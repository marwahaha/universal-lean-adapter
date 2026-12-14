import json
import random
import re
import sys
from collections import Counter
from glob import glob
from pathlib import Path

from windows import (
    FROM_VERSION, TO_VERSION, diagnostic_windows, diagnostics, diff_windows, migration_header, migration_versions,
    window_prompt,
)


def rules_rewriter(scripts, rules_dir):
    sys.path.append(str(scripts.resolve()))
    from apply_rules import Rules, apply

    rules = Rules(str(rules_dir.resolve()), {"removed_alias", "new_deprecation", "type_match"})
    return lambda source: apply(source, rules)[0]


def todo_candidate(row):
    source = row.get("after")
    if isinstance(source, str) and source.strip():
        return source, row["errors"]
    return None


def todo_start(row, original, module, rewrite=None, verify=None):
    if candidate := todo_candidate(row):
        return candidate
    errors = row["errors_unchanged"] if "errors_unchanged" in row else row["errors"]
    source = rewrite(original) if rewrite else original
    if source != original:
        try:
            info = verify(original, source, module)
        except TimeoutError:
            return original, errors
        if info.get("gate") != "timeout" and "errors_after" in info:
            return source, info["errors_after"]
    return original, errors


def make_prompt(before, errors, *, residual=False, from_version=FROM_VERSION, to_version=TO_VERSION,
                version_header=False):
    if not isinstance(errors, str):
        errors = json.dumps(errors, ensure_ascii=False)
    source_version, target_version = from_version.removeprefix("v"), to_version.removeprefix("v")
    instruction = (f"Repair the rules-applied source below so it compiles on Lean {target_version}.\n" if residual else
                   f"Migrate the Lean {source_version} source below so it compiles on Lean {target_version}.\n")
    header = migration_header(from_version, to_version) if version_header else ""
    label = "Rules-applied source" if residual else "Original source"
    return (
        header + instruction +
        "Preserve its meaning. Output only the complete migrated Lean source.\n\n"
        f"Lean {target_version} compiler errors:\n{errors}\n\n"
        f"{label}:\n{before}\n\nMigrated source:\n"
    )


def load_pairs(paths, tokenizer, *, max_prompt, max_completion, max_length, val_fraction, seed, limit=None,
               source_root=None, max_per_edit_signature=None, dedupe_files=False,
               excluded_sources=(), val_excluded_sources=(), reward_only=False, excluded_files=(),
               window_mode=None, input_counts=None, todo_rewrite=None, todo_verify=None, residual_eval_prompt=None,
               residual_sft=False, version_header=False):
    if not 0 <= val_fraction < 1:
        raise ValueError("Validation fraction must be in [0, 1).")
    if min(max_prompt, max_completion, max_length) < 1 or (limit is not None and limit < 1):
        raise ValueError("Token budgets and sample limit must be positive.")
    if max_per_edit_signature is not None and max_per_edit_signature < 1:
        raise ValueError("The edit signature cap must be positive.")
    if residual_eval_prompt is not None and (window_mode != "eval" or source_root is None):
        raise ValueError("Residual evaluation requires todo files and windowed evaluation.")
    rows = []
    too_long = 0
    paths = expand_jsonl_paths(paths)
    seen = {}
    if source_root is not None:
        source_root = source_root.resolve(strict=True)
    for path in paths:
        for line_no, line in read_jsonl(path):
            try:
                pair = json.loads(line)
                file = pair.get("file", pair.get("module"))
                if not isinstance(file, str) or not file.strip():
                    raise ValueError("file must be a non-empty string")
                key = file_key(file)
                origin = pair.get("source")
                system_prompt = pair.get("system_prompt")
                if system_prompt is not None and (window_mode != "sft" or not isinstance(system_prompt, str)):
                    raise ValueError("system_prompt requires windowed SFT and must be a string")
                sft_only = is_sft_only(pair)
                if key in excluded_files or source_family(origin) in excluded_sources or (reward_only and sft_only):
                    continue
                versions = migration_versions(pair)
                pair_key = (key, versions["from"], versions["to"])
                previous = seen.get(pair_key) if dedupe_files else None
                if previous is not None and (origin != "teacher" or source_family(rows[previous][0][0]["source"]) != "override"):
                    continue
                repair_source = None
                if source_root is None:
                    before, after, errors = (pair[key] for key in ("before", "after", "errors_before"))
                    if not isinstance(after, str) or not after.strip():
                        raise ValueError("after must be a non-empty string")
                else:
                    source_file = source_path(file, module="file" not in pair)
                    source = (source_root / source_file).resolve(strict=True)
                    source.relative_to(source_root)
                    errors = pair["errors_unchanged"] if "errors_unchanged" in pair else pair["errors"]
                    before, after = source.read_text(encoding="utf-8"), None
                    if residual_eval_prompt is not None:
                        candidate = todo_candidate(pair)
                        if candidate is None:
                            raise ValueError("residual evaluation needs a saved rules-applied after and its errors")
                        repair_source, errors = candidate
                        system_prompt = residual_eval_prompt
                    elif window_mode != "eval":
                        repair_source, errors = todo_start(pair, before, file, todo_rewrite, todo_verify)
                if not isinstance(before, str) or not before.strip():
                    raise ValueError("before must be a non-empty string")
                signature = ()
                if max_per_edit_signature is not None and source_family(origin) != "override":
                    signature = edit_signature(pair.get("edits", []))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{path}:{line_no}: invalid migration pair: {exc}") from exc

            def fits(prompt, completion):
                if len(tokenizer.encode(prompt)) > max_prompt:
                    return False
                if completion is None:
                    return True
                eos = tokenizer.eos_token
                target = completion if completion.endswith(eos) else completion + eos
                return (len(tokenizer.encode(target, add_special_tokens=False)) <= max_completion
                        and len(tokenizer.encode(prompt + target)) <= max_length)

            base = {"file": file, "before": before, "source": origin, "sft_only": sft_only, **versions}
            prompt_versions = dict(from_version=versions["from"], to_version=versions["to"],
                                   version_header=version_header)
            start_source = before if repair_source is None else repair_source
            if window_mode == "rl":
                base["repair_source"] = start_source
            if residual_eval_prompt is not None:
                base.update(repair_source=start_source, system_prompt=system_prompt)
            if window_mode:
                if after is None or (window_mode == "eval" and any(line > 0 for line, _ in diagnostics(errors))):
                    parts = [(a, b, None) for a, b in diagnostic_windows(start_source, errors)]
                else:
                    parts = diff_windows(before, after)
                def fitting_windows(parts):
                    records = []
                    spans = [(a, b) for a, b, _ in parts]
                    for a, b, replacement in parts:
                        prompt = window_prompt(start_source, errors, a, b, other_windows=spans,
                                               residual=residual_sft or system_prompt is not None or start_source != before,
                                               **prompt_versions)
                        completion = replacement
                        if system_prompt is not None:
                            prompt = [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]
                            n_prompt = len(tokenizer.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True))
                            if n_prompt > max_prompt:
                                continue
                            if window_mode == "sft":
                                completion = [{"role": "assistant", "content": replacement}]
                                n_total = len(tokenizer.apply_chat_template(prompt + completion, tokenize=True))
                                fits_window = n_total <= max_length and n_total - n_prompt <= max_completion
                            else:
                                fits_window = True
                        else:
                            fits_window = fits(prompt, replacement if window_mode == "sft" else None)
                        if fits_window:
                            records.append({"prompt": prompt, "completion": completion, "window_start": a,
                                            "window_end": b})
                    return records

                windows_fit = fitting_windows(parts)
                if not windows_fit and parts and window_mode == "sft" and source_family(origin) == "override":
                    windows_fit = fitting_windows(diff_windows(before, after, narrow=True))
                if window_mode == "eval":
                    records = ([{**base, "completion": after, "windows": windows_fit}]
                               if parts and len(windows_fit) == len(parts) else [])
                else:
                    records = [{**base, **window, "full_completion": after} for window in windows_fit]
            else:
                prompt = make_prompt(start_source, errors, residual=start_source != before, **prompt_versions)
                records = [{**base, "prompt": prompt, "completion": after}] if fits(prompt, after) else []
            if not records:
                too_long += 1
                continue
            if previous is None:
                seen[pair_key] = len(rows)
                rows.append((records, signature, path))
            else:
                rows[previous] = records, signature, path
    if not rows:
        raise ValueError(f"No usable records in {paths} ({too_long} exceeded token budgets).")

    rng = random.Random(seed)
    rng.shuffle(rows)
    if limit is not None:
        rows = rows[:limit]
    all_files = {file_key(group[0]["file"]) for group, _, _ in rows}
    files = sorted({file_key(group[0]["file"]) for group, _, _ in rows
                    if source_family(group[0]["source"]) not in val_excluded_sources})
    rng.shuffle(files)
    n_val = min(len(files), len(all_files) - 1, max(1, int(len(files) * val_fraction))) if val_fraction else 0
    val_files = set(files[:n_val])
    train, val, signatures = [], [], Counter()
    for group, signature, path in rows:
        if input_counts is not None:
            counts = input_counts.setdefault(path, {"eligible": 0, "train": 0, "validation": 0})
            counts["eligible"] += len(group)
        row = group[0]
        if file_key(row["file"]) in val_files:
            if source_family(row["source"]) not in val_excluded_sources:
                val.extend(group)
                if input_counts is not None:
                    counts["validation"] += len(group)
        elif not signature or signatures[signature] < max_per_edit_signature:
            train.extend(group)
            if input_counts is not None:
                counts["train"] += len(group)
            if signature:
                signatures[signature] += 1
    return train, val, too_long


def source_family(source):
    return source.split("+", 1)[0] if isinstance(source, str) else source


DECLARATION = re.compile(
    r"^[ \t]*(?:@\[[^\]\n]*\][ \t]*)?(?:(?:private|protected|noncomputable|unsafe|partial)\s+)*"
    r"(?:theorem|lemma|def|abbrev|opaque|axiom|instance|class|structure|inductive)\s+(\S+)", re.MULTILINE
)


def removes_declaration(before, after):
    return len(DECLARATION.findall(after)) < len(DECLARATION.findall(before))


def is_sft_only(row):
    kinds = {edit.get("kind") for edit in row.get("edits", ()) if isinstance(edit, dict)}
    source = row.get("source")
    sources = source.split("+") if isinstance(source, str) else ()
    if row.get("sft_only") or "drop_dup_decls" in kinds or "drop_dup_decls" in sources:
        return True
    before, after = row.get("before"), row.get("after")
    return ("drop_no_goals" in kinds and "errfix" in sources and isinstance(before, str)
            and isinstance(after, str) and removes_declaration(before, after))


def sft_only_files(paths):
    files = set()
    for path in expand_jsonl_paths(paths):
        for _, line in read_jsonl(path):
            row = json.loads(line)
            if is_sft_only(row):
                files.add(file_key(row.get("file", row.get("module"))))
    return files


CORPUS_ROOTS = ("Definitions", "Theorems", "Solutions", "Mathlib")


def file_key(file):
    """Module key (e.g. `Theorems.hex_aa.hex_bb.Thm_X`, `Mathlib.Data.Nat.Basic`) of a module name or of any
    path to its .lean file, whatever the prefix (`/tmp/x/corpus/envs/ENV/`, `.lake/packages/mathlib/`, ...)."""
    file = str(file)
    if file.endswith(".lean"):
        parts = Path(file[:-len(".lean")]).parts
    elif "/" in file:
        parts = Path(file).parts
    else:
        parts = tuple(file.split("."))
    roots = [i for i, part in enumerate(parts[:-1]) if part in CORPUS_ROOTS]
    if roots:
        parts = parts[roots[-1]:]
    elif "envs" in parts:
        parts = parts[parts.index("envs") + 2:]
    return ".".join(parts)


def module_path(module):
    parts = module.split(".")
    if any(not part or any(c in part for c in ("/", "\\", "\0")) for part in parts):
        raise ValueError(f"Invalid Lean module: {module!r}")
    return Path(*parts).with_suffix(".lean")


def source_path(file, *, module):
    if module:
        return module_path(file)
    path = Path(file)
    parts = path.parts
    if parts[:2] == ("/", "tmp") and parts[3:5] == ("corpus", "envs"):
        return Path(*parts[4:])
    return path


def expand_jsonl_paths(paths):
    if isinstance(paths, (str, Path)):
        paths = [paths]
    expanded = {}
    for pattern in paths:
        matches = sorted(glob(str(pattern)))
        if not matches:
            raise FileNotFoundError(f"No JSONL files match {pattern}")
        for name in matches:
            path = Path(name).resolve()
            expanded.setdefault(path, None)
    return list(expanded)


POSITIONAL_EDIT_KINDS = frozenset({
    "drop_no_goals", "drop_dup_decls", "drop_bad_alts", "fix_map_aemeasurable", "fix_pairwise_commute",
    "fix_ne_commute", "drop_bad_named_args", "bump_heartbeats", "requalify_unknown", "tfae_out_1based",
    "rw_to_erw", "shim_nhds_compact", "simp_coeff_add", "qualify_shadowed", "disch_aesm", "swap_convert_bullets",
})


def edit_signature(edits):
    if not isinstance(edits, list):
        raise ValueError("edits must be a list")
    signature = set()
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("each edit must be an object")
        kind = edit.get("kind")
        if kind in ("imports", "decl_imports"):
            added = edit["added"]
            if not isinstance(added, list) or not all(isinstance(module, str) for module in added):
                raise ValueError("added imports must be a list of module names")
            signature.update((kind, "", module) for module in added)
            continue
        if kind in POSITIONAL_EDIT_KINDS:
            signature.add((kind, "", ""))
            continue
        replacement = "" if kind in ("app1", "swap2", "explicit_to_named", "drop_arg") else edit["new"]
        change = (edit.get("kind", ""), edit["old"], replacement)
        if not all(isinstance(value, str) for value in change):
            raise ValueError("edit kind, old and new must be strings")
        signature.add(change)
    return tuple(sorted(signature))


def read_jsonl(path):
    with Path(path).open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            if line.strip():
                yield line_no, line
