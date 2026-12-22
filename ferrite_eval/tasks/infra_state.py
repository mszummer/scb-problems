"""infra_state for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

The model of plan and apply (work/infra_state/model.py) says what is right. A site is a workspace whose configuration changes again and again while several
clients carry out its steps. What a client was told is compared at once as far as that is possible; when it is quiet, `Site.replay` plays the service's own list
of changes in the model from the beginning: each has to have been allowed at its place, and every state that was shown has to be one of those that come out.
"""

import json
import random
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from task import PATIENCE_S, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "infra_state"))

import model  # noqa: E402
from graphs import Gardener, Workers, kinds  # noqa: E402

LONG_MS, SHORT_MS = 3_600_000, 1_000
FOREVER = 10**15
CHANGE = "`POST .../configurations`, `POST .../plans` and `POST .../plans/{id}/apply`; counted as one"
# How the kinds of requests are called in the specification.
KINDS = {
    "step": "`POST /claims`, then `POST .../complete` for the step; counted as one",
    "change": CHANGE,
    "idle": "`POST /claims` when there is no step",
    "wait": "The same with a `wait_ms` of 200",
    "lost": "`POST /claims`, `POST .../renew` with a short lease, its end, then `POST .../complete`; counted as one",
    "fail": "`POST /claims`, then `POST .../fail` for the step; counted as one",
    "plan": "`GET .../plans/{id}`",
    "state": "`GET .../state`",
    "old": "`GET .../state` with an earlier `serial`",
    "workspace": "`GET /workspaces/{w}`",
    "changes": "`GET .../changes`, the first page",
}
EARLY_KINDS = {}


def object_json(obj, second):
    found = {"address": obj.address, "type": obj.type, "attributes": obj.attributes, "outputs": obj.outputs, "dependencies": obj.dependencies,
             "created_at": obj.created_at, "updated_at": obj.updated_at, "serial": obj.serial}
    return {**found, "object": obj.number, "tainted": obj.tainted} if second else found


def state_json(state, second):
    """The state as the service has to show it. As text, so that 1 is not true and nobody changes it afterwards."""
    found = {"serial": state.serial, "objects": [object_json(state.objects[a], second) for a in sorted(state.objects)]}
    if second:
        found["deposed"] = [object_json(old, second) for old in state.deposed]
    return json.dumps(found, sort_keys=True)


def only(found, names):
    return {name: found[name] for name in names}


def shown_state(state, second):
    names = ["serial", "objects", *(["deposed"] if second else [])]
    members = ["address", "type", "attributes", "outputs", "dependencies", "created_at", "updated_at", "serial", *(["object", "tainted"] if second else [])]
    found = {name: state[name] if name == "serial" else [only(obj, members) for obj in state[name]] for name in names}
    return json.dumps(found, sort_keys=True)


def plan_json(plan, second):
    """What a new plan has to say."""
    changes = []
    for change in plan.changes:
        found = {"address": change.address, "type": change.type, "action": change.action, "attributes": change.attributes, "unknown": change.unknown,
                 "changed": change.changed, "forces_replace": change.forces, "dependencies": change.dependencies}
        changes.append({**found, "tainted": change.tainted, "create_before_destroy": change.early} if second else found)
    steps = []
    for step in plan.steps:
        found = {"step": step.number, "address": step.address, "action": step.action, "after": step.after, "status": "waiting", "attempts": 0}
        steps.append({**found, "object": step.object} if second else found)
    return {"summary": plan.summary(), "serial": plan.state.serial, "changes": changes, "steps": steps}


class Garden(Gardener):
    """Configurations of about the same size, which change in a few places at a time."""

    def fill(self):
        for name in self.rank:
            self.resources[name] = self.resource(name)
        return self.configuration()

    def tend(self):
        chance = self.chance
        for _ in range(chance.choice([1, 1, 2])):
            name = chance.choice(self.names)
            if name not in self.resources:
                self.resources[name] = self.resource(name)
            elif chance.random() < 0.15:
                del self.resources[name]
            else:
                self.change(self.resources[name])
        if chance.random() < 0.1:
            i, j = chance.sample(range(len(self.rank)), 2)
            self.rank[i], self.rank[j] = self.rank[j], self.rank[i]
        for resource in list(self.resources.values()):
            if not self.fits(resource):
                self.repair(resource)
        return self.configuration()


class Wrong(AssertionError):
    pass


class Site:
    """One workspace: what its clients have sent and were told."""

    SIZE = 25

    def __init__(self, name, seed, types, second):
        self.name, self.second, self.types = name, second, types
        self.path = f"/workspaces/{name}"
        self.garden = Garden(random.Random(f"{seed}-{name}"), "", [f"r{n}" for n in range(self.SIZE)], flags=second)
        self.garden.types = types
        self.lock = threading.RLock()
        self.changing = threading.Lock()  # Held by whoever plans and applies.
        self.busy = 0  # Clients that have a request about a step under way.
        self.configurations = 0
        self.number = 0  # Of the last plan.
        self.run = None  # Its apply, in the order in which the answers came.
        self.ended = True
        self.now = 0  # The time of `run`: nothing but an order of leases.
        self.plans = {}  # number -> model.Plan
        self.sent = {}  # (plan, step, attempt) -> what was reported
        self.gone = set()  # Of these, the ones that `run` knows.
        self.told = {}  # serial -> (plan, step, attempt)
        self.claimed = {}  # (plan, step, attempt) -> worker
        self.unsure = set()  # Steps whose lease is just ending.
        self.begun = 0  # Claims so far, to know which ones overlap.
        self.reads = []
        self.truth, self.at = model.State(), {}  # The state by serials, and the applies in it.

    # Making work

    def is_free(self):
        return self.ended and not self.busy

    def catch_up(self):
        """Bring `truth` to the last serial. All answers are in, so nothing is missing."""
        while self.truth.serial < len(self.told):
            serial = self.truth.serial + 1
            expect(serial in self.told, "nobody was told of serial", serial, "in", self.name)
            self.play(self.truth, self.at, *self.told[serial], 0)
        return self.truth

    def begin(self, plan):
        self.run, self.ended, self.now = model.Run(plan, plan.state, 0), False, 1
        self.unsure = set()
        self.ended = self.run.ended_at is not None

    def surely_free(self):
        return [] if self.ended else [n for n in self.run.free() if n not in self.unsure]

    # What is right

    def report(self, plan, step, attempt, late=False):
        """Tell `run` of a result that has been sent."""
        if (plan, step, attempt) in self.gone or plan != self.number:
            return
        self.gone.add((plan, step, attempt))
        sent = self.sent[plan, step, attempt]
        if sent["kind"] == "fail":
            self.run.fail(step, attempt, self.now, damaged=sent["damaged"], outputs=sent["outputs"])
        else:
            self.run.complete(step, attempt, sent["outputs"], self.now, late=late)

    def judge_claim(self, step, worker):
        """Was it right to give this step, with these values? `run` may not know yet of results whose answers are still under way: if the step was given,
        they have arrived."""
        plan, number = step["plan"], step["step"]
        expect(plan == self.number and not self.ended, "a step of plan", plan, "was given while", self.number, "is applied in", self.name)
        for other in self.run.steps[number].after:
            self.surely_over(other)
        progress = self.run.progress[number]
        expect(progress.status == "ready", f"step {number} of plan {plan} in {self.name} was given while it was", progress.status)
        wanted = self.run.claim(number, worker, self.now, FOREVER)
        has(step, only(wanted, ["step", "attempt", "address", "type", "action", "attributes", "changed", "current"]), f"the step {number}")
        expect((plan, number, step["attempt"]) not in self.claimed, "attempt", step["attempt"], "of step", number, "was given twice")
        self.claimed[plan, number, step["attempt"]] = worker
        self.unsure.discard(number)

    def surely_over(self, number):
        progress = self.run.progress[number]
        if progress.status in model.FINISHED:
            return
        attempts = [a for (plan, step, a) in self.sent if (plan, step) == (self.number, number) and (plan, step, a) not in self.gone]
        expect(attempts, f"a step of {self.name} was given before step {number} was finished")
        for other in self.run.steps[number].after:
            self.surely_over(other)
        attempt = max(attempts)
        self.report(self.number, number, attempt, late=not self.run.holds(number, attempt))

    def play(self, state, runs, plan, step, attempt, at):
        """One change, in the order of serials. It has to be allowed at this place."""
        sent = self.sent.get((plan, step, attempt))
        expect(sent, "nobody has reported attempt", attempt, "of step", step, "of plan", plan, "in", self.name)
        if plan not in runs:
            for number, run in runs.items():
                if number < plan and run.ended_at is None:
                    self.fail_quietly(run, number, at)
            expect(all(run.ended_at is not None or number > plan for number, run in runs.items()), "plan", plan, "began before the one before it was over")
            runs[plan] = model.Run(self.plans[plan], self.plans[plan].state, at)
            runs[plan].state = state
        run = runs[plan]
        progress = run.progress[step]
        late = sent["recorded"] is not None and sent["late"]
        try:
            while progress.attempts < attempt:
                run.claim(step, "w", at, 0)
                run.tick(at)
            if late:
                if sent["recorded"] == "state" and progress.status == "ready":
                    run.claim(step, "somebody", at, FOREVER)
                where = run.complete(step, attempt, sent["outputs"], at, late=True)
                expect(where == sent["recorded"], "a late result of", self.name, "was recorded as", sent["recorded"], "instead of", where)
                return run
            expect(progress.attempts == attempt and progress.status in ("ready", "running"), f"step {step} of plan {plan} was", progress.status)
            progress.status, progress.until = "running", FOREVER
            if sent["kind"] == "fail":
                run.fail(step, attempt, at, damaged=sent["damaged"], outputs=sent["outputs"])
            else:
                run.complete(step, attempt, sent["outputs"], at)
        except model.NotAllowedError as error:
            raise Wrong(f"step {step} of plan {plan} in {self.name} was not allowed at serial {state.serial + 1}: {error}") from None
        return run

    def fail_quietly(self, run, plan, at):
        """Failures without damage change no state, so no serial tells of them. They count at the latest when the next plan begins."""
        quiet = [(step, attempt) for (number, step, attempt), sent in self.sent.items() if number == plan and sent["kind"] == "fail" and not sent["damaged"]]
        for step, attempt in sorted(quiet):
            progress = run.progress[step]
            if progress.status not in ("ready", "running"):
                continue
            while progress.attempts < attempt:
                run.claim(step, "w", at, 0)
                run.tick(at)
            progress.status, progress.until = "running", FOREVER
            run.fail(step, attempt, at)

    def replay(self, changes):
        """All states by serial, and the finished steps of the plan that was applied at each."""
        expect([c["serial"] for c in changes] == list(range(1, len(changes) + 1)), "serials of", self.name, "have gaps")
        expect([c["at"] for c in changes] == sorted(c["at"] for c in changes), "the time of", self.name, "ran backwards")
        state, runs = model.State(), {}
        states, finished = {0: state_json(state, self.second)}, {}
        for change in changes:
            place = (change["plan"], change["step"], change["attempt"])
            told = self.told.get(change["serial"])
            expect(told in (None, place), "serial", change["serial"], "was told as", told, "and is", place)
            expect(change["worker"] == self.claimed.get(place, change["worker"]), "the worker of", place)
            run = self.play(state, runs, *place, change["at"])
            expect(state.serial == change["serial"], "a change that changes nothing:", change)
            states[state.serial] = state_json(state, self.second)
            finished[state.serial] = (change["plan"], {n: p.status for n, p in run.progress.items() if p.status in model.OVER})
        # Failures that did not change the state are in no list. They count once they are known.
        listed = [(c["plan"], c["step"], c["attempt"]) for c in changes]
        expect(len(set(listed)) == len(listed), "counted twice:", [p for p, n in Counter(listed).items() if n > 1][:5])
        missing = [place for serial, place in self.told.items() if serial > len(changes)]
        expect(not missing, "confirmed and lost in", self.name, missing[:5])
        return states, finished


class Load(BaseLoad):
    MIX = {
        1: {"step": 38, "change": 12, "idle": 8, "wait": 5, "lost": 3, "plan": 10, "state": 9, "old": 4, "workspace": 7, "changes": 4},
        2: {"step": 34, "change": 12, "idle": 8, "wait": 5, "lost": 4, "fail": 4, "plan": 10, "state": 8, "old": 4, "workspace": 7, "changes": 4},
    }
    SIZES = {"small": 100, "large": 2000}

    def setup(self):
        self.second = self.checkpoint >= 2
        self.types = kinds(f"t{self.seed}-")
        self.workers = Workers(random.Random(self.seed))
        self.sites, self.quiet = [], f"quiet-{self.seed}"
        self.refused = []  # (what, function that says whether it has happened after all)
        self.done = Counter()  # What was really tried, printed with the audits.
        self.roaming = self.roamed = 0  # Claims for any workspace: under way, and begun so far.
        # Workers whose claim once got no answer, and who were told in the end that there is no step. An instance that stood still can have held the first
        # request and carry it out later. That is a change that nobody was told of: it may be there once. {worker: the workspace it asked for, or None}
        self.unheard = {}
        for name, kind in self.types.items():
            self.change_it("/types", {"type": name, **kind}, 201)
        self.change_it("/workspaces", {"workspace": self.quiet}, 201)

    # Requests

    def change_it(self, path, body=None, status=200):
        return self.answer("POST", path, status, json=body or {}, headers={"Idempotency-Key": self.key()})

    def read(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def ask_for_step(self, body):
        """A claim, asked again until it is answered. Remembers its worker if a request before the last one got no answer and the last one got nothing."""
        headers, end, unheard = {"Idempotency-Key": self.key()}, time.time() + PATIENCE_S, False
        while True:
            try:
                response = self.http.post("/claims", json=body, headers=headers)
                facts = f"POST /claims: {response.status_code} {response.text[:200]}"
                if response.status_code < 500:
                    expect(response.status_code == 200, facts)
                    step = response.json()["step"]
                    if step is None and unheard:
                        with self.lock:
                            self.unheard[body["worker"]] = body.get("workspace")
                    return step
            except httpx.TransportError as error:
                facts = f"POST /claims: {type(error).__name__}"
            unheard = True
            if not self.patient:
                raise ValueError(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)

    def may_have(self, worker, site):
        """Whether a claim of this worker that got no answer can have been given a step of this site."""
        return worker in self.unheard and self.unheard[worker] in (None, site.name)

    # Filling

    def size(self):
        return len(self.sites) * Site.SIZE

    def fill(self, target, clients=16):
        first = len(self.sites)
        count = max(0, -(-target // Site.SIZE) - first, 3 - first)
        new = [Site(f"site-{self.seed}-{first + n}", self.seed, self.types, self.second) for n in range(count)]

        def build(site):
            self.change_it("/workspaces", {"workspace": site.name}, 201)
            self.go(site, site.garden.fill())
            while not site.ended:
                expect(self.work(site, "w") is not None, "a step is missing in", site.name)

        with ThreadPoolExecutor(clients) as pool:
            list(pool.map(build, new))
        self.sites += new

    # The kinds of requests

    def some(self, chance, wanted):
        """A site for which `wanted` is true. In bad times most clients meet at three of them, so that they really get in each other's way."""
        order = chance.sample(self.sites, len(self.sites))
        if self.patient and chance.random() < 0.7:
            order = chance.sample(self.sites[:3], 3) + order
        return next((site for site in order if wanted(site)), None)

    def go(self, site, configuration):
        """Configure, plan and apply. The caller has the site for itself."""
        with site.lock:
            plan = model.make_plan(configuration, site.catch_up(), self.types)
        made = self.change_it(f"{site.path}/configurations", {"resources": configuration}, 201)["configuration"]
        site.configurations += 1
        expect(made["version"] == site.configurations, "version", made["version"], "instead of", site.configurations)
        found = self.change_it(f"{site.path}/plans", {}, 201)["plan"]
        expect(found["id"] == site.number + 1, "plan", found["id"], "after", site.number)
        has(found, {**plan_json(plan, self.second), "configuration": site.configurations, "status": "planned", "stale": False}, "the plan")
        with site.lock:
            site.number, site.plans[found["id"]] = found["id"], plan
            # From the moment of sending on others can get steps.
            site.begin(plan)
            site.unsure = set(site.run.steps)
            ended = site.ended
        shown = self.change_it(f"{site.path}/plans/{found['id']}/apply")["plan"]
        expect(shown["status"] == ("applied" if ended else "applying"), "a new apply is", shown["status"])
        with site.lock:
            site.unsure = set()

    def change(self, chance):
        def take(site):
            if not site.is_free() or not site.changing.acquire(blocking=False):
                return False
            if site.is_free():
                return True
            site.changing.release()
            return False

        site = self.some(chance, take)
        if site is None:
            return self.step(chance)
        try:
            self.go(site, site.garden.tend())
        finally:
            site.changing.release()
        self.done["changes"] += 1
        return True

    def take_step(self, site, worker, anywhere=False):
        """Ask for a step. Nothing if there was none and that can be right."""
        with self.lock:
            # A name of its own for each claim, so that a lease tells which one it belongs to.
            self.numbers += 1
            worker = f"{worker}-{self.numbers}"
            roaming, roamed = self.roaming, self.roamed
            self.roaming += anywhere
            self.roamed += anywhere
        with site.lock:
            sure, before = len(site.surely_free()), site.busy
            site.begun += 1
            site.busy += 1
            begun = site.begun
        try:
            body = {"worker": worker, "lease_ms": LONG_MS, "types": list(self.types)}
            step = self.ask_for_step(body if anywhere else {**body, "workspace": site.name})
            if step is None:
                with self.lock:
                    # A claim for any workspace can have taken a step of this one.
                    roamers = roaming + self.roamed - roamed
                with site.lock:
                    # Others can have taken what was free: those who were asking already, and those who came later.
                    rivals = before + site.begun - begun + roamers
                    expect(anywhere or self.patient or sure <= rivals, sure, "steps were free in", site.name, "and nothing was given")
                return None
            if step["workspace"] != site.name:
                expect(anywhere, "a step of another workspace")
                other = next(one for one in self.sites if one.name == step["workspace"])
                with other.lock:
                    other.busy += 1
                    other.judge_claim(step, worker)
                return other, step
            with site.lock:
                site.busy += 1
                site.judge_claim(step, worker)
            return site, step
        finally:
            with self.lock:
                self.roaming -= anywhere
            with site.lock:
                site.busy -= 1

    def end_step(self, site, step, kind="complete", damaged=False, late=False, **more):
        """Report a result and check the answer."""
        place = (step["plan"], step["step"], step["attempt"])
        with self.lock:
            outputs = self.workers.outputs(self.types[step["type"]], step["action"], step["current"])
        body = {"attempt": step["attempt"], "outputs": outputs, **more}
        if kind == "fail":
            body["damaged"] = damaged
        with site.lock:
            site.sent[place] = {"kind": kind, "outputs": outputs, "damaged": damaged, "late": late, "recorded": None}
        answer = self.change_it(f"{site.path}/plans/{step['plan']}/steps/{step['step']}/{kind}", body)
        with site.lock:
            if self.second and kind == "complete":
                site.sent[place]["recorded"] = answer["recorded"]
            serial = answer["serial"]
            if kind == "complete" or damaged:
                expect(serial not in site.told, "serial", serial, "of", site.name, "was given twice")
                site.told[serial] = place
            wrong = (step["plan"] != site.number) and "a result of an older plan was taken"
            expect(late or not wrong, wrong)
            if not wrong:
                site.report(*place)
                site.ended = site.ended or answer["plan_status"] not in ("applying", "cancelling")
        return answer

    def work(self, site, worker, anywhere=False):
        got = self.take_step(site, worker, anywhere=anywhere)
        if got is None:
            return None
        site, step = got
        try:
            answer = self.end_step(site, step)
            expect(answer["step"]["status"] == "done", "the step is", answer["step"]["status"])
        finally:
            with site.lock:
                site.busy -= 1
        self.done["steps"] += 1
        return True

    def step(self, chance):
        site = self.some(chance, lambda site: site.surely_free())
        if site is None:
            # Nothing to do: look at something instead.
            self.done["no work"] += 1
            return self.workspace(chance)
        self.work(site, f"w{chance.randint(1, 9)}", anywhere=chance.random() < 0.3)
        return True

    def fail(self, chance):
        """A step that fails, half of the time with damage."""
        site = self.some(chance, lambda site: site.surely_free())
        got = site and self.take_step(site, "clumsy")
        if not got:
            return self.workspace(chance)
        site, step = got
        damaged = chance.random() < 0.5
        try:
            answer = self.end_step(site, step, "fail", damaged, error="no luck")
            expect(answer["step"]["status"] == "failed", "the step is", answer["step"]["status"])
        finally:
            with site.lock:
                site.busy -= 1
        self.done["failures"] += 1
        return True

    def lost(self, chance):
        """A worker whose lease ends before it reports. From checkpoint 2 on its result can still count."""
        site = self.some(chance, lambda site: site.surely_free())
        got = site and self.take_step(site, "slow")
        if not got:
            return self.workspace(chance)
        site, step = got
        place = (step["plan"], step["step"], step["attempt"])
        try:
            # The lease is made short only now that the worker is known to have it. A short one of a claim that got no answer would end unseen.
            path = f"{site.path}/plans/{step['plan']}/steps/{step['step']}"
            renewed = self.change_it(f"{path}/renew", {"attempt": step["attempt"], "lease_ms": SHORT_MS})["step"]
            has(renewed, only(step, ["workspace", "plan", "step", "attempt"]), "the renewed step")
            with site.lock:
                # From now on others can have it, but nobody can be sure of it.
                site.unsure.add(step["step"])
                site.now += 1
                site.run.progress[step["step"]].until = site.now
                site.run.tick(site.now)
            self.server.clock(advance_ms=SHORT_MS)
            path = f"{path}/complete"
            with self.lock:
                outputs = self.workers.outputs(self.types[step["type"]], step["action"], step["current"])
            body = {"attempt": step["attempt"], "outputs": outputs}
            refused = self.answer("POST", path, 409, json=body, headers={"Idempotency-Key": self.key()})
            expect(refused["error"]["code"] == "lease_lost", "a result without a lease got", refused)
            self.done["lost"] += 1
            if self.second and step["action"] == "create" and chance.random() < 0.7:
                self.come_late(site, step, place, path, body)
            with site.lock:
                site.unsure.discard(step["step"])
        finally:
            with site.lock:
                site.busy -= 1
        return True

    def come_late(self, site, step, place, path, body):
        """The object is there, whether or not somebody else has made another one by now."""
        with site.lock:
            site.sent[place] = {"kind": "complete", "outputs": body["outputs"], "damaged": False, "late": True, "recorded": None}
        answer = self.change_it(path, {**body, "late": True})
        with site.lock:
            recorded = site.sent[place]["recorded"] = answer["recorded"]
            expect(answer["serial"] not in site.told, "serial", answer["serial"], "was given twice")
            site.told[answer["serial"]] = place
            if recorded == "step":
                site.report(*place, late=True)
                site.ended = site.ended or answer["plan_status"] != "applying"
            else:
                # `run` need not know: only later plans see the object, and these come from `truth`.
                site.gone.add(place)
        self.done[f"late, {recorded}"] += 1

    def idle(self, chance):
        body = {"worker": "w", "lease_ms": LONG_MS, **chance.choice([{"workspace": self.quiet}, {"types": ["nobody"]}])}
        return self.change_it("/claims", body)["step"] is None

    def wait(self, chance):
        body = {"worker": "w", "lease_ms": LONG_MS, "workspace": self.quiet, "wait_ms": 200}
        begun = time.perf_counter()
        step = self.change_it("/claims", body)["step"]
        expect(step is None and time.perf_counter() - begun >= 0.19, "a claim did not wait for as long as it wanted to")
        return True

    def window(self, site, ask):
        """The answer to a read, and between which serials it has to be."""
        with site.lock:
            least = max(site.told, default=0)
        found = ask()
        with site.lock:
            most = len(site.sent)
        return found, least, most

    def plan(self, chance):
        site = self.some(chance, lambda site: site.number)
        with site.lock:
            number = max(1, site.number - chance.choice([0, 0, 0, 1]))
        found, least, most = self.window(site, lambda: self.read(f"{site.path}/plans/{number}")["plan"])
        expect(found["id"] == number and len(found["steps"]) == len(site.plans.get(number, site.plans[1]).steps) or number not in site.plans, "plan", number)
        site.reads.append(("plan", number, {s["step"]: (s["status"], s["attempts"], s["worker"]) for s in found["steps"]}, least, most))
        return True

    def state(self, chance):
        site = self.some(chance, lambda site: True)
        found, least, most = self.window(site, lambda: self.read(f"{site.path}/state")["state"])
        expect(least <= found["serial"] <= most, "serial", found["serial"], "of", site.name, "is not between", least, "and", most)
        site.reads.append(("state", found["serial"], shown_state(found, self.second)))
        return True

    def old(self, chance):
        site = self.some(chance, lambda site: site.told)
        with site.lock:
            serial = chance.randint(0, max(site.told))
        found = self.read(f"{site.path}/state", {"serial": serial})["state"]
        expect(found["serial"] == serial, "serial", found["serial"], "instead of", serial)
        site.reads.append(("state", serial, shown_state(found, self.second)))
        return True

    def workspace(self, chance):
        site = self.some(chance, lambda site: True)
        found, least, most = self.window(site, lambda: self.read(site.path)["workspace"])
        expect(least <= found["serial"] <= most, "serial", found["serial"], "of", site.name, "is not between", least, "and", most)
        return True

    def changes(self, chance):
        site = self.some(chance, lambda site: site.told)
        found, least, _ = self.window(site, lambda: self.read(f"{site.path}/changes"))
        listed = found["changes"]
        expect([c["serial"] for c in listed] == list(range(1, len(listed) + 1)) and len(listed) >= min(50, least), "the first page of", site.name)
        with site.lock:
            for change in listed:
                place = (change["plan"], change["step"], change["attempt"])
                expect(site.told.get(change["serial"], place) == place, "serial", change["serial"], "is", place)
        return True

    # When it is quiet

    def audits(self):
        print("   tried:", dict(sorted(self.done.items())), flush=True)
        return [("every confirmed result is there once, and each was allowed", self.audit_changes),
                ("everything that was shown was true at one moment", self.audit_reads),
                ("plans, versions and applies are as they were told", self.audit_plans),
                ("nothing was given to a claim that got nothing", self.audit_leases)]

    def all_changes(self, site):
        items, after = [], {}
        while True:
            body = self.read(f"{site.path}/changes", {"limit": 200, **after})
            items += body["changes"]
            if body["next"] is None:
                return items
            after = {"after": body["next"]}

    def audit_changes(self):
        self.states, self.finished = {}, {}
        for site in self.sites:
            states, finished = site.replay(self.all_changes(site))
            self.states[site.name], self.finished[site.name] = states, finished
            now = self.read(f"{site.path}/state")["state"]
            expect(now["serial"] == len(states) - 1, "the state of", site.name, "has serial", now["serial"], "after", len(states) - 1, "changes")
            expect(shown_state(now, self.second) == states[now["serial"]], "the state of", site.name, "is not what its changes make")

    def audit_reads(self):
        expect(self.states, "the changes could not be judged")
        for site in self.sites:
            states, finished = self.states[site.name], self.finished[site.name]
            for kind, *facts in site.reads:
                if kind == "state":
                    serial, shown = facts
                    expect(shown == states.get(serial), site.name, "was shown in a state with serial", serial, "that it never had")
                else:
                    self.judge_plan(site, finished, *facts)

    def judge_plan(self, site, finished, number, shown, least, most):
        """The finished steps have to be those after one of the serials that are possible."""
        over = {n: status for n, (status, _, _) in shown.items() if status in model.OVER}
        moments = [finished.get(serial) for serial in range(least, min(most, len(finished)) + 1)]
        fitting = [m for m in moments if m and m[0] == number and set(m[1].items()) <= set(over.items())]
        # Before the first result of a plan, and after the last one of an older plan, there is no moment of its own.
        fits = not over or fitting or any(m is None or m[0] != number for m in moments)
        expect(fits, "plan", number, "of", site.name, "was shown with", over, "between", least, "and", most)
        for step, (status, attempts, worker) in shown.items():
            if status == "running":
                known = site.claimed.get((number, step, attempts))
                expect(known in (None, worker), "step", step, "was shown with", worker, "and belongs to", known)
                expect(known or self.gave_up or self.may_have(worker, site), "nobody has step", step, "of plan", number, "in", site.name)

    def audit_plans(self):
        for site in self.sites:
            found = self.read(site.path)["workspace"]
            has(found, {"configuration": site.configurations, "plans": site.number}, site.name)
            if self.gave_up:
                continue
            shown = self.read(f"{site.path}/plans/{site.number}")["plan"]
            expect((found["applying"] is None) == site.ended, site.name, "applies", found["applying"], "and should be over:", site.ended)
            wanted = {n: p.status for n, p in site.run.progress.items()}
            found = {s["step"]: wanted[s["step"]] if self.may_have(s["worker"], site) else s["status"] for s in shown["steps"]}
            expect(found == wanted, "the steps of", site.name, "are not as far as they were told")

    def audit_leases(self):
        """Every step that somebody has was given to a client that knows of it, or to one whose request got no answer."""
        if self.gave_up:
            return
        late = set()
        for site in self.sites:
            shown = self.read(f"{site.path}/plans/{site.number}")["plan"]
            for step in shown["steps"]:
                known = [a for (plan, number, a) in site.claimed if (plan, number) == (site.number, step["step"])]
                # Nobody finishes such a step, and its lease is long: it is the one that has it now. One claim can have been given one step.
                worker = step["worker"]
                unheard = self.may_have(worker, site)
                expect(not unheard or worker not in late, "the claim of", worker, "was given two steps, the second one is", step["step"], "of", site.name)
                if unheard:
                    late.add(worker)
                expect(step["attempts"] == len(known) + unheard, "step", step["step"], "of", site.name, "was given", step["attempts"], "times, known are",
                       len(known), "and it belongs to", worker)
        print(f"   leases of claims that got no answer: {len(late)}, such claims: {len(self.unheard)}", flush=True)

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Something that is refused, or a claim that gets nothing, and then the reason goes away. Says whether it was refused."""
        self.read("/workspaces", {"limit": 1})  # Wait until the service is back.
        ways = [self.refuse_claim, self.refuse_type, self.refuse_claim_that_waits, self.refuse_plan]
        if self.second:
            ways += [self.refuse_taint, self.refuse_apply]
        way = ways[number % len(ways)]
        name = f"late-{self.seed}-{number}"
        self.change_it("/workspaces", {"workspace": name}, 201)
        path, body, code, take_away, has_happened = way(name)
        headers = {"Idempotency-Key": self.key()} if number // len(ways) % 2 else {}
        about_to_refuse()
        try:
            response = self.http.post(path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        if code is None:
            expect(response.status_code == 200 and response.json()["step"] is None, "a claim got something:", response.text)
        else:
            expect(response.is_client_error and response.json()["error"]["code"] == code, "not refused:", response.status_code, response.text)
        self.refused.append((f"{way.__name__} {name}", has_happened))
        take_away()
        return True

    def one_step(self, name, kind=None):
        """A plan with one step that creates something."""
        kind = kind or f"t{self.seed}-tag"
        self.change_it(f"/workspaces/{name}/configurations", {"resources": [{"address": "r", "type": kind}]}, 201)
        return self.change_it(f"/workspaces/{name}/plans", {}, 201)["plan"]["id"]

    def refuse_claim(self, name, **more):
        """A claim before the apply has begun. If it gets the step later, nobody works on it for the time of a lease."""
        self.one_step(name)
        body = {"worker": "ghost", "lease_ms": LONG_MS, "workspace": name, **more}

        def was_given():
            return self.read(f"/workspaces/{name}/plans/1")["plan"]["steps"][0]["attempts"] > 0

        return "/claims", body, None, lambda: self.change_it(f"/workspaces/{name}/plans/1/apply"), was_given

    def refuse_claim_that_waits(self, name):
        return self.refuse_claim(name, wait_ms=300)

    def refuse_type(self, name):
        """A configuration with a type that is created afterwards."""
        body = {"resources": [{"address": "r", "type": name}]}
        return (f"/workspaces/{name}/configurations", body, "type_not_found", lambda: self.change_it("/types", {"type": name}, 201),
                lambda: self.read(f"/workspaces/{name}")["workspace"]["configuration"] > 0)

    def refuse_plan(self, name):
        """A plan without a configuration."""
        take_away = lambda: self.change_it(f"/workspaces/{name}/configurations", {"resources": []}, 201)  # noqa: E731
        return (f"/workspaces/{name}/plans", {}, "no_configuration", take_away,
                lambda: self.read(f"/workspaces/{name}")["workspace"]["plans"] > 0)

    def refuse_taint(self, name):
        """A taint during an apply, which is cancelled afterwards."""
        self.one_step(name)
        self.change_it(f"/workspaces/{name}/plans/1/apply")
        self.change_it("/claims", {"worker": "w", "lease_ms": LONG_MS, "workspace": name})
        self.change_it(f"/workspaces/{name}/plans/1/steps/1/complete", {"attempt": 1})
        self.change_it(f"/workspaces/{name}/plans/{self.one_step(name, f't{self.seed}-log')}/apply")
        return (f"/workspaces/{name}/taint", {"address": "r"}, "apply_running", lambda: self.change_it(f"/workspaces/{name}/plans/2/cancel"),
                lambda: self.read(f"/workspaces/{name}")["workspace"]["serial"] > 1)

    def refuse_apply(self, name):
        """An apply beside another one, which is cancelled afterwards. Nothing has changed, so the plan is not stale."""
        self.one_step(name)
        self.change_it(f"/workspaces/{name}/plans", {}, 201)
        self.change_it(f"/workspaces/{name}/plans/1/apply")
        return (f"/workspaces/{name}/plans/2/apply", {}, "apply_running", lambda: self.change_it(f"/workspaces/{name}/plans/1/cancel"),
                lambda: self.read(f"/workspaces/{name}/plans/2")["plan"]["status"] != "planned")

    def audit_refusals(self):
        done = [what for what, has_happened in self.refused if has_happened()]
        expect(not done, f"{len(done)} of {len(self.refused)} refused requests took effect later:", done)


class Fuzz:
    """Random requests, right ones and wrong ones, to a few workspaces. A lease has no name of its own, so both sides have the same."""

    PLACES = ["w-a", "w-b", "w-C"]

    def __init__(self, checkpoint):
        self.second = checkpoint >= 2
        self.types = kinds()
        self.gardeners = {}
        self.workers = None
        self.steps = []  # Given ones, the newest last.
        self.plans = dict.fromkeys(self.PLACES, 0)
        self.serials = dict.fromkeys(self.PLACES, 0)
        self.moments = []  # When leases end: the clock is set to just these.
        self.sent = []  # (path, body), to send them again
        self.start = [("/types", {"type": name, **kind}) for name, kind in self.types.items()]
        self.start += [("/workspaces", {"workspace": name}) for name in self.PLACES]
        self.kinds = {"configure": 9, "plan": 9, "apply": 12, "claim": 24, "finish": 26, "renew": 3, "clock": 7, "look": 12, "wrong": 5, "again": 5, "cycle": 2}
        if self.second:
            self.kinds |= {"fail": 5, "late": 9, "cancel": 2, "taint": 4}

    def step(self, chance):
        if not self.gardeners:
            self.gardeners = {name: Gardener(chance, "", ["a", "b", "c", "d", "e", "B", "a-1"], flags=self.second) for name in self.PLACES}
            self.workers = Workers(chance)
        if self.start:
            return self.post(chance, *self.start.pop(0))
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        if step["method"] != "POST" or status >= 400:
            return
        if step["path"] == "/claims" and body["step"]:
            self.steps.append(body["step"])
            self.moments.append(body["step"]["leased_until"])
        elif "leased_until" in (body.get("step") or {}):
            self.moments.append(body["step"]["leased_until"])
        if step["path"].endswith("/plans"):
            self.plans[body["plan"]["workspace"]] = max(self.plans[body["plan"]["workspace"]], body["plan"]["id"])
        if "serial" in body and "step" in body:
            self.serials[body["step"]["workspace"]] = body["serial"]

    # One function for each kind of step

    def post(self, chance, path, body):
        self.sent.append((path, body))
        options = {"json": body}
        if chance.random() < 0.3:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 15)}"}
        return {"method": "POST", "path": path, "options": options}

    def get(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        return {"method": "GET", "path": path, "options": {"params": params}, "list": path}

    def place(self, chance):
        name = chance.choice(self.PLACES)
        return name, f"/workspaces/{name}"

    def configure(self, chance):
        name, path = self.place(chance)
        resources = json.loads(json.dumps(self.gardeners[name].grow()))
        if self.second and resources and chance.random() < 0.1:
            chance.choice(resources).setdefault("lifecycle", {})["prevent_destroy"] = True
        return self.post(chance, f"{path}/configurations", {"resources": resources})

    def cycle(self, chance):
        """Edges in all directions."""
        names = ["a", "b", "c", "B", "a-1", "d"]
        resources = [{"address": name, "type": "tag", "depends_on": chance.sample([*names, "zz"][: chance.choice([6, 6, 6, 7])], chance.choice([0, 1, 1, 2]))}
                     for name in names]
        return self.post(chance, f"{self.place(chance)[1]}/configurations", {"resources": resources})

    def plan(self, chance):
        name, path = self.place(chance)
        body = {}
        if self.second and chance.random() < 0.3:
            body["targets"] = chance.sample([*self.gardeners[name].names, "zz"], chance.choice([1, 1, 2]))
        return self.post(chance, f"{path}/plans", body)

    def number(self, chance, last):
        return chance.choice([last] * 12 + [max(1, last - 1), last + 1, chance.randint(1, max(1, last)), 0, "01", "x"])

    def apply(self, chance):
        name, path = self.place(chance)
        body = {"max_attempts": chance.choice([1, 2, 3])} if self.second and chance.random() < 0.4 else {}
        return self.post(chance, f"{path}/plans/{self.number(chance, self.plans[name])}/apply", body)

    def cancel(self, chance):
        name, path = self.place(chance)
        return self.post(chance, f"{path}/plans/{self.number(chance, self.plans[name])}/cancel", {})

    def taint(self, chance):
        name, path = self.place(chance)
        return self.post(chance, f"{path}/{chance.choice(['taint', 'taint', 'untaint'])}", {"address": chance.choice(self.gardeners[name].names)})

    def claim(self, chance):
        body = {"worker": f"w{chance.randint(1, 3)}", "lease_ms": chance.choice([1_000, 5_000, 60_000, 60_000, LONG_MS])}
        if chance.random() < 0.3:
            body["workspace"] = chance.choice(self.PLACES)
        if chance.random() < 0.3:
            body["types"] = chance.sample([*self.types, "nobody"], chance.randint(1, 4))
        if chance.random() < 0.02:
            body["wait_ms"] = 30
        return self.post(chance, "/claims", body)

    def given(self, chance):
        return chance.choice(self.steps[-3:] if chance.random() < 0.7 else self.steps[-20:])

    def about(self, chance, step, what, body):
        attempt = step["attempt"] if chance.random() < 0.95 else chance.choice([step["attempt"] + 1, 0, 1, "1"])
        path = f"/workspaces/{step['workspace']}/plans/{step['plan']}/steps/{step['step']}/{what}"
        return self.post(chance, path, {"attempt": attempt, **body})

    def finish(self, chance, **more):
        if not self.steps:
            return self.claim(chance)
        step = self.given(chance)
        outputs = self.workers.outputs(self.types[step["type"]], step["action"], step["current"])
        if chance.random() < 0.05 and outputs:
            outputs.pop(chance.choice(list(outputs)))
        return self.about(chance, step, "complete", {"outputs": outputs, **more})

    def late(self, chance):
        return self.finish(chance, late=True)

    def fail(self, chance):
        if not self.steps:
            return self.claim(chance)
        body = {"error": "broken", "damaged": chance.random() < 0.6, "outputs": {"id": chance.choice([1, "x"])}}
        return self.about(chance, self.given(chance), "fail", body)

    def renew(self, chance):
        if not self.steps:
            return self.claim(chance)
        return self.about(chance, self.given(chance), "renew", {"lease_ms": chance.choice([1_000, 60_000, 999])})

    def clock(self, chance):
        # A mistake of one millisecond shows only at the moment itself, and no random jump lands there.
        if self.moments and chance.random() < 0.7:
            return {"clock": {"set_ms": chance.choice(self.moments[-6:]) + chance.choice([-1, 0, 0, 1])}}
        return {"clock": {"advance_ms": chance.choice([1, 1, 999, 1_000, 60_000])}}

    def look(self, chance):
        name, path = self.place(chance)
        page = {"limit": chance.choice([None, "1", "3", "200", "0"]), "after": chance.choice([None, "NEXT", "NEXT"])}
        serial = chance.choice([None, None, str(chance.randint(0, max(1, self.serials[name]))), str(self.serials[name] + 1), "x"])
        return chance.choice([
            self.get(f"{path}/plans/{self.number(chance, self.plans[name])}"),
            self.get(f"{path}/plans/{self.number(chance, self.plans[name])}"),
            self.get(f"{path}/state", {"serial": serial}),
            self.get(f"{path}/state"),
            self.get(f"{path}/changes", page),
            self.get(path),
            self.get("/workspaces", page),
            self.get(f"{path}/configurations/{self.number(chance, 1)}"),
            self.get(f"/types/{chance.choice([*self.types, 'nobody'])}"),
        ])

    def wrong(self, chance):
        """Requests with one mistake."""
        name, path = self.place(chance)
        odd = chance.choice([None, 5, "", "-x", [], {}, True, 1.5, "x" * 65])
        good = {"address": "a", "type": "box", "attributes": {"size": 1}, "depends_on": []}
        member = chance.choice(list(good) + (["lifecycle"] if self.second else []))
        expression = chance.choice([{"ref": "a.nothing"}, {"ref": "zz.id"}, {"ref": "a"}, {"join": []}, {"eq": [1]}, {"if": [1, 2, 3, 4]}, {"not": 1}, 1.0,
                                    {"join": [{"ref": "b.id"}]}])
        return chance.choice([
            self.post(chance, f"{path}/configurations", {"resources": [{**good, member: odd}]}),
            self.post(chance, f"{path}/configurations", {"resources": [good, {**good, "address": "c", "attributes": {"size": 1, "note": expression}}]}),
            self.post(chance, f"{path}/configurations", {"resources": odd}),
            self.post(chance, "/claims", {"worker": "w", "lease_ms": 1000, chance.choice(["worker", "lease_ms", "types", "workspace", "wait_ms"]): odd}),
            self.post(chance, "/types", {"type": "net", chance.choice(["type", "replace_on", "outputs"]): odd}),
            self.post(chance, chance.choice(["/workspaces", "/nothing", path, "/workspaces/nobody/plans"]), {"workspace": "w-a"}),
            {"method": "POST", "path": f"{path}/plans", "options": {"content": chance.choice(["", "{", "[]", "null"])}},
            {"method": "DELETE", "path": path, "options": {}},
        ])

    def again(self, chance):
        """An earlier body once more, perhaps with its members in another order or with a small difference."""
        path, body = chance.choice(self.sent[-25:])
        if isinstance(body, dict):
            body = dict(chance.sample(list(body.items()), len(body)))
            if chance.random() < 0.15:
                body["extra"] = chance.choice([1, 1.0, None])
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 15)}"}}}


class Journey(BaseJourney):
    """Leaves workspaces in all conditions: with a long history, with an apply that is half done, with workers that have a step, or had one."""

    MANY = 80  # More workspaces than fit one commit of 64 keys.
    LONG = 70  # Applies in the workspace with the long history. Each changes several objects.
    TYPES = {"net": {"replace_on": ["cidr"], "outputs": {"id": "stable"}},
             "srv": {"replace_on": ["image"], "outputs": {"id": "stable", "ip": "volatile"}},
             "rec": {"replace_on": [], "outputs": {}}}

    def __init__(self, server):
        super().__init__(server)
        self.states = {}  # (workspace, serial) -> state
        self.workspaces, self.plans, self.configurations, self.kinds = {}, {}, {}, {}
        self.lists = {}  # workspace -> changes
        self.bound = []  # (path, key, body, status, answer)
        self.held = {}  # name -> step that somebody has
        self.lock = threading.Lock()
        self.working = Counter()
        self.moved = {}  # What `meanwhile` was told: (workspace, version) -> note

    # Requests

    def post(self, path, body=None, status=200, key=None):
        options = {"headers": {"Idempotency-Key": key}} if key else {}
        answer = self.ask("POST", path, status, json=body or {}, **options)
        if key:
            self.bound.append((path, key, body or {}, status, answer))
        return answer

    def get(self, path, **params):
        return self.ask("GET", path, params=params)

    def go(self, name, *resources, **fields):
        self.post(f"/workspaces/{name}/configurations", {"resources": list(resources)}, 201)
        plan = self.post(f"/workspaces/{name}/plans", {}, 201)["plan"]
        self.post(f"/workspaces/{name}/plans/{plan['id']}/apply", fields)
        return plan

    def claim(self, name, lease=LONG_MS, worker="w"):
        return self.post("/claims", {"worker": worker, "lease_ms": lease, "workspace": name})["step"]

    def path(self, step, what):
        return f"/workspaces/{step['workspace']}/plans/{step['plan']}/steps/{step['step']}/{what}"

    def outputs(self, step):
        return {name: f"{name}-{step['workspace']}-{step['plan']}-{step['step']}-{step['attempt']}" for name in self.TYPES[step["type"]]["outputs"]}

    def complete(self, step, **more):
        return self.post(self.path(step, "complete"), {"attempt": step["attempt"], "outputs": self.outputs(step), **more})

    def work(self, name):
        while step := self.claim(name):
            self.complete(step)

    @staticmethod
    def shop(size, cidr="a"):
        return [{"address": "net", "type": "net", "attributes": {"cidr": cidr}},
                {"address": "web", "type": "srv", "attributes": {"size": size, "net": {"ref": "net.id"}}},
                {"address": "dns", "type": "rec", "attributes": {"ip": {"join": ["-", {"ref": "web.ip"}]}}}]

    # What clients do

    def use(self, version):
        self.version = version
        if version > 1:
            return self.remember()
        for name, kind in self.TYPES.items():
            self.post("/types", {"type": name, **kind}, 201, f"type-{name}")
        names = ["long", "held", "lost", "done-twice", "half", "free", "flow", *(f"many-{n}" for n in range(self.MANY))]
        for name in names:
            self.post("/workspaces", {"workspace": name}, 201, f"workspace-{name}")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(self.build, ["held", "lost", "half", "free", *names[7:]]))
        for number in range(self.LONG):
            self.server.clock(advance_ms=10)
            self.go("long", *self.shop(number, cidr=f"c{number // 3}"))
            self.work("long")
        # Under way: somebody has a step, somebody had one, and one step waits for anybody.
        self.go("held", *self.shop(2, "b"))
        self.complete(self.claim("held"))
        self.held["held"] = self.claim("held", worker="patient")
        self.go("half", *self.shop(2, "b"))
        for _ in range(2):
            self.complete(self.claim("half"))
        self.go("free", *self.shop(3))
        self.go("done-twice", *self.shop(1))
        self.held["twin"] = self.claim("done-twice", SHORT_MS, "slow")
        self.go("lost", *self.shop(1), {"address": "new", "type": "srv", "attributes": {"net": {"ref": "net.id"}}})
        self.held["lost"] = self.claim("lost", SHORT_MS, "slow")
        self.server.clock(advance_ms=SHORT_MS)
        self.work("done-twice")
        # Many steps for `meanwhile`.
        self.go("flow", *({"address": f"r{n}", "type": "srv"} for n in range(200)))
        path = "/workspaces/many-0"
        self.post(f"{path}/configurations", {"resources": self.shop(5)}, 201, "bound")
        self.post(f"{path}/plans", {}, 201, "bound")
        self.post(f"{path}/plans/2/apply", {}, 200, "bound")
        body = {"worker": "w", "lease_ms": LONG_MS, "workspace": "many-0"}
        step = self.post("/claims", body, 200, "bound")["step"]
        self.post(self.path(step, "complete"), {"attempt": 1, "outputs": self.outputs(step)}, 200, "bound")
        self.remember()

    def build(self, name):
        self.go(name, *self.shop(1))
        self.work(name)

    def remember(self):
        # A restart begins with the clock where it was at first. See `checks`.
        self.time = self.server.clock(advance_ms=0)
        self.kinds = {name: self.get(f"/types/{name}")["type"] for name in self.TYPES}
        listed = self.get("/workspaces", limit=200)["workspaces"]
        self.order = [found["workspace"] for found in listed]
        self.workspaces = {found["workspace"]: found for found in listed}
        for name, found in self.workspaces.items():
            path = f"/workspaces/{name}"
            self.lists[name] = self.changes(name)
            serials = range(found["serial"] + 1) if name in ("held", "half") else {0, found["serial"] // 2, found["serial"]}
            if name == "long":
                serials = range(0, found["serial"] + 1, 7)
            for serial in serials:
                self.states[name, serial] = self.get(f"{path}/state", serial=serial)["state"]
            for number in {1, found["plans"]}:
                self.plans[name, number] = self.get(f"{path}/plans/{number}")["plan"]
                self.configurations[name, number] = self.get(f"{path}/configurations/{number}")["configuration"]

    def changes(self, name):
        items, after = [], {}
        while True:
            body = self.get(f"/workspaces/{name}/changes", limit=200, **after)
            items += body["changes"]
            if body["next"] is None:
                return items
            after = {"after": body["next"]}

    def first_request(self):
        return "GET", "/workspaces/long/state"

    def meanwhile(self, number, before):
        """Results and configurations with keys, and reads of things that do not change."""
        kind = number % 4
        if kind == 0:
            body = {"worker": f"m{number}", "lease_ms": LONG_MS, "workspace": "flow"}
            step = self.insist("/claims", body, f"m-{number}")["step"]
            if step:
                with self.lock:
                    self.working[step["step"]] += 1
                answer = self.insist(self.path(step, "complete"), {"attempt": step["attempt"], "outputs": self.outputs(step)}, f"m-{number}")
                expect(answer["step"]["status"] == "done", "a result got", answer)
        elif kind == 1:
            name = f"many-{1 + number % 4}"
            note = f"note {self.version}-{number}"
            body = {"resources": [{"address": "note", "type": "rec", "attributes": {"text": note}}]}
            version = self.insist(f"/workspaces/{name}/configurations", body, f"m-{number}", 201)["configuration"]["version"]
            with self.lock:
                expect((name, version) not in self.moved, "version", version, "of", name, "was given twice")
                self.moved[name, version] = note
        else:
            name, serial = list(self.states)[number * 7 % len(self.states)]
            if name != "flow":
                has(self.insist(f"/workspaces/{name}/state?serial={serial}")["state"], self.states[name, serial], f"{name} at {serial}")

    def insist(self, path, body=None, key=None, status=200):
        """Ask until there is an answer. Every change has a key."""
        end = time.time() + 40
        while True:
            if body is None:
                response = self.http.get(path)
            else:
                response = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            if response.status_code < 500:
                expect(response.status_code == status, path, response.status_code, response.text)
                return response.json()
            expect(time.time() < end, path, "got no answer for 40 s:", response.status_code)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        # Time has not run backwards for the clients: a lease that was over is over.
        self.server.clock(set_ms=self.time)
        found = [("types, workspaces and configurations are there", self.check_things), ("every state is there", self.check_states),
                 ("changes are there", self.check_changes), ("plans are there", self.check_plans),
                 ("what others did meanwhile is there once", self.check_meanwhile), ("keys stay bound", self.check_keys)]
        if before == 1:
            found += [("objects have their numbers", self.check_numbers), ("new members have their values", self.check_new_members),
                      ("whoever has a step keeps it", self.check_held), ("an apply goes on", self.check_going_on),
                      ("late results count", self.check_late), ("old objects can be replaced in the new way", self.check_first),
                      ("numbers and time go on", self.check_numbering)]
        return found

    def check_things(self):
        for name, kind in self.kinds.items():
            has(self.get(f"/types/{name}")["type"], kind, name)
        listed = self.get("/workspaces", limit=200)["workspaces"]
        expect([found["workspace"] for found in listed] == self.order, "other workspaces or another order")
        for found in listed:
            old = self.workspaces[found["workspace"]]
            if found["workspace"] != "flow":
                has(found, {k: v for k, v in old.items() if k != "configuration"}, found["workspace"])
        for (name, version), old in self.configurations.items():
            has(self.get(f"/workspaces/{name}/configurations/{version}")["configuration"], old, f"{name} {version}")

    def check_states(self):
        for (name, serial), old in self.states.items():
            has(self.get(f"/workspaces/{name}/state", serial=serial)["state"], old, f"{name} at {serial}")

    def check_changes(self):
        for name, old in self.lists.items():
            now = self.changes(name)
            expect(name == "flow" or len(now) == len(old), "changes of", name, "are", len(now), "instead of", len(old))
            has(now[: len(old)], old, f"changes of {name}")

    def check_plans(self):
        for (name, number), old in self.plans.items():
            if name != "flow" and (name, 2) not in self.moved:
                has(self.get(f"/workspaces/{name}/plans/{number}")["plan"], {k: v for k, v in old.items() if k != "stale"}, f"plan {number} of {name}")

    def check_meanwhile(self):
        """Everything that `meanwhile` was told, once."""
        twice = [step for step, count in self.working.items() if count > 1]
        expect(not twice, "given to two workers:", twice)
        plan = self.get("/workspaces/flow/plans/1")["plan"]
        done = {step["step"] for step in plan["steps"] if step["status"] == "done"}
        expect(done == set(self.working), "done are", sorted(done ^ set(self.working))[:9], "which nobody or only somebody knows of")
        expect(all(step["status"] == "ready" for step in plan["steps"] if step["step"] not in done), "a step belongs to nobody")
        expect(len(self.changes("flow")) == len(done), "results were counted twice")
        for name in {name for name, _ in self.moved}:
            versions = self.get(f"/workspaces/{name}")["workspace"]["configuration"]
            known = {version for other, version in self.moved if other == name}
            expect(known == set(range(2, versions + 1)), "versions of", name, "are", versions, "known are", len(known) + 1)
            for version in known:
                [resource] = self.get(f"/workspaces/{name}/configurations/{version}")["configuration"]["resources"]
                expect(resource["attributes"]["text"] == self.moved[name, version], "version", version, "of", name)

    def check_keys(self):
        for path, key, body, status, answer in self.bound[::9] + self.bound[-5:]:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect(again.status_code == status, "replay of", key, "on", path, "gives", again.status_code, again.text)
            expect(again.json() == answer, "replay of", key, "on", path, "gives another answer:", again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code)

    def check_numbers(self):
        """The number of an object is the serial of the last creation at its address, also in old states."""
        for name in ("long", "held", "half", "many-7"):
            numbers, changes = {}, self.changes(name)
            for change in changes:
                if change["action"] == "create":
                    numbers[change["address"]] = change["serial"]
                expect(change["object"] == numbers[change["address"]], "change", change["serial"], "of", name, "is about", change["object"])
                if name != "long" or change["serial"] % 11 == 0:
                    state = self.get(f"/workspaces/{name}/state", serial=change["serial"])["state"]
                    for obj in state["objects"]:
                        expect(obj["object"] == numbers[obj["address"]], obj["address"], "of", name, "at", change["serial"], "has number", obj["object"])

    def check_new_members(self):
        state = self.get("/workspaces/long/state", serial=40)["state"]
        expect(state["deposed"] == [] and all(obj["tainted"] is False for obj in state["objects"]), "new members of a state", state)
        [first, *_] = self.get("/workspaces/long/configurations/3")["configuration"]["resources"]
        has(first, {"lifecycle": {"create_before_destroy": False, "prevent_destroy": False}}, "a resource")
        plan = self.get("/workspaces/long/plans/4")["plan"]
        has(plan, {"targets": None, "max_attempts": None, "deposed": 0}, "a plan")
        for change in plan["changes"]:
            has(change, {"tainted": False, "create_before_destroy": False}, "a change")
        before = {obj["address"]: obj["object"] for obj in self.get("/workspaces/long/state", serial=plan["serial"])["state"]["objects"]}
        for step in plan["steps"]:
            has(step, {"error": None, "object": None if step["action"] == "create" else before[step["address"]]}, f"step {step['step']}")
        expect(all(change["late"] is False for change in self.changes("long")), "changes from before are late")

    def check_held(self):
        """A worker that got its step from the old version."""
        step = self.held["held"]
        renewed = self.post(self.path(step, "renew"), {"attempt": 1, "lease_ms": LONG_MS})["step"]
        expect(renewed["leased_until"] >= step["leased_until"], "the lease is shorter than before")
        serial = self.get("/workspaces/held")["workspace"]["serial"]
        answer = self.complete(step)
        has(answer, {"serial": serial + 1, "recorded": "step"}, "the answer")
        change = self.changes("held")[-1]
        has(change, {"worker": "patient", "address": step["address"], "action": step["action"]}, "the change")
        self.work("held")
        has(self.get("/workspaces/held/plans/2")["plan"], {"status": "applied"}, "the plan")
        self.nothing_to_do("held")

    def nothing_to_do(self, name):
        plan = self.post(f"/workspaces/{name}/plans", {}, 201)["plan"]
        expect(plan["steps"] == [], name, "still has to", plan["steps"][:3])

    def check_going_on(self):
        """Steps of old plans that nobody had. One of them fails, which the old version did not know."""
        self.work("free")
        self.nothing_to_do("free")
        step = self.claim("half")
        self.post(self.path(step, "fail"), {"attempt": 1, "error": "x", "damaged": True})
        has(self.get("/workspaces/half/plans/2")["plan"], {"status": "failed"}, "the plan")
        self.go("half", *self.shop(2, "b"))
        self.work("half")
        self.nothing_to_do("half")

    def check_late(self):
        """Attempts that were lost under the old version."""
        for name, where, count in (("twin", "state", 3), ("lost", "step", 4)):
            step = self.held[name]
            answer = self.complete(step, late=True)
            expect(answer["recorded"] == where, name, "was recorded as", answer["recorded"])
            state = self.get(f"/workspaces/{step['workspace']}/state")["state"]
            expect(len(state["objects"]) == count, name, "has", len(state["objects"]), "objects")
            made = [obj for obj in state["deposed" if where == "state" else "objects"] if obj["address"] == step["address"]]
            has(made, [{"attributes": step["attributes"], "outputs": self.outputs(step), "object": answer["serial"]}], name)
            again = self.http.post(self.path(step, "complete"), json={"attempt": 1, "outputs": self.outputs(step), "late": True})
            expect(again.status_code == 409, "one attempt gave two results:", again.text)
        second = {**self.held["twin"], "attempt": 2}
        again = self.http.post(self.path(second, "complete"), json={"attempt": 2, "outputs": self.outputs(second), "late": True})
        expect(again.status_code == 409, "an attempt from before gave two results:", again.text)
        self.work("lost")
        self.nothing_to_do("lost")
        plan = self.go("done-twice", *self.shop(1))
        expect([(s["action"], s["address"]) for s in plan["steps"]] == [("delete", "net")], "what was made twice is not removed:", plan["steps"])
        self.work("done-twice")

    def check_first(self):
        """The new object before the old one goes."""
        name = "many-9"
        old = {obj["address"]: obj["object"] for obj in self.get(f"/workspaces/{name}/state")["state"]["objects"]}
        net, web, dns = self.shop(1, "z")
        plan = self.go(name, {**net, "lifecycle": {"create_before_destroy": True}}, web, dns)
        has(plan["steps"][-1], {"action": "delete", "address": "net", "object": old["net"]}, "the last step")
        self.complete(self.claim(name))
        state = self.get(f"/workspaces/{name}/state")["state"]
        expect([obj["object"] for obj in state["deposed"]] == [old["net"]], "deposed are", state["deposed"])
        self.work(name)
        self.nothing_to_do(name)

    def check_numbering(self):
        found = self.get("/workspaces/long")["workspace"]
        last = self.changes("long")[-1]
        plan = self.go("long", *self.shop(999, "new"))
        expect(plan["id"] == found["plans"] + 1 and plan["configuration"] == found["configuration"] + 1, "numbers go on with", plan["id"])
        self.work("long")
        changes = self.changes("long")
        expect([c["serial"] for c in changes] == list(range(1, len(changes) + 1)) and len(changes) > last["serial"], "serials have gaps")
        expect([c["at"] for c in changes] == sorted(c["at"] for c in changes), "the time of the workspace ran backwards")
