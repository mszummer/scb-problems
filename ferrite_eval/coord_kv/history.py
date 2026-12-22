"""Does everything that clients were told fit one order of events?

Every answer of coord_kv carries a revision, and each change has one of its own. So the order is known but for the changes nobody was told of: those whose
answer was lost, and the ends of leases. `History` finds a place for them, carries out everything in a model of the store (`Store`), and compares each
answer with what the model says at its revision. Besides, every answer has to belong to a moment between its sending and its arrival:

- its revision is not older than any that somebody had been told of before it was sent;
- all changes up to its revision had been sent, and all leases had run out, before it arrived.

Together that is linearizability, and it can be decided, because the order is given. `Journey` uses the model alone.
"""

import bisect
from collections import defaultdict
from dataclasses import dataclass, field

ANY = object()  # Stands for what cannot be known, such as the time of a deletion whose answer was lost.
NEVER = float("inf")
LAST = chr(0x10FFFF)
MOST_REVISIONS = 1000  # What one answer to /watch looks at.


def differs(new, old, where="the answer"):
    """What of `old` is not in `new`, as a text, or None. `new` may have more members."""
    if old is ANY:
        return None
    if isinstance(old, dict):
        if not isinstance(new, dict):
            return f"{where} is {str(new)[:80]} instead of an object"
        for name, value in old.items():
            if name not in new:
                return f"{where}.{name} is missing"
            if wrong := differs(new[name], value, f"{where}.{name}"):
                return wrong
        return None
    if isinstance(old, list):
        if not isinstance(new, list) or len(new) != len(old):
            return f"{where} has {len(new) if isinstance(new, list) else new} items instead of {len(old)}"
        return next(filter(None, (differs(a, b, f"{where}[{n}]") for n, (a, b) in enumerate(zip(new, old, strict=True)))), None)
    return None if new == old and type(new) is type(old) else f"{where} is {str(new)[:80]} instead of {str(old)[:80]}"


@dataclass(eq=False)
class Call:
    """A request and what came of it. Times are those of the client's machine, `low` and `high` the platform's clock when it was sent and answered."""

    kind: str
    args: dict
    sent: float = 0.0
    answered: float | None = None  # None: nobody knows whether it happened.
    status: int = 0
    body: dict = field(default_factory=dict)
    low: int = 0
    high: int = 0

    @property
    def revision(self):
        """The store's revision in the answer, or in the error object of a key that does not exist."""
        return self.body.get("revision", self.body.get("error", {}).get("revision"))

    def made_revision(self):
        """Whether its answer says that it changed the store."""
        body = self.body
        if self.answered is None or self.status != 200:
            return False
        match self.kind:
            case "put":
                return True
            case "delete" | "revoke":
                return bool(body["deleted"])
            case "txn":
                return any(result["op"] == "put" or result.get("deleted") for result in body["results"])
            case "acquire":
                return body["lock"]["token"] == body["revision"]
            case "release":
                return body["released"]
        return False

    def __str__(self):
        return f"{self.kind} {str(self.args)[:120]}"


def holds(comparison, kv):
    target, value = comparison["target"], comparison["value"]
    if target == "exists":
        return (kv is not None) == value
    if target == "value" and kv is None:
        return False
    own = kv[target] if kv else 0
    return {"eq": own == value, "ne": own != value, "lt": own < value, "gt": own > value}[comparison["op"]]


class Store:
    """The store as the specification describes it. Changes can be taken back, for a search that tries several orders."""

    def __init__(self, checkpoint):
        self.has_leases = checkpoint >= 3
        self.kvs, self.keys = {}, []  # `keys` is sorted.
        self.attached = defaultdict(set)  # lease -> its keys
        self.ended = set()  # leases
        self.revision, self.latest = 0, 0  # `latest` is the time of the latest change whose time is known.
        self.undo = []

    def mark(self):
        return len(self.undo), self.revision, self.latest

    def go_back(self, mark):
        length, self.revision, self.latest = mark
        while len(self.undo) > length:
            key, kv, lease = self.undo.pop()
            if lease:
                self.ended.discard(lease)
            else:
                self._set(key, kv)

    def _set(self, key, kv):
        old = self.kvs.pop(key, None)
        if old and old.get("lease"):
            self.attached[old["lease"]].discard(key)
        if old and not kv:
            del self.keys[bisect.bisect_left(self.keys, key)]
        if kv:
            self.kvs[key] = kv
            if not old:
                bisect.insort(self.keys, key)
            if kv.get("lease"):
                self.attached[kv["lease"]].add(key)

    def end_lease(self, lease):
        if lease not in self.ended:
            self.ended.add(lease)
            self.undo.append((None, None, lease))

    def make(self, changes, at):
        """The next revision out of [(key, the key after it or None)]. Returns its events."""
        self.revision += 1
        if at is not ANY:
            self.latest = at
        for key, kv in changes:
            self.undo.append((key, self.kvs.get(key), None))
            self._set(key, kv)
        return [{"revision": self.revision, "type": "put" if kv else "delete", "key": key, "at": at, "kv": kv} for key, kv in changes]

    # Changes. Each returns the answer it should get and the changes it makes, and makes none itself.

    def _put(self, old, key, value, lease, at):
        revision = self.revision + 1
        kv = {"key": key, "value": value, "create_revision": old["create_revision"] if old else revision, "mod_revision": revision,
              "version": old["version"] + 1 if old else 1, "updated_at": at}
        return kv | {"lease": lease} if self.has_leases else kv

    def carry_out(self, call, at=ANY):
        args, following = call.args, self.revision + 1
        match call.kind:
            case "put":
                kv = self._put(self.kvs.get(args["key"]), args["key"], args["value"], args.get("lease"), at)
                return {"revision": following, "kv": kv}, [(args["key"], kv)]
            case "delete":
                changes = [(args["key"], None)] if args["key"] in self.kvs else []
                return {"revision": self.revision + len(changes), "deleted": bool(changes)}, changes
            case "txn":
                return self._txn(args, at)
            case "revoke":
                changes = [(key, None) for key in sorted(self.attached[args["lease"]])]
                return {"revision": self.revision + bool(changes), "deleted": len(changes)}, changes
            case "acquire":
                if place := self.place(args["name"], args["lease"]):
                    return {"revision": self.revision, "lock": place}, []
                key = f"locks/{args['name']}/{args['lease']}"
                position = len(self.contenders(args["name"]))
                lock = {"name": args["name"], "key": key, "lease": args["lease"], "token": following, "held": position == 0, "position": position}
                return {"revision": following, "lock": lock}, [(key, self._put(self.kvs.get(key), key, "", args["lease"], at))]
            case "release":
                changes = [(f"locks/{args['name']}/{args['lease']}", None)] if self.place(args["name"], args["lease"]) else []
                return {"revision": self.revision + len(changes), "released": bool(changes)}, changes
        raise ValueError(f"{call.kind} is no change")

    def _txn(self, args, at):
        succeeded = all(holds(comparison, self.kvs.get(comparison["key"])) for comparison in args.get("compare", []))
        now, changes, results = {}, [], []  # `now`: what the operations so far have left.
        for op in args.get("success" if succeeded else "failure", []):
            key = op["key"]
            old = now.get(key, self.kvs.get(key))
            if op["op"] == "get":
                results.append({"op": "get", "kv": old})
                continue
            if op["op"] == "put":
                now[key] = self._put(old, key, op["value"], op.get("lease"), at)
                results.append({"op": "put", "kv": now[key]})
            else:
                now[key] = None
                results.append({"op": "delete", "deleted": old is not None})
            if old or now[key]:
                changes.append((key, now[key]))
        return {"revision": self.revision + bool(changes), "succeeded": succeeded, "results": results}, changes

    # Reads

    def between(self, args):
        """The keys of a range, as positions in `keys`."""
        if "prefix" in args:
            return bisect.bisect_left(self.keys, args["prefix"]), bisect.bisect_left(self.keys, args["prefix"] + LAST)
        end = bisect.bisect_left(self.keys, args["end"]) if "end" in args else len(self.keys)
        return bisect.bisect_left(self.keys, args.get("start", "")), end

    def show(self, call):
        """The answer to a request that changes nothing."""
        args = call.args
        match call.kind:
            case "get":
                kv = self.kvs.get(args["key"])
                return {"revision": self.revision, "kv": kv} if kv else {"error": {"code": "key_not_found", "revision": self.revision}}
            case "range":
                first, end = self.between(args)
                start = max(first, bisect.bisect_right(self.keys, args["after"])) if "after" in args else first
                page = self.keys[start:min(end, start + args.get("limit", 50))]
                following = page[-1] if page and start + len(page) < end else None
                return {"revision": self.revision, "kvs": [self.kvs[key] for key in page], "count": max(0, end - first), "next": following}
            case "status":
                return {"revision": self.revision, "keys": len(self.keys)}
            case "grant" | "keepalive" | "lease_get":
                return {"revision": self.revision, "lease": {"keys": len(self.attached[call.body["lease"]["id"]])}}
            case "lease_keys":
                keys = sorted(self.attached[args["lease"]])
                return {"revision": self.revision, "keys": keys[: args.get("limit", 50)], "count": len(keys)}
            case "lease_list":
                return {"revision": self.revision, "leases": [{"keys": len(self.attached[lease["id"]])} for lease in call.body["leases"]]}
            case "lock_wait":
                return {"revision": self.revision, "lock": self.place(args["name"], args["lease"])}
            case "lock_get":
                line = [{"lease": lease, "token": token} for token, lease in self.contenders(args["name"])]
                return {"revision": self.revision, "holder": line[0] if line else None, "waiting": line[1:]}
            case "compact":
                return {"revision": self.revision, "compact_revision": args["revision"]}
        expected, changes = self.carry_out(call)
        return {"revision": "another one, for this is a change"} if changes else expected

    def contenders(self, name):
        prefix = f"locks/{name}/"
        first, end = self.between({"prefix": prefix})
        kvs = [self.kvs[key] for key in self.keys[first:end]]
        return sorted((kv["create_revision"], kv["lease"]) for kv in kvs if kv["lease"] and kv["key"] == f"{prefix}{kv['lease']}")

    def place(self, name, lease):
        for position, (token, one) in enumerate(self.contenders(name)):
            if one == lease:
                return {"name": name, "key": f"locks/{name}/{lease}", "lease": lease, "token": token, "held": position == 0, "position": position}
        return None


def matches(args, key):
    if "key" in args:
        return key == args["key"]
    if "prefix" in args:
        return key.startswith(args["prefix"])
    return args.get("start", "") <= key and ("end" not in args or key < args["end"])


def watched(events, args, start, revision):
    """The answer to /watch from `start` on when the store has `revision`. `events` maps revisions to their events."""
    found, following, limit = [], start, args.get("limit", 100)
    while following <= min(revision, start + MOST_REVISIONS - 1):
        own = [event for event in events.get(following, ()) if matches(args, event["key"])]
        if found and len(found) + len(own) > limit:
            break
        found += own
        following += 1
    return {"revision": revision, "events": found, "next": following}


def shown_kvs(body):
    """All keys that an answer shows, wherever they are in it."""
    if isinstance(body, dict):
        if "mod_revision" in body and "value" in body:
            yield body
        else:
            for part in body.values():
                yield from shown_kvs(part)
    elif isinstance(body, list):
        for part in body:
            yield from shown_kvs(part)


class History:
    """`calls`: everything that was sent. `leases`: id -> when it ran out or will, as last confirmed. `clock`: [(time, the platform's clock from then on
    at the latest)]. `problems` maps an area to what is wrong there."""

    MOST_STEPS = 200_000
    CHANGES = ("put", "delete", "txn", "revoke", "acquire", "release")

    def __init__(self, checkpoint, calls, leases, clock, prompt=False):
        self.checkpoint, self.calls, self.leases, self.clock = checkpoint, calls, leases, clock
        self.prompt = prompt  # Whether those who wait have to be answered in time. In bad times nobody promises that.
        self.problems = defaultdict(list)
        self.events = {}  # revision -> its events, in the order found
        self.causes = {}  # revision -> the call, or the number of the lease that ran out
        self.told = [call for call in calls if call.answered is not None and call.revision is not None]
        self.past = {call for call in self.told if "revision" in call.args and call.kind in ("get", "range")}
        self.last = max((call.revision for call in self.told), default=0)
        self._collect()
        self._put_in_order()
        self._judge_moments()
        self._judge_answers()
        self._judge_watches()

    def wrong(self, area, *facts):
        self.problems[area].append(" ".join(str(fact)[:240] for fact in facts))

    # What is known beforehand

    def _collect(self):
        self.made = {}
        for call in self.told:
            if call.made_revision():
                if other := self.made.get(call.revision):
                    self.wrong("changes", "revision", call.revision, "was given to two changes:", other, "and", call)
                self.made[call.revision] = call
        self.lost = [call for call in self.calls if call.answered is None and call.kind in self.CHANGES]
        # Every value is sent once, so a value that somebody has seen tells which change made its revision.
        self.place_of, self.times = {}, {}
        self.views = defaultdict(list)  # revision -> [(what was watched, the events shown)]
        self.reads = defaultdict(list)  # revision -> the answers that show the store as it was then
        for call in self.told:
            if call.kind != "watch" and not (call.made_revision() and self.made.get(call.revision) is call):
                self.reads[call.args["revision"] if call in self.past else call.revision].append(call)
            for kv in shown_kvs(call.body):
                self.place_of.setdefault(kv["value"], kv["mod_revision"])
                self._note_time(kv["mod_revision"], kv["updated_at"])
            if call.kind == "watch":
                self._note_view(call)
        # The earliest known time from each revision on.
        self.next_time, following = [NEVER] * (self.last + 2), NEVER
        for revision in range(self.last, 0, -1):
            following = self.next_time[revision] = min(following, self.times.get(revision, NEVER))
        # When the first answer came that shows a revision or a later one.
        self.shown_by = [NEVER] * (self.last + 2)
        for call in self.told:
            self.shown_by[call.revision] = min(self.shown_by[call.revision], call.answered)
        for revision in range(self.last, 0, -1):
            self.shown_by[revision] = min(self.shown_by[revision], self.shown_by[revision + 1])
        # Up to which revision somebody had been told, by time.
        self.told_at, self.told_up_to = [0.0], [0]
        for call in sorted(self.told, key=lambda call: call.answered):
            if call not in self.past:
                self.told_at.append(call.answered)
                self.told_up_to.append(max(self.told_up_to[-1], call.revision))

    def _note_time(self, revision, at):
        if self.times.setdefault(revision, at) != at:
            self.wrong("changes", "revision", revision, "has two times:", self.times[revision], "and", at)

    def _note_view(self, call):
        own = defaultdict(list)
        for event in call.body["events"]:
            own[event["revision"]].append(event)
            self._note_time(event["revision"], event["at"])
        start = call.args.get("from", min(own, default=call.body["next"]))
        for revision in range(start, min(call.body["next"], self.last + 1)):
            self.views[revision].append((call.args, own.get(revision, [])))

    def logged(self, revision):
        """The events of a revision as somebody saw them who watched all keys."""
        return next((events for args, events in self.views[revision] if not {"key", "prefix", "start", "end"} & set(args)), [])

    def known_before(self, moment):
        """The latest revision that somebody had been told of before a moment."""
        return self.told_up_to[bisect.bisect_left(self.told_at, moment) - 1] if moment > 0 else 0

    # One order

    def _put_in_order(self):
        """Look for an order that explains all answers. If there is none, for one that explains at least the changes, so that the reads can be judged by it.
        If there is none either, go through once more and say what does not fit."""
        if not self._search(with_reads=True) and not self._search(with_reads=False):
            self._put_in_order_as_far_as_possible()

    def _search(self, with_reads):
        """Try the possible causes of each revision until all fit. Returns whether they do."""
        store, tried, steps = Store(self.checkpoint), [], 0
        self.causes, self.events = {}, {}
        options = self._options(store, 1)
        while store.revision < self.last and steps < self.MOST_STEPS:
            steps += 1
            cause = next(options, None)
            if cause is None:
                if not tried:
                    break
                mark, options = tried.pop()
                store.go_back(mark)
                self.causes.pop(store.revision + 1)
                continue
            mark = store.mark()
            if (
                self._possible_since(cause) > self.shown_by[store.revision + 1]
                or self._enact(store, cause)
                or (with_reads and any(differs(call.body, store.show(call)) for call in self.reads[store.revision]))
            ):
                store.go_back(mark)
                continue
            tried.append((mark, options))
            self.causes[store.revision] = cause
            options = self._options(store, store.revision + 1)
        return store.revision == self.last

    def _put_in_order_as_far_as_possible(self):
        store = Store(self.checkpoint)
        self.causes, self.events = {}, {}
        while store.revision < self.last:
            revision, mark, reasons = store.revision + 1, store.mark(), []
            for cause in self._options(store, revision):
                reason = self._enact(store, cause)
                if not reason:
                    self.causes[revision] = cause
                    break
                reasons.append(f"{cause if isinstance(cause, Call) else f'the end of lease {cause}'}: {reason}")
                store.go_back(mark)
            else:
                call = self.made.get(revision)
                self.wrong("changes", "revision", revision, "cannot be explained.", *reasons[:2], "" if call else "Nobody was told of it.",
                           self.logged(revision) or "")
                changes = [(kv["key"], kv) for kv in shown_kvs(call.body if call else self.logged(revision))]
                changes += [(event["key"], None) for event in self.logged(revision) if event["type"] == "delete"]
                if call and call.kind == "delete":
                    changes.append((call.args["key"], None))
                self.events[revision] = store.make(changes, self.times.get(revision, ANY))

    def _options(self, store, revision):
        """What can have made the next revision, the likeliest first."""
        if revision in self.made:
            yield self.made[revision]
            return
        used = {id(self.causes[number]) for number in range(1, revision) if isinstance(self.causes.get(number), Call)} if self.lost else set()
        lost = [call for call in self.lost if id(call) not in used and self._can_be_at(call, revision)]
        yield from (call for call in lost if self._place_of(call) == revision)
        waiting = [(self.leases[lease], lease) for lease, keys in store.attached.items() if keys and lease in self.leases and lease not in store.ended]
        if waiting and min(waiting)[0] <= self.next_time[revision]:
            yield min(waiting)[1]
        yield from (call for call in lost if self._place_of(call) is None)

    def _place_of(self, call):
        """The revision that a lost change has, if somebody has seen what it did."""
        values = [call.args["value"]] if call.kind == "put" else [op.get("value") for op in call.args.get("success", [])]
        return next((self.place_of[value] for value in values if value in self.place_of), None)

    def _can_be_at(self, call, revision):
        return call.sent <= self.shown_by[revision] and revision > self.known_before(call.sent)

    def _possible_since(self, cause):
        """When a change was sent, or when the clock was led to the end of a lease."""
        if isinstance(cause, Call):
            return cause.sent
        return next((when for when, clock in self.clock if clock >= self.leases[cause]), NEVER)

    def _enact(self, store, cause):
        """Make the next revision. Returns what is wrong with that, if anything."""
        revision, at = store.revision + 1, self.times.get(store.revision + 1, ANY)
        if isinstance(cause, Call):
            now = at if at is not ANY else cause.low
            due = min(((self.leases[lease], lease) for lease, keys in store.attached.items() if keys and lease in self.leases), default=(NEVER, 0))
            if due[0] <= now:
                return f"it comes at {now}, and lease {due[1]} that ran out at {due[0]} still has keys"
            if at is not ANY and not (cause.low <= at and (cause.answered is None or at <= cause.high)):
                return f"its time is {at}, but it was sent at {cause.low} and answered by {cause.high}"
            named = [cause.args, *cause.args.get("success", []), *cause.args.get("failure", [])] if cause.kind in ("put", "txn", "acquire") else []
            if cause.answered is not None and any(part.get("lease") in store.ended for part in named if part.get("lease")):
                return "it names a lease that had ended"
            expected, changes = store.carry_out(cause, at)
            if not changes:
                return "it changes nothing"
            if cause.answered is not None and (wrong := differs(cause.body, expected)):
                return wrong
            if cause.kind == "revoke":
                store.end_lease(cause.args["lease"])
        else:
            end = self.leases[cause]
            if at is not ANY and at != end:
                return f"its time is {at} and not {end}"
            at, changes = end, [(key, None) for key in sorted(store.attached[cause])]
            store.end_lease(cause)
        if at is not ANY and at < store.latest:
            return f"its time {at} is before that of the change before it, {store.latest}"
        events = store.make(changes, at)
        self.events[revision] = events
        for args, seen in self.views[revision]:
            if wrong := differs(seen, [event for event in events if matches(args, event["key"])], "what a watcher saw"):
                return wrong
        return None

    # Every answer

    def _judge_moments(self):
        """Each answer belongs to a moment between its sending and its arrival."""
        possible_from = [0.0]
        for revision in range(1, self.last + 1):
            since = self._possible_since(self.causes[revision]) if revision in self.causes else 0.0
            possible_from.append(max(possible_from[-1], since))
        for call in self.told:
            if possible_from[call.revision] > call.answered:
                self.wrong("moments", call, "shows revision", call.revision, "before all that led to it had been sent")
            if call in self.past:
                continue
            known = self.known_before(call.sent)
            if call.revision < known + call.made_revision():
                self.wrong("moments", call, "shows revision", call.revision, "although", known, "was known before it was sent")

    def _judge_answers(self):
        """Each answer shows the store as it was at its revision."""
        store = Store(self.checkpoint)
        for revision in range(self.last + 1):
            if revision:
                events = self.events.get(revision, [])
                store.make([(event["key"], event["kv"]) for event in events], events[0]["at"] if events else ANY)
            for call in self.reads.get(revision, ()):
                if wrong := differs(call.body, store.show(call)):
                    self.wrong("locks" if call.kind.startswith("lock") or call.kind in ("acquire", "release") else "answers", call, "at", revision, wrong)
                if call not in self.past:
                    late = [lease for lease, keys in store.attached.items() if keys and self.leases.get(lease, NEVER) <= call.low]
                    if late:
                        self.wrong("leases", call, "at", revision, "shows the store with keys of leases that have run out:", late[:5])

    def _judge_watches(self):
        for call in (call for call in self.told if call.kind == "watch"):
            start = call.args.get("from")
            if start is None:
                # From the revision after the one there was when it came, whichever that was.
                start = call.body["events"][0]["revision"] if call.body["events"] else call.body["next"]
                if start <= self.known_before(call.sent):
                    self.wrong("events", call, "begins with revision", start, "which was known before")
            if wrong := differs(call.body, watched(self.events, call.args, start, call.revision)):
                self.wrong("events", call, "at", call.revision, wrong)
            if self.prompt and call.args.get("wait_ms") and call.body["events"]:
                cause = self.causes.get(call.body["events"][0]["revision"])
                if isinstance(cause, Call) and cause.answered is not None and call.answered > max(cause.answered, call.sent) + 2.5:
                    self.wrong("events", call, "was answered", round(call.answered - cause.answered, 1), "s after the change it waited for")
