#!/bin/bash
# score.sh TASK N APP_DIR : tests 1..N of a task against somebody's solution. Prints passed/total for all tests, for the core
# tests and for each test file, then the tests that failed. The log is in /tmp/logs/solve/TASK_N.log.
K=$(cd "$(dirname "$0")" && pwd); . "$K/common.sh"
task=$1; n=$2; app=$(realpath "$3"); cd "$REPO" || exit 2; L=/tmp/logs/solve; mkdir -p "$L"; base=/tmp/pt_solve_$$
[ -f "$app/ferrite.json" ] || { echo "no ferrite.json in $app"; exit 2; }
files=""; for k in $(seq 1 "$n"); do files="$files $task/tests/test_checkpoint_$k.py"; done
run_tests "$task" "$app" "$n" "$base" --collect-only -m "not functionality and not error" $files > "$L/${task}_$n.core" 2>&1
run_tests "$task" "$app" "$n" "$base" -rA --tb=short $files > "$L/${task}_$n.log" 2>&1
python3 - "$L/${task}_$n.core" "$L/${task}_$n.log" <<'EOF'
import re, sys
from collections import Counter
name = lambda line: re.split(r" - ", line.split("tests/", 1)[1].strip())[0]
core = {name(l) for l in open(sys.argv[1], errors="replace") if re.match(r"\S*tests/test_checkpoint_\d+\.py::", l)}
got = {}
for l in open(sys.argv[2], errors="replace"):
    m = re.match(r"(PASSED|FAILED|ERROR) (\S*tests/.*)", l)
    if m and got.get(name(m[2])) in (None, "PASSED"):
        got[name(m[2])] = m[1]
if not got:
    print("NO RESULTS, see the log"); print(open(sys.argv[2], errors="replace").read()[-1500:]); sys.exit(2)
part = lambda ids: f"{sum(got[i] == 'PASSED' for i in ids)}/{len(ids)}"
print(f"== all {part(got)}, core {part([i for i in got if i in core])}")
files = Counter(i.split("::")[0] for i in got)
key = lambda f: int(re.search(r"\d+", f)[0])
print("by checkpoint: " + ", ".join(f"{key(f)}: {part([i for i in got if i.startswith(f + '::')])}" for f in sorted(files, key=key)))
bad = [i for i in got if got[i] != "PASSED"]
for i in bad[:60]:
    print(got[i], "core" if i in core else "    ", i[:150])
if len(bad) > 60: print(f"... and {len(bad) - 60} more")
EOF
panics $(find "$base" -name dev.log); rm -rf "$base"
