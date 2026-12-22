"""Explain everything a cluster has gone through, revision by revision.

The watches of a load say what each revision has changed. The clients say what they have asked for and what they were told. `Replay` puts the two together:
each revision has to be the work of one request or of one moment, and the model has to come to the same objects. So a change that was lost, made twice, made late or
made by nobody is found, and so is every wrong decision of a controller.
"""

import json
from dataclasses import dataclass, field
from typing import Any

from model import Cluster

SINGLE = {"nodes": "node", "workloads": "workload", "pods": "pod", "budgets": "budget"}


def text(value):
    return json.dumps(value, sort_keys=True)


@dataclass
class Asked:
    """A change that a client has asked for."""

    method: str
    path: str
    body: Any
    key: str | None
    low: int  # The latest revision that somebody was told of before this was sent.
    answer: Any = None
    status: int = 0
    # It was sent more than once, and the answer is that of the last time.
    again: bool = False
    # Its client was told that it could not be done.
    refused: bool = False
    high: float = field(default=float("inf"))

    @property
    def is_sync(self):
        return self.path.endswith("/sync")

    @property
    def is_known(self):
        """Whether the answer says what this very request has done."""
        return self.answer is not None and not (self.is_sync and self.again)

    def __str__(self):
        return f"{self.method} {self.path} {text(self.body)[:200]}"


class Unexplained(AssertionError):
    pass


class Replay:
    def __init__(self, version, log, asked, refusals=()):
        """`log`: {revision: (at, {(kind, name): object or None})}. `refusals`: evictions that budgets have refused, as (lowest revision, highest
        revision, pod, budget): at one of these revisions this has to be the first budget that needs the pod."""
        self.model, self.log = Cluster(version), log
        self.refusals = list(refusals)
        self.known, self.open = {}, []
        for change in asked:
            if change.refused:
                continue
            if change.is_known:
                self.known.setdefault(change.answer["revision"], []).append(change)
            else:
                self.open.append(change)
        self.moments = self.requests = 0
        # node -> [(revision, since when it is quiet)], as the watches have shown it
        self.silences = {}
        for revision, (_, things) in sorted(log.items()):
            for (kind, name), thing in things.items():
                if kind == "nodes" and thing and thing["quiet_since"] is not None:
                    self.silences.setdefault(name, []).append((revision, thing["quiet_since"]))

    def run(self):
        last = max(self.log, default=0)
        if sorted(self.log) != list(range(1, last + 1)):
            missing = sorted(set(range(1, last + 1)) - set(self.log))
            raise Unexplained(f"no watch has shown the revisions {missing[:10]}")
        late = [revision for revision in self.known if revision > last]
        if late:
            raise Unexplained(f"confirmed, but no watch has shown the revisions {sorted(late)[:10]}")
        for revision in range(last + 1):
            if revision:
                self.make(revision)
            self.look_at_others(revision)
            self.refusals = [refusal for refusal in self.refusals if not self.is_right(refusal, revision)]
        if self.refusals:
            raise Unexplained(f"{len(self.refusals)} evictions were refused without a reason: {self.refusals[:3]}")
        return self

    def is_right(self, refusal, revision):
        low, high, name, budget = refusal
        pod = self.model.pods.get(name)
        return low <= revision <= high and bool(pod) and pod["available"] and self.model.forbidding(pod)[:1] == [budget]

    # One revision

    def make(self, revision):
        """Find out who has made it."""
        at, wanted = self.log[revision]
        for model in self.models(at, revision):
            found = self.maker(model, revision, at, wanted)
            if found:
                self.model, maker = found
                if maker is None:
                    self.moments += 1
                    return
                self.requests += 1
                if maker in self.open:
                    self.open.remove(maker)
                else:
                    self.known[revision].remove(maker)
                return
        raise Unexplained(self.complaint(revision, at, wanted))

    def end_of_lease(self, change):
        """Until when a sync without an answer of its own has extended the lease.

        Its repetition is told, unless the node has gone quiet meanwhile. Then the watches have shown when that was, and this was the last sync before
        it, since an agent says nothing else until it has an answer."""
        end = change.answer["expires_at"]
        if end is None:
            silences = self.silences.get(change.path.split("/")[2], [])
            end = next((since for revision, since in silences if change.low < revision <= change.high), None)
        return end

    def models(self, at, revision):
        """The present state, and as it is if syncs without an answer of their own have extended their leases."""
        yield self.model
        model = self.model.clone()
        # In the order of their times. Otherwise one would let the lease of another node run out that was extended before it.
        found = []
        for change in [c for c in self.open if c.is_sync and c.answer and c.low < revision]:
            node = model.nodes.get(change.path.split("/")[2])
            end = self.end_of_lease(change)
            if node and end and end - node["lease_ms"] <= at:
                found.append((end - node["lease_ms"], change.body["seq"], change))
        for now, _, change in sorted(found, key=lambda item: item[:2]):
            trial = model.clone()
            self.send(trial, change, now)
            name = change.path.split("/")[2]
            lease = trial.leases.get(name)
            if lease and (lease["session"], lease["seq"]) == (change.body["session"], change.body["seq"]):
                # It is made up for after it has happened, and the time of the model may have gone on since.
                trial.leases[name] = {**lease, "expires_at": self.end_of_lease(change)}
            if trial.revision == model.revision and trial.time <= at:
                model = trial
                self.open.remove(change)
                self.model = model
                yield model

    def maker(self, model, revision, at, wanted):
        if model.next_moment() == at:
            trial = model.clone()
            trial.moments(at)
            if trial.revision == revision and self.same(trial, revision, wanted):
                return trial, None
        unknown = [change for change in self.open if change.low < revision <= change.high]
        known = [change for change in self.known.get(revision, []) if change.low < revision]
        for change in [*known, *unknown]:
            trial = model.clone()
            status, answer = self.send(trial, change, at)
            if trial.revision != revision or not self.same(trial, revision, wanted):
                continue
            if change.is_known and (status, text(answer)) != (change.status, text(change.answer)):
                raise Unexplained(f"{change} was answered with {text(change.answer)[:600]}, right is {text(answer)[:600]}")
            return trial, change
        return None

    @staticmethod
    def send(model, change, now):
        body = json.loads(json.dumps(change.body))
        path, _, query = change.path.partition("?")
        params = dict(pair.split("=") for pair in query.split("&") if pair)
        return model.request(change.method, path, now=now, params=params, body=body, key=change.key)

    @staticmethod
    def changes(model, revision):
        _, before, after = model.history[revision]
        found = {}
        for kind in after:
            for name in {**before[kind], **after[kind]}:
                old, new = before[kind].get(name), after[kind].get(name)
                if old is not new and old != new:
                    found[kind, name] = new
        return found

    def same(self, model, revision, wanted):
        return self.changes(model, revision) == wanted

    def complaint(self, revision, at, wanted):
        """Say as much as possible about a revision that cannot be explained."""
        story = [f"revision {revision} at {at} is explained by no request and no moment"]
        due = self.model.next_moment()
        story.append(f"next moment: {due and due - at} ms from it")
        for change in [*self.known.get(revision, []), None]:
            trial = self.model.clone()
            if change is None and due != at:
                continue
            if change:
                self.send(trial, change, at)
            else:
                trial.moments(at)
            found = self.changes(trial, revision) if trial.revision >= revision else {}
            wrong = [k for k in {**found, **wanted} if found.get(k, 0) != wanted.get(k, 0)]
            story.append(f"{change or 'the moment'} would lead to revision {trial.revision}; different: {wrong[:4]}")
            for name in wrong[:2]:
                story.append(f"  shown {text(wanted.get(name, 'no change'))[:500]}; right {text(found.get(name, 'no change'))[:500]}")
        if len(story) == 2:
            story.append(f"shown: {text([[*k, v] for k, v in wanted.items()])[:800]}")
        return "\n".join(story)

    # Requests that have made no revision

    def look_at_others(self, revision):
        """Whoever was told of this revision without having made it has changed nothing, but perhaps extended a lease."""
        others = []
        for change in self.known.pop(revision, []):
            if revision < change.low:
                raise Unexplained(f"{change} was answered with revision {revision}, but {change.low} was confirmed before it was sent")
            now = self.model.time
            if change.is_sync and change.answer["expires_at"] and not change.answer["stale"]:
                node = self.model.nodes.get(change.path.split("/")[2], {})
                now = change.answer["expires_at"] - node.get("lease_ms", 0)
            others.append((now, change))
        for now, change in sorted(others, key=lambda item: (item[0], item[1].path, (item[1].body or {}).get("seq", 0))):
            for model in self.models(now, revision + 1):
                trial = model.clone()
                status, answer = self.send(trial, change, now)
                if trial.revision == revision and (status, text(answer)) == (change.status, text(change.answer)):
                    self.model = trial
                    break
            else:
                raise Unexplained(
                    f"{change} was answered with {text(change.answer)[:500]} at revision {revision}; right is revision {trial.revision}: {text(answer)[:500]}"
                )


class Story:
    """Collects the revisions from watches and says how each object was at each of them."""

    def __init__(self):
        self.log = {}
        self.shown = {}  # (kind, revision) -> the changes as shown, to find what is shown twice in different ways

    def add(self, kind, revision, at, changes):
        known = self.log.setdefault(revision, (at, {}))
        if known[0] != at:
            raise Unexplained(f"revision {revision} was shown with the times {known[0]} and {at}")
        for change in changes:
            thing = change["object"]
            known[1][kind, thing["name"]] = None if change["type"] == "removed" else thing

    def check(self, seen):
        """`seen`: [(revision, function of the objects at that revision, what it has to give, what it was)]"""
        things = {}
        seen = sorted(seen, key=lambda item: item[0])
        place = 0
        for revision in range(max(self.log, default=0) + 1):
            if revision:
                for name, thing in self.log[revision][1].items():
                    if thing is None:
                        things.pop(name, None)
                    else:
                        things[name] = thing
            while place < len(seen) and seen[place][0] == revision:
                _, view, wanted, what = seen[place]
                right = view(things)
                if text(right) != text(wanted):
                    raise Unexplained(f"{what} showed {text(wanted)[:500]} at revision {revision}, right is {text(right)[:500]}")
                place += 1
        if place < len(seen):
            raise Unexplained(f"{seen[place][3]} showed revision {seen[place][0]}, which no watch knows")
        return things
