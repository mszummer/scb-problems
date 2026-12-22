"""Give a solution and our reference the same random requests, one after the other, and compare the answers.

    uv run --no-project --with httpx python -B work/pilot/harness/differ.py TASK CHECKPOINT SOLUTION [REFERENCE] [--sessions N] [--steps N]
                                                                           [--seed N] [--json FILE]

The specification says everything a client can observe, so two right solutions give the same answers. Each session starts with an empty store and
ends at the first difference, because afterwards the two stores differ. Score: the share of sessions without a difference. A difference is a mistake
of one of the two, or a gap in the specification: look at it before it counts against anybody.

A task brings a class `Fuzz` with `step(random)`: it returns ((method, path, options), kind) or a change of the clock, and learns from the reference's
answers in `learn`. `normal` takes out what the specification leaves open, such as the text of a message.
"""

import importlib
import json
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tasks")]

import httpx  # noqa: E402
from serve import Server  # noqa: E402


def same(left, right):
    """Equal as JSON: 1 is not 1.0 and not true."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(map(same, left, right))
    return left == right


class Side:
    """One of the two programs, with the cursors it has given."""

    def __init__(self, server):
        self.server = server
        self.http = httpx.Client(base_url=server.url, timeout=40)
        self.cursors = {}

    def send(self, method, path, options, list_key):
        """Cursors are opaque, so each side gets its own. `list_key` names the list that is read on."""
        options = dict(options)
        if options.get("params", {}).get("after") == "NEXT":
            options["params"] = {**options["params"], "after": self.cursors.get(list_key)}
            if options["params"]["after"] is None:
                del options["params"]["after"]
        response = self.http.request(method, path, **options)
        try:
            body = response.json()
        except ValueError:
            body = {"no JSON": response.text[:200]}
        if isinstance(body, dict) and "next" in body:
            self.cursors[list_key] = body["next"]
            body["next"] = body["next"] is not None
        return response.status_code, body


def session(fuzz, sides, seed, steps):
    """None, or the first difference with what led to it."""
    chance, history = random.Random(seed), []
    with ThreadPoolExecutor(2) as both:
        for number in range(steps):
            step = fuzz.step(chance)
            if "clock" in step:
                history.append(step)
                for side in sides:
                    side.server.clock(**step["clock"])
                continue
            answers = list(both.map(lambda side: side.send(step["method"], step["path"], step["options"], step.get("list")), sides))
            normal = [(status, fuzz.normal(step, status, body)) for status, body in answers]
            history.append({**step, "status": answers[1][0]})
            if normal[0][0] != normal[1][0] or not same(normal[0][1], normal[1][1]):
                return {"seed": seed, "step": number, "request": step, "solution": answers[0], "reference": answers[1], "before": history[-6:-1]}
            fuzz.learn(step, *answers[1])
    return None


def run(task, checkpoint, solution, reference=None, sessions=12, steps=400, seed=1):
    module = importlib.import_module(task)
    reference = reference or ROOT / task / "solutions" / f"checkpoint_{checkpoint}"
    prepare = getattr(module, "prepare", None)
    differences = []
    with Server(prepare=prepare) as left:
        with Server(port=left.port + 1, prepare=prepare) as right:
            left.start(solution, fresh=True)
            right.start(reference, fresh=True)
            for number in range(sessions):
                if number:
                    for server in (left, right):
                        server.again()
                found = session(module.Fuzz(checkpoint), (Side(left), Side(right)), seed * 1000 + number, steps)
                if found:
                    differences.append(found)
    return {"score": 1 - len(differences) / sessions, "sessions": sessions, "steps": steps, "differences": differences}


def main():
    arguments, options = sys.argv[1:], {}
    for name in ("--sessions", "--steps", "--seed", "--json"):
        if name in arguments:
            place = arguments.index(name)
            options[name[2:]] = arguments[place + 1]
            del arguments[place : place + 2]
    target = options.pop("json", None)
    result = run(arguments[0], int(arguments[1]), *arguments[2:4], **{name: int(value) for name, value in options.items()})
    print(f"== score {result['score']:.2f}: {len(result['differences'])} of {result['sessions']} sessions of {result['steps']} steps differ")
    for found in result["differences"]:
        print(f"-- seed {found['seed']}, step {found['step']}: {json.dumps(found['request'])[:600]}")
        print(f"   solution:  {json.dumps(found['solution'])[:500]}")
        print(f"   reference: {json.dumps(found['reference'])[:500]}")
    if target:
        Path(target).write_text(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
