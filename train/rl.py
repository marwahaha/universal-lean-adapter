import os
import shlex
from datetime import timedelta
from math import gcd
from pathlib import Path

from accelerate import PartialState
from accelerate.utils import broadcast_object_list
from peft import PeftModel
from transformers import AutoModelForCausalLM, TrainerCallback
from transformers.trainer_utils import PREFIX_CHECKPOINT_DIR
from trl import GRPOConfig, GRPOTrainer

from data import rules_rewriter
from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("reward")
from reward import LocalVerifier, QueueVerifier, migration_verifier, parallel_reward
from sft_checkpoint import sft_resume_checkpoint
from training import RewardCSV, load_training_data, lora_config, parser, training_options

CHECKPOINT_COMPLETE = ".complete"


class MarkGRPOCheckpoint(TrainerCallback):
    def __init__(self, resume_checkpoint=None):
        self.resume_checkpoint = resume_checkpoint

    def on_train_begin(self, args, state, control, **kwargs):
        if self.resume_checkpoint and state.is_world_process_zero:
            print(f"GRPO loaded checkpoint {self.resume_checkpoint} at global step {state.global_step}", flush=True)

    def on_save(self, args, state, control, **kwargs):
        PartialState().wait_for_everyone()
        if state.is_world_process_zero:
            checkpoint = Path(args.output_dir) / f"{PREFIX_CHECKPOINT_DIR}-{state.global_step}"
            (checkpoint / CHECKPOINT_COMPLETE).touch()


def grpo_resume_checkpoint(args):
    if args.resume_from_checkpoint is not None:
        return sft_resume_checkpoint(args.output_dir, args.resume_from_checkpoint, int(os.environ.get("WORLD_SIZE", "1")))
    if int(os.environ.get("SLURM_RESTART_COUNT", "0")) <= 0:
        return None
    complete = [
        (int(step), path)
        for path in args.output_dir.glob(f"{PREFIX_CHECKPOINT_DIR}-*")
        if (step := path.name.rsplit("-", 1)[-1]).isdigit() and (path / CHECKPOINT_COMPLETE).is_file()
    ]
    if complete:
        return str(max(complete)[1])
    return None


def grpo_config(args, evaluation):
    options = training_options(args, evaluation, use_reentrant=True)
    if evaluation:
        world_size = int(os.environ.get("WORLD_SIZE", "1"))
        group_multiple = args.num_generations // gcd(args.num_generations, world_size)
        options["per_device_eval_batch_size"] = (
            (args.batch_size + group_multiple - 1) // group_multiple * group_multiple
        )
    return GRPOConfig(
        **options,
        max_prompt_length=args.max_prompt,
        max_completion_length=args.max_completion,
        num_generations=args.num_generations,
        remove_unused_columns=False,
        model_init_kwargs=None if args.adapter else {"torch_dtype": "float32" if args.cpu else "bfloat16"},
        log_completions=False,
    )


def main():
    cli = parser("Verifier-reward GRPO for Lean migration.", learning_rate=5e-6, batch_size=2)
    cli.set_defaults(save_steps=None)
    cli.add_argument("--adapter", help="Trainable SFT LoRA checkpoint for --model.")
    cli.add_argument("--todo", nargs="+", type=Path, help="Train on unresolved files instead of the supplied pairs.")
    cli.add_argument("--source-root", type=Path, help="Original Lean corpus to resolve --todo source paths.")
    cli.add_argument("--todo-rules", type=Path, help="Apply these rules and recompile legacy todo records without a candidate.")
    cli.add_argument("--num-generations", type=int, default=2)
    verifier_cli = cli.add_mutually_exclusive_group(required=True)
    verifier_cli.add_argument("--verifier-command", help="Sandboxed command argv with {before} and {after} arguments.")
    verifier_cli.add_argument("--verifier-queue", type=Path, help="Shared queue directory for a Grace reward worker.")
    cli.add_argument("--verifier-cwd", type=Path, default=Path.cwd())
    cli.add_argument("--verifier-timeout", type=float, default=300)
    cli.add_argument("--verifier-workers", type=int, default=2, help="Worker processes per training rank.")
    args = cli.parse_args()
    if args.num_generations < 2:
        cli.error("--num-generations must be at least 2")
    if args.verifier_timeout <= 0:
        cli.error("--verifier-timeout must be positive")
    if args.adapter and not args.lora:
        cli.error("--adapter continues LoRA fine-tuning and is incompatible with --no-lora")
    if bool(args.todo) != bool(args.source_root):
        cli.error("--todo and --source-root must be supplied together")
    if args.todo_rules and not args.todo:
        cli.error("--todo-rules requires --todo")
    if args.save_steps is None:
        args.save_steps = 1 if args.lora else 100
    resume_checkpoint = grpo_resume_checkpoint(args)
    if resume_checkpoint is not None:
        print(f"Resuming GRPO from {resume_checkpoint}", flush=True)
    if args.verifier_queue:
        verifier = QueueVerifier(args.verifier_queue.resolve(), args.verifier_timeout)
        if args.windows:
            verifier = migration_verifier(verifier, args.verifier_timeout)
    else:
        command = tuple(shlex.split(args.verifier_command))
        placeholders = {"{before}", "{after}"}
        if not placeholders <= set(command) or command[0] in placeholders:
            cli.error("--verifier-command must start with an executable and include {before} and {after} arguments")
        verifier = LocalVerifier(command, args.verifier_cwd.resolve(), args.verifier_timeout)

    scripts = Path(os.environ.get("LEAN_MIGRATE_ROOT", Path.home() / "lean-migrate")) / "code/scripts"
    rewrite = rules_rewriter(scripts, args.todo_rules) if args.todo_rules else None
    tokenizer, train, val, example = load_training_data(args, rl=True, todo_rewrite=rewrite,
                                                        todo_verify=verifier.details)
    reference = example["full_completion"] if args.windows else example["completion"]
    if args.validation_pairs:
        state = PartialState(timeout=timedelta(seconds=max(600, args.verifier_timeout + 60)))
        result = [None]
        if state.is_main_process:
            try:
                result[0] = verifier(example["before"], reference, example["file"])
            except (OSError, RuntimeError, ValueError) as exc:
                result[0] = str(exc)
        reference_reward = broadcast_object_list(result)[0]
        if isinstance(reference_reward, str):
            raise SystemExit(f"Verifier preflight failed for {example['file']!r}: {reference_reward}")
    else:
        reference_reward = verifier(example["before"], reference, example["file"])
    if reference_reward < 0.9:
        raise SystemExit(
            f"Verifier preflight failed for the reference {example['file']!r}; "
            f"reward={reference_reward}; check sandbox, Lean environment and source imports."
        )
    print(f"Verifier preflight: reference_reward={reference_reward}", flush=True)

    config = grpo_config(args, val is not None)
    prompts_per_batch = config.generation_batch_size // args.num_generations
    if len(train) < prompts_per_batch:
        cli.error(f"GRPO needs at least {prompts_per_batch} training rows for this generation batch; got {len(train)}")

    model = args.model
    if args.adapter:
        dtype = "float32" if args.cpu else "bfloat16"
        base = AutoModelForCausalLM.from_pretrained(model, torch_dtype=dtype)
        model = PeftModel.from_pretrained(base, args.adapter, is_trainable=True)
    with parallel_reward(verifier, workers=args.verifier_workers, scripts=scripts if args.windows else None) as reward:
        trainer = GRPOTrainer(
            model=model,
            args=config,
            train_dataset=train,
            eval_dataset=val,
            processing_class=tokenizer,
            reward_funcs=reward,
            peft_config=lora_config(args.lora and not args.adapter),
            callbacks=[RewardCSV(), MarkGRPOCheckpoint(resume_checkpoint)],
        )
        trainer.train(resume_from_checkpoint=resume_checkpoint)
        trainer.save_model()
        if args.validation_pairs:
            trainer.save_metrics("eval", trainer.evaluate())


if __name__ == "__main__":
    main()
