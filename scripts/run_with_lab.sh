#!/bin/bash
# Run the rule lab in the background next to the streamer (used by rule_gen_loop.slurm with LAB_BUCKET).
#   run_with_lab.sh N <N words: rule_lab command> <streamer command...>
# The lab stops by itself once the streamer has written run_summary.json; if the streamer fails, the lab
# is stopped too (its state is saved after every bucket, so --resume continues both).
set -uo pipefail
n="$1"; shift
lab=("${@:1:$n}"); shift "$n"
"${lab[@]}" &
lab_pid=$!
"$@"
rc=$?
if [ "$rc" -eq 0 ]; then
    wait "$lab_pid"
else
    kill "$lab_pid" 2>/dev/null
    wait "$lab_pid" 2>/dev/null
fi
exit "$rc"
