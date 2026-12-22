"""Put the specifications of the pilot together, as a solver gets them.

    python3 work/pilot/specs.py TASK LAST_CHECKPOINT OUTPUT_DIR

The checkpoint without its canary and with the start command filled in; from 2 on the section "Upgrade"; then what else counts. The first
checkpoint has that text in full, later ones only the numbers, which come from work/pilot/TASK/baseline/N.json (evaluate.py, parts
efficiency and speed, on our reference).
"""

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "harness"), str(HERE / "tasks")]
NAMES = {"calls": "calls", "kB": "kB", "cpu_ms": "processor ms"}
LATER = """### What else counts

As before: right answers most, then bad times, what the service spends, and
speed. The mix of 100 requests, and what a plain and correct solution of this
part needs:

"""
# With the second scoring, whose baselines have the part `pause`: the wait counts, and speed does not.
LATER_WITH_WAIT = """### What else counts

As before: right answers most, then bad times, how long clients wait when an
instance dies, and what the service spends. The mix of 100 requests, and what a
plain and correct solution of this part needs:

"""


def table(head, rows):
    lines = [head, ["---"] * len(head), *rows]
    return "".join("| " + " | ".join(map(str, line)) + " |\n" for line in lines) + "\n"


def numbers(task, checkpoint):
    """The mix and the baseline of one checkpoint."""
    module = __import__(task)
    mix = module.Load.MIX[max(stage for stage in module.Load.MIX if stage <= checkpoint)]
    # What a kind is called before something exists that its usual name speaks of: {kind: (first checkpoint with the usual name, name before it)}
    early = {kind: name for kind, (first, name) in getattr(module, "EARLY_KINDS", {}).items() if checkpoint < first}
    kinds = {**module.KINDS, **early}
    base = json.loads((HERE / task / "baseline" / f"{checkpoint}.json").read_text())
    text = table(["Kind of request", "Of 100"], [(kinds[kind], count) for kind, count in mix.items()])
    rows = [(name, *(f"{row[measure]:.1f}" for measure in NAMES)) for name, row in base["efficiency"]["measures"].items()]
    text += table(["For each right answer", *NAMES.values()], rows)
    if "pause" in base:
        # The second version of the scoring (score2.py): the wait counts, and speed does not.
        wait = base["pause"]["measures"]["while instances die"]["worst_s"]
        return text + f"The longest wait when an instance dies: {wait:.1f} seconds.\n"
    speed = base["speed"]["measures"]
    return text + (f"With calls of 3 ms: {speed['alone']['p50_ms']:.0f} ms for a request of a single client (median), and\n"
                   f"{speed['crowd']['req_s']:.0f} requests a second with 48 clients.\n")


def later(task, checkpoint):
    base = json.loads((HERE / task / "baseline" / f"{checkpoint}.json").read_text())
    return LATER_WITH_WAIT if "pause" in base else LATER


def main():
    task, last, output = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
    output.mkdir(parents=True, exist_ok=True)
    own = HERE / task
    for checkpoint in range(1, last + 1):
        text = (HERE.parent / task / f"checkpoint_{checkpoint}.md").read_text()
        text = re.sub(r"<!-- BENCHMARK DATA.*?-->\n", "", text, flags=re.S).rstrip() + "\n\n"
        text = text.replace("%%%ENTRYPOINT:entry_command%%%", "ferrite dev --dir app")
        if checkpoint > 1:
            text += (own / "upgrade.md").read_text().rstrip() + "\n\n" + (own / f"upgrade_{checkpoint}.md").read_text().rstrip() + "\n\n"
        text += (later(task, checkpoint) if checkpoint > 1 else (own / "quality.md").read_text().rstrip() + "\n\n") + numbers(task, checkpoint)
        if re.search(r"canary|SENTINEL|%%%", text):
            raise SystemExit(f"checkpoint {checkpoint} is not clean")
        (output / f"spec_{checkpoint}.md").write_text(text)
        print(f"spec_{checkpoint}.md: {len(text.splitlines())} lines")


if __name__ == "__main__":
    main()
