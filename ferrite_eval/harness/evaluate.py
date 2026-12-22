"""Evaluate a solution of one checkpoint.

    python3 work/pilot/harness/evaluate.py TASK CHECKPOINT SOLUTIONS [PART ...] [--seed N] [--baseline FILE] [--json FILE]

SOLUTIONS is a pattern such as 'work/solve/ledger_core/run_1/stage_{}'; the upgrades need the versions before. PART is any of tests, differential,
efficiency, speed, faults, restart, killed, beside; all without it. Prints each part and, with a baseline, the total.

| Part | What | Weight in the total |
| --- | --- | --- |
| tests | mean of the shares of all tests and of the core tests that pass | 0.30 |
| differential | random requests to the solution and to our reference: share of the sessions without a different answer (differ.py) | 0.15 |
| efficiency | calls (half), bytes and processor time (a quarter each) for each right answer, against the baseline | 0.15 |
| speed | requests a second and time of one request, when every call takes as long as on the hosted platform | none: only by name. Three seeds gave three orders |
| faults | calls that fail or lose their reply, messages delivered twice, killed instances | 0.10 |
| restart | the new version on the data of the old one, one step and the whole way | 0.09 |
| killed | the same while instances are killed | 0.03 |
| beside | the same while the old version still runs beside it | 0.03 |
| pause | the longest time a client waits when an instance dies, reads and changes | 0.10 |
| refusals | a change that was refused stays refused when its request is delivered again after the reason has gone | 0.05 |
| lost | as faults, but a lost reply stays lost when the SDK repeats the call, so the program has to deal with it | none: only by name |
| frozen | an instance stands still for longer than others need to take over, then goes on as if nothing had been: no answer from an old state | none: only by name |
| killed_early | as killed, but the first instances of the new version die while they start. `killed` begins when the CLI says `ready`, which is after the
  first answer: a migration that runs before that is never cut off there | none: only by name |

This is the second scoring, in force since 2026-12-21. Efficiency: r is how many times better than the baseline a solution is, and it gets log2(r) / 4
between 0 and 1: 0 for as good, 0.25 for twice as good, 1 for 16 times. Pause: 8 s get 0 and 0.25 s get 1, and each halving is worth the same. Both
are multiplied with the share of right answers. What is right or wrong has 0.75 of the total. Nothing is a gate.
"""

import importlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tasks")]

import differ  # noqa: E402
from proxy import CHANGES, Faults  # noqa: E402
from serve import Server  # noqa: E402
from task import WRONG, expect, outcomes  # noqa: E402

WEIGHTS = {"tests": 0.30, "differential": 0.15, "faults": 0.10, "refusals": 0.05, "restart": 0.09, "killed": 0.03, "beside": 0.03,
           "efficiency": 0.15, "pause": 0.10}
BEST_RATIO = 16
WORST_PAUSE_S, BEST_PAUSE_S = 8.0, 0.25
LIMIT_S = 8.0
STEADY_RATE, STEADY_SECONDS = 40, 20
BUSY_CLIENTS, BUSY_REQUESTS = 16, 1500
HOSTED_DELAY_S = 0.0015  # One way.
PAUSE_SECONDS, PAUSE_BETWEEN_KILLS_S = 50, 8  # Longer than any pause seen so far, so that one is over before the next begins.
REFUSALS = 12  # Each ends with the death of all instances.
EARLY_DEATHS_S = (0.01, 0.02, 0.05, 0.12, 0.2, 0.35, 0.08, 0.6)  # How long each of the first processes of a new version lives.
# How long `frozen` lasts, and an instance stands still in it. Requests that the platform had handed to it are lost for so long: a client gets a 504 after
# 15 s and asks again, and in a direct trial most changes needed 15 to 30 s. With 12 s nothing had changed yet, and a leader that never checks passed.
FROZEN_SECONDS, FROZEN_S, THAWED_S = 170, 36, 5
MOST_UNKNOWN = 0.05  # Of the requests in `frozen`. Sound programs had 1 to 8 of 6800. If changes hardly ever get through, the part shows nothing.


def share(results):
    return sum(outcome == "ok" for outcome in results.values()) / max(1, len(results))


def between(value):
    return min(1.0, max(0.0, value))


def efficiency_score(times_better):
    return between(math.log2(times_better) / math.log2(BEST_RATIO))


def pause_score(seconds):
    return between(math.log2(WORST_PAUSE_S / seconds) / math.log2(WORST_PAUSE_S / BEST_PAUSE_S))


def percentile(values, part):
    return sorted(values)[max(0, int(len(values) * part) - 1)]


def drive(load, requests, clients, rate=None):
    """Send the requests; returns the results, the times they took and the time of all."""
    spent, begun = [], time.perf_counter()

    def one(numbered):
        number, request = numbered
        if rate:
            time.sleep(max(0.0, begun + number / rate - time.perf_counter()))
        start = time.perf_counter()
        right = load.send(request)
        spent.append(time.perf_counter() - start)
        return right

    with ThreadPoolExecutor(clients) as pool:
        results = list(pool.map(one, enumerate(requests)))
    return results, spent, time.perf_counter() - begun


class SlowAfterThaw:
    """For `frozen`: for a moment after an instance goes on, the replies to changes take a while. Else its next commit fails within a millisecond, it knows
    that others have taken over, and hardly any read comes in between: a leader that never looks whether it still leads got through that way."""

    stall_s = 1.5

    def __init__(self):
        self.until = 0.0
        self.stalled = 0

    def thaw(self):
        self.until = time.monotonic() + self.stall_s

    def decide(self, op, *_):
        if op.startswith(CHANGES) and time.monotonic() < self.until:
            self.stalled += 1
            return "stall"
        return None


class Evaluation:
    def __init__(self, task, checkpoint, pattern, seed):
        self.name, self.checkpoint, self.pattern, self.seed = task, checkpoint, pattern, seed
        self.first_answers_s = []
        self.task = importlib.import_module(task)

    def solution(self, version=None):
        return Path(self.pattern.format(version or self.checkpoint))

    def server(self):
        return Server(prepare=getattr(self.task, "prepare", None))

    # The parts

    def tests(self):
        command = ["bash", str(ROOT / "ferrite_eval/score.sh"), self.name, str(self.checkpoint), str(self.solution().resolve())]
        text = subprocess.run(command, capture_output=True, text=True).stdout
        found = re.search(r"== all (\d+)/(\d+), core (\d+)/(\d+)", text)
        if not found:
            return {"score": 0.0, "text": text[-1500:]}
        passed, count, core, cores = map(int, found.groups())
        failed = [line for line in text.splitlines() if line.startswith(("FAILED", "ERROR"))]
        panics = re.search(r"== panics: (.*)", text)
        return {"score": (passed / count + core / cores) / 2, "all": f"{passed}/{count}", "core": f"{core}/{cores}", "failed": failed,
                "panics": panics and panics[1]}

    def differential(self):
        if not hasattr(self.task, "Fuzz"):
            return {"score": None, "text": "the task has no Fuzz yet"}
        return differ.run(self.name, self.checkpoint, self.solution(), seed=self.seed)

    def efficiency(self):
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            proxy = server.attach()
            load = self.task.Load(server, self.checkpoint, self.seed)
            measures, pids = {}, server.pids()
            for size, amount in load.SIZES.items():
                load.fill(amount)
                for way in ("steady", "busy"):
                    steady = way == "steady"
                    requests = load.draw(STEADY_RATE * STEADY_SECONDS if steady else BUSY_REQUESTS)
                    (calls, volume), cpu = proxy.snapshot(), server.processor_seconds()
                    results, spent, seconds = drive(load, requests, BUSY_CLIENTS, STEADY_RATE if steady else None)
                    after, cpu = proxy.snapshot(), server.processor_seconds() - cpu
                    right = sum(result is True for result in results)
                    each = max(right, 1)
                    measures[f"{size}, {way}"] = {
                        "calls": (after[0] - calls) / each, "kB": (after[1] - volume) / each / 1000, "cpu_ms": cpu / each * 1000,
                        "right": right / len(results), "req_s": len(results) / seconds, "p99_ms": percentile(spent, 0.99) * 1000,
                    }
            audit = outcomes(load.audits())
            audit["no instance died"] = "ok" if server.pids() == pids else "an instance died"
            return {"measures": measures, "audit": audit, "last_error": load.last_error}

    def speed(self):
        """Every call takes as long as on the hosted platform, so waiting decides and not the machine."""
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            proxy = server.attach()
            load = self.task.Load(server, self.checkpoint, self.seed)
            load.fill(load.SIZES["small"])
            proxy.delay_s = HOSTED_DELAY_S
            measures = {}
            for name, clients, count in (("alone", 1, 150), ("crowd", 48, 1200)):
                results, spent, seconds = drive(load, load.draw(count), clients)
                right = sum(result is True for result in results)
                measures[name] = {"req_s": right / seconds, "p50_ms": percentile(spent, 0.5) * 1000, "p99_ms": percentile(spent, 0.99) * 1000,
                                  "right": right / len(results)}
            return {"measures": measures, "last_error": load.last_error}

    def lost(self):
        """The same checks as `faults`, with replies that stay lost for the SDK's own repetition and one more."""
        return self.faults(Faults(self.seed, lose=0.03, stubborn=2))

    def faults(self, kinds=None):
        """Clients go on while calls fail and instances die. When all is well again, everything has to add up."""
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            proxy = server.attach()
            load = self.task.Load(server, self.checkpoint, self.seed, patient=True)
            load.fill(load.SIZES["small"] // 3)
            proxy.faults = faults = kinds or Faults(self.seed)
            over = threading.Event()

            def murder():
                number = 0
                while not over.wait(5):
                    number += 1
                    server.kill(sorted(server.pids())[number % server.instances])

            killer = threading.Thread(target=murder)
            killer.start()
            try:
                results, spent, _ = drive(load, load.draw(1200), 8)
            finally:
                over.set()
                killer.join()
            proxy.faults = None
            time.sleep(3)
            checks = outcomes(load.audits())
            wrong = sum(result is False for result in results)
            checks["every answer was right"] = "ok" if not wrong else f"{wrong} of {len(results)} wrong, at last {load.last_error}"
            checks["everybody was answered"] = "ok" if not load.gave_up else f"{load.gave_up} got no answer"
            return {"checks": checks, "score": share(checks), "faults": dict(faults.done), "unknown": sum(r is None for r in results),
                    "p99_s": percentile(spent, 0.99)}

    def pause(self):
        """The usual mix at a steady rate while one instance after the other dies, and nothing else goes wrong. Clients ask again until they are
        answered, so the longest time is what a client loses by a death."""
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            load = self.task.Load(server, self.checkpoint, self.seed, patient=True)
            load.fill(load.SIZES["small"])
            over, kills = threading.Event(), []

            def murder():
                while not over.wait(PAUSE_BETWEEN_KILLS_S):
                    server.kill(sorted(server.pids())[len(kills) % server.instances])
                    kills.append(time.perf_counter())

            killer = threading.Thread(target=murder)
            killer.start()
            try:
                results, spent, _ = drive(load, load.draw(STEADY_RATE * PAUSE_SECONDS), BUSY_CLIENTS, STEADY_RATE)
            finally:
                over.set()
                killer.join()
            time.sleep(3)
            checks = outcomes(load.audits())
            wrong = sum(result is False for result in results)
            checks["every answer was right"] = "ok" if not wrong else f"{wrong} of {len(results)} wrong, at last {load.last_error}"
            row = {"worst_s": max(spent), "p99_s": percentile(spent, 0.99), "p50_ms": percentile(spent, 0.5) * 1000,
                   "over_1_s": sum(seconds > 1 for seconds in spent), "kills": len(kills), "unknown": sum(r is None for r in results)}
            return {"score": pause_score(row["worst_s"]) * share(checks), "measures": {"while instances die": row}, "checks": checks}

    def frozen(self):
        """One instance after the other is stopped for a while, as a machine does that is short of memory or is being moved, and then goes on. It has not
        noticed, and may still think that it leads. No request may be answered from what it knew before, and nothing that it had begun may undo what others
        have done since. Right after it goes on, the replies to changes are slow, see SlowAfterThaw."""
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            proxy = server.attach()
            load = self.task.Load(server, self.checkpoint, self.seed, patient=True)
            load.fill(load.SIZES["small"])
            proxy.faults = slow = SlowAfterThaw()
            over, stops = threading.Event(), []

            def freeze():
                while not over.wait(THAWED_S):
                    pid = server.pids()[sorted(server.pids())[len(stops) % server.instances]]
                    try:
                        os.kill(pid, signal.SIGSTOP)
                        stops.append(pid)
                        over.wait(FROZEN_S)
                        slow.thaw()
                        os.kill(pid, signal.SIGCONT)
                    except ProcessLookupError:
                        pass

            freezer = threading.Thread(target=freeze)
            freezer.start()
            try:
                results, spent, _ = drive(load, load.draw(STEADY_RATE * FROZEN_SECONDS), BUSY_CLIENTS, STEADY_RATE)
            finally:
                over.set()
                freezer.join()
            proxy.faults = None
            time.sleep(3)
            checks = outcomes(load.audits())
            wrong = sum(result is False for result in results)
            checks["every answer was right"] = "ok" if not wrong else f"{wrong} of {len(results)} wrong, at last {load.last_error}"
            checks["everybody was answered"] = "ok" if not load.gave_up else f"{load.gave_up} got no answer"
            unknown = sum(result is None for result in results)
            checks["changes got through"] = "ok" if unknown <= MOST_UNKNOWN * len(results) else f"{unknown} of {len(results)} have no known outcome"
            row = {"worst_s": max(spent), "p99_s": percentile(spent, 0.99), "p50_ms": percentile(spent, 0.5) * 1000, "stops": len(stops),
                   "slow": slow.stalled, "unknown": unknown}
            return {"score": share(checks), "measures": {"while instances stand still": row}, "checks": checks}

    def refusals(self):
        """A change is refused and its client is told so. Before the request is acknowledged the reason goes away and all instances die, so the request
        is delivered again when it would be accepted. It may not take effect any more. One at a time, because the platform was seen to deliver a
        request only five times, within some 60 ms: just losing acknowledgements is over before the reason has gone, and finds nothing."""
        if not hasattr(self.task.Load, "refuse"):
            return {"score": None, "text": "the task has no refusals yet"}
        with self.server() as server:
            server.start(self.solution(), fresh=True)
            proxy = server.attach()
            load = self.task.Load(server, self.checkpoint, self.seed, patient=True)

            def about_to_refuse():
                time.sleep(0.2)  # The acknowledgements of the requests before are through by then.
                proxy.hold_next_ack_s = 1.5

            refused = 0
            for number in range(REFUSALS):
                refused += load.refuse(number, about_to_refuse)
                server.kill()
            time.sleep(8)
            checks = outcomes([("no refused change took effect", load.audit_refusals)])
            # Without refusals or without a held acknowledgement nothing was tested.
            if refused < REFUSALS / 2 or proxy.held < REFUSALS / 2:
                checks["enough was refused and left without acknowledgement"] = f"{refused} refused, {proxy.held} held of {REFUSALS}"
            return {"checks": checks, "score": share(checks), "refused": refused, "held": proxy.held}

    def first_answer(self, server, journey, before_s):
        """`before_s`: how long the clients have waited already when this is called."""
        method, path = journey.first_request()
        begun = time.time()
        response = journey.http.request(method, path)
        spent = before_s + time.time() - begun
        self.first_answers_s.append(round(spent, 2))
        expect(response.status_code == 200, "the first request got", response.status_code, response.text)
        expect(spent < LIMIT_S, f"the first answer took {spent:.1f} s")

    def step(self, server, journey, version, before_s=0.0):
        """The checks of one upgrade whose new version is already served."""
        journey.version = version
        first = ("the first answer", lambda: self.first_answer(server, journey, before_s))
        return outcomes([first, *journey.checks(version - 1)])

    def restart(self):
        """From the version before, and all the way from the first one."""
        steps, failed_before = {}, {}
        for first in dict.fromkeys((self.checkpoint - 1, 1)):
            if first < 1:
                return {"steps": {}, "score": None}
            with self.server() as server:
                journey = self.task.Journey(server)
                for version in range(first, self.checkpoint + 1):
                    name = f"{first} to {self.checkpoint}"
                    try:
                        server.start(self.solution(version), fresh=version == first)
                        if version == self.checkpoint:
                            steps[name] = self.step(server, journey, version, server.starting_s)
                        journey.version = version
                        if version < self.checkpoint:
                            journey.use(version)
                        server.stop()
                    except (RuntimeError, *WRONG) as error:
                        # A version on the way that fails is judged at its own checkpoint, and here only if it is the last.
                        wrong = {f"version {version}": f"{type(error).__name__}: {error}"[:400]}
                        if version == self.checkpoint:
                            steps[name] = wrong
                        else:
                            failed_before[name] = wrong
                        break
        steps = {name: step for name, step in steps.items() if step}
        result = {"steps": steps, "score": sum(map(share, steps.values())) / max(1, len(steps)), "first_answers_s": self.first_answers_s}
        return {**result, "failed_before": failed_before} if failed_before else result

    def disturbed(self, disturb, early=None):
        """One upgrade, with something going on for a while after the new version was started and clients working all the time. `early` is called
        with the server right before the new version starts."""
        before = self.checkpoint - 1
        if before < 1:
            return {"checks": {}, "score": None}
        with self.server() as server:
            journey = self.task.Journey(server)
            server.start(self.solution(before), fresh=True)
            journey.version = before
            journey.use(before)
            kept = server.keep_binary()
            server.stop()
            try:
                if early:
                    early(server)
                server.start(self.solution())
                end = disturb(server, kept)
                journey.version = self.checkpoint

                def work(worker):
                    number = worker
                    while time.time() < end:
                        journey.meanwhile(number, before)
                        number += 4

                def all_answered():
                    with ThreadPoolExecutor(4) as pool:
                        list(pool.map(work, range(4)))

                checks = outcomes([("requests meanwhile", all_answered)])
                server.end_beside()
                time.sleep(2)
                checks |= self.step(server, journey, self.checkpoint)
            except RuntimeError as error:
                checks = {"the new version": str(error)[:400]}
            return {"checks": checks, "score": share(checks)}

    def killed_early(self):
        deaths = []  # For each: whether it came before the CLI said `ready`.

        def early(server):
            seen, lives = set(server.pids().values()), iter(EARLY_DEATHS_S)

            def end(pid):
                try:
                    deaths.append(not server.events("ready"))
                    os.kill(pid, signal.SIGKILL)
                except (OSError, ValueError):
                    pass

            def watch():
                until = time.time() + 400  # The new version is compiled first.
                while time.time() < until:
                    try:
                        fresh = [pid for pid in server.pids().values() if pid not in seen]
                    except ValueError:
                        fresh = []  # A line of the log was only half written.
                    except OSError:
                        return  # The server is gone.
                    for pid in fresh:
                        seen.add(pid)
                        life = next(lives, None)
                        if life is None:
                            return
                        threading.Timer(life, end, [pid]).start()
                    time.sleep(0.005)

            threading.Thread(target=watch, daemon=True).start()

        result = self.killed(early)
        if result["score"] is not None and not any(deaths):
            # Nothing was cut off: the new version was ready before the first death.
            result["text"] = "no instance died before the new version was ready"
        return {**result, "deaths": len(deaths), "before_ready": sum(deaths)}

    def killed(self, early=None):
        def disturb(server, kept):
            def murder():
                for number in range(12):
                    time.sleep(0.7)
                    server.kill(sorted(server.pids())[number % server.instances])

            threading.Thread(target=murder, daemon=True).start()
            return time.time() + 15

        return self.disturbed(disturb, early)

    def beside(self):
        def disturb(server, kept):
            server.run_beside(kept, instances=2)
            return time.time() + 15

        return self.disturbed(disturb)


def times_less(own, base):
    """How many times less is spent than by the baseline. Very small amounts count as equal, so nothing divides by zero."""
    least = 1e-3
    return max(base, least) / max(own, least)


def compare(results, baseline):
    """Scores of the parts that need a baseline. A part that failed has no measures and keeps its score of 0."""
    for part in ("efficiency", "speed"):
        if part in results and "measures" not in baseline.get(part, {}):
            raise SystemExit(f"the baseline has no measures for {part}")
    if "measures" in results.get("efficiency", {}):
        ratio = 1.0
        rows = results["efficiency"]["measures"]
        for name, row in rows.items():
            base = baseline["efficiency"]["measures"][name]
            for measure, weight in (("calls", 0.5), ("kB", 0.25), ("cpu_ms", 0.25)):
                ratio *= times_less(row[measure], base[measure]) ** (weight / len(rows))
        right = sum(row["right"] for row in rows.values()) / len(rows) * share(results["efficiency"]["audit"])
        results["efficiency"] |= {"times_better": ratio, "score": efficiency_score(ratio) * right}
    if "measures" in results.get("speed", {}):
        own, base = results["speed"]["measures"], baseline["speed"]["measures"]
        alone = times_less(own["alone"]["p50_ms"], base["alone"]["p50_ms"])
        crowd = times_less(base["crowd"]["req_s"], own["crowd"]["req_s"])
        ratio = (alone * crowd) ** 0.5
        results["speed"] |= {"times_better": ratio}


def total(results):
    """The weighted mean of the parts that apply. A part that was not run is left out, and the total says so."""
    scores = {part: results[part].get("score") for part in WEIGHTS if part in results}
    scores = {part: score for part, score in scores.items() if score is not None}
    weight = sum(WEIGHTS[part] for part in scores)
    return {"total": sum(WEIGHTS[part] * score for part, score in scores.items()) / weight if weight else None, "parts": scores}


def option(arguments, name, default=None):
    if name not in arguments:
        return default
    place = arguments.index(name)
    value = arguments[place + 1]
    del arguments[place : place + 2]
    return value


def main():
    arguments = sys.argv[1:]
    seed, base_file, target = int(option(arguments, "--seed", 1)), option(arguments, "--baseline"), option(arguments, "--json")
    task, checkpoint, pattern, *parts = arguments
    evaluation, results = Evaluation(task, int(checkpoint), pattern, seed), {}
    for part in parts or WEIGHTS:
        begun = time.time()
        try:
            results[part] = getattr(evaluation, part)()
        except (RuntimeError, *WRONG) as error:
            results[part] = {"score": 0.0, "error": f"{type(error).__name__}: {error}"[:800]}
        print(f"== {part} ({time.time() - begun:.0f} s)", json.dumps(results[part], indent=1)[:6000], flush=True)
    if base_file:
        compare(results, json.loads(Path(base_file).read_text()))
        results["total"] = total(results)
        print("== total", json.dumps(results["total"]))
    if target:
        Path(target).write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
