# Sourced by the other scripts: paths, tool versions and the pytest command.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# with_deps TASK : `--with X` for each entry of the task's test_dependencies
with_deps() {
  sed -n '/^test_dependencies:/,/^[a-z]/p' "$REPO/$1/config.yaml" | sed -n 's/^ *- *//p' | sed 's/^/--with /' | tr '\n' ' '
}

# has_memory : whether /dev/shm has room for a server and its build, which take about half a GB, and lets programs run
has_memory() {
  [ "$(df --output=avail -m /dev/shm 2>/dev/null | tail -1)" -gt 2000 ] 2>/dev/null &&
    ! grep -E '^[^ ]+ /dev/shm ' /proc/mounts | grep -qw noexec
}

# run_tests TASK SOLUTION_DIR CHECKPOINT BASETEMP args... : pytest against a solution
# The disks of the sandboxes stall for up to ten seconds, and the local runtime writes its state all the time. So the servers
# work in memory if there is room. Only their logs are left in BASETEMP then.
run_tests() {
  local task=$1 solution=$2 checkpoint=$3 base=$4 work=$4 code; shift 4
  has_memory && work=/dev/shm/$(basename "$base")
  uv run --no-project --with pytest==9.0.3 --with pytest-timeout==2.4.0 $(with_deps "$task") \
    pytest -p no:cacheprovider --basetemp="$work" --checkpoint "checkpoint_$checkpoint" -q --timeout=900 \
    --entrypoint "ferrite dev --dir $solution" "$@"
  code=$?
  if [ "$work" != "$base" ] && [ -d "$work" ]; then
    mkdir -p "$base"; (cd "$work" && find . -name dev.log -exec cp --parents {} "$base" \;); rm -rf "$work"
  fi
  return $code
}

# panics LOG... : how often the application panicked, and where. The CLI starts a dead process again and delivers its request
# once more, so the tests can be green all the same. Prints one line that starts with "==".
panics() {
  [ $# -gt 0 ] || { echo "== panics: unknown, the application left no log"; return; }
  local found; found=$(cat "$@" 2>/dev/null | grep -oE 'panicked at [^ "\\]+' | sed -E 's/panicked at .*\/(src|vendor)\//\1\//; s/:$//' | sort | uniq -c | tr -s ' \n' ' ')
  echo "== panics: ${found:-none}"
}

# leftovers TASK : app processes still running, and build output inside the task
leftovers() {
  echo "leftover processes: $(pgrep -fc "target/debug/$1"); stray build output: $(find "$REPO/$1" \( -name target -o -name .ferrite -o -name __pycache__ -o -name vendor \) | wc -l)"
}
