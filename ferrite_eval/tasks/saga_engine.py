"""saga_engine for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

The heart is `Story`. It is given a definition and all that the service shows of one run, takes from it only what somebody outside decided (who
claimed a task and when, what was reported, which signal came), works out everything else from the specification, and compares: which steps
there are, their inputs and outputs, the attempts, and every time to the millisecond. `Load` and `Journey` hold every run against it.
"""

import bisect
import json
import math
import os
import random
import re
import signal as signals
import sys
import threading
import time
from collections import ChainMap, Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

import httpx
from task import PATIENCE_S, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

END = "$end"
MAX_STARTS = 500
HOUR_MS = 3_600_000
# How the kinds of requests are called in the specification.
KINDS = {
    "start": "`POST /runs` with a key of its own",
    "work": "`POST /queues/{queue}/claim`, then the report on the task, one in twelve a failure; counted as one",
    "signal": "`POST /runs/{id}/signals` to a run that waits for it",
    "run": "`GET /runs/{id}`, any run",
    "steps": "`GET /runs/{id}/steps`, any run",
    "step": "`GET /runs/{id}/steps/{seq}`, any run",
    "list": "`GET /runs`, the first page",
}


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def parallel(clients, work, items):
    with ThreadPoolExecutor(clients) as pool:
        return list(pool.map(work, items))


# Mappings and conditions, as checkpoints 2 and 4 define them

MISSING = object()
SEGMENT = re.compile(r'\.([A-Za-z_][A-Za-z0-9_-]*)|\[(-?[0-9]+)\]|\[("(?:[^"\\]|\\.)*")\]|\[(\*)\]')


def follow(value, segments):
    if not segments:
        return value
    (word, index, quoted, _), rest = segments[0], segments[1:]
    if index:
        found = isinstance(value, list) and -len(value) <= int(index) < len(value)
        return follow(value[int(index)], rest) if found else MISSING
    if word or quoted:
        name = word or json.loads(quoted)
        return follow(value[name], rest) if isinstance(value, dict) and name in value else MISSING
    items = [follow(item, rest) for item in value] if isinstance(value, list) else [MISSING]
    return MISSING if any(item is MISSING for item in items) else items


def find(path, data):
    segments = SEGMENT.findall(path[1:].removesuffix("?"))
    root, segments = segments[0][0], segments[1:]
    if root == "steps":
        root, segments = ("steps", segments[0][0] or json.loads(segments[0][2])), segments[1:]
    found = follow(data[root], segments) if root in data else MISSING
    return None if found is MISSING and path.endswith("?") else found


def make(mapping, data):
    """What a mapping makes, or MISSING if it fails."""
    if isinstance(mapping, str) and mapping.startswith("$"):
        return mapping[1:] if mapping.startswith("$$") else find(mapping, data)
    if isinstance(mapping, list):
        made = [make(item, data) for item in mapping]
        return MISSING if any(item is MISSING for item in made) else made
    if isinstance(mapping, dict):
        made = {name: make(item, data) for name, item in mapping.items()}
        return MISSING if any(item is MISSING for item in made.values()) else made
    return mapping


def holds(condition, data):
    """The forms that the definitions here use."""
    if "not" in condition:
        return not holds(condition["not"], data)
    left = find(condition["path"], data)
    if condition["op"] == "exists":
        return left is not MISSING
    right = make(condition["value"], data)
    if left is MISSING or right is MISSING:
        return False
    if condition["op"] == "eq":
        return left == right
    numbers = all(isinstance(side, int) and not isinstance(side, bool) for side in (left, right))
    return numbers and {"lt": left < right, "ge": left >= right}[condition["op"]]


class Story:
    """One run held against its definition. `steps` is the whole list of its steps, `tasks` has those of each step by its `seq`; a step whose
    tasks were not looked at has none there. `gave_up` says whether the report on a task asked for no other attempt.

    `check(now)` raises at the first thing that is not as specified, among them whatever was due by `now` and has not happened. Afterwards
    `started_by` and `ended_by` say for each step what caused it: ("start",), ("report", task id), ("signal", seq), or None for time."""

    def __init__(self, definition, run, steps, tasks, gave_up=lambda task: False, base=""):
        self.definition, self.run, self.steps, self.tasks, self.gave_up = definition, run, steps, tasks, gave_up
        self.where = f"{base}run {run['id']}"
        self.started_by, self.ended_by = {}, {}
        self.created_by = {}  # task id -> cause

    def check(self, now=0):
        self.now = now
        run, steps = self.run, self.steps
        expect([step["seq"] for step in steps] == list(range(1, len(steps) + 1)), self.where, "has steps numbered", [s["seq"] for s in steps][:9])
        self.left = defaultdict(deque)
        for step in steps:
            self.left[step.get("branch")].append(step)
        end, value, at, cause = self.go(self.definition["steps"], None, run["input"], run["started_at"], ("start",), {})
        wanted = {"definition": self.definition["name"], "status": "running", "output": None, "error": None, "ended_at": None}
        if end == "completed":
            made = self.map(self.definition.get("output", "$.last"), {**self.data, "last": value})
            if made is MISSING:
                end, value = "failed", {"step": None, "type": "mapping_failed"}
            else:
                value = made
        if end != "running":
            wanted |= {"status": end, "ended_at": at, "output" if end == "completed" else "error": value}
        has(run, wanted, self.where)
        self.run_ended_by = cause if end != "running" else None
        extra = [step["seq"] for steps in self.left.values() for step in steps]
        expect(not extra, self.where, "has steps that nothing led to:", extra[:5])
        return self

    def map(self, mapping, data):
        made = make(mapping, data)
        return MISSING if made is not MISSING and len(json.dumps(made, separators=(",", ":"), ensure_ascii=False).encode()) > 8192 else made

    def go(self, specs, label, last, at, cause, around):
        """Follow one list of steps. Returns (how it ended, its output or error, when, what ended it)."""
        scope = ChainMap({}, around)
        by_name, name = {spec["name"]: place for place, spec in enumerate(specs)}, specs[0]["name"]
        is_first = True
        while name != END:
            if not self.left[label]:
                if len(self.steps) == MAX_STARTS and label is None:
                    return "failed", {"step": None, "type": "step_limit"}, at, cause
                # A branch that is given up before its turn has no steps at all.
                expect(is_first and label is not None, self.where, "did not start", name, "after", self.steps[-1]["name"] if self.steps else "nothing")
                return "never started", None, at, cause
            spec, step = specs[by_name[name]], self.left[label].popleft()
            where = f"{self.where}, step {step['seq']}"
            has(step, {"name": name, "started_at": at}, where)
            self.started_by[step["seq"]] = cause
            data = ChainMap({"input": self.run["input"], "last": last}, scope)
            self.data = data if label is None else self.data
            end, value, chosen, cause = getattr(self, spec.get("type", "activity"))(spec, step, last, data, scope, where, cause)
            wanted = {"status": end, "output": value if end == "completed" else None, "error": None}
            if "chosen" in step:
                wanted["chosen"] = chosen if end == "completed" else None
            if "wakes_at" in step and (end != "running" or spec.get("type") not in ("wait", "signal")):
                wanted["wakes_at"] = None
            if end == "failed":
                wanted["error"] = {key: value[key] for key in ("type", "message") if key in value}
            has(step, wanted, where)
            if end == "running":
                expect(step["ended_at"] is None, where, "runs and has ended")
                return end, None, None, None
            self.ended_by[step["seq"]] = cause
            at = step["ended_at"]
            if end != "completed":
                return end, value, at, cause
            scope["steps", name] = last = value
            following = specs[by_name[name] + 1]["name"] if by_name[name] + 1 < len(specs) else END
            name = chosen or spec.get("next", following)
            is_first = False
        return "completed", last, at, cause

    # One function for each type of step: (status, output or error, chosen, cause of its end). Each checks when the step ended.

    def activity(self, spec, step, last, data, scope, where, cause):
        value = self.map(spec.get("input", "$.last"), data)
        if value is MISSING:
            has(step, {"input": None, "task_id": None, "ended_at": step["started_at"]}, where)
            return "failed", {"step": spec["name"], "type": "mapping_failed"}, None, cause
        has(step, {"input": value}, where)
        tasks = self.tasks.get(step["seq"])
        if tasks is None:
            has(step, {"status": "running"}, f"{where}, which nobody touched,")
            self.created_by[step["task_id"]] = cause
            return "running", None, None, None
        retry, created_at, done = spec.get("retry", {"max_attempts": 1}), step["started_at"], None
        expect(tasks, where, "has no task")
        has(step, {"task_id": tasks[-1]["id"]} | ({"attempts": len(tasks)} if "attempts" in step else {}), where)
        next_attempt_at = None
        for attempt, task in enumerate(tasks, 1):
            place = f"task {task['id']} ({attempt} of {len(tasks)})"
            expect(done is None, place, "exists although the one before it was the last")
            self.created_by[task["id"]] = cause if attempt == 1 else None
            wanted = {"run_id": self.run["id"], "definition": self.definition["name"], "step": spec["name"], "step_seq": step["seq"],
                      "activity": spec["activity"], "queue": spec["queue"], "created_at": created_at}
            if "input" in task:
                wanted["input"] = value
            if "attempt" in task:
                wanted["attempt"] = attempt
            has(task, wanted, place)
            self.times(spec, task, place)
            if task["status"] in ("pending", "claimed"):
                expect(attempt == len(tasks), place, "is open and has a later one")
                self.next_is(step, None, where)
                return "running", None, None, None
            ended_at = task["ended_at"]
            if task["status"] == "cancelled":
                expect(attempt == len(tasks), place, "was cancelled and has a later one")
                self.next_is(step, None, where)
                has(step, {"status": "cancelled", "ended_at": ended_at}, where)
                return "cancelled", None, None, None
            source = ("report", task["id"]) if task["status"] in ("completed", "failed") else None
            if task["status"] == "completed":
                made = self.map(spec.get("output", "$.result"), ChainMap({"result": task["output"]}, data))
                done = ("failed", {"step": spec["name"], "type": "mapping_failed"}) if made is MISSING else ("completed", made)
            elif attempt == retry["max_attempts"] or self.gave_up(task):
                done = "failed", {"step": spec["name"], **task["error"]}
            else:
                delay = retry["initial_delay_ms"] * retry["backoff"] ** (attempt - 1)
                created_at = next_attempt_at = ended_at + min(delay, retry["max_delay_ms"])
        if done is None:
            if step["status"] == "cancelled":
                self.next_is(step, None, where)
                expect(step["ended_at"] <= next_attempt_at, where, "was given up after its next attempt was due")
                return "cancelled", None, None, None
            self.next_is(step, next_attempt_at, where)
            expect(next_attempt_at > max(self.now, ended_at), where, "was not attempted again at", next_attempt_at)
            return "running", None, None, None
        self.next_is(step, None, where)
        has(step, {"ended_at": ended_at}, where)
        return *done, None, source

    def next_is(self, step, wanted, where):
        if "next_attempt_at" in step:
            has(step, {"next_attempt_at": wanted}, where)

    def times(self, spec, task, place):
        """Whether the times of a task, its worker and its error fit its status."""
        status, never = task["status"], math.inf
        claim_by = task["created_at"] + spec.get("wait_timeout_ms", never)
        was_claimed = task["claimed_at"] is not None
        expect(was_claimed == (task["worker"] is not None), place, "has a worker or a time of its claim, not both")
        expect(was_claimed or status in ("pending", "timed_out", "cancelled"), place, "is", status, "and nobody claimed it")
        expect(not was_claimed or status != "pending", place, "is pending with a worker")
        if was_claimed:
            expect(task["created_at"] <= task["claimed_at"] < claim_by, place, "was claimed at", task["claimed_at"])
        deadline = task["claimed_at"] + spec.get("work_timeout_ms", never) if was_claimed else claim_by
        is_open = status in ("pending", "claimed")
        if "times_out_at" in task:
            has(task, {"times_out_at": deadline if is_open and deadline != never else None}, place)
        expect(is_open == (task["ended_at"] is None), place, "is", status, "and its end is", task["ended_at"])
        if is_open:
            expect(self.now < deadline, place, "has not timed out at", deadline, "although it is", self.now)
        elif status == "timed_out":
            has(task, {"ended_at": deadline, "error": {"type": "work_timeout" if was_claimed else "wait_timeout"}}, place)
        elif status == "cancelled":
            expect(task["ended_at"] <= deadline, place, "was cancelled after its deadline")
        else:
            expect(task["claimed_at"] <= task["ended_at"] < deadline, place, "ended at", task["ended_at"])
        expect((task["error"] is None) == (status not in ("failed", "timed_out")), place, "is", status, "with the error", task["error"])
        expect(status == "completed" or task["output"] is None, place, "is", status, "with an output")

    def choice(self, spec, step, last, data, scope, where, cause):
        has(step, {"input": last, "ended_at": step["started_at"], "task_id": None}, where)
        chosen = next((case["next"] for case in spec["choices"] if holds(case["when"], data)), spec.get("default"))
        if chosen is None:
            return "failed", {"step": spec["name"], "type": "no_choice"}, None, cause
        return "completed", last, chosen, cause

    def fail(self, spec, step, last, data, scope, where, cause):
        has(step, {"input": last, "ended_at": step["started_at"], "task_id": None}, where)
        return "failed", {"step": spec["name"], **spec["error"]}, None, cause

    def wait(self, spec, step, last, data, scope, where, cause):
        started_at = step["started_at"]
        given = self.map(spec["duration_ms"] if "duration_ms" in spec else spec["until"], data)
        over_at = max(started_at + 1, given + (started_at if "duration_ms" in spec else 0))
        has(step, {"input": last, "task_id": None}, where)
        return self.until(step, over_at, where) or ("completed", last, None, None)

    def until(self, step, over_at, where):
        """What a step is that waits until a time, or None if that time has come for it."""
        if step["status"] == "cancelled":
            expect(step["ended_at"] <= over_at, where, "was cancelled after its time")
            return "cancelled", None, None, None
        if step["ended_at"] is None:
            has(step, {"wakes_at": None if over_at == math.inf else over_at}, where)
            expect(self.now < over_at, where, "still waits for", over_at, "although it is", self.now)
            return "running", None, None, None
        has(step, {"ended_at": over_at}, where)
        return None

    def signal(self, spec, step, last, data, scope, where, cause):
        timeout_at = step["started_at"] + spec.get("timeout_ms", math.inf)
        has(step, {"input": last, "task_id": None}, where)
        if step["status"] == "completed" and step["ended_at"] < timeout_at:
            return "completed", step["output"], None, ("signal", step["seq"])
        waits = self.until(step, timeout_at, where)
        if waits or "on_timeout" not in spec:
            return waits or ("failed", {"step": spec["name"], "type": "signal_timeout"}, None, None)
        return "completed", None, spec["on_timeout"], None

    def parallel(self, spec, step, last, data, scope, where, cause):
        has(step, {"input": last, "task_id": None}, where)
        name = f"{step['branch']}/{spec['name']}" if step["branch"] else spec["name"]
        ends = []
        for index, branch in enumerate(spec["branches"]):
            ends.append(self.go(branch["steps"], f"{name}[{index}]", last, step["started_at"], cause, scope))
        needed = {"all": len(ends), "any": 1}.get(spec["join"], spec["join"])
        completed, failed = ([end for end in ends if end[0] == kind] for kind in ("completed", "failed"))
        is_completed, is_failed = len(completed) >= needed, len(ends) - len(failed) < needed
        if not (is_completed or is_failed):
            if step["status"] != "cancelled":
                expect(all(end[0] in ("completed", "failed", "running") for end in ends), where, "runs with branches", [end[0] for end in ends])
                return "running", None, None, None
            result = "cancelled", None, None, None
        else:
            deciding = completed if is_completed else failed
            expect(len(deciding) == (needed if is_completed else len(ends) - needed + 1), where, "went on after it was decided")
            last_end = max(end[2] for end in deciding)
            has(step, {"ended_at": last_end}, where)
            latest = [end for end in deciding if end[2] == last_end]
            source = latest[0][3] if len(latest) == 1 else None
            if is_completed:
                outputs = [end[1] if end[0] == "completed" else None for end in ends]
                made = self.map(spec.get("output", "$.result"), ChainMap({"result": outputs}, data))
                failure = {"step": spec["name"], "type": "mapping_failed"}
                result = ("failed", failure, None, source) if made is MISSING else ("completed", made, None, source)
            else:
                # If several failed in the same millisecond, any of them can have been the last.
                shown = [end for end in latest if all(step["error"].get(key) == end[1].get(key, step["error"].get(key)) for key in ("type", "message"))]
                expect(shown, where, "failed with", step["error"], "and not as its branch")
                result = "failed", shown[0][1], None, source
        ended_at = step["ended_at"]
        for index, end in enumerate(ends):
            fits = end[0] in ("completed", "failed") and end[2] <= ended_at or end[0] == "cancelled" and end[2] == ended_at
            fits = fits or end[0] == "never started" and ended_at == step["started_at"]
            expect(fits, where, f"ended at {ended_at}, but its branch {index} is {end[0]} at {end[2]}")
        return result


def look_at(ask, run, with_tasks=True):
    """All steps of a run, and the tasks of each by its `seq`."""
    steps, tasks = pages(ask, f"/runs/{run['id']}/steps", "steps"), {}
    for step in steps if with_tasks else []:
        if step["task_id"] is None:
            continue
        if "attempts" in step:
            tasks[step["seq"]] = ask(f"/runs/{run['id']}/steps/{step['seq']}", {})["step"]["tasks"]
        else:
            tasks[step["seq"]] = [ask(f"/tasks/{step['task_id']}", {})["task"]]
    return steps, tasks


# The definitions that runs of `Load` have


def work_step(name, queue, checkpoint, times, **fields):
    step = {"name": name, "activity": f"do_{name}", "queue": queue, **fields}
    if checkpoint >= 3:
        step |= {"retry": {"max_attempts": 3, "initial_delay_ms": 40, "backoff": 3}, **times}
    return step


def load_definitions(checkpoint, times):
    """[(definition, how many of 100 runs have it)]"""

    def do(name, queue, **fields):
        return work_step(name, queue, checkpoint, times, **fields)

    # Beside those with deadlines there are always tasks without any in the same queues. One that gets lost there waits for ever, while one with a
    # deadline would time out as if nobody had wanted it.
    slow = {"name": "slow", "steps": [{"name": "first", "activity": "do", "queue": "picking"}, {"name": "second", "activity": "do", "queue": "packing"}]}

    # Before mappings a step hands on what the worker reported.
    maps = checkpoint >= 2
    order = {"name": "order", "steps": [
        do("pick", "picking", **({"output": {"by": "$.result.text", "n": "$.input.n"}} if maps else {})),
        do("pack", "packing", **({"input": {"n": "$.input.n", "picked": "$.last.by"}} if maps else {})),
        do("ship", "desk", **({"input": {"n": "$.input.n", "all": ["$.steps.pick.by", "$.steps.pack.text"]}} if maps else {})),
    ]}
    if maps:
        order["output"] = {"n": "$.input.n", "by": "$.last.text"}
    triage = {"name": "triage", "steps": [
        do("look", "desk"),
        {"name": "sort", "type": "choice", "default": "mend", "choices": [
            {"when": {"path": "$.last.score", "op": "ge", "value": 60}, "next": END},
            {"when": {"path": "$.last.score", "op": "ge", "value": 40}, "next": "look"},
        ]},
        do("mend", "packing", input={"n": "$.input.n", "seen": "$.steps.look.text"}, next="look"),
    ]}
    approval = {"name": "approval", "steps": [
        {"name": "ask", "type": "signal", "signal": "go", "timeout_ms": times.get("wait_timeout_ms", HOUR_MS), "on_timeout": "late"},
        {"name": "cool", "type": "wait", "duration_ms": 60},
        do("act", "desk", next=END),
        do("late", "packing"),
    ]}

    def fan(name, join):
        lanes = [[do("left", "picking"), do("further", "packing", input=["$.last.text", "$.input.n"])], [do("right", "desk")]]
        split = {"name": "split", "type": "parallel", "branches": [{"steps": steps} for steps in lanes], "join": join}
        return {"name": name, "steps": [split, do("after", "packing")]}

    shares = {1: (100,), 3: (75, 25), 4: (45, 15, 40), 5: (35, 10, 25, 30), 6: (27, 8, 20, 25, 10, 10)}
    share = shares[max(stage for stage in shares if stage <= checkpoint)]
    return list(zip([order, slow, triage, approval, fan("both", "all"), fan("first", "any")], share))


class Act:
    """Something a client did: when it was sent first, when its answer came, and the answer. Without one its outcome is unknown."""

    def __init__(self, clock, **facts):
        self.sent, self.done, self.answer, self.clock = time.perf_counter(), None, None, clock
        self.refused = None  # The code of a 409.
        self.__dict__ |= facts


class Load(BaseLoad):
    MIX = {
        1: {"start": 20, "work": 40, "run": 15, "steps": 15, "list": 10},
        3: {"start": 20, "work": 40, "run": 15, "steps": 10, "step": 5, "list": 10},
        5: {"start": 18, "work": 35, "signal": 7, "run": 15, "steps": 10, "step": 5, "list": 10},
    }
    # Runs. Most of them are under way, and most of their tasks are waiting.
    SIZES = {"small": 150, "large": 3000}
    QUEUES = ("picking", "packing", "desk")
    PAGE = 50

    def setup(self):
        # In bad times deadlines are short, so that some are reached while calls fail. Otherwise they are long, and just many.
        times = {"wait_timeout_ms": 1_200, "work_timeout_ms": 1_500} if self.patient else {"wait_timeout_ms": 24 * HOUR_MS, "work_timeout_ms": HOUR_MS}
        self.clock = self.server.clock(advance_ms=0)
        # Everything that was sent, by a text of its own: the input of a run, the name of a worker, the text of a report or of a signal.
        self.starts, self.claims, self.reports, self.signals = {}, {}, {}, {}
        self.runs = []  # ids of confirmed runs
        self.waiting = []  # ids of runs that wait for a signal, as far as nobody sent one
        self.replays = []  # (path, body, headers, answer)
        self.seen = []  # (what, Act of the read, run id, what was shown)
        self.refusals = Refusals(self)
        self.definitions, self.shares = {}, []
        for body, share in load_definitions(self.checkpoint, times):
            made = self.answer("POST", "/definitions", 201, json=body, headers={"Idempotency-Key": body["name"]})
            self.definitions[body["name"]] = made["definition"]
            self.shares.append(share)

    def size(self):
        return len(self.runs)

    def fill_one(self, chance):
        self.start(chance)
        if chance.random() < 0.15:
            self.work(chance)

    # Sending

    def tell(self, path, statuses, options):
        """`answer` for a change that can also be refused rightly: (status, JSON)."""
        end = time.time() + PATIENCE_S
        while True:
            try:
                response = self.http.post(path, **options)
                status, facts = response.status_code, f"POST {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                status, facts = 599, f"POST {path}: {type(error).__name__}"
            if status < 500:
                expect(status in statuses, facts)
                return status, response.json()
            if not self.patient:
                raise ValueError(facts)
            if "headers" not in options:
                raise Unknown(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)

    def change(self, chance, act, path, body, key, status=200, refusals=()):
        """Send a change and note in `act` what came of it. In bad times some clients use no key, and some send a request twice at once."""
        keyed = not (self.patient and chance.random() < 0.2)
        options = {"json": body, **({"headers": {"Idempotency-Key": key}} if keyed else {})}
        statuses = (status, 409) if refusals else (status,)
        if keyed and self.patient and chance.random() < 0.15:
            twins = parallel(2, lambda _: self.tell(path, statuses, options), range(2))
            expect(twins[0] == twins[1] or 409 in (twins[0][0], twins[1][0]), "two answers under one key:", *twins)
            got, answer = min(twins, key=lambda twin: twin[0])
        else:
            got, answer = self.tell(path, statuses, options)
        act.done = time.perf_counter()
        if got == 409:
            act.refused = answer["error"]["code"]
            expect(act.refused in refusals, path, "was refused with", act.refused)
            return None
        act.answer = answer
        if keyed and chance.random() < 0.1:
            self.replays.append((path, body, options["headers"], status, answer))
        return answer

    def tick(self, chance):
        """Time has to pass for delays, waits and deadlines."""
        if chance.random() < 0.5:
            now = self.server.clock(advance_ms=chance.choice((1, 5, 20, 40)))
            with self.lock:
                self.clock = max(self.clock, now)

    def timely(self, shown, act):
        """What was due when the request was sent has happened in what it shows."""
        for name in ("times_out_at", "next_attempt_at", "wakes_at"):
            due = shown.get(name)
            expect(due is None or due > act.clock, name, due, "had been reached at", act.clock, "in", shown)

    # The kinds of requests

    def start(self, chance):
        name, key = chance.choices(list(self.definitions), self.shares)[0], self.key()
        body = {"definition": name, "input": {"n": key, "size": chance.randint(1, 9)}}
        act = self.starts[key] = Act(self.clock, body=body)
        run = self.change(chance, act, "/runs", body, key, 201)["run"]
        has(run, {**body, "status": "running", "output": None, "error": None, "ended_at": None}, "run")
        with self.lock:
            self.runs.append(run["id"])
            if name == "approval":
                self.waiting.append(run["id"])

    def work(self, chance):
        """Claim a task and report on it: two requests that belong together."""
        self.tick(chance)
        queue, worker = chance.choice(self.QUEUES), self.key()
        act = self.claims[worker] = Act(self.clock, queue=queue)
        task = self.change(chance, act, f"/queues/{queue}/claim", {"worker": worker}, worker)["task"]
        if task is not None:
            has(task, {"queue": queue, "worker": worker, "status": "claimed", "output": None, "error": None, "ended_at": None}, "claimed task")
            self.timely(task, act)
            self.report(chance, task, worker)

    def report(self, chance, task, worker, bad=0.08):
        text, path = self.key(), f"/tasks/{task['id']}"
        body = {"worker": worker, "output": {"text": text, "score": chance.randint(0, 99)}}
        wanted, is_last = {"output": body["output"], "error": None, "status": "completed"}, False
        if chance.random() < bad:
            is_last = self.checkpoint >= 3 and chance.random() < 0.2
            body = {"worker": worker, "error": {"type": "broken", "message": text}, **({"retryable": False} if is_last else {})}
            wanted = {"output": None, "error": body["error"], "status": "failed"}
        path += f"/{'fail' if 'error' in body else 'complete'}"
        act = self.reports[text] = Act(self.clock, task=task["id"], is_last=is_last, wanted=wanted)
        if self.patient and chance.random() < 0.5:
            # Two others look at just this run while it goes on: an answer put together from two moments shows a step that ended and none after it. The
            # moments are about 1 ms apart here, so it takes many looks.
            is_over = threading.Event()

            def look(place):
                if place == 0:
                    try:
                        return self.send_report(chance, act, task, path, body, text)
                    finally:
                        is_over.set()
                for number in range(40):
                    if is_over.is_set() and number >= 3:
                        break
                    self.read("steps", task["run_id"], f"/runs/{task['run_id']}/steps", "steps", limit=self.PAGE)

            parallel(3, look, range(3))
        else:
            self.send_report(chance, act, task, path, body, text)

    def send_report(self, chance, act, task, path, body, text):
        wanted = act.wanted
        try:
            answer = self.change(chance, act, path, body, text, refusals=("task_closed",))
        except Unknown:
            # The answer got lost. The worker says it again, now under a key: it happens now, or the task has ended, by the first report or by its
            # deadline. The first report can even be handled after this one.
            status, answer = self.tell(path, (200, 409), {"json": body, "headers": {"Idempotency-Key": text}})
            act.done = time.perf_counter()
            if status == 409:
                expect(answer["error"]["code"] == "task_closed", "report again:", answer)
                shown = self.answer("GET", f"/tasks/{task['id']}", 200)["task"]
                if shown["status"] in ("completed", "failed"):
                    act.answer = {"task": shown}
                    has(shown, wanted, f"task {task['id']} after a report whose answer got lost")
                else:
                    act.refused = "task_closed"
                return
            act.answer = answer
        if answer:
            has(answer["task"], {**task, **wanted, "ended_at": answer["task"]["ended_at"], **({"times_out_at": None} if "times_out_at" in task else {})}, "reported task")
        else:
            # Its deadline was reached, or its branch is not needed any more.
            shown = self.answer("GET", f"/tasks/{task['id']}", 200)["task"]
            expect(shown["status"] in ("timed_out", "cancelled"), "a report was refused as task_closed, and the task is", shown["status"])

    def signal(self, chance):
        with self.lock:
            run_id = self.waiting.pop(chance.randrange(len(self.waiting))) if self.waiting else None
        if run_id is None:
            return self.start(chance)
        text = self.key()
        act = self.signals[text] = Act(self.clock, run=run_id)
        body, refusals = {"name": "go", "payload": {"text": text}}, ("signal_not_expected", "run_ended")
        answer = self.change(chance, act, f"/runs/{run_id}/signals", body, text, refusals=refusals if self.patient else ())
        if answer:
            has(answer["step"], {"seq": 1, "name": "ask", "status": "completed", "output": body["payload"]}, "signalled step")

    def some_run(self, chance):
        with self.lock:
            return chance.choice(self.runs)

    def read(self, what, run_id, path, member, **params):
        act = Act(self.clock)
        shown = self.answer("GET", path, 200, params=params)[member]
        act.done = time.perf_counter()
        items = shown if isinstance(shown, list) else [shown, *shown.get("tasks", [])]
        for item in items:
            self.timely(item, act)
        self.seen.append((what, act, run_id, shown))
        return shown

    def run(self, chance):
        run_id = self.some_run(chance)
        has(self.read("run", run_id, f"/runs/{run_id}", "run"), {"id": run_id}, "run")

    def steps(self, chance):
        run_id = self.some_run(chance)
        self.read("steps", run_id, f"/runs/{run_id}/steps", "steps", limit=self.PAGE)

    def step(self, chance):
        run_id = self.some_run(chance)
        self.read("step", run_id, f"/runs/{run_id}/steps/1", "step")

    def list(self, chance):
        shown = self.read("runs", None, "/runs", "runs", limit=self.PAGE)
        expect([run["id"] for run in shown] == list(range(1, self.PAGE + 1)), "ids of the first page")

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        return self.refusals.refuse(number, about_to_refuse)

    def audit_refusals(self):
        self.refusals.audit()

    # When it is quiet

    def audits(self):
        self.stored, self.final = {}, {}  # run id -> run, run id -> Story
        found = [("repeated requests get the same answer", self.audit_replays),
                 ("every confirmed run is there once, and nothing else", self.audit_runs),
                 ("every run went as its definition says", self.audit_stories),
                 ("every claim and report is there once", self.audit_changes),
                 ("tasks were handed out in order", self.audit_order),
                 ("every answer was true at one moment", self.audit_history)]
        if self.patient:
            found.append(("every run goes on to its end", self.audit_end))
        return found

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def audit_replays(self):
        # Before the runs are counted, so that a repeated request that does something is found.
        for path, body, headers, status, answer in self.replays:
            expect(self.tell(path, (status,), {"json": body, "headers": headers}) == (status, answer), "replay of", path, headers)
            _, other = self.tell(path, (409,), {"json": {**body, "more": 1}, "headers": headers})
            has(other, {"error": {"code": "idempotency_conflict"}}, "another body under a used key")

    def audit_runs(self):
        for name, definition in self.definitions.items():
            expect(self.ask(f"/definitions/{name}") == {"definition": definition}, "definition", name)
        listed = pages(self.ask, "/runs", "runs")
        expect([run["id"] for run in listed] == list(range(1, len(listed) + 1)), "runs are not numbered without gaps")
        # A run that nobody did anything to is still at its first tasks. In good times it is enough to look at its steps: the first one has its input.
        touched = {act.answer["task"]["run_id"] for act in self.claims.values() if act.answer and act.answer["task"]}
        touched |= {act.run for act in self.signals.values()}
        self.touched = {run["id"] for run in listed if self.patient or run["id"] in touched or run["status"] != "running"}

        def whole_run(run):
            if run["id"] in self.touched:
                return self.ask(f"/runs/{run['id']}")["run"], look_at(self.ask, run)
            looks = look_at(self.ask, run, with_tasks=False)
            return {**run, "input": looks[0][0]["input"], "output": None}, looks

        found = parallel(16, whole_run, listed)
        whole = [run for run, _ in found]
        self.stored = {run["id"]: run for run in whole}
        self.looks = {run["id"]: looks for run, looks in found}
        for run in listed:
            has(self.stored[run["id"]], run, f"run {run['id']} in the list")
        texts = Counter(run["input"]["n"] for run in whole)
        expect(not [text for text, count in texts.items() if count > 1], "started twice:", [text for text, count in texts.items() if count > 1][:5])
        expect(set(texts) <= set(self.starts), "nobody started", list(set(texts) - set(self.starts))[:5])
        for run in whole:
            has(run, self.starts[run["input"]["n"]].body, f"run {run['id']}")
        for text, act in self.starts.items():
            if act.answer:
                run = act.answer["run"]
                expect(run["id"] in self.stored, "confirmed run", run["id"], "is lost")
                has(self.stored[run["id"]], {key: run[key] for key in ("id", "definition", "input", "started_at")}, f"run {run['id']}")

    def said_last(self, task):
        act = self.reports.get((task["error"] or {}).get("message"))
        return act is not None and act.is_last

    def tell_story(self, run, looks=None):
        steps, tasks = looks or look_at(self.ask, run)
        return Story(self.definitions[run["definition"]], run, steps, tasks, self.said_last).check(self.clock)

    def audit_stories(self):
        expect(self.stored, "the runs could not be read")
        stories = [self.tell_story(run, self.looks[run["id"]]) for run in self.stored.values()]
        self.final = {story.run["id"]: story for story in stories}
        self.tasks = {task["id"]: task for story in stories for tasks in story.tasks.values() for task in tasks}
        expect(len(self.tasks) == sum(len(tasks) for story in stories for tasks in story.tasks.values()), "two tasks have the same id")

    def audit_changes(self):
        expect(self.final, "the runs could not be read")
        by_worker = defaultdict(list)
        for task in self.tasks.values():
            if task["worker"]:
                by_worker[task["worker"]].append(task["id"])
        expect(set(by_worker) <= set(self.claims), "claimed by nobody:", list(set(by_worker) - set(self.claims))[:5])
        for worker, act in self.claims.items():
            got = by_worker.get(worker, [])
            expect(len(got) <= 1, "one claim took", got)
            if act.answer:
                task = act.answer["task"]
                expect(got == ([task["id"]] if task else []), "claim of", worker, "was answered with", task and task["id"], "and took", got)
                if task:
                    kept = ("claimed_at", "created_at", "step", "step_seq", "run_id", "queue", "worker")
                    has(self.tasks[task["id"]], {key: task[key] for key in kept}, f"task {task['id']}")
        for task in self.tasks.values():
            text = {"completed": lambda: task["output"]["text"], "failed": lambda: task["error"]["message"]}.get(task["status"], lambda: None)()
            expect(text is None or text in self.reports and self.reports[text].task == task["id"], "nobody reported", text, "on", task["id"])
        for act in self.reports.values():
            task = self.tasks[act.task]
            if act.answer:
                has(task, {key: value for key, value in act.answer["task"].items() if key != "input"}, f"task {act.task} after its report")
            elif act.refused:
                expect(task["status"] in ("timed_out", "cancelled"), "task", act.task, "refused its report and is", task["status"])
        for text, act in self.signals.items():
            step = self.final[act.run].steps[0]
            if act.answer:
                has(step, act.answer["step"], f"signalled step of run {act.run}")
            elif act.refused:
                expect(step["output"] is None and step["ended_at"], "run", act.run, "refused a signal it waited for")
        given = {(act.run, text) for text, act in self.signals.items()}
        for story in self.final.values():
            if story.run["definition"] == "approval" and story.steps[0]["output"]:
                expect((story.run["id"], story.steps[0]["output"]["text"]) in given, "nobody sent run", story.run["id"], "its signal")

    def cause(self, story, source):
        """The act that something came of, if it was one."""
        if source is None:
            return None
        if source[0] == "start":
            return self.starts[story.run["input"]["n"]]
        if source[0] == "signal":
            return self.signals.get(story.steps[source[1] - 1]["output"]["text"])
        task = self.tasks[source[1]]
        return self.reports[task["output"]["text"] if task["status"] == "completed" else task["error"]["message"]]

    def audit_order(self):
        expect(self.final, "the runs could not be read")
        queues = defaultdict(list)  # queue -> [(task, act that created it)]
        for story in self.final.values():
            for task_id, source in story.created_by.items():
                seq = next((s["seq"] for s in story.steps if s["task_id"] == task_id), None) if task_id not in self.tasks else None
                task = self.tasks.get(task_id)
                if task is None:
                    step = story.steps[seq - 1]
                    spec = next(s for s in self.specs(story.definition["steps"]) if s["name"] == step["name"])
                    task = {"id": task_id, "queue": spec["queue"], "created_at": step["started_at"], "claimed_at": None, "ended_at": None, "worker": None}
                queues[task["queue"]].append((task, self.cause(story, source)))
        for queue, entries in queues.items():
            self.in_order_of_time(queue, [task for task, _ in entries])
            self.in_order_of_requests(queue, entries)

    def specs(self, steps):
        for step in steps:
            yield step
            for branch in step.get("branches", []):
                yield from self.specs(branch["steps"])

    @staticmethod
    def in_order_of_time(queue, tasks):
        """A task that was created in an earlier millisecond left the queue before a later one was claimed."""
        tasks.sort(key=lambda task: task["created_at"])
        latest, latest_id, group = 0, None, []
        for place, task in enumerate(tasks):
            if place and tasks[place - 1]["created_at"] != task["created_at"]:
                for other in group:
                    left = other["claimed_at"] or other["ended_at"] or math.inf
                    if left > latest:
                        latest, latest_id = left, other["id"]
                group = []
            group.append(task)
            expect(not task["claimed_at"] or latest <= task["claimed_at"], "in", queue, "task", task["id"], "was handed out before the older", latest_id)

    def in_order_of_requests(self, queue, entries):
        """The same for tasks of one millisecond: if the request that created one was answered before that for another was sent, it is the older
        one. It was not claimed by a request that was sent after the claim of the other one was answered. And no claim that was sent while a task
        waited was told that there is none."""
        known = sorted(((act.done, task) for task, act in entries if act and act.done), key=lambda entry: entry[0])
        times, latest = [done for done, _ in known], []
        for _, task in known:
            claim = self.claims.get(task["worker"])
            # When it may have left the queue at the earliest. Of one that timed out that is not known.
            left = claim.sent if claim else math.inf if task["ended_at"] is None else 0
            latest.append(max(latest[-1] if latest else (0, ""), (left, task["id"])))
        for task, act in entries:
            claim = self.claims.get(task["worker"])
            place = bisect.bisect_left(times, act.sent) if act else 0
            if claim and claim.done and place:
                left, older = latest[place - 1]
                expect(left <= claim.done, "in", queue, "task", task["id"], "was handed out before the older", older)
        for claim in self.claims.values():
            if claim.queue == queue and claim.answer and claim.answer["task"] is None:
                place = bisect.bisect_left(times, claim.sent)
                left, older = latest[place - 1] if place else (0, "")
                expect(left <= claim.done, "a claim found nothing in", queue, "while task", older, "waited")

    def audit_history(self):
        """Each thing that was shown agrees with the whole story, has everything that was confirmed before it was asked for, and nothing that was
        sent after it came."""
        expect(self.final, "the runs could not be read")
        for what, act, run_id, shown in self.seen:
            if what == "runs":
                for run in shown:
                    self.fits_run(act, self.final[run["id"]], run)
            else:
                story = self.final[run_id]
                {"run": self.fits_run, "steps": self.fits_steps, "step": self.fits_step}[what](act, story, shown)

    def in_time(self, act, story, source, has_happened, *facts):
        cause = self.cause(story, source)
        if cause is None:
            return
        if has_happened:
            expect(cause.sent <= act.done, *facts, "was shown before anybody sent what led to it")
        else:
            expect(cause.done is None or cause.done >= act.sent, *facts, "was not shown although it had been confirmed")

    def fits_run(self, act, story, run):
        where = f"run {run['id']}, which was shown,"
        if run["status"] == "running":
            has(story.run, {key: value for key, value in run.items() if key not in ("status", "output", "error", "ended_at")}, where)
            expect(run["ended_at"] is None and run["error"] is None, where, "runs and has ended")
        else:
            has(story.run, run, where)
        if story.run_ended_by:
            self.in_time(act, story, story.run_ended_by, run["status"] != "running", "the end of run", run["id"])

    def fits_one(self, act, story, step):
        """A step as it was shown, in a list or by itself."""
        final, where = story.steps[step["seq"] - 1], f"step {step['seq']} of run {story.run['id']}, which was shown,"
        if step["status"] == "running":
            has(final, {key: step[key] for key in ("seq", "name", "input", "started_at", "branch") if key in step}, where)
            if step.get("next_attempt_at"):
                tasks = story.tasks[step["seq"]]
                expect(len(tasks) == step["attempts"] or tasks[step["attempts"]]["created_at"] == step["next_attempt_at"], where, "was attempted later")
        else:
            has(final, step, where)
        if final["status"] != "running":
            self.in_time(act, story, story.ended_by[step["seq"]], step["status"] != "running", "the end of step", step["seq"], "of run", story.run["id"])
        self.in_time(act, story, story.started_by[step["seq"]], True, "step", step["seq"], "of run", story.run["id"])

    def fits_steps(self, act, story, steps):
        expect(steps and len(steps) <= len(story.steps), "run", story.run["id"], "was shown with", len(steps), "steps")
        for step in steps:
            self.fits_one(act, story, step)
        if len(steps) < min(self.PAGE, len(story.steps)):
            missing = story.steps[len(steps)]
            self.in_time(act, story, story.started_by[missing["seq"]], False, "step", missing["seq"], "of run", story.run["id"])
            # A step that ends leads to the next one or to the end of the run, at once.
            expect(any(step["status"] == "running" for step in steps), "run", story.run["id"], "was shown between two steps")

    def fits_step(self, act, story, step):
        self.fits_one(act, story, {key: value for key, value in step.items() if key != "tasks"})
        for task, final in zip(step["tasks"], story.tasks.get(step["seq"], [])):
            where = f"task {task['id']}, which was shown,"
            has(final, {key: task[key] for key in ("id", "attempt", "queue", "activity", "created_at")}, where)
            if task["claimed_at"]:
                has(final, {key: task[key] for key in ("worker", "claimed_at")}, where)
                expect(self.claims[task["worker"]].sent <= act.done, where, "was claimed before anybody asked for it")
            elif final["claimed_at"]:
                claim = self.claims[final["worker"]]
                expect(claim.done is None or claim.done >= act.sent, where, "was not claimed although that had been confirmed")
            if task["ended_at"]:
                has(final, task, where)

    def audit_end(self):
        """Do all that is left: whatever got lost on the way, a task that is in no queue or a time that nobody keeps, leaves a run that never ends."""
        expect(self.final, "the runs could not be read")
        chance = self.random
        for story in self.final.values():
            for tasks in story.tasks.values():
                if tasks[-1]["status"] == "claimed":
                    self.report(chance, tasks[-1], tasks[-1]["worker"], bad=0)

        def empty(queue):
            count = 0
            while True:
                worker = self.key()
                act = self.claims[worker] = Act(self.clock, queue=queue)
                act.answer = self.answer("POST", f"/queues/{queue}/claim", 200, json={"worker": worker}, headers={"Idempotency-Key": worker})
                task, act.done = act.answer["task"], time.perf_counter()
                if task is None:
                    return count
                # A high score leads out of the loops.
                text = self.key()
                output = {"text": text, "score": 99}
                self.reports[text] = Act(self.clock, task=task["id"], is_last=False, wanted=None)
                path = f"/tasks/{task['id']}/complete"
                # In a parallel step another report can have made this one needless.
                self.tell(path, (200, 409), {"json": {"worker": worker, "output": output}, "headers": {"Idempotency-Key": text}})
                count += 1

        for _ in range(40):
            if not sum(parallel(3, empty, self.QUEUES)):
                running = [run for run in pages(self.ask, "/runs", "runs") if run["status"] == "running"]
                if not running:
                    break
                # Nothing is left but what waits for time. The longest are the timeouts of signals.
            self.clock = self.server.clock(advance_ms=7_000)

        def tell_again(run):
            return self.tell_story(self.ask(f"/runs/{run['id']}")["run"])

        ended = parallel(8, tell_again, self.stored.values())
        left = [story.run["id"] for story in ended if story.run["status"] == "running"]
        expect(not left, len(left), "runs never end, such as", left[:5])


class Refusals:
    """For the part `refusals`: changes that are refused and would be accepted a moment later.

    Each kind is a function that prepares, sends the change through `first`, takes the reason away and returns a check of what is there at the end: None if the
    change had no effect, otherwise what is seen of it. Without an answer to the change nothing is known, and it returns None instead of a check."""

    # (the checkpoint that brings it, the function)
    KINDS = [(1, "report_unclaimed"), (1, "start_undefined"), (5, "signal_unexpected"), (9, "signal_queue_full"), (12, "migrate_claimed"), (12, "migrate_incompatible"),
             (13, "schedule_exists"), (13, "delete_unknown"), (13, "backfill_future"), (15, "cancel_ended"), (15, "bulk_after_the_last")]

    def __init__(self, load):
        self.load, self.ask, self.sent = load, load.ask, []  # (kind, its check)
        self.kinds = [name for since, name in self.KINDS if since <= load.checkpoint]

    def refuse(self, number, about_to_refuse):
        """Says whether the change was refused. `about_to_refuse` is called right before it is sent, when everything before it is answered."""
        self.ask("/runs", {"limit": 1})  # Wait until the service is back.
        turn, place = divmod(number, len(self.kinds))
        # Each kind with a key of the client and without one, over two seeds if it comes only once.
        is_keyed = (turn + place + self.load.seed) % 2

        def first(method, path, body, status, code=None):
            headers = {"Idempotency-Key": self.load.key()} if is_keyed and method == "POST" else {}
            about_to_refuse()
            try:
                response = self.load.http.request(method, path, headers=headers, **({} if body is None else {"json": body}))
            except httpx.TransportError:
                return False
            if response.status_code >= 500:
                return False
            right = response.status_code == status and (code is None or response.json()["error"]["code"] == code)
            expect(right, method, path, "was answered with", response.status_code, response.text)
            return True

        kind = self.kinds[place]
        check = getattr(self, kind)(f"late-{self.load.seed}-{number}", first)
        if check:
            self.sent.append((f"{kind}{' with a key' if is_keyed else ''}", check))
        return bool(check)

    def audit(self):
        effects = [(kind, seen) for kind, check in self.sent if (seen := check()) is not None]
        # The harness cuts what it reports, so the whole goes to the output.
        print(f"    {len(self.sent)} sent: {', '.join(kind for kind, _ in self.sent)}\n    took effect: {effects}", flush=True)
        expect(not effects, f"{len(effects)} of {len(self.sent)} took effect later:", *(kind for kind, _ in effects))

    # Common

    def ensure(self, path, status, body):
        return self.load.answer("POST", path, status, json=body, headers={"Idempotency-Key": self.load.key()})

    def define(self, name, steps, **fields):
        steps = [step if "type" in step else {"activity": "do", "queue": name, **step} for step in steps]
        self.ensure("/definitions", 201, {"name": name, "steps": steps, **fields})

    def begin(self, name):
        return self.ensure("/runs", 201, {"definition": name})["run"]["id"]

    def claim(self, name):
        return self.ensure(f"/queues/{name}/claim", 200, {"worker": name})["task"]["id"]

    def finish(self, name, task_id):
        self.ensure(f"/tasks/{task_id}/complete", 200, {"worker": name})

    def stays(self, path, member, name, wanted):
        """A check: this member is as wanted."""
        def check():
            shown = self.ask(path)[member][name]
            return None if shown == wanted else f"{name} is {shown}"
        return check

    def schedule(self, name, **fields):
        """The body of a schedule that does not fire by itself while this runs."""
        return {"name": name, "definition": name, "every_ms": 365 * 24 * HOUR_MS, **fields}

    def is_scheduled(self, name, wanted):
        def check():
            names = [one["name"] for one in self.ask("/schedules")["schedules"]]
            return None if (name in names) == wanted else f"the schedule is {'gone' if wanted else 'there'}"
        return check

    # The kinds

    def report_unclaimed(self, name, first):
        """A report on a task that nobody has claimed. Then its worker claims it: he works on it, and it must not be done already."""
        self.define(name, [{"name": "a"}])
        task_id = self.ask(f"/runs/{self.begin(name)}/steps")["steps"][0]["task_id"]
        if not first("POST", f"/tasks/{task_id}/complete", {"worker": name, "output": "too early"}, 409, "task_not_claimed"):
            return None
        expect(self.claim(name) == task_id, "another task was claimed than", task_id)
        return self.stays(f"/tasks/{task_id}", "task", "status", "claimed")

    def start_undefined(self, name, first):
        """A run of a definition that does not exist. Then it is created."""
        if not first("POST", "/runs", {"definition": name}, 404, "definition_not_found"):
            return None
        self.define(name, [{"name": "a"}])
        return lambda: next((f"run {run['id']}" for run in pages(self.ask, "/runs", "runs") if run["definition"] == name), None)

    def signal_unexpected(self, name, first):
        """A signal before the run waits for it. Then the run comes to that point: what was refused must not let it pass."""
        self.define(name, [{"name": "a"}, {"name": "ask", "type": "signal", "signal": "go"}, {"name": "b"}])
        run_id = self.begin(name)
        if not first("POST", f"/runs/{run_id}/signals", {"name": "go", "payload": "too early"}, 409, "signal_not_expected"):
            return None
        self.finish(name, self.claim(name))
        return self.stays(f"/runs/{run_id}/steps/2", "step", "status", "running")

    def signal_queue_full(self, name, first):
        """The 101st signal. Then the run takes one, and there is room."""
        self.define(name, [{"name": "a"}, {"name": "ask", "type": "signal", "signal": "go"}, {"name": "b"}], signals=["go"])
        path = f"/runs/{self.begin(name)}/signals"
        for count in range(100):
            self.ensure(path, 202, {"name": "go", "payload": count})
        if not first("POST", path, {"name": "go", "payload": "one too many"}, 409, "signal_queue_full"):
            return None
        self.finish(name, self.claim(name))

        def check():
            count = len(pages(self.ask, path, "signals"))
            return None if count == 100 else f"{count} signals"
        return check

    def migrate_claimed(self, name, first):
        """A migration while a worker is at a task. Then he reports."""
        self.define(name, [{"name": "a"}, {"name": "b"}])
        self.ensure(f"/definitions/{name}/versions", 201, {"steps": [{"name": step, "activity": "new", "queue": name} for step in "ab"]})
        run_id = self.begin_old(name)
        task_id = self.claim(name)
        if not first("POST", f"/runs/{run_id}/migrate", {"version": 2}, 409, "run_not_waiting"):
            return None
        self.finish(name, task_id)
        return self.stays(f"/runs/{run_id}", "run", "version", 1)

    def migrate_incompatible(self, name, first):
        """A migration to a version without the running step. Then the run comes to a step that this version has."""
        self.define(name, [{"name": "a"}, {"name": "b"}])
        self.ensure(f"/definitions/{name}/versions", 201, {"steps": [{"name": "b", "activity": "new", "queue": name}]})
        run_id = self.begin_old(name)
        if not first("POST", f"/runs/{run_id}/migrate", {"version": 2}, 409, "step_not_compatible"):
            return None
        self.finish(name, self.claim(name))
        return self.stays(f"/runs/{run_id}", "run", "version", 1)

    def begin_old(self, name):
        """A run of version 1; without that it would be of the latest."""
        return self.ensure("/runs", 201, {"definition": name, "version": 1})["run"]["id"]

    def schedule_exists(self, name, first):
        """A schedule of a name that is taken. Then the other one is deleted."""
        self.define(name, [{"name": "a"}])
        self.ensure("/schedules", 201, self.schedule(name))
        if not first("POST", "/schedules", self.schedule(name, overlap="allow"), 409, "schedule_exists"):
            return None
        response = self.load.http.delete(f"/schedules/{name}")
        expect(response.status_code == 200, "DELETE", name, response.status_code, response.text)
        return self.is_scheduled(name, False)

    def delete_unknown(self, name, first):
        """Deleting a schedule that does not exist. Then somebody creates it."""
        self.define(name, [{"name": "a"}])
        if not first("DELETE", f"/schedules/{name}", None, 404, "schedule_not_found"):
            return None
        self.ensure("/schedules", 201, self.schedule(name))
        return self.is_scheduled(name, True)

    def backfill_future(self, name, first):
        """A backfill up to a time that has not come: a 422 that only the time makes one. Then it comes."""
        self.define(name, [{"name": "a"}])
        now = self.load.server.clock(advance_ms=0)
        self.ensure("/schedules", 201, self.schedule(name, every_ms=HOUR_MS, start_at=now - 3 * HOUR_MS))
        self.ensure(f"/schedules/{name}/pause", 200, {})
        if not first("POST", f"/schedules/{name}/backfill", {"from": now - 2 * HOUR_MS, "to": now + 1000}, 422, "invalid_request"):
            return None
        self.load.server.clock(advance_ms=2000)
        self.begin(name)  # The request keeps its stamp, so only a change makes it later for it.

        def check():
            count = len(self.ask(f"/schedules/{name}/firings")["firings"])
            return f"{count} firings" if count else None
        return check

    def cancel_ended(self, name, first):
        """Cancelling a run that has completed. Then it is reset and goes on."""
        self.define(name, [{"name": "a"}])
        run_id = self.begin(name)
        self.finish(name, self.claim(name))
        if not first("POST", f"/runs/{run_id}/cancel", {}, 409, "run_ended"):
            return None
        self.ensure(f"/runs/{run_id}/reset", 200, {"step_seq": 1})
        return self.stays(f"/runs/{run_id}", "run", "status", "running")

    def bulk_after_the_last(self, name, first):
        """Terminating all runs behind one that does not exist: a 422 that only the number of runs makes one. Then there are more."""
        self.define(name, [{"name": "a"}])
        # Where refused changes take effect later, those before this one can still start runs of their own.
        margin = 10
        after = len(pages(self.ask, "/runs", "runs")) + margin
        if not first("POST", "/bulk/terminate", {"filter": {"definition": name}, "after": str(after)}, 422, "invalid_request"):
            return None
        run_id = [self.begin(name) for _ in range(margin + 1)][-1]
        return self.stays(f"/runs/{run_id}", "run", "status", "running")


class Own(dict):
    """The ids of tasks are for the service to choose, so two right solutions can have different ones. The harness sends both the same path, in
    which a task has a label: run, step and attempt. This is given to httpx as `auth`, which may change a request before it is sent, and puts in
    the id that this side has given. A dict, so that a difference can be printed as JSON."""

    def __call__(self, request):
        side = 0 if request.url.port == int(os.environ.get("HARNESS_PORT", "18970")) else 1
        request.url = request.url.copy_with(path=request.url.path.replace(self["label"], self["ids"][side]))
        return request


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for:

    - a cursor that could be one, `1.0` for `1` in a repeated body, integers of more than 15 digits, bodies nested very deep;
    - whether a claim that finds nothing is a request "that changed something". It decides what time it is when the clock is set back afterwards, so
      that is only done right after a change that shows its time.
    """

    BASE = 1_800_000_000_000
    DEFINITIONS = ["order", "A", "b-1", "c_2", "x" * 64, *(f"d{number}" for number in range(40))]
    STEPS = ["a", "b", "c", "d", "e", "f", "g", "h", "s-1", "S_2", "y" * 64, "k", "l", "m", "n", "o"]
    QUEUES = ["default", "q1", "q2"]
    WORKERS = ["w1", "w2", "w3"]
    ODD_NAMES = ["", "-x", "1a", "a b", "z" * 65, "\u00fc", 5, None, ["a"]]
    DEEP = json.loads("[" * 32 + "]" * 32)
    VALUES = [None, 0, 7, 250, -3, True, "x", "\u20ac \"q\"", [], {}, [1, 2, 3], {"k": 5, "score": 40}, {"k": None, "score": 80, "list": [{"x": 1}, {"x": [2]}]},
              {"list": [{"x": 1, "y": 2}, {"x": 3}], "ship to": "Oslo", "ms": 1000}, "v" * 8190, DEEP]
    # What paths find something in, most of the time.
    RICH = [{"k": 5, "score": score, "list": [{"x": 1, "y": 2}, {"x": [3]}], "ship to": "Oslo", "ms": ms} for score, ms in ((40, 1000), (80, 1), (250, 5000))]
    ODD_VALUES = ["v" * 8191, [DEEP], {"a": "\u00fc" * 4096}]
    TIMES = [1, 1000, 1000, 5000, 60_000]
    YEAR = 31_536_000_000
    # Errors that the service itself finds have a message of its choice.
    SERVICE_ERRORS = ("mapping_failed", "wait_timeout", "work_timeout", "no_choice", "step_limit", "invalid_wait", "signal_timeout")

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.now, self.is_dated = self.BASE, False  # Whether the last answer was that to a change that fixes the time of the service.
        self.sent = []  # (path, body, more options) of changes, to send them again
        self.known = {}  # definition -> {step: its fields}
        self.runs = {}  # run id -> definition
        self.running = []  # ids of runs that were running when they were seen last
        self.tasks = {}  # label -> (status, worker)
        self.hearing = []  # (run id, signal)
        self.moments = []  # when something falls due
        self.ids = [{}, {}]  # For each side: label -> id.
        self.side = 0
        self.is_limited = False
        kinds = {"define": 8, "wrong_define": 9, "start": 16, "claim": 16, "report": 28, "wrong_report": 4, "look": 16, "lists": 5, "again": 8, "odd": 2, "clock": 5}
        if checkpoint >= 3:
            kinds["clock"] = 13
        if checkpoint >= 5:
            kinds |= {"signal": 10, "limit": 1}
        self.kinds = kinds

    def step(self, chance):
        if len(self.known) < 2:
            return self.define(chance)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    # What both sides have to agree on

    def normal(self, step, status, body):
        """The harness calls this for the solution and then for the reference."""
        ids, self.side = self.ids[self.side], 1 - self.side
        found = re.fullmatch(r"/runs/([0-9]+)/(?:steps|signals).*", step["path"])
        return self.plain(body, ids, found and found[1])

    def plain(self, value, ids, run_id):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, list):
            return [self.plain(item, ids, run_id) for item in value]
        if not isinstance(value, dict):
            return value
        made = {}
        for key, item in value.items():
            if key == "message" and ("code" in value or value.get("type") in self.SERVICE_ERRORS):
                continue
            if key == "id" and "step_seq" in value:
                item = self.label(ids, f"T{value['run_id']}.{value['step_seq']}.{value.get('attempt', 1)}", item)
            elif key == "task_id" and item is not None and run_id:
                item = self.label(ids, f"T{run_id}.{value['seq']}.{value.get('attempts', 1)}", item)
            elif key not in ("input", "output"):  # Those are values of clients, whatever their members are called.
                item = self.plain(item, ids, run_id)
            made[key] = item
        return made

    @staticmethod
    def label(ids, label, given):
        is_id = isinstance(given, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", given)
        if not is_id or ids.get(label, given) != given or any(other == given and one != label for one, other in ids.items()):
            return {"not the id of": label, "but": given}
        ids[label] = given
        return label

    def learn(self, step, status, body):
        path = step["path"]
        self.is_dated = step["method"] == "POST" and status in (200, 201) and body.get("task", 1) is not None and "headers" not in step["options"]
        if status == 201 and "definition" in body:
            self.known[body["definition"]["name"]] = dict(self.flat(body["definition"]["steps"]))
        for run in body.get("runs", [body.get("run")]):
            if run:
                self.runs[run["id"]] = run["definition"]
                self.running = [other for other in self.running if other != run["id"]] + [run["id"]] * (run["status"] == "running")
                if status == 201:
                    self.hearing += [(run["id"], signal) for signal in self.heard_first(list(self.known.get(run["definition"], {}).values())[:1])]
        found = re.fullmatch(r"/runs/([0-9]+)/(?:steps|signals).*", path)
        run_id = int(found[1]) if found else None
        label = path.split("/")[2] if path.startswith("/tasks/") else None
        if label in self.tasks and status == 409 and body["error"]["code"] == "task_closed":
            self.tasks[label] = "closed", self.tasks[label][1]
        if path.endswith("/signals") and status in (200, 409):
            # It is heard once, or was not waited for.
            self.hearing = [one for one in self.hearing if one != (run_id, step["options"]["json"].get("name"))]
        for one in body.get("steps", [body.get("step")]):
            if one:
                self.note(one)
                spec = self.known.get(self.runs.get(run_id), {}).get(one["name"], {})
                if one["status"] == "running" and "signal" in spec and (run_id, spec["signal"]) not in self.hearing:
                    self.hearing.append((run_id, spec["signal"]))
        tasks = (body.get("step") or {}).get("tasks", [])
        for task in [*tasks, *([body["task"]] if body.get("task") else [])]:
            self.note(task)
            self.tasks[f"T{task['run_id']}.{task['step_seq']}.{task.get('attempt', 1)}"] = task["status"], task["worker"]

    def heard_first(self, steps):
        """The signals that a list of steps waits for right after its start."""
        for step in steps[:1]:
            yield from [step["signal"]] if "signal" in step else []
            for branch in step.get("branches", []):
                yield from self.heard_first(branch["steps"])

    def note(self, shown):
        due = [shown.get(key) for key in ("times_out_at", "next_attempt_at", "wakes_at")]
        self.moments = (self.moments + [at for at in due if at and at not in self.moments])[-40:]

    def flat(self, steps):
        for step in steps:
            yield step["name"], step
            for branch in step.get("branches", []):
                yield from self.flat(branch["steps"])

    # Requests

    def change(self, chance, path, body, more=None, keyed=0.3):
        options = {"json": body, **(more or {})}
        self.sent.append((path, body, more))
        if chance.random() < keyed:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 9)}"}
        return {"method": "POST", "path": path, "options": options}

    def read(self, path, params=None, more=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        return {"method": "GET", "path": path, "options": {"params": params, **(more or {})}, "list": path}

    def page(self, chance):
        limit = chance.choice([None, None, None, "1", "2", "3", "200", *(["0", "201", "x", "-1"] if chance.random() < 0.2 else [])])
        return {"limit": limit, "after": chance.choice([None, None, "NEXT", "NEXT", "NEXT", *(["!"] if chance.random() < 0.2 else [])])}

    def some_run(self, chance):
        """Mostly one that is running, and what stands just beside those that exist."""
        if self.running and chance.random() < 0.7:
            return chance.choice(self.running[-12:])
        return self.number(chance, self.runs)

    def number(self, chance, known):
        """Mostly one of those that exist, and what stands just beside them."""
        last = max(known, default=0)
        return chance.choice([chance.choice(list(known) or [1])] * 12 + [last, last + 1, 0, "01", "x"])

    # Definitions

    def define(self, chance):
        return self.change(chance, "/definitions", self.definition(chance), keyed=0.15)

    def definition(self, chance):
        free = [name for name in self.DEFINITIONS if name not in self.known]
        name = chance.choice(free if free and chance.random() < 0.9 else self.DEFINITIONS)
        names = chance.sample(self.STEPS, len(self.STEPS))
        if self.checkpoint >= 4 and chance.random() < 0.2:
            return {"name": name, **self.loop(chance, names)}
        body = {"name": name, "steps": self.steps(chance, names, [], 1)}
        if self.checkpoint >= 2 and chance.random() < 0.4:
            body["output"] = self.mapping(chance, "$.last", [step["name"] for step in body["steps"]])
        if chance.random() < 0.1:
            body["more"] = [1, {"b": 2}]
        return body

    def loop(self, chance, names):
        """A step that is done again until its score is high enough, and others that use what it put out the last time. Chance alone hardly ever
        makes a run go round and look back."""
        first, sort, then, *_ = names
        output = chance.choice(["$.result.score?", {"score": "$.result.score?", "before": f"$.steps.{first}?"}, None])
        path = "$.last" if output == "$.result.score?" else "$.last.score"
        again = {"path": path, "op": chance.choice(["lt", "le"]), "value": chance.choice([80, 250])}
        steps = [{"name": first, "activity": "do", "queue": "q1", **({"output": output} if output else {})},
                 {"name": sort, "type": "choice", "choices": [{"when": again, "next": first}], "default": chance.choice([then, END])},
                 {"name": then, "activity": "do", "queue": "q1", "input": [f"$.steps.{first}", f"$.steps.{then}?", "$.last"]}]
        return {"steps": steps, "output": {"k": f"$.steps.{first}", "last": "$.last"}}

    def steps(self, chance, names, around, depth):
        own = [names.pop() for _ in range(min(len(names), chance.choice([1, 2, 2, 3, 3, 4]) if depth == 1 else chance.choice([1, 1, 2, 2])))]
        types = ["activity"] * 7
        if self.checkpoint >= 4:
            types += ["choice", "choice", *(["fail"] if chance.random() < 0.3 else [])]
        if self.checkpoint >= 5:
            types += ["wait", "wait", "signal", "signal"]
        if self.checkpoint >= 6:
            types += ["parallel"] * 3
        kinds = [chance.choice([kind for kind in types if kind != "parallel" or depth < 4 and len(names) > 5]) for _ in own]
        # A way back always leads through an activity, so that no run goes round by itself.
        activities = [name for name, kind in zip(own, kinds) if kind == "activity"]
        made = []
        for place, (name, kind) in enumerate(zip(own, kinds)):
            targets = [*own[place + 1 :], *own[place + 1 :], END, *(own if kind == "activity" else activities)]
            step = {"name": name}
            if kind != "activity" or self.checkpoint >= 4 and chance.random() < 0.3:
                step["type"] = kind
            if kind == "parallel":
                branches = [{"steps": self.steps(chance, names, own + around, depth + 1)} for _ in range(chance.choice([2, 2, 3])) if names]
                step["branches"] = [branch for branch in branches if branch["steps"]]
                if chance.random() < 0.7:
                    step["join"] = chance.choice(["all", "any", 1, 2, len(branches)])
                if chance.random() < 0.3:
                    step["output"] = self.mapping(chance, "$.result", own + around)
            else:
                step |= getattr(self, f"make_{kind}")(chance, targets, own + around)
            if self.checkpoint >= 4 and kind not in ("choice", "fail") and chance.random() < 0.3:
                step["next"] = chance.choice(targets)
            made.append(step)
        return made

    def make_activity(self, chance, targets, reach):
        step = {"activity": chance.choice(["do", "work_2"])}
        if chance.random() < 0.6:
            step["queue"] = chance.choice(self.QUEUES)
        if self.checkpoint >= 2:
            for field, current, share in (("input", "$.last", 0.35), ("output", "$.result", 0.25)):
                if chance.random() < share:
                    step[field] = self.mapping(chance, current, reach)
        if self.checkpoint >= 3:
            if chance.random() < 0.5:
                step["retry"] = {"max_attempts": chance.choice([1, 2, 3, 3, 10]), "initial_delay_ms": chance.choice([0, 1, 1000, 5000, 86_400_000])}
                if chance.random() < 0.5:
                    step["retry"]["backoff"] = chance.choice([1, 2, 10])
                if chance.random() < 0.5:
                    step["retry"]["max_delay_ms"] = chance.choice([0, 1500, 5000, 86_400_000])
            for field in ("wait_timeout_ms", "work_timeout_ms"):
                if chance.random() < 0.35:
                    step[field] = chance.choice([*self.TIMES, self.YEAR])
        return step

    def make_choice(self, chance, targets, reach):
        cases = [{"when": self.condition(chance, reach, 1), "next": chance.choice(targets)} for _ in range(chance.choice([1, 2, 3]))]
        return {"choices": cases, **({"default": chance.choice(targets)} if chance.random() < 0.85 else {})}

    def make_fail(self, chance, targets, reach):
        return {"error": {"type": chance.choice(["broken", "T-1"]), **({"message": chance.choice(["", "no", "m" * 500])} if chance.random() < 0.6 else {})}}

    def make_wait(self, chance, targets, reach):
        if chance.random() < 0.7:
            odd = ["$.last.k?", "$.input", self.YEAR + 1, -1, 1.5, "1000"]
            return {"duration_ms": chance.choice([0, 1, 1000, 1000, 5000, 5000, 60_000, self.YEAR] if chance.random() < 0.85 else odd)}
        return {"until": chance.choice([self.BASE, self.now + 1, self.now + 5000, self.now + 5000, self.now + 60_000, 0, self.BASE + self.YEAR * 3, "$.last", None])}

    def make_signal(self, chance, targets, reach):
        step = {"signal": chance.choice(["go", "go", "ok"])}
        if chance.random() < 0.6:
            step["timeout_ms"] = chance.choice(self.TIMES)
            if chance.random() < 0.6:
                step["on_timeout"] = chance.choice(targets)
        return step

    def path_of(self, chance, current, reach):
        root = chance.choice(["$.input", "$.input", current, current, f"$.steps.{chance.choice(reach)}", f"$.steps[{json.dumps(chance.choice(reach))}]"])
        rest = chance.choice(["", "", ".k", ".score", ".list", ".list[*].x", ".list[*].y", ".list[0]", ".list[-1].x", "[1]", "[-1]", "[*]", "[\"ship to\"]", ".ms"])
        return root + rest + ("?" if chance.random() < 0.85 else "")

    def mapping(self, chance, current, reach, depth=0):
        draw = chance.random()
        if draw < 0.6 or depth > 2:
            return self.path_of(chance, current, reach)
        if draw < 0.75:
            return chance.choice([None, 5, True, "plain", "$$.input", "$$", "costs $5", [], {}])
        parts = [self.mapping(chance, current, reach, depth + 1) for _ in range(chance.choice([1, 2, 2]))]
        return parts if draw < 0.87 else dict(zip(["$.a", "k", "score"], parts))

    def condition(self, chance, reach, depth):
        if depth < 5 and chance.random() < 0.3:
            form = chance.choice(["all", "any", "not"])
            parts = [self.condition(chance, reach, depth + 1) for _ in range(chance.choice([1, 2, 3]))]
            return {form: parts[0] if form == "not" else parts}
        op = chance.choice(["eq", "ne", "lt", "le", "gt", "ge", "in", "exists"])
        path = chance.choice(["$.last.score", "$.last.k", "$.last", "$.input", self.path_of(chance, "$.last", reach)])
        values = [40, 5, 250, 250.0, 80, "x", "w", None, True, [1, 2, 3], [5.0, 40, "x", None], {"k": 5, "score": 40.0}, "$.last.score", "$.input"]
        return {"path": path, "op": op, **({"value": chance.choice(values)} if op != "exists" else {})}

    BAD_MAPPINGS = ["$", "$.", "$.foo", "$.input..k", "$.input[01]", "$.input[-0]", "$.input[1234567890]", "$.input k", "$.input.1a", "$.input['k']", "$.steps",
                    "$.input??", ["$.nothing"], {"k": "$."}, "$.steps.nobody", {"k": ["$.steps.nobody?"]}, "$.input." + "k" * 249, "$.input[\"k]", *ODD_VALUES]
    BAD_TIMES = [0, YEAR + 1, 1.0, 1.5, None, "5", True, -1, [5]]
    BAD_TARGETS = ["nobody", "$END", "end", "", None, 5, "-x", "$end "]
    BAD = {
        "name": ODD_NAMES, "activity": ODD_NAMES, "queue": ODD_NAMES, "signal": ODD_NAMES, "type": ["Activity", "", None, 5, "map"],
        "input": [*BAD_MAPPINGS, "$.result"], "output": [*BAD_MAPPINGS, "$.last"],
        "retry": [None, 5, {}, {"max_attempts": 2}, {"max_attempts": 0, "initial_delay_ms": 0}, {"max_attempts": 11, "initial_delay_ms": -1},
                  {"max_attempts": 2, "initial_delay_ms": 86_400_001}, {"max_attempts": 2, "initial_delay_ms": 1, "backoff": 0},
                  {"max_attempts": 2, "initial_delay_ms": 1, "backoff": 11}, {"max_attempts": 2.0, "initial_delay_ms": 1},
                  {"max_attempts": 2, "initial_delay_ms": 1, "max_delay_ms": None}, {"max_attempts": 2, "initial_delay_ms": 1, "max_delay_ms": 86_400_001}],
        "wait_timeout_ms": BAD_TIMES, "work_timeout_ms": BAD_TIMES, "timeout_ms": BAD_TIMES, "next": BAD_TARGETS, "default": BAD_TARGETS, "on_timeout": BAD_TARGETS,
        "choices": [None, [], {}, [5], [{}], [{"when": {}, "next": END}], [{"when": {"path": "$.last", "op": "exists"}}],
                    [{"when": {"path": "$.last", "op": "exists"}, "next": END}] * 21, [{"when": {"path": "$.last", "op": "like", "value": 1}, "next": END}],
                    [{"when": {"path": "$.last", "op": "eq"}, "next": END}], [{"when": {"path": "$.result", "op": "exists"}, "next": END}],
                    [{"when": {"path": "$.last", "op": "exists", "not": {}}, "next": END}], [{"when": {"all": []}, "next": END}],
                    [{"when": {"not": {"not": {"not": {"not": {"not": {"path": "$.last", "op": "exists"}}}}}}, "next": END}],
                    [{"when": {"path": "$.steps.nobody", "op": "exists"}, "next": "nowhere"}], [{"when": {"any": [{"path": "$.last", "op": "exists"}] * 21}, "next": END}]],
        "error": [None, {}, 5, {"type": "-x"}, {"type": "x", "message": 5}, {"type": "x", "message": "m" * 501}],
        "duration_ms": ["$.", "$.result", "$.steps.nobody"], "until": [5, "$.", None],
        "branches": [None, [], [{"steps": [{"name": "p", "activity": "do"}]}], [5, 5], [{}, {}], [{"steps": []}, {"steps": []}],
                     [{"steps": [{"name": f"p{number}", "activity": "do"}]} for number in range(11)]],
        "join": [0, 9, "some", None, 1.0, True, "All"],
    }
    # The fields of each type of step, from the checkpoint on that brings them.
    FIELDS = {
        "activity": {"activity": 1, "queue": 1, "input": 2, "output": 2, "retry": 3, "wait_timeout_ms": 3, "work_timeout_ms": 3, "next": 4},
        "choice": {"choices": 4, "default": 4}, "fail": {"error": 4}, "wait": {"duration_ms": 5, "until": 5, "next": 5},
        "signal": {"signal": 5, "timeout_ms": 5, "on_timeout": 5, "next": 5}, "parallel": {"branches": 6, "join": 6, "output": 6, "next": 6},
    }

    def wrong_define(self, chance):
        body = json.loads(json.dumps(self.definition(chance)))
        for _ in range(chance.choice([1, 1, 1, 2])):
            steps = [step for _, step in self.flat(body["steps"])] if self.is_whole(body.get("steps")) else []
            draw = chance.random()
            if draw < 0.12 or not steps:
                field = chance.choice(["name", "steps", *(["output"] if self.checkpoint >= 2 else [])])
                many = [{"name": f"p{number}", "activity": "do"} for number in range(chance.choice([50, 51]))]
                body[field] = chance.choice({"name": self.ODD_NAMES, "output": [*self.BAD_MAPPINGS, "$.result"], "steps": [None, [], {}, [5], "x", many, many]}[field])
                continue
            step = chance.choice(steps)
            if draw < 0.2:
                step["name"] = chance.choice(steps)["name"]
                continue
            fields = self.FIELDS.get(step.get("type", "activity") if isinstance(step.get("type", "activity"), str) else "", {})
            fields = ["name", *(field for field, since in fields.items() if since <= self.checkpoint), *(["type"] if self.checkpoint >= 4 else [])]
            field = chance.choice(fields)
            if draw < 0.3:
                step.pop(field, None)
                if field == "name":
                    break
            else:
                step[field] = json.loads(json.dumps(chance.choice(self.BAD[field])))
                if field in ("name", "branches"):
                    break
        return self.change(chance, "/definitions", body, keyed=0.1)

    def is_whole(self, steps):
        return isinstance(steps, list) and all(isinstance(step, dict) and "name" in step for step in steps)

    # Runs and tasks

    def start(self, chance):
        body = {"definition": chance.choice([*list(self.known)[-6:]] * 4 + ["nobody"]) if chance.random() < 0.97 else chance.choice(self.ODD_NAMES)}
        if chance.random() < 0.9:
            body["input"] = self.value(chance)
        return self.change(chance, "/runs", body, keyed=0.2)

    def value(self, chance):
        draw = chance.random()
        return chance.choice(self.RICH if draw < 0.6 else self.VALUES if draw < 0.98 else self.ODD_VALUES)

    def claim(self, chance):
        queue = chance.choice(self.QUEUES) if chance.random() < 0.95 else chance.choice(["nobody", "-x", "z" * 65, "q%31"])
        body = {"worker": chance.choice(self.WORKERS)} if chance.random() < 0.95 else chance.choice([{}, *({"worker": name} for name in self.ODD_NAMES)])
        return self.change(chance, f"/queues/{queue}/claim", body, keyed=0.15)

    def some_task(self, chance, wanted=None):
        """(label, worker) of a task that both sides have shown."""
        known = [label for label in self.tasks if all(label in ids for ids in self.ids)]
        fitting = [label for label in known if self.tasks[label][0] == wanted] or known
        if not fitting or chance.random() < 0.03:
            return "nobody", None
        label = chance.choice(fitting[-8:])
        return label, self.tasks[label][1]

    def own(self, label):
        """The options that put in the id of each side."""
        return {"auth": Own(label=label, ids=[ids[label] for ids in self.ids])} if label != "nobody" else {}

    def report(self, chance):
        if not any(status == "claimed" for status, _ in self.tasks.values()) and chance.random() < 0.85:
            return self.claim(chance)
        label, worker = self.some_task(chance, "claimed" if chance.random() < 0.9 else None)
        body = {"worker": worker if worker and chance.random() < 0.93 else chance.choice(self.WORKERS)}
        if chance.random() < 0.7:
            if chance.random() < 0.9:
                body["output"] = self.value(chance)
            return self.change(chance, f"/tasks/{label}/complete", body, self.own(label), 0.4)
        body["error"] = {"type": chance.choice(["broken", "E_2"]), **({"message": chance.choice(["", "why", "m" * 500])} if chance.random() < 0.6 else {})}
        if self.checkpoint >= 3 and chance.random() < 0.3:
            body["retryable"] = chance.choice([True, False])
        return self.change(chance, f"/tasks/{label}/fail", body, self.own(label), 0.4)

    def wrong_report(self, chance):
        label, worker = self.some_task(chance, "claimed")
        end, body = chance.choice(["complete", "fail"]), {"worker": worker or "w1", "error": {"type": "broken"}, "output": 5}
        field = chance.choice(["worker", "output"] if end == "complete" else ["worker", "error", *(["retryable"] if self.checkpoint >= 3 else [])])
        body[field] = chance.choice({"worker": self.ODD_NAMES, "output": self.ODD_VALUES, "error": self.BAD["error"], "retryable": [None, 0, "true"]}[field])
        return self.change(chance, f"/tasks/{label}/{end}", body, self.own(label), 0.2)

    def signal(self, chance):
        if not self.hearing and self.running and chance.random() < 0.8:
            # Somebody has to look first which runs wait.
            return self.read(f"/runs/{chance.choice(self.running)}/steps", {"limit": "200"})
        run_id, name = chance.choice(self.hearing[-6:]) if self.hearing and chance.random() < 0.9 else (self.some_run(chance), "go")
        body = {"name": name if chance.random() < 0.9 else chance.choice(["ok", "nobody", *self.ODD_NAMES])}
        if chance.random() < 0.85:
            body["payload"] = self.value(chance)
        return self.change(chance, f"/runs/{run_id}/signals", body)

    def limit(self, chance):
        """Once in a session: a run that goes round by itself until it has started all the steps it can."""
        if "limit" not in self.known:
            return self.change(chance, "/definitions", {"name": "limit", "steps": [{"name": "w", "type": "wait", "duration_ms": 1, "next": "w"}]}, keyed=0)
        if not self.is_limited:
            self.is_limited = True
            return self.change(chance, "/runs", {"definition": "limit"}, keyed=0)
        return self.read("/runs", {"limit": "200"})

    def again(self, chance):
        """An earlier body once more under a key, perhaps with its members in another order or with a small difference."""
        if not self.sent:
            return self.define(chance)
        path, body, more = chance.choice(self.sent[-30:])
        if isinstance(body, dict):
            body = dict(chance.sample(list(body.items()), len(body)))
            if chance.random() < 0.15:
                body["extra"] = chance.choice([1, None])
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 9)}"}, **(more or {})}}

    # Reading

    def look(self, chance):
        run_id = self.some_run(chance)
        what = chance.choice(["run", "steps", "steps", "steps", "task", "definition", *(["step", "step"] if self.checkpoint >= 3 else [])])
        if what == "task":
            label, _ = self.some_task(chance)
            return self.read(f"/tasks/{label}", more=self.own(label))
        if what == "definition":
            return self.read(f"/definitions/{chance.choice([*self.known] * 3 + ['nobody', '-x'])}")
        if what == "step":
            return self.read(f"/runs/{run_id}/steps/{self.number(chance, range(1, 4))}")
        return self.read(f"/runs/{run_id}" + ("/steps" if what == "steps" else ""), self.page(chance) if what == "steps" else None)

    def lists(self, chance):
        return self.read(chance.choice(["/runs", "/runs", "/definitions"]), self.page(chance))

    def odd(self, chance):
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": chance.choice(["/definitions", "/runs", "/queues/q1/claim", "/tasks/nobody/fail"]), "options": {"content": content}},
            {"method": "DELETE", "path": chance.choice(["/runs", "/definitions/A", "/runs/1"]), "options": {}},
            {"method": "GET", "path": chance.choice(["/nothing", "/queues/q1/claim", "/tasks", "/runs/1/steps/1/tasks"]), "options": {}},
        ])

    def clock(self, chance):
        # A mistake of one millisecond shows only at the moment itself, and no random jump lands there.
        ahead = sorted(at for at in self.moments if at > self.now)
        draw = chance.random()
        if ahead and draw < 0.65:
            return self.set_clock(max(self.now, chance.choice(ahead[:3]) + chance.choice([-1, 0, 0, 1])))
        if self.is_dated and draw < 0.75:
            # The time of the service does not run backwards. Only right after a change is it certain which one it is.
            return self.set_clock(self.BASE + chance.choice([0, 1000]), is_back=True)
        return self.set_clock(self.now + chance.choice([1, 1, 999, 1000, 5000, 5000, 60_000, 3_600_000]))

    def set_clock(self, at, is_back=False):
        self.is_dated = False
        # After a jump back the moments ahead are still those that nobody has seen come.
        self.now = at
        return {"clock": {"set_ms": at}}


class Journey(BaseJourney):
    """Every version leaves runs in each state it knows, in groups. A group has a definition and queues of its own, so that several clients can
    bring its runs to the same point. What falls due comes in two kinds: `soon`, while the version is replaced or nobody serves, and `late`, for
    the checks, which go to the very millisecond."""

    # Runs in a group: of what the version that is replaced brought, of older kinds, and on the way through several versions. With them there are up to
    # 1000 runs, as many as the texts promise something for.
    MANY, FEWER, LATER = 66, 24, 8
    SMALL_DEFINITIONS = 70
    SOON, DOWNTIME_MS = {"delay": 10_000, "wait": 15_000, "work": 20_000, "signal": 12_000}, 45_000
    LATE = {"delay": 2 * HOUR_MS, "wait": 3 * HOUR_MS, "work": 4 * HOUR_MS, "signal": 6 * HOUR_MS}
    TIMES = {"soon": SOON, "late": LATE}
    # How long after its start each of the first processes of a new version lives, in the part `killed`.
    EARLY_KILLS_S = (0.12, 0.2, 0.06, 0.3)
    # Members that a version adds: {version: (of a step, of a task)}.
    NEW = {3: (("attempts", "next_attempt_at"), ("attempt", "times_out_at")), 4: (("chosen",), ()), 5: (("wakes_at",), ()), 6: (("branch",), ())}

    def __init__(self, server):
        super().__init__(server)
        self.lock = threading.Lock()
        self.now = 0  # The time of the platform as far as clients have seen it. The harness starts each version with the clock set back.
        self.latest = 0  # The latest time that an answer has shown.
        self.definitions = {}  # name -> as last seen, in the order of creation
        self.made_by = {}  # name -> version
        self.seen = {}  # run id -> (run, steps, tasks) as last seen
        self.bound = []  # (path, key, body, status, answer)
        self.held = []  # (task, worker): claimed and not reported on
        self.last_words = set()  # ids of tasks whose report asked for no other attempt
        self.delayed = []  # runs that wait for their second attempt, in the order in which they failed
        # What clients did while the version was replaced: text -> answer, or None if it is unknown.
        self.starts, self.claims, self.reports = {}, {}, {}
        self.told = set()  # ids of runs that were sent a signal
        self.is_moved = False

    # Requests

    def get(self, path, params=None):
        return self.ask("GET", path, params=params)

    def post(self, path, body, key=None, status=200):
        options = {"headers": {"Idempotency-Key": key}} if key else {}
        answer = self.ask("POST", path, status, json=body, **options)
        if key:
            self.bound.append((path, key, body, status, answer))
        return answer

    def clock(self, **change):
        self.now = self.server.clock(**change)

    def define(self, name, steps, **fields):
        body = {"name": name, "steps": steps, **fields}
        shown = self.post("/definitions", body, f"define-{name}", 201)["definition"]
        with self.lock:
            self.definitions[name], self.made_by[name] = shown, self.version

    def start(self, name, number=0, **more):
        text = f"{name}-{number}"
        return self.post("/runs", {"definition": name, "input": {"n": text, **more}}, f"start-{text}", 201)["run"]

    def claim(self, queue, worker, key=None):
        return self.post(f"/queues/{queue}/claim", {"worker": worker}, key)["task"]

    def complete(self, task, worker, key=None, score=99, status=200):
        return self.post(f"/tasks/{task['id']}/complete", {"worker": worker, "output": {"text": f"by {worker}", "score": score}}, key, status)

    def give_up(self, task, worker, **more):
        if more.get("retryable") is False:
            self.last_words.add(task["id"])
        body = {"worker": worker, "error": {"type": "broken", "message": f"by {worker}"}, **more}
        return self.post(f"/tasks/{task['id']}/fail", body, f"fail-{worker}")

    # Leaving things unfinished

    def use(self, version):
        self.version, is_first = version, not self.definitions
        if self.now:
            self.clock(set_ms=self.now)
        self.clock(advance_ms=10)
        if is_first:
            parallel(8, lambda n: self.define(f"small-{n}", [{"name": "a", "activity": "do", "queue": "small"}]), range(self.SMALL_DEFINITIONS))
        if version >= 5:
            self.leave_long_runs()
        for kind in range(1, version + 1):
            count = self.LATER if not is_first else self.MANY if kind == version else self.FEWER
            getattr(self, f"leave_{kind}")(count)
        self.look()
        self.kill_early()

    def kill_early(self):
        """In the part `killed`: end the first processes of the version that comes next while they start.

        The harness begins to kill when the server says that it is ready. `ferrite dev` says so after the application has given its first answer, so
        a migration that comes before that is over by then: 5 ms after the start for one without any, 443 ms for one that converts the steps one by
        one. It could never be cut off. The harness does not say which part is running, so this looks who called."""
        frame, callers = sys._getframe(), set()
        while frame:
            callers.add(frame.f_code.co_name)
            frame = frame.f_back
        if "killed" not in callers:
            return
        known, delays = set(self.server.pids().values()), iter(self.EARLY_KILLS_S)

        def end(pid):
            try:
                os.kill(pid, signals.SIGKILL)
            except ProcessLookupError:
                pass

        def watch():
            until = time.time() + 400  # The next version has to be compiled first.
            while time.time() < until:
                try:
                    fresh = set(self.server.pids().values()) - known
                except (OSError, ValueError):
                    fresh = set()  # A line of the log is only half written.
                for pid in fresh:
                    delay = next(delays, None)
                    if delay is None:
                        return
                    known.add(pid)
                    threading.Timer(delay, end, [pid]).start()
                time.sleep(0.01)

        threading.Thread(target=watch, daemon=True).start()

    def group(self, name, count, steps, *phases, **more):
        """Runs of one definition, brought on together: `phases` are done one after the other, each for as many tasks as there are runs."""
        name = f"v{self.version}-{name}"
        fields = {key: more.pop(key) for key in ("output",) if key in more}
        self.define(name, [self.own_queues(name, step) for step in steps], **fields)
        parallel(8, lambda n: self.start(name, n, **{key: value(n) for key, value in more.items()}), range(count))
        for number, (step, what) in enumerate(phases):
            parallel(8, lambda n: self.act(name, step, what, f"{name}-{number}-{n}"), range(count))
        return name

    def own_queues(self, name, step):
        if "branches" in step:
            return {**step, "branches": [{"steps": [self.own_queues(name, inner) for inner in branch["steps"]]} for branch in step["branches"]]}
        return step if "type" in step else {"activity": f"do_{step['name']}", "queue": f"{name}-{step['name']}", **step}

    def act(self, name, step, what, worker):
        """Claim a task of a step, then `hold` it, `complete` it, report that it can be `repeated`, or that it is `broken` for good."""
        task = self.claim(f"{name}-{step}", worker, f"claim-{worker}")
        expect(task is not None, "no task in", name, step)
        if what == "hold":
            self.held.append((task, worker))
        elif what == "complete":
            self.complete(task, worker, f"complete-{worker}")
        elif what == "again":
            self.complete(task, worker, f"complete-{worker}", score=10)
        else:
            self.give_up(task, worker, **({"retryable": False} if what == "broken" and self.version >= 3 else {}))

    def leave_1(self, count):
        plain = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
        self.group("waiting", count, plain)
        self.group("held", count, plain, ("a", "hold"))
        self.group("second", count, plain, ("a", "complete"))
        self.group("second-held", count, plain, ("a", "complete"), ("b", "hold"))
        self.group("done", count, plain[:1], ("a", "complete"))
        self.group("broken", count, plain[:2], ("a", "broken"))
        expect(self.claim(f"v{self.version}-nobody", "early", f"nothing-{self.version}") is None, "a task in a queue that nobody uses")

    def leave_2(self, count):
        mapped = [{"name": "a", "output": {"kept": "$.result.text", "n": "$.input.n"}},
                  {"name": "b", "input": {"a": "$.steps.a.kept", "last": "$.last", "later": "$.steps.c?", "$n": "$$.input.n"}},
                  {"name": "c", "input": ["$.steps.a.kept", "$.steps.b.text", "$.input.n"]}]
        output = {"first": "$.steps.a", "last": "$.last.text"}
        self.group("mapped", count, mapped, ("a", "complete"), output=output)
        self.group("mapped-held", count, mapped, ("a", "complete"), ("b", "hold"), output=output)
        self.group("unmade", count, [{"name": "a"}, {"name": "b", "input": "$.last.nothing"}], ("a", "complete"))

    def leave_3(self, count):
        for due, times in self.TIMES.items():
            retry = {"max_attempts": 3, "initial_delay_ms": times["delay"], "backoff": 2}
            name = self.group(f"delayed-{due}", count // 2, [{"name": "a", "retry": retry}, {"name": "b"}])
            for number in range(count // 2):
                # One after the other, for their order. Time passes between some of them, and not between the last ones.
                if number < count // 2 - 3:
                    self.clock(advance_ms=number % 3)
                worker = f"{name}-{number}"
                task = self.claim(f"{name}-a", worker)
                self.give_up(task, worker)
                if due == "late":
                    self.delayed.append(task["run_id"])
            again = {"max_attempts": 2, "initial_delay_ms": 7}
            self.group(f"timed-{due}", count // 2, [{"name": "a", "wait_timeout_ms": times["wait"], "retry": again}])
            self.clock(advance_ms=3)
            self.group(f"timed-held-{due}", count // 2, [{"name": "a", "work_timeout_ms": times["work"], "retry": again}], ("a", "hold"))
            self.clock(advance_ms=3)
        self.group("again", count, [{"name": "a", "retry": {"max_attempts": 2, "initial_delay_ms": 0}}, {"name": "b"}], ("a", "repeated"))
        # Tasks that nobody claimed in time, in front of others in the same queue.
        self.group("expired", count, [{"name": "a", "wait_timeout_ms": 5}])
        self.clock(advance_ms=5)
        self.group("behind", count, [{"name": "a", "queue": f"v{self.version}-expired-a"}])

    def leave_4(self, count):
        ways = [{"when": {"path": "$.last.score", "op": "ge", "value": 60}, "next": "b"}]
        looped = [{"name": "a"}, {"name": "sort", "type": "choice", "choices": ways, "default": "a"}, {"name": "b", "input": ["$.steps.a", "$.last"]},
                  {"name": "c", "input": ["$.steps.a", "$.steps.b.text"]}]
        self.group("looped", count, looped, ("a", "again"))
        self.group("looped-held", count, looped, ("a", "again"), ("a", "hold"))
        # The step that comes under the next version looks back at one that has completed twice.
        self.group("looped-twice", count, looped, ("a", "again"), ("a", "complete"))
        self.group("chosen", count, looped, ("a", "complete"))
        self.group("stopped", count, [{"name": "a"}, {"name": "stop", "type": "fail", "error": {"type": "stopped"}}], ("a", "complete"))

    def leave_5(self, count):
        wait, hear = {"name": "w", "type": "wait", "duration_ms": "$.input.ms"}, {"name": "h", "type": "signal", "signal": "go"}
        self.group("waits-soon", count // 2, [wait, {"name": "b"}], ms=lambda n: 5_000 + n * 700)
        self.group("waits-late", count // 2, [wait, {"name": "b"}], ms=lambda n: 5 * HOUR_MS + n)
        self.group("hears", count, [{"name": "a"}, hear, {"name": "b", "input": ["$.steps.h", "$.steps.a.text"]}], ("a", "complete"))
        for due, times in self.TIMES.items():
            timed = {**hear, "timeout_ms": times["signal"]}
            self.group(f"elsewhere-{due}", count // 2, [{**timed, "on_timeout": "late"}, {"name": "b", "next": END}, {"name": "late"}])
            self.clock(advance_ms=3)
            self.group(f"unheard-{due}", count // 2, [timed, {"name": "b"}])
            self.clock(advance_ms=3)

    def leave_long_runs(self):
        """Runs that have nearly all the steps they can have, and still go on: they end at their limit under the next version."""
        self.group("long", 2, [{"name": "w", "type": "wait", "duration_ms": 1000, "next": "w"}])
        self.clock(advance_ms=470_000)
        self.get("/runs")

    def leave_6(self, count):
        def fan(join):
            lanes = [[{"name": "a"}, {"name": "b", "input": ["$.steps.a.text", "$.input.n"]}], [{"name": "c"}],
                     [{"name": "w", "type": "wait", "duration_ms": 5 * HOUR_MS}]]
            return [{"name": "fan", "type": "parallel", "branches": [{"steps": steps} for steps in lanes], "join": join}, {"name": "end"}]

        self.group("all", count, fan("all"), ("a", "complete"), ("c", "hold"))
        self.group("two", count, fan(2), ("c", "complete"))
        self.group("any", count, fan("any"), ("a", "complete"), ("b", "complete"))

    # Looking

    def look(self):
        """Read everything, and keep it for the next version."""
        for listed in pages(self.get, "/definitions", "definitions"):
            self.definitions[listed["name"]] = self.definitions.pop(listed["name"])  # Into the order of creation.
        self.seen = {run["id"]: looks for run, *looks in self.look_at_runs()}

    def look_at_runs(self, only=None):
        listed = [run for run in pages(self.get, "/runs", "runs") if only is None or only(run)]
        found = parallel(8, lambda run: (run, self.get(f"/runs/{run['id']}")["run"], *look_at(self.get, run)), listed)
        for _, run, steps, tasks in found:
            times = [run["started_at"], run["ended_at"], *(s[key] for s in steps for key in ("started_at", "ended_at"))]
            times += [task[key] for some in tasks.values() for task in some for key in ("created_at", "claimed_at", "ended_at")]
            self.latest = max(self.latest, *(at for at in times if at is not None))
        return found

    def look_at_open(self):
        """[(run as the list shows it, steps, tasks of the steps that go on)] of all runs that go on: enough to see what is left to do."""
        def look(run):
            steps = pages(self.get, f"/runs/{run['id']}/steps", "steps")
            going_on = [step for step in steps if step["ended_at"] is None and step["task_id"]]
            if self.version < 3:
                return run, steps, {step["seq"]: [self.get(f"/tasks/{step['task_id']}")["task"]] for step in going_on}
            return run, steps, {step["seq"]: self.get(f"/runs/{run['id']}/steps/{step['seq']}")["step"]["tasks"] for step in going_on}

        return parallel(8, look, [run for run in pages(self.get, "/runs", "runs") if run["status"] == "running"])

    def is_legal(self, run, steps, tasks):
        # The clock may be behind: then what is due by the latest time has happened, and that is known less exactly.
        return Story(self.definitions[run["definition"]], run, steps, tasks, lambda task: task["id"] in self.last_words).check(self.now)

    def first_request(self):
        if self.version > 3:
            # Nobody served for a while, and what was to happen soon is due now.
            self.clock(set_ms=self.now + self.DOWNTIME_MS)
        return "GET", f"/runs/{min(self.seen)}"

    # While the version is replaced

    def insist(self, method, path, status, key=None, body=None):
        """Ask until there is an answer. A change without a key is sent once, and may have happened."""
        options = {"json": body} if body else {}
        if key:
            options["headers"] = {"Idempotency-Key": key}
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, **options)
                got, text = response.status_code, response.text
            except httpx.TransportError as error:
                got, text = 599, type(error).__name__
            if got < 500:
                expect(got == status, method, path, got, text)
                return response.json()
            if method == "POST" and not key:
                return None
            expect(time.time() < end, method, path, "got no answer for 40 s:", got)
            time.sleep(0.1)

    def meanwhile(self, number, before):
        chance = random.Random(number * 7919 + before)
        with self.lock:
            if not self.is_moved:
                self.clock(set_ms=self.now)
                self.is_moved = True
        shares = {"begin": 3, "work": 4, "report_held": 3, "read_old": 3, "pass_time": 2, **({"tell": 2} if before >= 5 else {})}
        getattr(self, chance.choices(list(shares), list(shares.values()))[0])(chance, f"meanwhile-{before}-{number}", before)

    def begin(self, chance, text, before):
        body = {"definition": f"v{before}-waiting", "input": {"n": text}}
        self.starts[text] = None
        answer = self.insist("POST", "/runs", 201, text if chance.random() < 0.8 else None, body)
        if answer:
            has(answer["run"], {**body, "status": "running"}, "started run")
            self.starts[text] = answer["run"]

    def work(self, chance, text, before):
        queue = f"v{before}-{chance.choice(('waiting-a', 'waiting-b', 'second-b'))}"
        self.claims[text] = "unknown"
        answer = self.insist("POST", f"/queues/{queue}/claim", 200, text if chance.random() < 0.8 else None, {"worker": text})
        if answer is None:
            return
        self.claims[text] = answer["task"]
        if answer["task"]:
            has(answer["task"], {"worker": text, "status": "claimed", "queue": queue}, "claimed task")
            self.say(chance, answer["task"], text)

    def report_held(self, chance, text, before):
        """A worker that got its task from the old version. Some are left for the checks."""
        with self.lock:
            mine = [held for held in self.held if held[0]["definition"] == f"v{before}-second-held"]
            if len(mine) <= 5:
                return
            self.held.remove(mine[0])
        self.say(chance, *mine[0])

    def say(self, chance, task, worker):
        body = {"worker": worker, "output": {"text": f"by {worker}", "score": 99}}
        path = f"/tasks/{task['id']}/complete"
        answer = None
        if chance.random() < 0.3:
            answer = self.insist("POST", path, 200, None, body)
            if answer is None:
                # Nobody knows whether that was heard. Say it again: it is refused if it was.
                for _ in range(400):
                    response = self.http.post(path, json=body)
                    if response.status_code < 500:
                        break
                    time.sleep(0.1)
                expect(response.status_code == 200 or response.json()["error"]["code"] == "task_closed", "report again:", response.status_code, response.text)
                answer = self.insist("GET", f"/tasks/{task['id']}", 200)
        answer = answer or self.insist("POST", path, 200, "report", body)
        has(answer["task"], {"id": task["id"], "status": "completed", "worker": worker, "output": body["output"]}, "reported task")
        self.reports[task["id"]] = answer["task"]

    def read_old(self, chance, text, before):
        run_id = chance.choice(list(self.seen))
        run, steps, _ = self.seen[run_id]
        shown = self.insist("GET", f"/runs/{run_id}", 200)["run"]
        has(shown, run if run["ended_at"] else {key: run[key] for key in ("id", "definition", "input", "started_at")}, f"run {run_id}")
        if steps and steps[0]["ended_at"]:
            has(self.insist("GET", f"/runs/{run_id}/steps", 200)["steps"][0], steps[0], f"step 1 of run {run_id}")

    def pass_time(self, chance, text, before):
        with self.lock:
            self.clock(advance_ms=chance.choice((20, 100, 400)))

    def tell(self, chance, text, before):
        with self.lock:
            waiting = [run_id for run_id, (run, _, _) in self.seen.items() if run["definition"] == f"v{before}-hears" and run_id not in self.told]
            if len(waiting) <= 5:
                return
            self.told.add(waiting[0])
        answer = self.insist("POST", f"/runs/{waiting[0]}/signals", 200, text, {"name": "go", "payload": text})
        has(answer["step"], {"name": "h", "status": "completed", "output": text}, "signalled step")

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("definitions are there", self.check_definitions), ("runs, steps and tasks are there", self.check_runs)]
        if self.starts or self.claims:
            found.append(("what was done meanwhile is there once", self.check_meanwhile))
        found += [("keys stay bound", self.check_keys), ("claimed tasks can be reported on", self.check_held),
                  ("waiting tasks are handed out in order", lambda: self.check_order(before))]
        if before >= 5:
            found.append(("signals reach the runs that wait", lambda: self.check_signals(before)))
        if before >= 3:
            found.append(("what is due happens at its time", lambda: self.check_due(before)))
        found += [("numbers and time go on", lambda: self.check_going_on(before)), ("every run goes on to its end", self.check_end)]
        return found

    def check_definitions(self):
        listed = pages(self.get, "/definitions", "definitions")
        expect([one["name"] for one in listed] == list(self.definitions), "other definitions or another order:", [one["name"] for one in listed][:9])
        now = parallel(8, lambda one: self.get(f"/definitions/{one['name']}")["definition"], listed)
        for one, shown in zip(listed, now):
            old = self.definitions[one["name"]]
            if self.version >= 4:
                old = {**old, "steps": [self.typed(step) for step in old["steps"]]}
            expect(shown == old and one["created_at"] == old["created_at"], "definition", one["name"], "is", shown, "instead of", old)
            self.definitions[one["name"]] = shown

    @staticmethod
    def typed(step):
        return step if "type" in step else {**step, "type": "activity"}

    def check_runs(self):
        found = {run["id"]: (listed, run, steps, tasks) for listed, run, steps, tasks in self.look_at_runs()}
        expect(list(found) == list(range(1, len(found) + 1)), "runs are not numbered without gaps")
        for run_id, (run, steps, tasks) in self.seen.items():
            expect(run_id in found, "run", run_id, "is lost")
            self.goes_on(run, steps, tasks, *found[run_id][1:])
        for listed, run, steps, tasks in found.values():
            has(run, listed, f"run {run['id']} in the list")
            for version, (of_step, of_task) in self.NEW.items():
                if version <= self.version:
                    expect(all(key in step for step in steps for key in of_step), "a step of run", run["id"], "lacks one of", of_step)
                    expect(all(key in task for some in tasks.values() for task in some for key in of_task), "a task of run", run["id"], "lacks", of_task)
            self.is_legal(run, steps, tasks)
        self.seen = {run_id: looks for run_id, (_, *looks) in found.items()}

    def goes_on(self, run, steps, tasks, run_now, steps_now, tasks_now):
        """All that was finished is as it was, and what was not started from the same point."""
        fixed = ("id", "definition", "input", "started_at")
        has(run_now, run if run["ended_at"] else {key: run[key] for key in fixed}, f"run {run['id']}")
        expect(len(steps_now) >= len(steps), "run", run["id"], "has lost steps")
        for old, new in zip(steps, steps_now):
            where = f"step {old['seq']} of run {run['id']}"
            has(new, old if old["ended_at"] else {key: old[key] for key in ("seq", "name", "input", "started_at")}, where)
            for one, other in zip(tasks.get(old["seq"], []), tasks_now.get(old["seq"], [])):
                fixed = ("id", "run_id", "step", "step_seq", "activity", "queue", "created_at") + (("worker", "claimed_at") if one["claimed_at"] else ())
                # The task by itself has the input, the one in its step has not.
                kept = {key: value for key, value in one.items() if key != "input"} if one["ended_at"] else {key: one[key] for key in fixed}
                has(other, kept, f"task {one['id']}")
            expect(len(tasks_now.get(old["seq"], [])) >= len(tasks.get(old["seq"], [])), where, "has lost tasks")
        # A task is found under its id by itself, also if that is the form of an older version.
        if steps and steps[-1]["task_id"] and run["id"] % 5 == 0:
            task = tasks[steps[-1]["seq"]][-1]
            has(self.get(f"/tasks/{task['id']}")["task"], {key: task[key] for key in ("id", "run_id", "step", "created_at")}, f"task {task['id']}")

    def check_meanwhile(self):
        texts = Counter(run["input"]["n"] for run, _, _ in self.seen.values())
        expect(max(texts.values()) == 1, "started twice:", [text for text, count in texts.items() if count > 1][:5])
        for text, answer in self.starts.items():
            if answer:
                expect(answer["id"] in self.seen, "confirmed run", answer["id"], "is lost")
                has(self.seen[answer["id"]][0], {key: answer[key] for key in ("id", "definition", "input", "started_at")}, f"run {answer['id']}")
        tasks = {task["id"]: task for _, _, tasks in self.seen.values() for some in tasks.values() for task in some}
        by_worker = defaultdict(list)
        for task in tasks.values():
            by_worker[task["worker"]].append(task["id"])
        for worker, task in self.claims.items():
            got = by_worker.get(worker, [])
            expect(len(got) <= 1 if task == "unknown" else got == ([task["id"]] if task else []), "claim of", worker, "took", got)
        for task_id, answer in self.reports.items():
            has(tasks[task_id], {key: answer[key] for key in ("status", "worker", "output", "claimed_at", "ended_at")}, f"task {task_id}")
        for run_id in self.told:
            expect(self.seen[run_id][1][1]["ended_at"], "the signal to run", run_id, "is lost")

    def check_keys(self):
        kinds = defaultdict(list)
        for entry in self.bound:
            kinds[re.sub(r"/[^/]*[0-9][^/]*", "/*", entry[0])].append(entry)
        for entries in kinds.values():
            for path, key, body, status, answer in entries[:: max(1, len(entries) // 25)] + entries[-3:]:
                again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
                expect((again.status_code, again.json()) == (status, answer), "replay of", key, "gives", again.status_code, again.text, "instead of", answer)
                other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
                expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        expect(len(pages(self.get, "/runs", "runs")) == len(self.seen), "replays have started runs")

    def check_held(self):
        """Workers report on what they got from an older version. Those with a deadline are for `check_due`."""
        mine = [held for held in self.held if "timed" not in held[0]["definition"]]
        for task, worker in mine[:: max(1, len(mine) // 60)]:
            wrong = self.complete(task, "somebody", status=409)
            has(wrong, {"error": {"code": "wrong_worker"}}, f"task {task['id']}")
            has(self.complete(task, worker)["task"], {"id": task["id"], "status": "completed", "worker": worker, "claimed_at": task["claimed_at"]}, "task")
            has(self.complete(task, worker, status=409), {"error": {"code": "task_closed"}}, f"task {task['id']}")
            run_id = task["run_id"]
            self.is_legal(self.get(f"/runs/{run_id}")["run"], *look_at(self.get, {"id": run_id}))
            self.held.remove((task, worker))

    def check_order(self, before):
        """The first tasks of runs come in the order of the runs, those of now behind those from before."""
        groups = ["waiting"] + (["behind"] if before >= 3 else [])
        for group in groups:
            name = f"v{before}-{group}"
            waiting = [run_id for run_id, (run, steps, tasks) in self.seen.items() if run["definition"] == name and tasks[1][0]["status"] == "pending"]
            waiting += [self.start(name, f"late-{number}")["id"] for number in range(3)]
            queue = f"v{before}-expired-a" if group == "behind" else f"{name}-a"
            for place, run_id in enumerate(waiting):
                worker = f"in-order-{group}-{place}"
                task = self.claim(queue, worker)
                expect(task is not None and task["run_id"] == run_id, "claim", place + 1, "of", queue, "got", task and task["id"], "and not one of run", run_id)
                self.complete(task, worker)
            expect(self.claim(queue, "last") is None, "a task too many in", queue)

    def check_signals(self, before):
        for group in ("hears", "elsewhere-late", "unheard-late"):
            waiting = [run["id"] for run, steps, _ in self.seen.values() if run["definition"] == f"v{before}-{group}" and steps[-1]["name"] == "h"
                       and steps[-1]["ended_at"] is None]
            expect(waiting, "no run of", group, "waits for a signal")
            for run_id in waiting[:: 1 if group == "hears" else 4]:
                path = f"/runs/{run_id}/signals"
                has(self.post(path, {"name": "stop"}, status=409), {"error": {"code": "signal_not_expected"}}, f"run {run_id}")
                step = self.post(path, {"name": "go", "payload": [run_id]})["step"]
                has(step, {"name": "h", "status": "completed", "output": [run_id], "wakes_at": None, "chosen": None}, f"signalled step of run {run_id}")
                self.is_legal(self.get(f"/runs/{run_id}")["run"], *look_at(self.get, {"id": run_id}))

    # What the old version has set to happen

    def due(self):
        """[(when, what, run id, seq)] of all that running steps wait for, by the runs as they are now."""
        found = []
        for run, steps, tasks in self.look_at_open():
            for step in steps:
                task = (tasks.get(step["seq"]) or [{}])[-1]
                if step["ended_at"] is None:
                    of_task = "claimed" if task.get("claimed_at") else "pending"
                    kinds = ((step.get("next_attempt_at"), "delayed"), (step.get("wakes_at"), step["name"]), (task.get("times_out_at"), of_task))
                    found += [(at, what, run["id"], step["seq"]) for at, what in kinds if at]
        return sorted(found)

    def check_due(self, before):
        self.check_delays(before)
        due = [entry for entry in self.due() if entry[0] > self.now]
        first = {what: next(entry for entry in due if entry[1] == what) for what in {entry[1] for entry in due}}
        expect("claimed" in first and "pending" in first, "nothing is left that has a deadline:", list(first))
        for at, what, run_id, seq in sorted(first.values()):
            if at - 1 < self.now:
                continue
            self.clock(set_ms=at - 1)
            path = f"/runs/{run_id}/steps/{seq}"
            step = self.get(path)["step"]
            expect(step["ended_at"] is None and len(step["tasks"]) <= 1, what, "of run", run_id, "happened a millisecond early")
            in_time = [entry for entry in due if entry[1] == what == "claimed" and entry[0] == at and entry[2] != run_id][:1]
            for _, _, other, other_seq in in_time:
                task = self.get(f"/runs/{other}/steps/{other_seq}")["step"]["tasks"][-1]
                has(self.complete(task, task["worker"])["task"], {"status": "completed", "ended_at": at - 1}, "a report in time")
            self.clock(set_ms=at)
            if what == "claimed":
                task = step["tasks"][-1]
                has(self.complete(task, task["worker"], status=409), {"error": {"code": "task_closed"}}, "a report at the deadline")
            run, looks = self.get(f"/runs/{run_id}")["run"], look_at(self.get, {"id": run_id})
            self.is_legal(run, *looks)
            shown = looks[0][seq - 1]
            expect(shown["ended_at"] == at or looks[1].get(seq) and looks[1][seq][0]["ended_at"] == at, what, "of run", run_id, "did not happen at", at)

    def check_delays(self, before):
        """Delays that end in the same millisecond do so in the order in which they were set: first those of the old version, then one of now."""
        # On the way through several versions each has left such a group, in a queue of its own.
        mine = [run_id for run_id in self.delayed if self.seen[run_id][0]["definition"] == f"v{before}-delayed-late"]
        waiting = {run_id: at for at, what, run_id, _ in self.due() if what == "delayed" and run_id in mine}
        waiting = {run_id: waiting[run_id] for run_id in mine if waiting.get(run_id, 0) > self.now}
        expect(waiting, "no run waits for its next attempt")
        end, name = max(waiting.values()), self.seen[next(iter(waiting))][0]["definition"]
        queue, late = f"{name}-a", f"now-{self.version}"
        self.define(late, [{"name": "a", "activity": "do", "queue": queue, "retry": {"max_attempts": 2, "initial_delay_ms": end - self.now}}])
        run_id = self.start(late)["id"]
        task = self.claim(queue, late)
        expect(task and task["run_id"] == run_id, "the first task in", queue, "is not the only one that is there")
        self.give_up(task, late)
        self.clock(set_ms=end - 1)
        before = [self.claim(queue, f"before-{number}") for number in range(sum(at < end for at in waiting.values()))]
        expect(self.claim(queue, "early") is None, "a delay ended a millisecond early in", queue)
        self.clock(set_ms=end)
        after = [self.claim(queue, f"after-{number}") for number in range(len(waiting) - len(before) + 1)]
        got = [task and task["run_id"] for task in before + after]
        expect(got == [*waiting, run_id], "second attempts came for", got, "and not for", [*waiting, run_id])
        for task in before + after:
            has(task, {"attempt": 2, "created_at": waiting.get(task["run_id"], end)}, f"task {task['id']}")

    def check_going_on(self, before):
        last, clock = max(run["id"] for run in pages(self.get, "/runs", "runs")), self.now
        # An answer to a change fixes the time of the service. Then the clock of the platform goes back.
        latest = max(self.latest, self.start(f"v{before}-second", "fixed")["started_at"])
        self.server.clock(set_ms=1_800_000_000_000)
        started = parallel(8, lambda number: self.start(f"v{before}-second", f"on-{number}"), range(24))
        expect(sorted(run["id"] for run in started) == list(range(last + 2, last + 26)), "numbers", sorted(run["id"] for run in started)[:5], "after", last + 1)
        expect(min(run["started_at"] for run in started) >= latest, "time ran backwards from", latest, "to", min(run["started_at"] for run in started))
        refused = self.post("/definitions", {"name": "small-1", "steps": [{"name": "a", "activity": "b"}]}, status=409)
        has(refused, {"error": {"code": "definition_exists"}}, "an old name")
        self.clock(set_ms=max(clock, latest))

    def check_end(self):
        """Do all that is left. What the upgrade has lost, a task in no queue or a time that nobody keeps, leaves a run that never ends."""
        was_running = {run["id"] for run in pages(self.get, "/runs", "runs") if run["status"] == "running"}
        for turn in range(60):
            running = self.look_at_open()
            if not running:
                break
            queues, idle, latest = set(), True, self.now
            for run, steps, tasks in running:
                for step in steps:
                    task = (tasks.get(step["seq"]) or [{}])[-1]
                    if step["ended_at"] is None and task.get("status") == "claimed":
                        # A task in another branch can have become needless.
                        response = self.http.post(f"/tasks/{task['id']}/complete", json={"worker": task["worker"], "output": {"text": "late", "score": 99}})
                        expect(response.status_code == 200 or self.version >= 6 and response.status_code == 409, "task", task["id"], response.text)
                        idle = False
                    elif task.get("status") == "pending":
                        queues.add(task["queue"])
                    latest = max(latest, step.get("next_attempt_at") or 0, step.get("wakes_at") or 0)
                    if step["ended_at"] is None and step["name"] == "h" and step["wakes_at"] is None:
                        self.post(f"/runs/{run['id']}/signals", {"name": "go", "payload": "end"})
                        idle = False
            if not sum(parallel(8, lambda queue: self.empty(queue, turn), sorted(queues))) and idle:
                expect(latest > self.now, len(running), "runs wait for nothing, such as run", running[0][0]["id"], "with the tasks", running[0][2])
                self.clock(set_ms=latest)
        # Those that had ended before have been looked at then. A few are looked at again.
        ended = self.look_at_runs(lambda run: run["id"] in was_running or run["id"] % 10 == 0)
        left = [run["id"] for _, run, _, _ in ended if run["status"] == "running"]
        expect(not left, len(left), "runs never end, such as", left[:5])
        for _, run, steps, tasks in ended:
            self.is_legal(run, steps, tasks)

    def empty(self, queue, turn):
        count = 0
        while True:
            worker = f"end-{turn}-{count}"
            task = self.claim(queue, worker)
            if task is None:
                return count
            self.complete(task, worker)
            count += 1
