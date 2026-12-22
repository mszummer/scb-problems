"""cluster_control for the evaluation harness.

How the load is judged: three watchers follow the cluster from its first revision on. When it is quiet, every revision has to be the work of one request or of one
moment, with exactly the objects that the model gives (`work/cluster_control/replay.py`). Every answer to a read has to be the state of its revision, and that revision
not older than what was confirmed before the read was sent.

In bad times the clock goes on in real time, agents fall silent for a while, and nodes lose their pods.
"""

import json
import pickle
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import Unknown, expect, has, outcomes

EVAL = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(EVAL / "cluster_control"), str(EVAL.parent / "cluster_control/tests")]

from _scenarios import Scenario, normal  # noqa: E402
from replay import Asked, Replay, Story, Unexplained  # noqa: E402

KINDS = {
    "sync": "`POST /nodes/{name}/sync`: most without a report, some with news about a few pods",
    "session": "`POST /nodes/{name}/sessions`, then the first sync; counted as one",
    "scale": "`PUT /workloads/{name}` with other `replicas`",
    "drop": "`DELETE /pods/{name}`",
    "workload": "`GET /workloads/{name}`",
    "node": "`GET /nodes/{name}`",
    "pods": "`GET /pods?workload=...`, the first page",
    "watch": "`GET /watch/pods?node=...` from a revision a little while ago",
    "rollout": "`PUT /workloads/{name}` with another `template`, or `POST /workloads/{name}/rollback`",
    "evict": "`POST /pods/{name}/evict`, also if it is refused",
    "drain": "`PUT /nodes/{name}` with another `drain`",
}
EARLY_KINDS = {}

# Where the history of a load is kept that cannot be explained.
KEPT = Path("/tmp/logs/cluster_control")

PODS_A_WORKLOAD = 30
PODS_A_NODE = 40
LONG_MS = 3_600_000
# In bad times: how long a lease lasts, how long a silent node keeps its pods, and how long an agent is silent, now and then.
LEASE_MS, GRACE_MS, SILENT_S = 6000, 4000, 12
TICK_S = 0.2
# Between a request and its repetition under the same key: so many that change nothing, so many that do (more than the history has revisions).
IDLE_CHANGES, REAL_CHANGES = 10_000, 1200
# While nothing happens and somebody waits: calls to the platform a second, and seconds until a moment is shown.
MAX_IDLE_CALLS, MAX_DELAY_S = 10, 1.0
# The local runtime itself stands still for a second or so once in 300 moments (work/cluster_control/moment_delay.py), so one late one says nothing.
MOST_LATE = 1


class Agent:
    """The agent of a node: what it was told, and what it has said."""

    def __init__(self, node):
        self.node = node
        self.lock = threading.Lock()
        self.session = self.seq = 0
        self.told = []
        self.said = {}  # pod -> what was reported last
        self.silent_until = 0.0


class Load(BaseLoad):
    MIX = {1: {"sync": 58, "session": 1, "scale": 8, "drop": 2, "workload": 10, "node": 3, "pods": 6, "watch": 12},
           2: {"sync": 56, "session": 1, "scale": 5, "rollout": 5, "evict": 3, "drop": 1, "drain": 1, "workload": 9, "node": 2, "pods": 5,
               "watch": 12}}
    SIZES = {"small": 300, "large": 6000}  # Pods.

    def setup(self):
        self.agents, self.workloads = [], []
        self.asked = []  # Every change, see `replay`.
        self.seen = []  # Reads: (revision, view, what it showed, what was asked for)
        self.confirmed = 0  # The latest revision that anybody was told of.
        self.story, self.watchers, self.over = Story(), [], threading.Event()
        self.ticking = None
        self.trouble = None
        self.quiet = None  # {check: outcome} of what is timed while nothing else happens.
        self.late = []  # What `refuse` has to look at in the end.
        self.planned = 0  # Pods that all workloads want.
        self.images = {}  # workload -> the number of the image that it was last given.
        self.draining = None  # The node that is being drained.
        self.no = []  # Evictions that were refused: (lowest revision, highest revision, pod, budget)
        if self.patient:
            for kind in self.kinds_of_objects():
                watcher = threading.Thread(target=self.follow, args=(kind,), daemon=True)
                self.watchers.append(watcher)
                watcher.start()

    def kinds_of_objects(self):
        return ["nodes", "workloads", "pods", *(["budgets"] if self.checkpoint > 1 else [])]

    # Sending

    def told(self, revision):
        with self.lock:
            self.confirmed = max(self.confirmed, revision)

    def change(self, method, path, body=None, status=(200, 201), keyed=True, unless=()):
        """A change with a key, or without one, which some clients dare in bad times. Returns the error if its code is in `unless`."""
        key = self.key() if keyed else None
        asked = Asked(method, path, body, key, self.confirmed)
        self.asked.append(asked)
        options = {"headers": {"Idempotency-Key": key}} if key else {}
        if body is not None:
            options["json"] = body
        end = time.time() + 60
        while True:
            response, facts = self.once(method, path, options)
            if response is not None:
                break
            if not self.patient or time.time() > end:
                with self.lock:
                    self.gave_up += self.patient
                raise ValueError(facts)
            asked.again = True
            if not key:
                raise Unknown(facts)
            time.sleep(0.1)
        if response.status_code >= 400 and response.json()["error"]["code"] in unless:
            # If it was sent before, that one may still be on its way.
            asked.refused = not asked.again
            return response.json()
        expect(response.status_code in status, method, path, response.status_code, response.text)
        asked.answer, asked.status = response.json(), response.status_code
        self.told(asked.answer["revision"])
        return asked.answer

    def once(self, method, path, options):
        """(the response or None, what happened)"""
        try:
            response = self.http.request(method, path, **options)
        except httpx.TransportError as error:
            return None, f"{method} {path}: {type(error).__name__}"
        facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
        return (None if response.status_code >= 500 else response), facts

    def read(self, path, view, **params):
        """A read whose answer has to be `view` of all objects at its revision, and not older than what was known before."""
        low = self.confirmed
        shown = self.answer("GET", path, 200, params=params)
        expect(shown["revision"] >= low, f"{path} showed revision {shown['revision']}, but {low} was confirmed before")
        self.told(shown["revision"])
        self.seen.append((shown["revision"], view, shown, f"{path} {params}"))
        return shown

    # Agents

    def free_agent(self, chance):
        """An agent that nobody else is speaking for at the moment, locked."""
        for _ in range(200):
            agent = chance.choice(self.agents)
            if agent.silent_until < time.time() and agent.lock.acquire(blocking=False):
                return agent
            time.sleep(0.002)
        agent = min(self.agents, key=lambda agent: agent.silent_until)
        agent.lock.acquire()
        return agent

    def news(self, agent, chance, everything=False):
        """Reports: what has been done of what it was told, and what has happened to its pods."""
        reports = []
        for pod in agent.told:
            name = pod["name"]
            if pod["phase"] == "stopping":
                reports.append({"pod": name, "phase": "stopped"})
            elif everything or agent.said.get(name) != "ready" or pod["phase"] == "bound":
                reports.append({"pod": name, "phase": "running", "ready": True})
        if agent.told and chance is not None:
            name, draw = chance.choice(agent.told)["name"], chance.random()
            if draw < 0.02:
                reports.append({"pod": name, "phase": "failed"})
            elif draw < 0.05:
                reports.append({"pod": name, "phase": "running", "ready": False})
        return reports

    def speak(self, agent, reports):
        """One sync. The same one is sent until it is answered."""
        agent.seq += 1
        body = {"session": agent.session, "seq": agent.seq, "reports": reports}
        path = f"/nodes/{agent.node}/sync"
        asked = Asked("POST", path, body, None, self.confirmed)
        self.asked.append(asked)
        end = time.time() + 60
        while True:
            response, facts = self.once("POST", path, {"json": body})
            if response is not None:
                break
            if not self.patient or time.time() > end:
                with self.lock:
                    self.gave_up += self.patient
                raise ValueError(facts)
            asked.again = True
            time.sleep(0.1)
        expect(response.status_code == 200, facts)
        answer = response.json()
        # The platform can deliver a sync twice, and the answer to the second delivery comes first.
        asked.again |= self.patient and answer["stale"]
        expect(asked.again or not answer["stale"], "a new sync is called stale", answer)
        asked.answer, asked.status, asked.high = answer, 200, answer["revision"]
        self.told(answer["revision"])
        there = {pod["name"] for pod in answer["pods"]}
        agent.said = {name: what for name, what in agent.said.items() if name in there}
        for report in reports:
            if report["pod"] in there:
                agent.said[report["pod"]] = "ready" if report.get("ready") else "not ready"
        agent.told = answer["pods"]
        return answer

    def open_session(self, agent):
        opened = self.change("POST", f"/nodes/{agent.node}/sessions", {}, status=(201,))
        agent.session, agent.seq, agent.said = opened["session"], 0, {}

    # The kinds of requests

    def sync(self, chance):
        agent = self.free_agent(chance)
        try:
            # After a silence the pods count as not ready until the agent says something else.
            self.speak(agent, self.news(agent, chance, everything=self.patient and chance.random() < 0.3))
            if self.ticking and chance.random() < 0.01:
                agent.silent_until = time.time() + SILENT_S
        finally:
            agent.lock.release()

    def session(self, chance):
        agent = self.free_agent(chance)
        try:
            before = agent.session
            self.open_session(agent)
            self.speak(agent, [])
            if self.patient:
                # The agent from before comes back with something that would hurt.
                body = {"session": before, "seq": 10**9, "reports": [{"pod": p["name"], "phase": "failed"} for p in agent.told]}
                answer = self.insist("POST", f"/nodes/{agent.node}/sync", body)
                expect(answer.status_code == 409, "an old session was heard:", answer.text)
        finally:
            agent.lock.release()

    def insist(self, method, path, body):
        """Ask until there is an answer; for what has to be refused each time."""
        while True:
            response, _ = self.once(method, path, {"json": body})
            if response is not None:
                return response
            time.sleep(0.1)

    def daring(self, chance):
        """Whether a change carries a key. In bad times some do without."""
        return not (self.patient and chance.random() < 0.2)

    def workload_body(self, name, replicas, chance):
        body = {"replicas": replicas, "template": self.template(name)}
        # Every third workload has no updates. While the clock stands still nothing may depend on time.
        if self.checkpoint > 1 and self.place(name) % 3:
            body["update"] = {"max_surge": "25%", "max_unavailable": 1}
            if self.patient:
                body["update"] |= {"min_ready_ms": 500, "deadline_ms": 9000, "on_deadline": "rollback"}
                body["paused"] = chance.random() < 0.1
        return body

    @staticmethod
    def place(name):
        return int(name.rpartition("-")[2])

    def template(self, name):
        return {"labels": {"app": name}, "image": f"app:{self.images.get(name, 1)}", "cpu": 100, "memory": 200}

    def scale(self, chance):
        name = chance.choice(self.workloads)
        replicas = PODS_A_WORKLOAD + chance.randint(-4, 4)
        body = self.workload_body(name, replicas, chance)
        shown = self.change("PUT", f"/workloads/{name}", body, keyed=self.daring(chance))
        has(shown["workload"], {"name": name, "replicas": replicas}, "workload")
        if not body.get("update"):
            expect(shown["workload"]["status"]["pods"] == replicas, "a workload has", shown["workload"]["status"], "for", replicas)

    def rollout(self, chance):
        name, keyed = chance.choice(self.workloads), self.daring(chance)
        if chance.random() < 0.2:
            self.change("POST", f"/workloads/{name}/rollback", {}, status=(200,), keyed=keyed, unless=("nothing_to_roll_back",))
            return
        self.images[name] = image = chance.randint(1, 4)
        body = self.workload_body(name, PODS_A_WORKLOAD, chance)
        body["template"]["image"] = f"app:{image}"
        shown = self.change("PUT", f"/workloads/{name}", body, keyed=keyed)
        has(shown["workload"], {"template": body["template"]}, "workload")

    def drop(self, chance):
        name = self.some_pod(chance)
        if name:
            # It can be gone by now, which is as good.
            self.change("DELETE", f"/pods/{name}", keyed=self.daring(chance), unless=("pod_not_found",))

    def evict(self, chance):
        name, low = self.some_pod(chance), self.confirmed
        if not name:
            return
        answer = self.change("POST", f"/pods/{name}/evict", {}, keyed=self.daring(chance), unless=("pod_not_found", "disruption_refused"))
        error = answer.get("error", {})
        if self.patient and error.get("code") == "disruption_refused":
            # Whatever was the reason, it was there at some moment before this answer.
            self.no.append((low, self.answer("GET", "/cluster", 200)["revision"], name, error["budget"]))

    def some_pod(self, chance):
        told = chance.choice(self.agents).told
        return chance.choice(told)["name"] if told else None

    def drain(self, chance):
        with self.lock:
            node, self.draining = self.draining, None
            name = node or chance.choice(self.agents).node
            self.draining = None if node else name
        shown = self.change("PUT", f"/nodes/{name}", self.node_body(drain=not node))
        has(shown["node"], {"drain": not node}, name)

    def node_body(self, **more):
        lease, grace = (LEASE_MS, GRACE_MS) if self.patient else (LONG_MS, LONG_MS)
        return {"capacity": {"cpu": 8000, "memory": 16_000, "pods": 60}, "lease_ms": lease, "grace_ms": grace, **more}

    def workload(self, chance):
        name = chance.choice(self.workloads)
        self.read(f"/workloads/{name}", lambda things: things.get(("workloads", name)))

    def node(self, chance):
        name = chance.choice(self.agents).node
        self.read(f"/nodes/{name}", lambda things: things.get(("nodes", name)))

    def pods(self, chance):
        name = chance.choice(self.workloads)

        def view(things):
            own = [t for (kind, _), t in things.items() if kind == "pods" and t["workload"] == name]
            return sorted(own, key=lambda pod: pod["number"])[:100]

        shown = self.read("/pods", view, workload=name)
        numbers = [pod["number"] for pod in shown["pods"]]
        expect(numbers == sorted(numbers) and len(numbers) >= PODS_A_WORKLOAD - 4, "pods of", name, numbers)

    def watch(self, chance):
        node, low = chance.choice(self.agents).node, self.confirmed
        after = max(0, low - chance.randint(0, 30))
        params = {"after": after, "node": node}
        shown = self.answer("GET", "/watch/pods", 200, params=params)
        expect(shown["revision"] >= low, f"a watch showed revision {shown['revision']}, but {low} was confirmed before")
        numbers = [revision["revision"] for revision in shown["revisions"]]
        expect(numbers == sorted(set(numbers)) and all(n > after for n in numbers), "revisions of a watch:", numbers)
        self.told(shown["revision"])

    # How large the store is

    def size(self):
        return self.planned

    def fill_one(self, chance):
        raise NotImplementedError  # `fill` does it in larger steps.

    def fill(self, target, clients=16):
        missing = max(0, target - self.planned)
        new_agents, new_workloads = [], []
        while (len(self.agents) + len(new_agents)) * PODS_A_NODE < target + 2 * PODS_A_NODE:
            new_agents.append(Agent(f"node-{self.seed}-{len(self.agents) + len(new_agents)}"))
        for _ in range(0, missing, PODS_A_WORKLOAD):
            new_workloads.append(f"app-{self.seed}-{len(self.workloads) + len(new_workloads)}")

        def add_node(agent):
            self.change("PUT", f"/nodes/{agent.node}", self.node_body())
            self.open_session(agent)

        def add_workload(name):
            self.change("PUT", f"/workloads/{name}", self.workload_body(name, PODS_A_WORKLOAD, random.Random(0)))
            if self.checkpoint > 1 and self.place(name) % 2:
                # It covers this workload and the one before.
                names = [name, f"{name.rpartition('-')[0]}-{self.place(name) - 1}"]
                self.change("PUT", f"/budgets/{name}", {"selector": f"app in ({','.join(names)})", "max_unavailable": 3})

        with ThreadPoolExecutor(clients) as pool:
            list(pool.map(add_node, new_agents))
            self.agents += new_agents
            list(pool.map(add_workload, new_workloads))
            self.workloads += new_workloads
            self.planned += len(new_workloads) * PODS_A_WORKLOAD
            for _ in range(2):
                list(pool.map(lambda agent: self.speak(agent, self.news(agent, None)), self.agents))
        if self.trouble:
            raise ValueError(self.trouble)
        if not self.patient and self.quiet is None:
            # The local runtime stands still for a second or more now and then, once much has been sent to it. So this is timed at the beginning.
            self.quiet = outcomes([("a moment is shown within a second", self.audit_moment), ("few calls while nothing happens", self.audit_idle)])

    # Bad times

    def draw(self, count):
        if self.patient and not self.ticking:
            self.ticking = threading.Thread(target=self.tick, daemon=True)
            self.ticking.start()
        return super().draw(count)

    def tick(self):
        while not self.over.wait(TICK_S):
            try:
                self.server.clock(advance_ms=int(TICK_S * 1000))
            except (httpx.HTTPError, KeyError, ValueError):
                pass

    def follow(self, kind):
        """Watch everything of a kind from the first revision on."""
        with httpx.Client(base_url=self.server.url, timeout=40) as http:
            after = 0
            while True:
                is_last = self.over.is_set()
                try:
                    params = {"after": after, "limit": 500, "wait_ms": 0 if is_last else 1000}
                    response = http.get(f"/watch/{kind}", params=params)
                    if response.status_code >= 500:
                        raise ValueError(response.text)
                    if response.status_code != 200:
                        self.trouble = f"watching {kind} from {after}: {response.status_code} {response.text[:300]}"
                        return
                    body = response.json()
                    for shown in body["revisions"]:
                        expect(shown["revision"] > after, f"revision {shown['revision']} was shown again")
                        with self.lock:
                            self.story.add(kind, shown["revision"], shown["at"], shown["changes"])
                    after = body["next"]
                    if is_last and after == body["revision"]:
                        return
                except (httpx.HTTPError, ValueError):
                    time.sleep(0.1)
                except (AssertionError, KeyError) as error:
                    self.trouble = f"watching {kind}: {error}"
                    return

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Something that cannot be done, but could be a moment later."""
        self.answer("GET", "/cluster", 200)  # Wait until the service is back.
        kinds = [self.refuse_version, self.refuse_session, self.refuse_sync, self.refuse_nothing, self.refuse_deletion]
        if self.checkpoint > 1:
            kinds = [self.refuse_eviction, self.refuse_rollback, *kinds]
        method, path, body, status, code, take_away, check = kinds[number % len(kinds)](f"late-{self.seed}-{number}")
        headers = {"Idempotency-Key": self.key()} if number // len(kinds) % 2 and code else {}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        found = response.json().get("error", {}).get("code")
        expect((response.status_code, found) == (status, code), "not refused:", method, path, response.status_code, response.text)
        take_away()
        self.late.append(check)
        return True

    def small(self, name, replicas, **more):
        return {"replicas": replicas, "template": {**self.template(name), "node_selector": "nowhere"}, **more}

    def shown(self, path, member):
        return self.answer("GET", path, 200)[member]

    def refuse_version(self, name):
        """A workload that must not exist yet, and is deleted afterwards."""
        path = f"/workloads/{name}"
        self.change("PUT", path, self.small(name, 1))

        def check():
            response = self.insist("GET", path, None)
            expect(response.status_code == 404, name, "was made although that was refused")

        return "PUT", path, self.small(name, 2, resource_version=0), 409, "conflict", lambda: self.change("DELETE", path), check

    def refuse_deletion(self, name):
        """A deletion of version n + 1, which comes to be afterwards."""
        path = f"/workloads/{name}"
        version = self.change("PUT", path, self.small(name, 1))["workload"]["resource_version"]
        check = lambda: expect(self.shown(path, "workload")["replicas"] == 2, name, "was deleted although that was refused")
        take_away = lambda: self.change("PUT", path, self.small(name, 2))
        return "DELETE", f"{path}?resource_version={version + 1}", None, 409, "conflict", take_away, check

    def refuse_session(self, name):
        """A session on a node that is not there yet."""
        capacity = {"cpu": 1, "memory": 1, "pods": 1}
        take_away = lambda: self.change("PUT", f"/nodes/{name}", {"capacity": capacity})
        check = lambda: expect(self.shown(f"/nodes/{name}", "node")["session"] is None, name, "has a session although that was refused")
        return "POST", f"/nodes/{name}/sessions", {}, 404, "node_not_found", take_away, check

    def refuse_sync(self, name):
        """A sync of the session that comes next, with a report that would hurt."""
        capacity = {"cpu": 1000, "memory": 1000, "pods": 1}
        body = {"capacity": capacity, "labels": {"only": name}, "lease_ms": LONG_MS}
        self.change("PUT", f"/nodes/{name}", body)
        agent = Agent(name)
        self.open_session(agent)
        only = {**self.template(name), "node_selector": f"only={name}"}
        self.change("PUT", f"/workloads/{name}", {"replicas": 1, "template": only})
        body = {"session": 2, "seq": 5, "reports": [{"pod": f"{name}-1", "phase": "failed"}]}
        check = lambda: expect(self.shown(f"/workloads/{name}", "workload")["status"]["failures"] == 0, name, "has a failure although the sync was refused")
        return "POST", f"/nodes/{name}/sync", body, 409, "session_over", lambda: self.open_session(agent), check

    def refuse_eviction(self, name):
        """A pod that a budget needs, until the budget is deleted."""
        capacity = {"cpu": 1000, "memory": 1000, "pods": 1}
        self.change("PUT", f"/nodes/{name}", {"capacity": capacity, "labels": {"only": name}, "lease_ms": LONG_MS})
        agent = Agent(name)
        self.open_session(agent)
        only = {**self.template(name), "node_selector": f"only={name}"}
        self.change("PUT", f"/workloads/{name}", {"replicas": 1, "template": only})
        self.speak(agent, [{"pod": f"{name}-1", "phase": "running", "ready": True}])
        self.change("PUT", f"/budgets/{name}", {"selector": f"app={name}", "min_available": 1})
        path = f"/pods/{name}-1"
        check = lambda: expect(self.shown(path, "pod")["phase"] == "running", name, "was evicted although that was refused")
        return "POST", f"{path}/evict", {}, 409, "disruption_refused", lambda: self.change("DELETE", f"/budgets/{name}"), check

    def refuse_rollback(self, name):
        """There is no other release, until there is one."""
        path = f"/workloads/{name}"
        self.change("PUT", path, self.small(name, 1))
        other = self.small(name, 1)
        other["template"]["image"] = "app:2"
        check = lambda: expect(self.shown(path, "workload")["release"] == 2, name, "was rolled back although that was refused")
        return "POST", f"{path}/rollback", {}, 409, "nothing_to_roll_back", lambda: self.change("PUT", path, other), check

    def refuse_nothing(self, name):
        """Not refused, but its client is told that nothing has changed. Another value is set afterwards."""
        path = f"/workloads/{name}"
        self.change("PUT", path, self.small(name, 1))
        check = lambda: expect(self.shown(path, "workload")["replicas"] == 2, name, "has an old value again")
        return "PUT", path, self.small(name, 1), 200, None, lambda: self.change("PUT", path, self.small(name, 2)), check

    def audit_refusals(self):
        wrong = []
        for check in self.late:
            try:
                check()
            except AssertionError as error:
                wrong.append(str(error))
        expect(not wrong, f"{len(wrong)} of {len(self.late)} refused changes were carried out later:", wrong[:6])

    # When it is quiet

    def audits(self):
        if self.patient:
            checks = [("every revision is explained", self.audit_replay), ("every answer was the state of one moment", self.audit_reads),
                      ("the lists show what the watches did", self.audit_lists)]
            if not self.server.proxy:
                # Only the part `pause` works without the proxy. It is about deaths, and once is enough for what takes half a minute.
                checks.append(("keys stay bound for good", self.audit_old_keys))
            return checks
        return [("the lists agree with each other", self.audit_state), ("answers agree with the history", self.audit_recent),
                *((name, lambda outcome=outcome: expect(outcome == "ok", outcome)) for name, outcome in self.quiet.items())]

    def settle(self):
        """The clock stands still, and the watchers have seen everything."""
        self.over.set()
        if self.ticking:
            self.ticking.join()
            self.ticking = None
        for watcher in self.watchers:
            watcher.join(60)
            expect(not watcher.is_alive(), "a watcher does not come to an end")
        self.watchers = []
        expect(not self.trouble, self.trouble)

    def audit_replay(self):
        self.settle()
        for asked in self.asked:
            if asked.answer is None:
                asked.high = float("inf")
        kept = self.story.log, self.asked, self.no
        try:
            self.replayed = Replay(self.checkpoint, *kept).run()
        except Unexplained as error:
            # The harness keeps 400 characters of the reason. With this the replay can be run again: see work/cluster_control/again.py.
            KEPT.mkdir(parents=True, exist_ok=True)
            path = KEPT / f"unexplained_{self.checkpoint}_{self.seed}_{int(time.time())}.pickle"
            path.write_bytes(pickle.dumps((self.checkpoint, *kept)))
            raise Unexplained(f"{path.name}: {error}") from None
        expect(self.replayed.moments or not self.agents, "no moment has passed: the load does not test what it should")

    def put_bound(self, name, replicas, key=None, labels=None):
        """Put a workload, and ask until there is an answer. This comes after the replay, so nobody has to know of it."""
        options = {"json": self.small(name, replicas, labels=labels or {}), "headers": {"Idempotency-Key": key} if key else {}}
        end = time.time() + 60
        while True:
            response, facts = self.once("PUT", f"/workloads/{name}", options)
            if response is not None:
                return response
            expect(time.time() < end, "no answer for 60 s:", facts)
            time.sleep(0.1)

    def audit_old_keys(self):
        """"A binding does not expire": neither after thousands of requests and the death of all instances, nor if its request has changed nothing. From
        work/pilot/cluster_control/old_keys.py."""
        self.settle()
        first = {key: self.put_bound("old", 0, key) for key in ("old-made", "old-same")}
        expect([response.status_code for response in first.values()] == [201, 200], "the keys were not bound as intended")
        expect(first["old-made"].json()["revision"] == first["old-same"].json()["revision"], "the second request was to change nothing")
        self.put_bound("old", 1)
        self.put_bound("old-other", 0)
        with ThreadPoolExecutor(32) as pool:
            list(pool.map(lambda _: self.put_bound("old-other", 0), range(IDLE_CHANGES)))
            list(pool.map(lambda n: self.put_bound(f"old-{n % 20}", 0, labels={"n": str(n)}), range(REAL_CHANGES)))
        before = self.server.pids()
        expect(len(before) == self.server.instances, "expected all instances running before kill:", before)
        self.server.kill()
        now, restarted, until = {}, False, time.time() + 30
        while time.time() < until:
            try:
                now = self.server.pids()
                if all(now.get(tag) is not None and now[tag] != pid for tag, pid in before.items()):
                    restarted = True
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        expect(restarted, "instances did not restart after kill:", before, now)
        for key, response in first.items():
            again = self.put_bound("old", 0, key)
            expect((again.status_code, again.json()) == (response.status_code, response.json()), key, "was forgotten and gives", again.status_code, again.text)
            expect(self.shown("/workloads/old", "workload")["replicas"] == 1, key, "was forgotten: its request took effect again")

    def audit_reads(self):
        self.settle()
        things = self.views()
        self.story.check(things)

    def views(self):
        """Reads as `Story.check` wants them: without the members that do not belong to an object."""
        return [(revision, view, self.object_of(shown), what) for revision, view, shown, what in self.seen]

    @staticmethod
    def object_of(shown):
        for member in ("node", "workload", "pod", "budget", "pods"):
            if member in shown:
                return shown[member]
        raise KeyError("no object in the answer")

    def audit_lists(self):
        self.settle()
        things = self.story.check([])
        for kind in self.kinds_of_objects():
            listed, _ = self.all(kind)
            known = [thing for (of_kind, _), thing in things.items() if of_kind == kind]
            expect(len(listed) == len(known), len(listed), kind, "in the list,", len(known), "by the watches")
            for thing in listed:
                expect(things.get((kind, thing["name"])) == thing, "the list has", thing, "the watches", things.get((kind, thing["name"])))

    def all(self, kind):
        items, params = [], {"limit": 500}
        while True:
            body = self.answer("GET", f"/{kind}", 200, params=params)
            items += body[kind]
            if body["next"] is None:
                return items, body["revision"]
            params["after"] = body["next"]

    def audit_state(self):
        """What the pods say has to be what nodes and workloads show."""
        pods, _ = self.all("pods")
        nodes = {n["name"]: n for n in self.all("nodes")[0]}
        workloads = {w["name"]: w for w in self.all("workloads")[0]}
        expect(set(workloads) >= set(self.workloads) and len(nodes) >= len(self.agents), "something is missing")
        for name, node in nodes.items():
            there = [p for p in pods if p["node"] == name]
            allocated = {"cpu": sum(p["cpu"] for p in there), "memory": sum(p["memory"] for p in there), "pods": len(there)}
            expect(node["allocated"] == allocated, name, "shows", node["allocated"], "and has", allocated)
            expect(all(allocated[k] <= node["capacity"][k] for k in allocated), name, "has more than it can hold")
        for name, workload in workloads.items():
            own = [p for p in pods if p["workload"] == name]
            staying = [p for p in own if p["phase"] != "stopping"]
            status = {"pods": len(staying), "ready": sum(p["ready"] for p in own), "stopping": len(own) - len(staying),
                      "pending": sum(p["phase"] == "pending" for p in own)}
            has(workload["status"], status, name)
            self.audit_count(workload, own, staying)
        self.told(self.answer("GET", "/cluster", 200)["revision"])

    def audit_count(self, workload, own, staying):
        """A workload that is being updated can have more or fewer pods for a while."""
        few, many = 0, 0
        if workload.get("update"):
            few, many = 2, PODS_A_WORKLOAD // 4 + 2
        expect(workload["replicas"] - few <= len(staying) <= workload["replicas"] + many, workload["name"], "has", len(staying), "pods for",
               workload["replicas"])

    def audit_recent(self):
        """Objects that were shown within the history have to be those that the watches show for that revision."""
        latest = self.answer("GET", "/cluster", 200)["revision"]
        first, versions = max(0, latest - 1000), {}
        for kind in self.kinds_of_objects():
            after = first
            while after < latest:
                body = self.answer("GET", f"/watch/{kind}", 200, params={"after": after, "limit": 500})
                for shown in body["revisions"]:
                    for change in shown["changes"]:
                        thing = change["object"] if change["type"] != "removed" else None
                        versions.setdefault((kind, change["object"]["name"]), []).append((shown["revision"], thing))
                after = body["next"]
        checked = 0
        for revision, _, shown, what in self.seen:
            thing = self.object_of(shown)
            for one in thing if isinstance(thing, list) else [thing]:
                kind = "pods" if isinstance(thing, list) else what.split("/")[1]
                known = [t for r, t in versions.get((kind, one["name"]), []) if r <= revision]
                if revision > first and known:
                    checked += 1
                    expect(known[-1] == one, what, "at revision", revision, "showed", one, "but the watch", known[-1])
        expect(checked > 10, "hardly any answer could be compared:", checked)

    def audit_moment(self):
        """A node goes quiet while somebody waits, and nobody asks for anything."""
        late = []
        for number in range(4):
            name = f"brief-{self.seed}-{number}-{self.checkpoint}-{self.planned}"
            capacity = {"cpu": 1, "memory": 1, "pods": 1}
            self.change("PUT", f"/nodes/{name}", {"capacity": capacity, "labels": {"brief": name}, "lease_ms": 5000, "grace_ms": 0})
            opened = self.change("POST", f"/nodes/{name}/sessions", {})
            with ThreadPoolExecutor(1) as pool:
                params = {"after": opened["revision"], "selector": f"brief={name}", "wait_ms": 5000}
                waiting = pool.submit(self.answer, "GET", "/watch/nodes", 200, params=params)
                time.sleep(0.4)
                self.server.clock(set_ms=opened["expires_at"])
                begun = time.perf_counter()
                shown = waiting.result()
                delay = time.perf_counter() - begun
            expect(shown["revisions"] and shown["revisions"][0]["at"] == opened["expires_at"], "the moment was not shown:", shown)
            late += [round(delay, 2)] if delay > MAX_DELAY_S else []
        expect(len(late) <= MOST_LATE, f"{len(late)} of 4 moments were shown late, after so many seconds:", late)

    def audit_idle(self):
        """Two watches wait, and nothing happens."""
        if not self.server.proxy:
            return
        latest = self.answer("GET", "/cluster", 200)["revision"]
        with ThreadPoolExecutor(2) as pool:
            time.sleep(1)
            params = {"after": latest, "wait_ms": 5000}
            waiting = [pool.submit(self.answer, "GET", "/watch/nodes", 200, params=params) for _ in range(2)]
            time.sleep(0.5)
            before, begun = self.server.proxy.snapshot()[0], time.perf_counter()
            time.sleep(4)
            calls = (self.server.proxy.snapshot()[0] - before) / (time.perf_counter() - begun)
            expect(all(not future.done() for future in waiting), "something has happened")
        self.idle_calls = calls
        expect(calls <= MAX_IDLE_CALLS, f"{calls:.1f} calls a second while nothing happens")


class Fuzz:
    """Random requests for `differential`: the scenarios that the tests use as well."""

    def __init__(self, checkpoint):
        self.scenario = Scenario(checkpoint)

    def step(self, chance):
        return self.scenario.step(chance)

    def normal(self, step, status, body):
        return normal(body)

    def learn(self, step, status, body):
        self.scenario.learn(step, status, json.loads(json.dumps(body)))


__all__ = ["EARLY_KINDS", "KINDS", "Fuzz", "Journey", "Load", "Unexplained"]


class Journey(BaseJourney):
    """A cluster in use, with everything that can be unfinished, goes through an upgrade."""

    MANY = 70  # Nodes and workloads, each more than one commit has keys.
    MOVERS = 4  # Each has a node and a workload of its own, for `meanwhile`.
    KINDS = ("nodes", "workloads", "pods")

    def __init__(self, server):
        super().__init__(server)
        self.agents = {}  # node -> Agent
        self.kept = {}  # (kind, name) -> as last seen
        self.bound = []  # (method, path, key, body, status, answer)
        self.puts = [0] * self.MOVERS  # How often the workload of each mover was changed after it was made.
        self.failures = [0] * self.MOVERS
        self.replicas = [1] * self.MOVERS
        self.latest = 0  # The time of the latest change.

    # Requests

    def change(self, method, path, body=None, key=None):
        options = {"json": body} if body is not None else {}
        if key:
            options["headers"] = {"Idempotency-Key": key}
        response = self.insist(method, path, **options)
        expect(response.status_code in (200, 201), method, path, response.status_code, response.text)
        if key:
            self.bound.append((method, path, key, body, response.status_code, response.json()))
        return response.json()

    def insist(self, method, path, **options):
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    return response
            except httpx.TransportError:
                pass
            expect(time.time() < end, method, path, "got no answer for 40 s")
            time.sleep(0.1)

    def pages(self, kind):
        items, params = [], {"limit": 500}
        while True:
            body = self.ask("GET", f"/{kind}", params=params)
            items += body[kind]
            if body["next"] is None:
                return items
            params["after"] = body["next"]

    def sync(self, node, *reports):
        agent = self.agents[node]
        agent.seq += 1
        body = {"session": agent.session, "seq": agent.seq, "reports": list(reports)}
        answer = self.change("POST", f"/nodes/{node}/sync", body)
        agent.told = answer["pods"]
        return answer

    def obey(self, node):
        """Do what the node was told, and say so."""
        reports = []
        for pod in self.sync(node)["pods"]:
            done = {"phase": "stopped"} if pod["phase"] == "stopping" else {"phase": "running", "ready": True}
            reports.append({"pod": pod["name"], **done})
        return self.sync(node, *reports)

    def add_node(self, name, **more):
        body = {"capacity": {"cpu": 5000, "memory": 5000, "pods": 40}, "labels": {"pool": name}, "lease_ms": LONG_MS, **more}
        self.change("PUT", f"/nodes/{name}", body, f"node-{name}")
        self.agents[name] = agent = Agent(name)
        agent.session = self.change("POST", f"/nodes/{name}/sessions", {}, f"session-{name}")["session"]
        return body

    def workload(self, name, replicas, image=1, pool=None, key=None, **more):
        template = {"image": f"app:{image}", "cpu": 10, "memory": 10, "labels": {"app": name}, "node_selector": f"pool={pool}" if pool else "none"}
        return self.change("PUT", f"/workloads/{name}", {"replicas": replicas, "template": template, **more}, key)

    # What happens with version 1

    def use(self, version):
        self.version = version
        expect(version == 1, "this journey only knows how to use version 1")

        def one(number):
            self.add_node(f"node-{number}")
            self.workload(f"app-{number}", 5, pool=f"node-{number}", key=f"app-{number}")
            if number % 3:
                self.obey(f"node-{number}")
            if number % 5 == 0:
                self.workload(f"app-{number}", 3, pool=f"node-{number}")  # Two of its pods are stopping.

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(self.MANY)))
        for number in range(self.MOVERS):
            self.add_node(f"move-{number}")
            self.workload(f"move-{number}", 1, pool=f"move-{number}")
            self.obey(f"move-{number}")
        self.server.clock(advance_ms=1000)
        # Pods of three templates, of which the present one is not the latest that was new.
        self.add_node("mixed")
        for image, replicas in ((1, 2), (2, 3), (3, 5), (2, 6)):
            self.workload("mixed", replicas, image, pool="mixed")
            self.server.clock(advance_ms=10)
        self.obey("mixed")
        # A template that no pod has.
        self.workload("unused", 2, 1)
        self.workload("unused", 2, 2)
        # A workload that is gone, while its pods are still stopping, and one that was made again under its name.
        self.add_node("gone")
        for name in ("gone", "again"):
            self.workload(name, 2, 1, pool="gone")
        self.obey("gone")
        for name in ("gone", "again"):
            self.change("DELETE", f"/workloads/{name}", key=f"delete-{name}")
        self.workload("again", 1, 2, pool="gone")
        # A node that was deleted, and two whose time runs out: one is quiet already, the other will be.
        self.add_node("deleted")
        self.change("DELETE", "/nodes/deleted")
        self.add_node("quiet", lease_ms=1000, grace_ms=600_000)
        self.workload("quiet", 2, pool="quiet")
        self.obey("quiet")
        self.server.clock(advance_ms=1000)
        self.add_node("soon", lease_ms=300_000, grace_ms=0)
        self.workload("soon", 2, pool="soon")
        self.soon = self.obey("soon")["expires_at"]
        self.keep()
        expect(self.kept["nodes", "quiet"]["state"] == "quiet", "the node is not quiet")

    def keep(self):
        self.kept = {(kind, thing["name"]): thing for kind in self.KINDS for thing in self.pages(kind)}
        cluster = self.ask("GET", "/cluster")
        self.revision, self.latest = cluster["revision"], cluster["time"]

    def first_request(self):
        return "GET", "/workloads/mixed"

    def meanwhile(self, number, before):
        """Each worker has a node and a workload of its own, so it knows what has to come out."""
        mine, kind = number % self.MOVERS, number // self.MOVERS % 4
        name = f"move-{mine}"
        if kind == 0:
            self.replicas[mine] = 1 + self.replicas[mine] % 5
            shown = self.workload(name, self.replicas[mine], pool=name, key=f"meanwhile-{number}")["workload"]
            self.puts[mine] += 1
            has(shown, {"replicas": self.replicas[mine], "generation": 1 + self.puts[mine]}, name)
        elif kind == 1:
            self.obey(name)
        elif kind == 2:
            pod = next((pod for pod in self.agents[name].told if pod["phase"] != "stopping"), None)
            if pod:
                self.failures[mine] += 1
                self.sync(name, {"pod": pod["name"], "phase": "failed"})
        else:
            wanted = self.kept["workloads", f"app-{number % self.MANY}"]
            shown = self.insist("GET", f"/workloads/{wanted['name']}")
            has(shown.json()["workload"], wanted, wanted["name"])

    # The promises of the section "Upgrade"

    def checks(self, before):
        return [("everything is there", self.check_objects), ("new members have their values", self.check_new_members),
                ("templates have their numbers", self.check_releases), ("changes meanwhile took effect once", self.check_movers),
                ("keys stay bound", self.check_keys), ("agents go on in their sessions", self.check_agents),
                ("numbers and time go on", self.check_going_on), ("revisions go on", self.check_revisions),
                ("budgets see the pods from before", self.check_budget), ("an old workload can be updated", self.check_update),
                ("what was to fall due does so in time", self.check_moments)]

    @staticmethod
    def is_moving(name):
        return name.startswith("move-")

    def check_objects(self):
        now = {(kind, thing["name"]): thing for kind in self.KINDS for thing in self.pages(kind)}
        still = {key: thing for key, thing in self.kept.items() if not self.is_moving(key[1])}
        others = [key for key in now if not self.is_moving(key[1]) and key not in still]
        expect(not others, "there are objects that nobody has made:", others[:5])
        for key, thing in still.items():
            expect(key in now, key, "is lost")
            has(now[key], thing, key[1])

    def check_new_members(self):
        expect(self.pages("budgets") == [], "there are budgets")
        for node in self.pages("nodes"):
            has(node, {"drain": False, "drained": False}, node["name"])
        for workload in self.pages("workloads"):
            has(workload, {"update": None, "paused": False}, workload["name"])
            has(workload["status"], {"rollout": None, "stable_release": None, "available": workload["status"]["ready"]}, workload["name"])
        for pod in self.pages("pods"):
            has(pod, {"available": pod["ready"]}, pod["name"])
        # Also of what was made while both versions were running.
        for number in range(self.MOVERS):
            name = f"move-{number}"
            [release] = self.ask("GET", f"/workloads/{name}/releases")["releases"]
            for pod in self.ask("GET", "/pods", params={"workload": name})["pods"]:
                has(pod, {"release": release["release"], **release["template"]}, pod["name"])
            status = self.ask("GET", f"/workloads/{name}")["workload"]["status"]
            expect(status["updated"] == status["pods"], name, "has pods without a release:", status)

    def check_releases(self):
        numbers = {pod["name"]: pod["release"] for pod in self.pages("pods")}
        found = [numbers[f"mixed-{number}"] for number in range(1, 7)]
        expect(found == [1, 1, 2, 3, 3, 2], "the pods of `mixed` have the releases", found)
        expect([numbers[f"again-{number}"] for number in range(1, 4)] == [1, 1, 2], "pods of `again`")
        expect(numbers["gone-1"] == 1, "a pod whose workload is gone")
        for name, release, images in (("mixed", 2, [1, 2, 3]), ("unused", 2, [1, 2]), ("again", 2, [1, 2]), ("app-1", 1, [1])):
            shown = self.ask("GET", f"/workloads/{name}")["workload"]
            expect(shown["release"] == release, name, "has the release", shown["release"])
            own = [p for p in self.kept.values() if p.get("workload") == name]
            releases = self.ask("GET", f"/workloads/{name}/releases")["releases"]
            expect([(r["release"], r["template"]["image"]) for r in releases] == [(n, f"app:{i}") for n, i in enumerate(images, 1)], name, releases)
            for one in releases:
                made = [p["created_at"] for p in sorted(own, key=lambda p: p["number"]) if p["image"] == one["template"]["image"]]
                expect(one["created_at"] == (made or [shown["created_at"]])[0], name, "created_at of release", one["release"])
        has(self.ask("GET", "/workloads/mixed")["workload"]["status"], {"updated": 2}, "mixed")

    def check_movers(self):
        for number in range(self.MOVERS):
            name = f"move-{number}"
            shown = self.ask("GET", f"/workloads/{name}")["workload"]
            wanted = {"replicas": self.replicas[number], "generation": 1 + self.puts[number]}
            has(shown, {**wanted, "status": {"pods": self.replicas[number], "failures": self.failures[number]}}, name)

    def check_keys(self):
        revision = self.ask("GET", "/cluster")["revision"]
        for method, path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 40)] + self.bound[-8:]:
            options = {} if body is None else {"json": body}
            again = self.http.request(method, path, headers={"Idempotency-Key": key}, **options)
            expect((again.status_code, again.json()) == (status, answer), "replay of", key, "gives", again.status_code, again.text)
            if body is not None:
                other = self.http.request(method, path, headers={"Idempotency-Key": key}, json={**body, "more": 1})
                expect(other.status_code == 409, "another body under", key, "gives", other.status_code)
        expect(self.ask("GET", "/cluster")["revision"] == revision, "replays have changed something")

    def check_agents(self):
        for name in ("node-1", "node-3", "node-5"):
            agent = self.agents[name]
            stale = self.ask("POST", f"/nodes/{name}/sync", json={"session": agent.session, "seq": max(1, agent.seq)})
            expect(stale["stale"] or agent.seq == 0, name, "has forgotten its syncs")
            agent.seq = max(1, agent.seq)
            expect(self.obey(name)["stale"] is False, name, "calls a new sync stale")
            workload = self.ask("GET", f"/workloads/{name.replace('node', 'app')}")["workload"]
            has(workload["status"], {"ready": workload["replicas"], "stopping": 0}, workload["name"])

    def check_going_on(self):
        self.workload("gone", 1, 1, pool="gone")
        numbers = [p["number"] for p in self.ask("GET", "/pods", params={"workload": "gone"})["pods"]]
        expect(numbers == [1, 2, 3], "pods of `gone` are numbered", numbers)
        made = self.ask("GET", "/pods/gone-3")["pod"]
        expect(made["created_at"] >= self.latest, "time runs backwards")
        self.change("PUT", "/nodes/deleted", {"capacity": {"cpu": 1, "memory": 1, "pods": 1}})
        opened = self.change("POST", "/nodes/deleted/sessions", {})
        expect(opened["session"] == 2, "the next session of `deleted` is", opened["session"])

    def check_revisions(self):
        start = self.ask("GET", "/cluster")["revision"]
        expect(start > self.revision, "revisions begin anew")
        self.workload("fresh", 1)
        shown = self.ask("GET", "/watch/workloads", params={"after": start})
        expect([r["revision"] for r in shown["revisions"]] == [start + 1], "a watch from now on shows", shown)
        # From before it may be refused, but not answered wrongly.
        old = self.http.get("/watch/workloads", params={"after": self.revision, "limit": 500})
        expect(old.status_code in (200, 410), "a watch from before the upgrade:", old.status_code, old.text)
        if old.status_code == 200:
            names = {c["object"]["name"] for r in old.json()["revisions"] for c in r["changes"]}
            expect("fresh" in names and "gone" in names, "a watch from before the upgrade misses something:", names)

    def check_budget(self):
        self.change("PUT", "/budgets/old", {"selector": "app=app-1", "min_available": 5})
        has(self.ask("GET", "/budgets/old")["budget"]["status"], {"pods": 5, "available": 5, "required": 5, "allowed": 0}, "budget")
        refused = self.http.post("/pods/app-1-1/evict", json={})
        expect(refused.status_code == 409, "an eviction against the budget:", refused.status_code, refused.text)
        self.change("PUT", "/nodes/node-1", {"capacity": {"cpu": 5000, "memory": 5000, "pods": 40}, "lease_ms": LONG_MS, "drain": True})
        has(self.ask("GET", "/workloads/app-1")["workload"]["status"], {"available": 5, "stopping": 0}, "a drain against the budget")

    def check_update(self):
        update = {"max_surge": 1, "max_unavailable": 1}
        start = self.ask("GET", "/cluster")["revision"]
        self.workload("mixed", 6, 4, pool="mixed", update=update)
        for _ in range(40):
            status = self.ask("GET", "/workloads/mixed")["workload"]["status"]
            expect(status["available"] >= 5 and status["pods"] + status["stopping"] <= 7, "the limits of the update do not hold:", status)
            if status["rollout"]["state"] == "complete":
                break
            self.obey("mixed")
        has(status, {"updated": 6, "stable_release": 4}, "mixed")
        expect(self.ask("GET", "/cluster")["revision"] > start + 5, "that was no rolling update")

    def check_moments(self):
        """The clock has been set back by the restart."""
        self.server.clock(set_ms=self.soon - 1)
        has(self.ask("GET", "/nodes/soon")["node"], {"state": "ready"}, "soon")
        self.server.clock(set_ms=self.soon)
        has(self.ask("GET", "/nodes/soon")["node"], {"state": "quiet", "quiet_since": self.soon, "allocated": {"pods": 0}}, "soon")
        numbers = [p["number"] for p in self.ask("GET", "/pods", params={"workload": "soon"})["pods"]]
        expect(numbers == [3, 4], "pods of `soon` are", numbers)
        end = self.kept["nodes", "quiet"]["quiet_since"] + 600_000
        self.server.clock(set_ms=end - 1)
        has(self.ask("GET", "/nodes/quiet")["node"], {"allocated": {"pods": 2}}, "quiet")
        self.server.clock(set_ms=end)
        has(self.ask("GET", "/nodes/quiet")["node"], {"allocated": {"pods": 0}}, "quiet")
