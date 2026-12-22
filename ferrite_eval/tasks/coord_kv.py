"""coord_kv for the evaluation harness: every answer has to fit one history of the store, and what has to survive an upgrade.

`Load` records every request with its answer and the times of both. At the end `History` (work/pilot/coord_kv/history.py) looks for one order of events
that explains all of them, lost answers and leases that ran out included.
"""

import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from task import WRONG, Unknown, expect
from task import Journey as BaseJourney
from task import Load as BaseLoad

sys.path.append(str(Path(__file__).resolve().parent.parent / "coord_kv"))

from history import Call, History, Store, differs, matches, watched  # noqa: E402

PATHS = {
    "put": ("POST", "/kv/put"), "delete": ("POST", "/kv/delete"), "txn": ("POST", "/kv/txn"), "compact": ("POST", "/kv/compact"),
    "get": ("GET", "/kv/get"), "range": ("GET", "/kv/range"), "status": ("GET", "/status"), "watch": ("GET", "/watch"),
    "grant": ("POST", "/leases/grant"), "keepalive": ("POST", "/leases/keepalive"), "revoke": ("POST", "/leases/revoke"),
    "lease_get": ("GET", "/leases/get"), "lease_keys": ("GET", "/leases/keys"), "lease_list": ("GET", "/leases/list"),
    "acquire": ("POST", "/locks/acquire"), "release": ("POST", "/locks/release"), "lock_get": ("GET", "/locks/get"),
    "lock_wait": ("GET", "/locks/wait"),
}
COUNTER = "shared/counter"
# How the kinds of requests are called in the specification.
KINDS = {
    "put": "`POST /kv/put`, mostly of a key that exists",
    "delete": "`POST /kv/delete`",
    "get": "`GET /kv/get`",
    "range": "`GET /kv/range`, a page of 50 with a prefix, or of 100 between two keys",
    "status": "`GET /status`",
    "txn": "`GET /kv/get`, then `POST /kv/txn` with one comparison and 4 or 5 operations; counted as one",
    "count": "the same to raise a number that all clients share, repeated until it succeeds; counted as one",
    "lease": "`POST /leases/grant`, 1 to 3 keys put with it, often a keepalive, a read of the lease, sometimes `POST /leases/revoke`; counted as one",
    "watch": "`GET /watch`, going on where the client stopped, or waiting for the next event",
    "past": "`GET /kv/range`, its second page at the same `revision`, and `GET /kv/get` some revisions ago; counted as one",
    "compact": "`POST /kv/compact`, which leaves 500 revisions",
    "lock": "a lease, `POST /locks/acquire`, `GET /locks/wait` until it is held, a change behind the lock, and its release; counted as one",
}


def compared(key, target, value, op="eq"):
    return {"key": key, "target": target, "op": op, "value": value}


def put_of(key, value, **more):
    return {"op": "put", "key": key, "value": value, **more}


class Follower(threading.Thread):
    """A client that follows a stream, and comes back when it breaks off or falls silent. It asks to go on after the last revision it has received, so
    whatever is missing or comes twice is the service's fault."""

    SILENCE_S = 5

    def __init__(self, url, args, start=1):
        super().__init__(daemon=True)
        self.url, self.args = url, args
        self.start_at = self.next = start
        self.events, self.faults = [], []
        self.over = threading.Event()
        self.start()

    def run(self):
        while not self.over.is_set():
            try:
                self.read()
            except httpx.HTTPError:
                pass  # Lost or silent: come back.
            self.over.wait(0.1)

    def read(self):
        params = {**self.args, "from": self.next}
        with httpx.stream("GET", f"{self.url}/streams/watch", params=params, timeout=httpx.Timeout(10, read=self.SILENCE_S)) as response:
            kind, heard = None, time.time()
            for line in response.iter_lines():
                if self.over.is_set() or time.time() > heard + self.SILENCE_S:
                    return
                if line.startswith("event:"):
                    kind = line[6:].strip()
                elif line.startswith("data:") and kind:
                    heard = time.time()
                    if not self.receive(kind, json.loads(line[5:])):
                        return

    def receive(self, kind, data):
        """Returns whether the stream goes on."""
        if kind == "error" and data["error"]["code"] == "revision_compacted":
            # What it has missed is gone, which is right if somebody compacted that. It begins anew, and so does the comparison.
            if data["error"]["compact_revision"] < self.next:
                self.faults.append(f"was refused at {self.next}: {data}")
            self.events, self.start_at = [], data["error"]["compact_revision"] + 1
            self.next = self.start_at
            return False
        if kind != "change":
            self.faults.append(f"received {kind}: {data}")
            return False
        if data["revision"] < self.next:
            self.faults.append(f"received revision {data['revision']} after {self.next - 1}")
            return False
        self.events += data["events"]
        self.next = data["revision"] + 1
        return True

    def catch_up(self, last, patience_s=30):
        """Wait until it has all events up to `last`, the last revision with one for it."""
        end = time.time() + patience_s
        while self.next <= last and time.time() < end:
            time.sleep(0.1)
        self.over.set()


class Cursor:
    """A client that asks for events again and again, and passes on `next`."""

    def __init__(self, args):
        self.args, self.next, self.lock = args, 1, threading.Lock()


class Load(BaseLoad):
    MIX = {
        1: {"put": 40, "get": 30, "range": 15, "delete": 10, "status": 5},
        2: {"put": 25, "txn": 20, "count": 8, "get": 25, "range": 12, "delete": 7, "status": 3},
        3: {"put": 22, "txn": 16, "count": 7, "get": 23, "range": 12, "delete": 6, "status": 2, "lease": 12},
        4: {"put": 20, "txn": 14, "count": 6, "get": 20, "range": 10, "delete": 5, "status": 2, "lease": 10, "watch": 13},
        5: {"put": 19, "txn": 13, "count": 6, "get": 18, "range": 9, "delete": 5, "status": 2, "lease": 9, "watch": 12, "past": 6, "compact": 1},
        6: {"put": 18, "txn": 12, "count": 5, "get": 16, "range": 8, "delete": 5, "status": 2, "lease": 8, "watch": 11, "past": 5, "compact": 1,
            "lock": 9},
    }
    SIZES = {"small": 250, "large": 5000}  # Keys.
    GROUPS = 25
    LOCKS = ("north", "south", "east")
    KEPT = 500  # How many revisions compaction leaves.

    def setup(self):
        self.calls, self.names = [], []
        self.leases = {}  # id -> when it runs out or ran out
        self.replays = []
        self.counted = 0
        self.sections = dict.fromkeys(self.LOCKS, 0)  # How often somebody was alone behind a lock.
        self.spare = []  # Leases for locks that nobody uses at the moment.
        self.known = 0  # The latest revision seen.
        self.asked_compactions, self.compacted = [], 0
        self.clock_lock = threading.Lock()
        self.low = self.high = self.server.clock(advance_ms=0)
        self.clock_steps = [(0.0, self.low)]
        self.cursors = [Cursor({})] + [Cursor({"prefix": f"app/{group:02}/"}) for group in range(0, 6, 2)] + [Cursor({"key": COUNTER})]
        self.couples = ThreadPoolExecutor(16)
        self.followers = []
        self.history = None
        self.refused = []  # (what was refused, a function that says whether it happened all the same)
        if self.patient and self.checkpoint >= 4:
            self.followers = [Follower(self.server.url, args) for args in ({}, {"prefix": "app/0"}, {"start": "m"})]

    def size(self):
        return len(self.names)

    def new_name(self):
        with self.lock:
            number = len(self.names)
            self.names.append(f"app/{number % self.GROUPS:02}/{number:05}")
            return self.names[-1]

    def fill_one(self, chance):
        self.do("put", {"key": self.new_name(), "value": self.text(chance)})

    def fill(self, target, clients=16):
        """With transactions, once there are any: one key after the other would take several minutes for the large store."""
        if self.checkpoint < 2:
            return super().fill(target, clients)
        names = [self.new_name() for _ in range(target - self.size())]
        parts = [(names[at : at + 10], random.Random(self.random.random())) for at in range(0, len(names), 10)]
        with ThreadPoolExecutor(clients) as pool:
            return list(pool.map(lambda part: self.do("txn", {"success": [put_of(name, self.text(part[1])) for name in part[0]]}), parts))

    # Sending

    def text(self, chance):
        """A value that nobody else ever sends."""
        length = 2000 if chance.random() < 0.05 else chance.randint(0, 150)
        return f"{self.key()} {'x' * length}"

    def tick(self, step_ms):
        """Time only passes when somebody says so. Whoever reads `low` and `high` later knows between which times the platform's clock is."""
        with self.clock_lock:
            self.high += step_ms
            self.clock_steps.append((time.perf_counter(), self.high))
            self.low = self.server.clock(advance_ms=step_ms)
            expect(self.low == self.high, "the platform's clock is", self.low, "and not", self.high)

    def do(self, kind, args, keyed=True, others=()):
        """Send a request and record it. `others`: codes of errors that can be right."""
        method, path = PATHS[kind]
        options = {"json": args} if method == "POST" else {"params": args}
        if method == "POST" and keyed:
            options["headers"] = {"Idempotency-Key": self.key()}
        call = Call(kind, args, sent=time.perf_counter(), low=self.low)
        try:
            twice = self.patient and method == "POST" and keyed and int(options["headers"]["Idempotency-Key"].split("-")[-1]) % 8 == 0
            response = self.send_twice(method, path, options, call) if twice else self.exchange(method, path, options)
        except (Unknown, *WRONG):
            if method == "POST":
                with self.lock:
                    self.calls.append(call)
            raise
        call.answered, call.high = call.answered or time.perf_counter(), self.high
        call.status, call.body = response.status_code, response.json()
        code = call.body["error"]["code"] if call.status != 200 else None
        expect(code is None or code in others, method, path, args, call.status, response.text)
        with self.lock:
            self.calls.append(call)
            self.known = max(self.known, call.revision or 0)
            if code is None and "headers" in options and len(self.replays) < 400 and len(self.calls) % 5 == 0:
                self.replays.append((path, options, call.body))
        return call

    def send_twice(self, method, path, options, call):
        """The same request two times at once, as from a client that has lost patience. It takes effect once, and both get the same answer."""
        first, second = (self.couples.submit(lambda: (self.exchange(method, path, options), time.perf_counter())) for _ in range(2))
        (one, one_at), (other, other_at) = first.result(), second.result()
        if one.status_code == other.status_code == 200:
            expect(one.json() == other.json(), "the same request", path, options, "got two answers:", one.text, "and", other.text)
        # An error binds nothing, so the second one can succeed where the first did not.
        good, call.answered = (one, one_at) if one.status_code == 200 else (other, other_at)
        if one.status_code == other.status_code == 200:
            call.answered = min(one_at, other_at)
        return good

    def exchange(self, method, path, options):
        """As `answer`, but whatever comes that is no 5xx."""
        # With a service that has stopped answering for good, a minute for each request would take hours.
        end = time.time() + (60 if self.gave_up < 8 else 2)
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    return response
                facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                facts = f"{method} {path}: {type(error).__name__}"
            if not self.patient:
                raise ValueError(facts)
            if method == "POST" and "headers" not in options:
                raise Unknown(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer in time, at last {facts}")
            time.sleep(0.1)

    def is_keyed(self, chance):
        """In bad times some clients do without a key, and never learn whether a change that got no answer happened."""
        return not (self.patient and chance.random() < 0.2)

    def some(self, chance, count):
        """Keys of a request. In bad times most requests meet on four of them, so that they really get in each other's way."""
        hot = self.patient and chance.random() < 0.6
        return chance.sample(self.names[:4] if hot else self.names, count)

    # The kinds of requests

    def put(self, chance):
        name = self.some(chance, 1)[0] if chance.random() < 0.8 else f"new/{chance.randrange(400):03}"
        self.do("put", {"key": name, "value": self.text(chance)}, self.is_keyed(chance))

    def delete(self, chance):
        name = self.some(chance, 1)[0] if chance.random() < 0.5 else f"new/{chance.randrange(400):03}"
        self.do("delete", {"key": name}, self.is_keyed(chance))

    def get(self, chance):
        self.do("get", {"key": self.some(chance, 1)[0]}, others=("key_not_found",))

    def range(self, chance):
        if self.patient and chance.random() < 0.6:
            # Somewhere in the store a key comes or goes all the time. So a count from another moment than the keys is wrong soon.
            return self.do("range", {"limit": 50})
        if chance.random() < 0.7:
            return self.do("range", {"prefix": f"app/{chance.randrange(self.GROUPS):02}/", "limit": 50})
        start = chance.choice(self.names)
        return self.do("range", {"start": start, "end": "b", "limit": 100})

    def status(self, chance):
        self.do("status", {})

    def txn(self, chance):
        """Move something from one key to another and look at a third, if the first is as it was seen last."""
        first, second, third = self.some(chance, 3)
        seen = self.do("get", {"key": first}, others=("key_not_found",)).body.get("kv")
        comparison = compared(first, "mod_revision", seen["mod_revision"] if seen else 0)
        success = [put_of(first, self.text(chance)), {"op": "get", "key": first}, put_of(second, self.text(chance)), {"op": "get", "key": third}]
        if chance.random() < 0.3:
            success.append({"op": "delete", "key": third})
        failure = [{"op": "get", "key": first}, {"op": "get", "key": second}]
        self.do("txn", {"compare": [comparison], "success": success, "failure": failure}, self.is_keyed(chance))

    def count(self, chance):
        """Raise a number that all share by one: the change on which everybody wants the same key."""
        for _ in range(200):
            seen = self.do("get", {"key": COUNTER}, others=("key_not_found",)).body.get("kv")
            # The number is followed by a text of its own, as in every value.
            number = int(seen["value"].split()[0]) if seen else 0
            check = compared(COUNTER, "value", seen["value"]) if seen else compared(COUNTER, "exists", False)
            if self.do("txn", {"compare": [check], "success": [put_of(COUNTER, f"{number + 1} {self.key()}")]}).body["succeeded"]:
                with self.lock:
                    self.counted += 1
                return
        expect(False, "200 attempts to count up have failed")

    def grant(self, ttl_ms):
        call = self.do("grant", {"ttl_ms": ttl_ms})
        lease = call.body["lease"]
        with self.lock:
            expect(lease["id"] not in self.leases, "lease", lease["id"], "was granted twice")
            self.leases[lease["id"]] = lease["expires_at"]
        expect(call.low <= lease["granted_at"] <= call.high and lease["ttl_ms"] == ttl_ms, "a lease granted between", call.low, call.high, lease)
        expect(lease["expires_at"] == lease["granted_at"] + ttl_ms, "the end of", lease)
        return lease

    def with_lease(self, kind, args, lease):
        """A request that needs a lease. It is refused exactly if that has run out. Returns None then."""
        end = self.leases[lease]
        late = self.low >= end
        call = self.do(kind, args, others=("lease_not_found", "not_contending"))
        if call.status == 200:
            expect(not late, "lease", lease, "has run out and is still there:", call)
            return call
        expect(self.high >= end, "lease", lease, "is gone before its time:", call)
        return None

    def lease(self, chance):
        """A client that registers some keys, keeps them alive for a while, and signs off or just goes away."""
        self.tick(400 if self.patient else 100)
        lease = self.grant(chance.randint(8_000, 25_000))
        number = lease["id"]
        names = [f"member/{number:05}/{part}" for part in range(chance.randint(1, 3))]
        if chance.random() < 0.5:
            attached = self.with_lease("txn", {"success": [put_of(name, self.text(chance), lease=number) for name in names]}, number)
        else:
            attached = [self.with_lease("put", {"key": name, "value": self.text(chance), "lease": number}, number) for name in names][-1]
        if attached and chance.random() < 0.6:
            kept = self.with_lease("keepalive", {"lease": number}, number)
            if kept:
                shown = kept.body["lease"]
                expect(kept.low + lease["ttl_ms"] <= shown["expires_at"] <= kept.high + lease["ttl_ms"], "the end after a keepalive:", shown)
                self.leases[number] = shown["expires_at"]
        kind = chance.choice(["lease_get", "lease_keys"])
        shown = self.with_lease(kind, {"lease": number}, number)
        if shown and kind == "lease_get":
            expect(not differs(shown.body["lease"], {**lease, "keys": len(names), "expires_at": self.leases[number]}), "lease", shown.body)
        if chance.random() < 0.4:
            self.with_lease("revoke", {"lease": number}, number)

    def events(self, args, start):
        """Events from a revision on, or None if they were given up. Records the answer."""
        call = self.do("watch", {**args, "from": start}, others=("revision_compacted",))
        if call.status == 200:
            expect(start > self.compacted_before(call), "events of a compacted revision:", call)
            return call.body
        self.is_gone(start - 1, call)
        return None

    def watch(self, chance):
        cursor = chance.choice(self.cursors)
        if chance.random() < 0.8 and cursor.lock.acquire(blocking=False):
            try:
                body = self.events({**cursor.args, "limit": 100}, cursor.next)
                cursor.next = body["next"] if body else self.compacted + 1
            finally:
                cursor.lock.release()
        else:
            # Somebody who only wants to know what comes next.
            args = {} if chance.random() < 0.5 else {"prefix": f"app/{chance.randrange(self.GROUPS):02}/"}
            self.do("watch", {**args, "wait_ms": 500})

    # The past

    def compacted_before(self, call):
        """The latest compaction that somebody had been told of when a request was sent."""
        with self.lock:
            return max((one for one, answered in self.asked_compactions if answered is not None and answered < call.sent), default=0)

    def is_gone(self, revision, call):
        """Check the refusal of a request that needs everything after `revision`."""
        error = call.body["error"]
        with self.lock:
            asked = {one for one, _ in self.asked_compactions}
            self.compacted = max(self.compacted, error["compact_revision"])
        expect(error["compact_revision"] in asked, "nobody compacted", error)
        expect(revision < error["compact_revision"], "revision", revision, "is not gone:", error)

    def at(self, kind, args, revision):
        call = self.do(kind, {**args, "revision": revision}, others=("key_not_found", "revision_compacted"))
        if call.status == 410:
            self.is_gone(revision, call)
            return
        expect(revision >= self.compacted_before(call), "revision", revision, "was compacted and is shown")
        expect(call.revision == revision, "asked for revision", revision, "and got", call.revision)

    def past(self, chance):
        """Read a range page by page as it was with the first page, and look a key up some revisions ago."""
        args = {"prefix": "app/0", "limit": 30}
        first = self.do("range", args).body
        if first["next"]:
            self.at("range", {**args, "after": first["next"]}, first["revision"])
        revision = max(1, self.compacted, first["revision"] - chance.randrange(self.KEPT))
        self.at("get", {"key": chance.choice(self.names)}, revision)

    def compact(self, chance):
        revision = self.known - self.KEPT
        if revision <= self.compacted:
            return self.status(chance)
        asked = [revision, None]
        with self.lock:
            self.asked_compactions.append(asked)
        call = self.do("compact", {"revision": revision}, others=("revision_compacted",))
        if call.status == 410:
            return self.is_gone(revision - 1, call)
        with self.lock:
            asked[1] = call.answered
            self.compacted = max(self.compacted, revision)
        return None

    # Locks

    def lock_flow(self, name, lease, chance):
        place = self.with_lease("acquire", {"name": name, "lease": lease}, lease)
        end = time.time() + 60
        while place and not place.body["lock"]["held"]:
            expect(time.time() < end, "lock", name, "was not passed on for 60 s:", place.body)
            place = self.with_lease("lock_wait", {"name": name, "lease": lease, "wait_ms": 3000}, lease)
        if not place:
            return
        # Nobody else is here now, so a number can be raised without comparing it. Half of the clients trust in that alone.
        key = f"behind/{name}"
        seen = self.do("get", {"key": key}, others=("key_not_found",)).body.get("kv")
        change = {"key": key, "value": f"{int(seen['value'].split()[0]) + 1 if seen else 1} {self.key()}"}
        if chance.random() < 0.5:
            self.do("put", change)
        else:
            fence = compared(place.body["lock"]["key"], "create_revision", place.body["lock"]["token"])
            fenced = self.do("txn", {"compare": [fence], "success": [{"op": "put", **change}]})
            expect(fenced.body["succeeded"], "the holder of", name, "was refused:", place.body)
        with self.lock:
            self.sections[name] += 1
        if chance.random() < 0.3:
            self.do("lock_get", {"name": name})
        self.do("release", {"name": name, "lease": lease})

    def lock_kind(self, chance):
        # With a lease from before, as a client has that uses several locks. Taken just now, leases would stand in the queue in the order of their numbers,
        # and a lock that belongs to the lowest number instead of the first in the queue would look right. The first clients take two, for the stock.
        new = [self.grant(3_600_000)["id"] for _ in range(1 if len(self.spare) >= 6 else 2)]
        with self.lock:
            self.spare += new
            lease = self.spare.pop(chance.randrange(len(self.spare)))
        self.lock_flow(chance.choice(self.LOCKS), lease, chance)
        self.do("revoke", {"lease": lease})

    def send(self, request):
        # `lock` is taken: the harness keeps its mutex there.
        kind, chance = request
        return super().send(("lock_kind" if kind == "lock" else kind, chance))

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take the reason away. Says whether it was refused; without an answer nothing is known.

        Checkpoint 1 refuses no change because of what is in the store, so the part does not apply there. The harness has no way to be told that."""
        expect(self.checkpoint >= 2, "NOT APPLICABLE: checkpoint 1 refuses no change because of what is in the store")
        kinds = [self.refuse_comparison] if self.checkpoint == 2 else [self.refuse_lease]
        if self.checkpoint >= 5:
            kinds.append(self.refuse_compaction)
        if self.checkpoint >= 6:
            kinds = [self.refuse_lock, *kinds]
        for since, later in ((7, self.refuse_proclamation), (10, self.refuse_quota), (11, self.refuse_tenant), (14, self.refuse_session)):
            if self.checkpoint >= since:
                kinds.append(later)
        self.do("status", {})  # Wait until the service is back.
        kind, args, status, take_away, happened = kinds[number % len(kinds)](number)
        path = PATHS[kind][1] if kind in PATHS else kind
        options = {"json": args}
        if number % 2:
            options["headers"] = {"Idempotency-Key": self.key()}
        about_to_refuse()
        try:
            response = self.http.post(path, **options)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code == status and not response.json().get("succeeded"), "not refused:", kind, args, response.status_code, response.text)
        self.refused.append((f"{kind} {args}", happened))
        take_away()
        return True

    def shows(self, key):
        """A key as it is now, or None."""
        return self.do("get", {"key": key}, others=("key_not_found",)).body.get("kv")

    def refuse_comparison(self, number):
        """A transaction that is only to happen if a key exists. That is a 200, but its client is told that it did not happen."""
        key = f"refused/{number}"
        args = {"compare": [compared(f"{key}/there", "exists", True)], "success": [put_of(key, "all the same")]}
        return "txn", args, 200, lambda: self.do("put", {"key": f"{key}/there", "value": "now"}), lambda: self.shows(key)

    def refuse_lease(self, number):
        """A key is to be attached to a lease that does not exist yet. The next one granted has its number, and belongs to somebody else."""
        lease, key = self.grant(3_600_000)["id"] + 1, f"refused/{number}"
        return "put", {"key": key, "value": "all the same", "lease": lease}, 404, lambda: self.grant(3_600_000), lambda: self.shows(key)

    AHEAD = 15  # Revisions. More than there are refusals in the part, each of which can come true once in a defective version.

    def refuse_compaction(self, number):
        """The past before a revision that the store has not reached is to be given up. Some changes later it has. Not just one change later: in a defective
        version a change of the step before can be delivered again right here and make that revision, and then the compaction is rightly accepted."""
        revision = self.do("status", {}).body["revision"] + self.AHEAD

        def reach():
            for _ in range(self.AHEAD):
                self.do("put", {"key": "refused/next", "value": self.key()})

        def happened():
            return self.do("status", {}).body["compact_revision"] >= revision

        return "compact", {"revision": revision}, 409, reach, happened

    def refuse_lock(self, number):
        """A lock is refused because the key has another use. If it is taken later, it is held by somebody who does not know, and all others wait."""
        lease, name = self.grant(3_600_000)["id"], f"refused-{number}"
        key = f"locks/{name}/{lease}"
        self.do("put", {"key": key, "value": "in use"})
        return "acquire", {"name": name, "lease": lease}, 409, lambda: self.do("delete", {"key": key}), lambda: self.shows(key)

    # Refusals of the checkpoints after 6. `History` knows nothing of their requests, so they are not recorded.

    def tell(self, path, body):
        return self.answer("POST", path, 200, json=body, headers={"Idempotency-Key": self.key()})

    def refuse_proclamation(self, number):
        """Somebody who does not lead yet proclaims something."""
        name = f"refused-{number}"
        first, second = (self.grant(3_600_000)["id"] for _ in range(2))
        for lease in (first, second):
            self.tell("/elections/campaign", {"name": name, "lease": lease, "value": "at first"})

        def happened():
            return self.answer("GET", "/elections/leader", 200, params={"name": name})["leader"]["value"] != "at first"

        args = {"name": name, "lease": second, "value": "all the same"}
        return "/elections/proclaim", args, 409, lambda: self.tell("/elections/resign", {"name": name, "lease": first}), happened

    def refuse_quota(self, number):
        """A value is longer than allowed, and later there is no quota any more. Nothing else here is that long."""
        key = f"refused/{number}"
        self.tell("/quota/set", {"max_value_bytes": 5000})
        return "put", {"key": key, "value": "x" * 5001}, 409, lambda: self.tell("/quota/set", {}), lambda: self.shows(key)

    def refuse_tenant(self, number):
        """A change in a tenant that somebody creates only later, and who expects it to be empty."""
        base = f"/tenants/refused-{number}"

        def happened():
            return self.exchange("GET", f"{base}/kv/get", {"params": {"key": "a"}}).status_code == 200

        return f"{base}/kv/put", {"key": "a", "value": ""}, 404, lambda: self.tell("/tenants/create", {"tenant": f"refused-{number}"}), happened

    def refuse_session(self, number):
        """A session is full, and then one of its leases ends."""
        session = self.tell("/sessions/open", {"ttl_ms": 3_600_000})["session"]["id"]
        args = {"ttl_ms": 3_600_000, "session": session}
        leases = [self.tell("/leases/grant", args)["lease"]["id"] for _ in range(16)]

        def happened():
            return len(self.answer("GET", "/sessions/get", 200, params={"session": session})["session"]["leases"]) != 15

        return "/leases/grant", args, 409, lambda: self.tell("/leases/revoke", {"lease": leases[0]}), happened

    def audit_refusals(self):
        undone = [what for what, happened in self.refused if happened()]
        expect(not undone, f"{len(undone)} of {len(self.refused)} refused changes happened later:", *undone[:4])

    # When it is quiet

    def audits(self):
        found = [("repeated requests get the same answer", self.audit_replays),
                 ("every confirmed change happened once, and nothing else", lambda: self.audit("changes")),
                 ("every answer was true at one moment", lambda: self.audit("answers", "moments"))]
        if self.checkpoint >= 2:
            found.append(("what all count is counted once each", self.audit_counters))
        if self.checkpoint >= 3:
            found.append(("leases end at their time with all their keys", self.audit_leases))
        if self.checkpoint >= 4:
            found.append(("events are complete, for everybody who asks", lambda: self.audit("events")))
        if self.followers:
            found.append(("streams miss nothing and repeat nothing", self.audit_streams))
        if self.checkpoint >= 6:
            found.append(("a lock has one holder", lambda: self.audit("locks")))
        return found

    def judged(self):
        """Read everything there is, let all leases run out, read everything again, and judge all of it together with what was recorded."""
        if self.history is None:
            self.read_all()
            if self.leases:
                self.tick(max(0, max(self.leases.values()) - self.high))
                self.read_all()
            if self.checkpoint >= 4:
                self.read_log()
            # Within a checkpoint in good times, those who wait are answered in time.
            self.history = History(self.checkpoint, self.calls, self.leases, self.clock_steps, prompt=not self.patient)
        return self.history

    def read_all(self):
        after = {}
        while "after" not in after or after["after"] is not None:
            page = self.do("range", {"limit": 100, **after}).body
            after = {"after": page["next"]}
        self.do("status", {})

    def read_log(self):
        following = self.compacted + 1
        while True:
            body = self.events({}, following)
            expect(body is not None, "events after the last compaction are gone")
            following = body["next"]
            if following > body["revision"]:
                return

    def audit(self, *areas):
        problems = [problem for area in areas for problem in self.judged().problems[area]]
        expect(not problems, len(problems), "problems:", *problems[:2])

    def audit_replays(self):
        for path, options, body in self.replays:
            again = self.exchange("POST", path, options)
            expect((again.status_code, again.json()) == (200, body), "replay of", path, options, "gives", again.status_code, again.text, "not", body)
            other = self.exchange("POST", path, {**options, "json": {**options["json"], "more": 1}})
            expect(other.status_code == 409, "another body under the key of", path, options, "gives", other.status_code, other.text)

    def number_at(self, key):
        kv = self.do("get", {"key": key}, others=("key_not_found",)).body.get("kv")
        return int(kv["value"].split()[0]) if kv else 0

    def audit_counters(self):
        found, wanted = {COUNTER: self.number_at(COUNTER)}, {COUNTER: self.counted}
        if self.checkpoint >= 6:
            found |= {name: self.number_at(f"behind/{name}") for name in self.LOCKS}
            wanted |= self.sections
        expect(found == wanted, "counted", found, "and confirmed", wanted)

    def audit_leases(self):
        self.audit("leases")
        listed = self.do("lease_list", {"limit": 100}).body
        expect((listed["count"], listed["leases"]) == (0, []), "leases that have run out are listed:", listed)
        expect(self.do("status", {}).body["leases"] == 0, "/status counts leases that have run out")
        expect(self.gave_up or sorted(self.leases) == list(range(1, len(self.leases) + 1)), "leases are not numbered without gaps")

    def audit_streams(self):
        history, facts = self.judged(), []
        for follower in self.followers:
            own = [event for events in history.events.values() for event in events if matches(follower.args, event["key"])]
            follower.catch_up(max((event["revision"] for event in own), default=0))
            wanted = [event for event in own if event["revision"] >= follower.start_at]
            wrong = differs(sorted(follower.events, key=lambda event: event["revision"]), sorted(wanted, key=lambda event: event["revision"]), "the stream")
            facts += [f"{follower.args}: {fault}" for fault in (*follower.faults, *([wrong] if wrong else []))]
        expect(not facts, *facts[:3])


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones, and the clock forward and back.

    Left out, because the specification leaves it open or the harness cannot compare it: streams, parameters given twice, a member twice in one object,
    and setting the clock back before a request has seen what had run out by then (whether a lease has ended in between is a matter of the 2 seconds
    that the end may take). `next` is only compared as there or not there; the harness does that for all tasks."""

    KEYS = ["a", "b", "app/x", "app/y", "app/ü", "app0", "日", "k" * 256]
    ODD_KEYS = ["", "k" * 257, "ü" * 129, 5, None, True, ["a"]]
    VALUES = ["", "x", "9", "10", "ä", "v" * 8192]
    ODD_VALUES = ["v" * 8193, "ä" * 4097, 5, None, {}, False]
    NAMES = ["m", "A.b_c-9", "n" * 64]
    ODD_NAMES = ["", "a/b", "n" * 65, "ü", "a b", 5, None]
    TARGETS = ["version", "create_revision", "mod_revision", "value", "exists"]
    MOST = 2**53 - 1
    START = 1_800_000_000_000

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.sent = []  # (path, body) of changes, to send them again
        self.queue = []  # steps that come next, whatever is drawn
        self.revision = self.compacted = self.granted = 0
        self.ends = {}  # lease -> when it runs out
        self.time = self.START
        self.filled = 0
        self.contending = []  # (name, lease) that acquired a lock some time
        kinds = {"put": 22, "delete": 7, "get": 8, "range": 12, "status": 2, "odd": 3, "again": 9, "clock": 5}
        if checkpoint >= 2:
            kinds["txn"] = 20
        if checkpoint >= 3:
            kinds |= {"grant": 6, "use_lease": 7, "read_lease": 9, "fill": 0.4}
        if checkpoint >= 4:
            kinds["watch"] = 14
        if checkpoint >= 5:
            kinds["compact"] = 3
        if checkpoint >= 6:
            kinds |= {"contend": 12, "read_lock": 9, "crowd": 0.1}
        self.kinds = kinds

    def step(self, chance):
        if self.queue:
            return self.queue.pop(0)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {name: value for name, value in body["error"].items() if name != "message"}}
        return body

    def learn(self, step, status, body):
        shown = body.get("error", body) if isinstance(body, dict) else {}
        if "revision" not in step["options"].get("params", {}):
            self.revision = max(self.revision, shown.get("revision") or 0)
        self.compacted = max(self.compacted, shown.get("compact_revision") or 0)
        if status == 200 and "lease" in body:
            self.granted = max(self.granted, body["lease"]["id"])
            self.ends[body["lease"]["id"]] = body["lease"]["expires_at"]
        if status == 200 and "lock" in body:
            self.contending.append((body["lock"]["name"], body["lock"]["lease"]))

    # Parts of requests

    def change(self, chance, path, body):
        options = {"json": body}
        self.sent.append((path, body))
        if chance.random() < 0.4:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 12)}"}
        return {"method": "POST", "path": path, "options": options}

    def read(self, path, params):
        params = {name: value for name, value in params.items() if value is not None}
        filters = {name: value for name, value in params.items() if name not in ("after", "limit", "revision")}
        return {"method": "GET", "path": path, "options": {"params": params}, "list": path + json.dumps(filters)}

    def spoil(self, chance, body, odd, share=0.08):
        """Now and then one member is wrong or missing, or there is one more."""
        if chance.random() < share:
            name = chance.choice(list(odd))
            body[name] = chance.choice(odd[name])
        elif chance.random() < share / 2:
            body.pop(chance.choice(list(body)))
        elif chance.random() < share / 2:
            body["more"] = chance.choice([1, None, {"key": 5}])
        return body

    def key(self, chance):
        keys = self.KEYS
        if self.checkpoint >= 3 and chance.random() < 0.15:
            keys = [f"locks/m/{number}" for number in (1, 2, self.granted, self.granted + 1)] + ["locks/m/01", "locks/m/x", "locks/m/1/a", "locks/m"]
        return chance.choice(keys)

    def lease_id(self, chance):
        alive = [number for number, end in self.ends.items() if end > self.time] or [1]
        return chance.choice(alive[-6:]) if chance.random() < 0.85 else chance.choice([*self.ends, 1, self.granted + 1, self.MOST])

    ODD_LEASES = [0, -1, 2**53, 1.0, "1", None, True, 10**30]

    def put_fields(self, chance):
        body = {"key": self.key(chance), "value": chance.choice(self.VALUES if chance.random() < 0.9 else self.VALUES[-1:])}
        if self.checkpoint >= 3 and chance.random() < 0.45:
            body["lease"] = self.lease_id(chance)
        return body

    def odd_put(self):
        return {"key": self.ODD_KEYS, "value": self.ODD_VALUES, **({"lease": self.ODD_LEASES} if self.checkpoint >= 3 else {})}

    def number(self, chance, last):
        """A parameter that is a number up to `last`, often right at the border."""
        right = [str(chance.randint(1, max(1, last))), str(max(1, last)), str(last + 1)]
        return chance.choice(right) if chance.random() < 0.9 else chance.choice(["0", "01", "-1", "1.0", "x", "", "+1", str(self.MOST), str(self.MOST + 1), "9" * 30])

    def limit(self, chance, most=100):
        return chance.choice([None, None, "1", "2", "3", str(most)]) if chance.random() < 0.9 else chance.choice(["0", str(most + 1), "x", "01", ""])

    def scope(self, chance):
        """The parameters of a range."""
        some = [None, "", "a", "app/", "app0", "b", "日", "locks/", "k" * 256, "k" * 257]
        kind = chance.random()
        if kind < 0.3:
            return {}
        if kind < 0.6:
            return {"prefix": chance.choice(some[1:])}
        if kind < 0.97:
            return {"start": chance.choice(some), "end": chance.choice(some)}
        return {"prefix": "a", "start": chance.choice(some), "end": chance.choice(some)}

    # One function for each kind of step

    def put(self, chance):
        return self.change(chance, "/kv/put", self.spoil(chance, self.put_fields(chance), self.odd_put()))

    def delete(self, chance):
        return self.change(chance, "/kv/delete", self.spoil(chance, {"key": self.key(chance)}, {"key": self.ODD_KEYS}))

    def at(self, chance, share=0.45):
        if self.checkpoint < 5 or chance.random() > share:
            return None
        near = [self.compacted - 1, self.compacted, self.compacted + 1]
        return self.number(chance, self.revision) if chance.random() < 0.7 else str(max(1, chance.choice(near)))

    def get(self, chance):
        key = self.key(chance) if chance.random() < 0.95 else chance.choice([None, "", "k" * 257])
        return self.read("/kv/get", {"key": key, "revision": self.at(chance)})

    def range(self, chance):
        after = chance.choice([None, "NEXT", "NEXT", self.key(chance), "", "k" * 257])
        return self.read("/kv/range", {**self.scope(chance), "limit": self.limit(chance), "after": after, "revision": self.at(chance)})

    def status(self, chance):
        return self.read("/status", {})

    def odd(self, chance):
        path = chance.choice(["/kv/put", "/kv/delete", *(["/kv/txn"] if self.checkpoint >= 2 else [])])
        content = chance.choice(["", "{", "[]", "5", "null", '"x"', '{"key": "a",}', '{"key": "a", "value": "x"} x'])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "GET", "path": path, "options": {}},
            {"method": chance.choice(["POST", "PUT", "DELETE"]), "path": chance.choice(["/kv/get", "/kv/range", "/status"]), "options": {}},
            {"method": "GET", "path": chance.choice(["/", "/kv", "/kv/put/x", "/nope"]), "options": {}},
        ])

    def again(self, chance):
        """An earlier body once more under a key that may be bound, perhaps with its members in another order."""
        if not self.sent:
            return self.put(chance)
        path, body = chance.choice(self.sent[-25:])
        if chance.random() < 0.15:
            body = dict(chance.sample(list(body.items()), len(body)))
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 12)}"}}}

    def clock(self, chance):
        """Forward to a border, or back. A request that sees the new time comes right after it."""
        ends = [end for end in self.ends.values() if end >= self.time]
        if chance.random() < 0.2:
            return {"clock": {"set_ms": self.time - chance.choice([1, 1000, 3_600_000])}}
        if ends and chance.random() < 0.6:
            now = chance.choice(sorted(ends)[:3]) + chance.choice([-1, 0, 0, 1])
        else:
            now = self.time + chance.choice([1, 500, 1000, 5000])
        self.time = max(self.time, now)
        self.queue.append(self.status(chance))
        return {"clock": {"set_ms": self.time}}

    def comparison(self, chance):
        target = chance.choice(self.TARGETS)
        value = {"value": chance.choice(self.VALUES), "exists": chance.choice([True, False]), "version": chance.choice([0, 1, 2, 3])}.get(
            target, chance.choice([0, 1, self.revision, max(0, self.revision - 1), self.MOST]))
        one = compared(self.key(chance), target, value, "eq" if target == "exists" else chance.choice(["eq", "ne", "lt", "gt"]))
        return self.spoil(chance, one, {"key": self.ODD_KEYS, "target": ["Version", "lease", 1, None], "op": ["ge", "", 1, None, "ne"],
                                        "value": [-1, 1.0, None, 2**53, True, "v" * 8193, 3]}, 0.03)

    def operation(self, chance):
        kind = chance.choice(["put", "put", "delete", "get", "get"])
        fields = self.put_fields(chance) if kind == "put" else {"key": self.key(chance)}
        return self.spoil(chance, {"op": kind, **fields}, {"op": ["range", "Put", 1, None], **self.odd_put()}, 0.02)

    def operations(self, chance):
        """Mostly without two changes of one key, which are not allowed."""
        operations, changed = [], set()
        for _ in range(chance.choice([0, 1, 2, 3, 6])):
            one = self.operation(chance)
            if one.get("op") == "get" or str(one.get("key")) not in changed or chance.random() < 0.03:
                operations.append(one)
                changed |= {str(one.get("key"))} if one.get("op") != "get" else set()
        return operations

    def txn(self, chance):
        body = {"compare": [self.comparison(chance) for _ in range(chance.choice([0, 1, 1, 2]))], "success": self.operations(chance),
                "failure": self.operations(chance)}
        if chance.random() < 0.05:
            many = [{"op": "get", "key": "a"}] * chance.choice([32, 33])
            body[chance.choice(["success", "failure"])] = many
        return self.change(chance, "/kv/txn", self.spoil(chance, body, dict.fromkeys(body, [None, {}, "x", [5], [None]]), 0.06))

    def grant(self, chance):
        ttl = chance.choice([1000, 1001, 5000, 5000, 60_000, 86_400_000])
        return self.change(chance, "/leases/grant", self.spoil(chance, {"ttl_ms": ttl}, {"ttl_ms": [999, 86_400_001, 1000.0, "5000", None, -1]}))

    def use_lease(self, chance):
        path = chance.choice(["/leases/keepalive", "/leases/keepalive", "/leases/revoke"])
        return self.change(chance, path, self.spoil(chance, {"lease": self.lease_id(chance)}, {"lease": self.ODD_LEASES}))

    def read_lease(self, chance):
        kind = chance.choice(["get", "keys", "list"])
        after = chance.choice([None, None, "NEXT", "NEXT", "0", str(self.granted), "x"] if kind == "list" else [None, "NEXT", "NEXT", "app/", ""])
        page = {"limit": self.limit(chance), "after": after}
        lease = self.lease_id(chance) if chance.random() < 0.93 else chance.choice([None, "0", "01", "x", str(2**53)])
        return self.read(f"/leases/{kind}", page if kind == "list" else {"lease": lease, **(page if kind == "keys" else {})})

    def fill(self, chance):
        """Fill a lease up to its limit of 500 keys and one beyond."""
        self.filled += 1
        lease = self.granted + 1
        names = [f"full/{self.filled}/{number:03}" for number in range(501)]
        self.queue = [{"method": "POST", "path": "/kv/txn", "options": {"json": {"success": [put_of(name, "", lease=lease) for name in names[at : at + 32]]}}}
                      for at in range(0, 480, 32)]
        self.queue += [{"method": "POST", "path": "/kv/txn", "options": {"json": {"success": [put_of(name, "", lease=lease) for name in part]}}}
                       for part in (names[480:501], names[480:500], names[490:501], names[490:500])]
        self.queue += [{"method": "POST", "path": "/kv/put", "options": {"json": {"key": names[500], "value": "", "lease": lease}}},
                       self.read("/leases/get", {"lease": lease}),
                       {"method": "POST", "path": "/leases/revoke", "options": {"json": {"lease": lease}}}, self.status(chance)]
        return {"method": "POST", "path": "/leases/grant", "options": {"json": {"ttl_ms": 86_400_000}}}

    def watch(self, chance):
        scope = {"key": self.key(chance)} if chance.random() < 0.35 else self.scope(chance)
        if chance.random() < 0.03:
            scope |= {"key": chance.choice(["a", ""]), "prefix": ""}
        start = chance.choice([None, *[self.number(chance, self.revision)] * 5])
        if self.checkpoint >= 5 and chance.random() < 0.2:
            start = str(max(1, self.compacted + chance.choice([0, 1])))
        wait = chance.choice([None, None, None, "0", "1", "30"]) if chance.random() < 0.95 else chance.choice(["5001", "x", "-1"])
        return self.read("/watch", {**scope, "from": start, "limit": self.limit(chance), "wait_ms": wait})

    def compact(self, chance):
        near = [self.revision, self.revision + 1, self.compacted, self.compacted + 1, max(1, self.revision - 5), max(1, self.revision - 20)]
        return self.change(chance, "/kv/compact", self.spoil(chance, {"revision": max(1, chance.choice(near))}, {"revision": self.ODD_LEASES}))

    # Locks

    def contender(self, chance, known=0.0):
        """A lock and a lease; with the chance `known` a pair that did contend."""
        if self.contending and chance.random() < known:
            name, lease = chance.choice(self.contending[-6:])
            return {"name": name, "lease": lease}
        return {"name": chance.choice(["m", "m", *self.NAMES]), "lease": self.lease_id(chance)}

    def contend(self, chance):
        path = chance.choice(["/locks/acquire", "/locks/acquire", "/locks/release"])
        body = self.contender(chance, 0.6 if path == "/locks/release" else 0.1)
        step = self.change(chance, path, self.spoil(chance, body, {"name": self.ODD_NAMES, "lease": self.ODD_LEASES}))
        if path == "/locks/acquire" and chance.random() < 0.08:
            # The key of the lease is there already, and means something else.
            self.queue.append(step)
            return self.change(chance, "/kv/put", {"key": f"locks/{body.get('name')}/{body.get('lease')}", "value": "mine"})
        return step

    def read_lock(self, chance):
        params = self.contender(chance, 0.7)
        if chance.random() < 0.06:
            params[chance.choice(list(params))] = chance.choice([None, "", "a/b", "0"])
        if chance.random() < 0.5:
            return self.read("/locks/get", {"name": params["name"]})
        return self.read("/locks/wait", {**params, "wait_ms": chance.choice([None, None, "0", "1", "30", "5001"])})

    def crowd(self, chance):
        """Put 1000 keys below a lock and one more: up to there it can be used."""
        names = [f"locks/crowd/x{number:04}" for number in range(1001)]
        look = self.read("/locks/get", {"name": "crowd"})
        self.queue = [{"method": "POST", "path": "/kv/txn", "options": {"json": {"success": [put_of(name, "") for name in names[at : min(1000, at + 32)]]}}}
                      for at in range(32, 1000, 32)]
        self.queue += [look, {"method": "POST", "path": "/kv/put", "options": {"json": {"key": names[1000], "value": ""}}}, look]
        return {"method": "POST", "path": "/kv/txn", "options": {"json": {"success": [put_of(name, "") for name in names[:32]]}}}


class Journey(BaseJourney):
    """One store over all versions. `store` is a model of it. Time only passes when the journey says so, and changes that run side by side are sorted by
    their revisions afterwards, so the model knows every answer in advance."""

    FIRST_CHANGES, LATER_CHANGES = 1500, 150
    KEYS = 600
    MANY = 300  # Leases, more than the platform reads at once.
    CROWD = 90  # Contenders for one lock, and keys of one lease: more than one commit holds.
    DAY, WHILE_REPLACED, SOON = 86_400_000, 30_000, 600_000  # How long leases last.
    IN_TIME_S = 2.0 + 1.0  # What the specification allows those who wait, and something for a slow machine.
    SPECIAL = {"special/ünï/日本": "wert ✓", "special/empty": "", "special/" + "k" * 248: "long key", "special/large": "v" * 8192,
               "special/with space&=%?#": "a+b"}

    def __init__(self, server):
        super().__init__(server)
        self.store = Store(1)
        self.events = {}  # revision -> its events, as far as a version from 4 on can know them
        self.leases = {}  # id -> as last seen, those that have not ended
        self.granted = 0
        self.roles = {}  # (version, name) -> id of a lease
        self.bound = []  # (path, key, body, answer)
        self.fresh = []  # calls that the model has not seen yet
        self.borders = []  # the revision at which each version took over
        self.now = 0  # the current time of the service
        self.resumed = 0  # the version for which the platform's clock has been put right
        self.used = 0  # the last version that clients worked with
        self.cursor = 1
        self.followed = []  # what a client saw that went on watching all the time
        self.compacted = 0
        self.pasts = {}  # revision -> the store as it was then
        self.unlogged = range(0)  # revisions made while a version without events could still serve
        self.mutex, self.watching = threading.Lock(), threading.Lock()

    # Sending

    def send(self, kind, args, status=200, key=None):
        method, path = PATHS[kind]
        options = {"json": args} if method == "POST" else {"params": args}
        if key:
            options["headers"] = {"Idempotency-Key": key}
        end = time.time() + 40
        while True:
            # A 5xx is only right while something is going on. Then clients ask again, with the same key.
            try:
                response = self.http.request(method, path, **options)
                facts = f"{response.status_code} {response.text[:300]}"
                if response.status_code < 500:
                    break
            except httpx.TransportError as error:
                facts = type(error).__name__
            expect(self.patient and time.time() < end, method, path, args, "got", facts)
            time.sleep(0.1)
        expect(response.status_code == status, method, path, args, "got", facts)
        return response.json()

    patient = False

    def read(self, kind, args=None, status=200):
        """The answer to a request that changes nothing, compared with the model."""
        body = self.send(kind, args or {}, status)
        wrong = differs(body, self.store.show(Call(kind, args or {}, body=body)), f"{kind} {args or ''}")
        expect(not wrong, wrong)
        return body

    def change(self, kind, args, key=None, learn=True):
        body = self.send(kind, args, key=key)
        with self.mutex:
            self.fresh.append(Call(kind, args, answered=1.0, status=200, body=body))
            if key:
                self.bound.append((PATHS[kind][1], key, args, body))
        if learn:
            self.learn()
        return body

    def learn(self):
        """Carry out in the model what clients did, in the order of the revisions, and compare the answers."""
        with self.mutex:
            calls, self.fresh = self.fresh, []
            for call in sorted(calls, key=lambda call: (call.revision, not call.made_revision())):
                if call.kind in ("grant", "keepalive"):
                    lease = {name: value for name, value in call.body["lease"].items() if name != "keys"}
                    expect(lease["expires_at"] == self.now + lease["ttl_ms"], call, "at", self.now, "gives", lease)
                    self.leases[lease["id"]] = lease
                    continue
                expected, changes = self.store.carry_out(call, self.now)
                wrong = differs(call.body, expected, str(call))
                expect(not wrong, wrong)
                if changes:
                    self.record(changes, self.now)
                if call.kind == "revoke":
                    self.leases.pop(call.args["lease"])

    def record(self, changes, at):
        events = self.store.make(changes, at)
        self.events[self.store.revision] = events

    def side_by_side(self, calls):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda call: self.change(*call, learn=False), calls))
        self.learn()

    # Time

    def lead_clock(self, now):
        """Put the platform's clock forward. What runs out by then ends in the model."""
        self.server.clock(set_ms=now)
        self.now = max(self.now, now)
        for lease in sorted(self.leases.values(), key=lambda lease: (lease["expires_at"], lease["id"])):
            if lease["expires_at"] <= self.now:
                del self.leases[lease["id"]]
                if keys := sorted(self.store.attached[lease["id"]]):
                    self.record([(key, None) for key in keys], lease["expires_at"])

    def resume(self):
        """The platform's clock begins at the same time whenever it is started. Lead it to a minute after the version before was stopped: time has passed
        meanwhile, and some leases have run out."""
        with self.mutex:
            if self.resumed == self.version:
                return
            self.resumed = self.version
            self.pass_by()
            self.lead_clock((self.now or self.server.clock(advance_ms=0)) + 60_000)

    def pass_by(self):
        """What a version changes about things from before, by taking over the store."""
        self.borders.append(self.store.revision)
        if self.version >= 3 and not self.store.has_leases:
            for key, kv in list(self.store.kvs.items()):
                self.store.kvs[key] = {**kv, "lease": None}
            self.store.has_leases = True
        if self.version == 4:
            self.events = self.shown_by_keys(range(1, self.store.revision + 1))

    def shown_by_keys(self, revisions):
        """The events that the keys still tell of."""
        events = {}
        for key in self.store.keys:
            kv = self.store.kvs[key]
            if (revision := kv["mod_revision"]) in revisions:
                events.setdefault(revision, []).append({"revision": revision, "type": "put", "key": key, "at": kv["updated_at"], "kv": kv})
        return events

    # Using a version

    def use(self, version):
        self.version = self.used = version
        self.resume()
        first = not self.store.revision
        if first:
            for number, (key, value) in enumerate(self.SPECIAL.items()):
                self.change("put", {"key": key, "value": value}, f"special-{number}")
        count = self.FIRST_CHANGES if first else self.LATER_CHANGES
        for part in range(3):
            self.side_by_side(self.some_change(version, number) for number in range(part * count // 3, (part + 1) * count // 3))
            self.lead_clock(self.now + 1000)
        for key in (f"again/{version}", f"gone/{version}"):
            self.change("put", {"key": key, "value": "first"})
            self.change("delete", {"key": key}, f"delete-{key}")
        self.change("put", {"key": f"again/{version}", "value": "second"})
        self.change("delete", {"key": "never/there"}, f"delete-nothing-{version}")
        if version >= 2:
            self.use_transactions(version)
        if version >= 3:
            self.use_leases(version)
        if version >= 4:
            self.follow()
        if version >= 5:
            # The last thing: what it leaves to be cleared away is there when the next version comes.
            self.compact(self.compacted + (self.store.revision - self.compacted) // 5)

    def some_change(self, version, number):
        key = f"base/{number * 7 % self.KEYS:04}" if number % 5 else f"v{version}/{number:04}"
        idempotency_key = f"v{version}-{number}" if number % 6 == 0 else None
        if number % 11 == 10:
            return "delete", {"key": f"base/{number * 3 % self.KEYS:04}"}, idempotency_key
        return "put", {"key": key, "value": f"{version}-{number} {'x' * (number * 13 % 200)}"}, idempotency_key

    def use_transactions(self, version):
        # In another order than that of the keys, and more than one commit of the platform holds.
        wide = [put_of(f"wide/{number * 13 % 32:02}/{version}", f"{version} {number}") for number in range(32)]
        self.change("txn", {"success": wide}, f"wide-{version}")
        again = [*wide[:20], {"op": "delete", "key": "wide/31/2"}, {"op": "get", "key": wide[0]["key"]}]
        self.change("txn", {"compare": [compared(wide[3]["key"], "version", 1)], "success": again}, f"again-{version}")
        failing = {"compare": [compared("special/empty", "exists", False)], "success": wide, "failure": [{"op": "get", "key": "special/large"}]}
        self.change("txn", failing, f"failing-{version}")

    def grant(self, version, role, ttl_ms, names=()):
        body = self.change("grant", {"ttl_ms": ttl_ms}, f"grant-{version}-{role}")
        self.granted += 1
        lease = body["lease"]["id"]
        expect(lease == self.granted, "lease", lease, "was granted after", self.granted - 1)
        self.roles[version, role] = lease
        for name in names:
            self.change("put", {"key": name.format(lease), "value": role, "lease": lease})
        return lease

    def use_many_leases(self, version):
        """Leases that run out one after the other, a millisecond apart, with a key each. Many of them want the same lock."""
        count = self.CROWD if self.granted else self.MANY
        self.side_by_side(("grant", {"ttl_ms": self.SOON + 1000 + number}, f"grant-{version}-{number}") for number in range(count))
        numbers = range(self.granted + 1, self.granted + count + 1)
        expect(all(number in self.leases for number in numbers), "leases are not numbered without gaps after", self.granted)
        self.granted += count
        keys = [(f"many/{number}", number) for number in numbers] + [(f"locks/many-{version}/{number}", number) for number in numbers[: self.CROWD]]
        for at in range(0, len(keys), 32):
            self.change("txn", {"success": [put_of(key, "", lease=lease) for key, lease in keys[at : at + 32]]})

    def use_leases(self, version):
        place = f"leased/{version}"
        self.use_many_leases(version)
        self.grant(version, "empty", self.SOON // 2)
        # Two that run out while the version is replaced, the later one first.
        self.grant(version, "replaced", self.WHILE_REPLACED + 5_000, [f"{place}/b1", f"{place}/b2", f"{place}/moved"])
        self.grant(version, "replaced too", self.WHILE_REPLACED, [f"{place}/c"])
        # Two at the same time, and before them one with a place in front of the queue for a lock.
        self.grant(version, "soon", self.SOON - 1000, [f"{place}/soon/2", f"{place}/soon/1", f"locks/old-{version}/{{}}"])
        self.grant(version, "twin", self.SOON, [f"{place}/soon/z"])
        self.grant(version, "other twin", self.SOON, [f"{place}/soon/a", f"{place}/detached"])
        kept = self.grant(version, "kept", self.DAY, [f"locks/old-{version}/{{}}", f"{place}/kept/1", f"{place}/kept/2", f"{place}/moved"])
        for role, name in (("other twin", "soon/n"), ("kept", "kept/n")):
            keys = [f"{place}/{name}{number:03}" for number in range(self.CROWD)]
            for at in range(0, self.CROWD, 32):
                self.change("txn", {"success": [put_of(key, role, lease=self.roles[version, role]) for key in keys[at : at + 32]]})
        self.change("put", {"key": f"{place}/detached", "value": "on its own"})
        # Keys that look like places in the queue and are none.
        for key, lease in ((f"locks/old-{version}/0{kept}", kept), (f"locks/old-{version}/9999", kept), (f"locks/old-{version}/{kept}/x", kept),
                           (f"locks/old-{version}/{self.roles[version, 'empty']}", None)):
            self.change("put", {"key": key, "value": "", **({"lease": lease} if lease else {})})
        self.lead_clock(self.now + 2_000)
        self.change("keepalive", {"lease": kept}, f"kept-{version}")
        gone = self.grant(version, "revoked", self.DAY, [f"{place}/gone/1", f"{place}/gone/2"])
        self.change("revoke", {"lease": gone}, f"revoke-{version}")
        if version >= 6:
            self.use_locks(version)

    def use_locks(self, version):
        for role in ("soon", "kept", "twin"):
            self.change("acquire", {"name": f"lock-{version}", "lease": self.roles[version, role]}, f"acquire-{version}-{role}")
        self.change("release", {"name": f"lock-{version}", "lease": self.roles[version, "twin"]}, f"release-{version}")

    def compact(self, revision):
        body = self.send("compact", {"revision": revision}, key=f"compact-{revision}")
        expect(body == {"revision": self.store.revision, "compact_revision": revision}, "compacted", revision, "and got", body)
        self.bound.append((PATHS["compact"][1], f"compact-{revision}", {"revision": revision}, body))
        self.compacted = revision

    def follow(self):
        """Go on watching where this client stopped the last time, up to the present."""
        while True:
            body = self.send("watch", {"from": self.cursor})
            self.followed += body["events"]
            expect(body["next"] > self.cursor or self.cursor > body["revision"], "next is", body["next"], "after", self.cursor)
            self.cursor = body["next"]
            if self.cursor > body["revision"]:
                return

    # While something is going on

    def first_request(self):
        self.resume()
        return "GET", "/kv/get?key=special/empty"

    def meanwhile(self, number, before):
        self.resume()
        self.patient = True
        kinds = [self.meet_put, self.meet_get, self.meet_put, self.meet_range]
        if before >= 2:
            kinds.append(self.meet_count)
        if before >= 3:
            kinds.append(self.meet_keepalive)
        if before >= 4:
            kinds.append(self.meet_watch)
        if before >= 5:
            kinds.append(self.meet_past)
        kinds[number // 4 % len(kinds)](number, before)
        if self.server.beside and before == 3:
            self.unlogged = range(self.borders[-1] + 1, 1 << 53)

    def meet_put(self, number, before):
        self.change("put", {"key": f"moving/{number % 7}", "value": f"{self.version} {number}"}, f"meanwhile-{self.version}-{number}", learn=False)

    def as_before(self, key, before):
        """A key as the version before can still show it, without what is new."""
        kv = dict(self.store.kvs[key])
        return kv if before >= 3 else {name: value for name, value in kv.items() if name != "lease"}

    def meet_get(self, number, before):
        names = [key for key in self.store.keys if key.startswith("base/")]
        key = names[number % len(names)]
        wrong = differs(self.send("get", {"key": key})["kv"], self.as_before(key, before), key)
        expect(not wrong, wrong)

    def meet_range(self, number, before):
        names = [key for key in self.store.keys if key.startswith("base/")]
        page = self.send("range", {"prefix": "base/", "limit": 100})
        wrong = differs(page, {"count": len(names), "kvs": [self.as_before(key, before) for key in names[:100]], "next": names[99]}, "base/")
        expect(not wrong, wrong)

    def meet_count(self, number, before):
        """Raise a number by one. Whoever comes too late leaves it to the others."""
        response = self.http.get("/kv/get", params={"key": COUNTER})
        if response.status_code in (200, 404):
            seen = response.json().get("kv")
            check = compared(COUNTER, "value", seen["value"]) if seen else compared(COUNTER, "exists", False)
            success = [put_of(COUNTER, str(int(seen["value"]) + 1 if seen else 1))]
            self.change("txn", {"compare": [check], "success": success}, f"count-{self.version}-{number}", learn=False)

    def meet_keepalive(self, number, before):
        self.change("keepalive", {"lease": self.roles[before, "kept"]}, f"alive-{self.version}-{number}", learn=False)

    def meet_watch(self, number, before):
        if self.watching.acquire(blocking=False):
            try:
                body = self.send("watch", {"from": self.cursor, "wait_ms": 1000})
                self.followed += body["events"]
                self.cursor = body["next"]
            finally:
                self.watching.release()

    def meet_past(self, number, before):
        revision = self.borders[-1] - number % 50
        wrong = differs(self.send("range", {"prefix": "base/", "limit": 20, "revision": revision}), self.past(revision, prefix="base/", limit=20), "the past")
        expect(not wrong, wrong)

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("every change was made once", self.check_changes), ("keys are there", self.check_keys)]
        if self.version == 3:
            found.append(("keys have no lease, and there is none", self.check_no_leases))
        found.append(("idempotency keys stay bound", self.check_bound))
        if self.version >= 2:
            found.append(("transactions work with old keys", self.check_transactions))
        if before >= 3:
            found.append(("leases go on", self.check_leases))
        if self.version >= 4:
            found.append(("events are there", self.check_events))
        if before >= 4:
            found.append(("who watches misses nothing and gets nothing twice", self.check_follower))
        if self.version >= 5:
            found.append(("the past can be read", self.check_past))
        if self.version >= 6 and self.used >= 3:
            found.append(("keys from before contend for locks", lambda: self.check_locks(self.used)))
        if self.used >= 3:
            found.append(("old leases end in time for those who wait", lambda: self.check_ends(self.used)))
        found.append(("revisions, versions and time go on", self.check_going_on))
        if self.version >= 3:
            found.append(("an old key goes with a new lease", self.check_new_lease))
        if self.version >= 5:
            found.append(("the past before the upgrade can be compacted", self.check_compaction))
        return found

    def check_changes(self):
        self.patient = False
        self.learn()
        if self.unlogged:
            self.unlogged = range(self.unlogged.start, self.store.revision + 1)
        self.read("status")

    def check_keys(self):
        after = {}
        while "after" not in after or after["after"] is not None:
            after = {"after": self.read("range", {"limit": 100, **after})["next"]}
        for key in self.SPECIAL:
            self.read("get", {"key": key}, 200 if key in self.store.kvs else 404)
        self.read("get", {"key": "gone/1"}, 404)
        self.read("range", {"prefix": "special/", "limit": 2})

    def check_no_leases(self):
        expect(self.send("status", {})["leases"] == 0, "/status shows leases")
        listed = self.send("lease_list", {})
        expect((listed["leases"], listed["count"], listed["next"]) == ([], 0, None), "leases are listed:", listed)
        expect(self.read("get", {"key": "special/large"})["kv"]["lease"] is None, "the lease of an old key")
        self.send("lease_get", {"lease": 1}, 404)

    def check_bound(self):
        for path, key, body, answer in self.bound[:: max(1, len(self.bound) // 40)] + self.bound[-30:]:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (200, answer), "replay of", key, "gives", again.status_code, again.text, "and not", answer)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        self.read("status")

    def check_transactions(self):
        kv = self.store.kvs["again/1" if "again/1" in self.store.kvs else self.store.keys[0]]
        compare = [compared(kv["key"], target, kv[target]) for target in ("version", "create_revision", "mod_revision", "value")]
        compare.append(compared("special/empty", "exists", True))
        success = [{"op": "get", "key": kv["key"]}, put_of(kv["key"], f"by {self.version}"), {"op": "get", "key": kv["key"]}]
        body = self.change("txn", {"compare": compare, "success": success})
        expect(body["succeeded"], "an old key is not as it was shown:", kv)

    def check_leases(self):
        wanted = [{**self.leases[number], "keys": len(self.store.attached[number])} for number in sorted(self.leases)]
        listed, after = [], {}
        while "after" not in after or after["after"] is not None:
            page = self.send("lease_list", {"limit": 100, **after})
            expect(page["count"] == len(wanted), page["count"], "leases are counted instead of", len(wanted))
            listed += page["leases"]
            after = {"after": page["next"]}
        wrong = differs(listed, wanted, "the list of leases")
        expect(not wrong, wrong)
        for number in {*sorted(self.leases)[::10], *self.roles.values()} & set(self.leases):
            self.read("lease_keys", {"lease": number})
        expect(self.send("status", {})["leases"] == len(self.leases), "/status counts other leases")

    # Events

    def watch_all(self, args, start):
        """All events from a revision on. Each answer is the one that the model gives."""
        events = []
        while True:
            body = self.send("watch", {**args, "from": start})
            wrong = differs(body, watched(self.events, args, start, self.store.revision), f"watching {args} from {start}")
            expect(self.unlogged or not wrong, wrong)
            events += body["events"]
            expect(body["next"] > start or start > body["revision"], "next is", body["next"], "after", start)
            start = body["next"]
            if start > body["revision"]:
                return events

    def check_events(self):
        shown = self.watch_all({}, self.compacted + 1)
        if self.unlogged:
            self.settle_unlogged(shown)
        if self.compacted:
            self.send("watch", {"from": self.compacted}, 410)
        self.watch_all({"prefix": "wide/", "limit": 7}, self.compacted + 1)
        self.watch_all({"key": "special/empty"}, self.compacted + 1)
        self.watch_all({"start": "base/01", "end": "base/02"}, self.compacted + 1)

    def settle_unlogged(self, shown):
        """While an instance of version 3 ran beside this one, a change could still be one that nobody logged. So it is right to show it or not."""
        told, least = {}, self.shown_by_keys(self.unlogged)
        for event in shown:
            told.setdefault(event["revision"], []).append(event)
        for revision in self.unlogged:
            if revision in self.events and revision not in told and revision not in least:
                del self.events[revision]
        self.unlogged = range(0)
        wrong = differs(shown, [event for revision in sorted(self.events) for event in self.events[revision]], "the events")
        expect(not wrong, wrong)

    def check_follower(self):
        self.follow()
        wanted = [event for revision in sorted(self.events) for event in self.events[revision]]
        wrong = differs(self.followed, wanted, "what a client has seen from the beginning")
        expect(not wrong, wrong)

    # The past

    def past(self, revision, **args):
        """The answer to a range request at a revision: what the events up to it make of an empty store."""
        store = self.pasts.get(revision)
        if not store:
            store = Store(self.version)
            for number in sorted(self.events):
                if number <= revision:
                    store.make([(event["key"], event["kv"]) for event in self.events[number]], 0)
            store.revision = revision
            self.pasts[revision] = store
        return store.show(Call("range", args))

    def check_past(self):
        first, last = max(1, self.compacted), self.store.revision
        revisions = {first, first + 1, (first + last) // 2, last - 1, last, *(border + step for border in self.borders for step in (-1, 0, 1))}
        for revision in sorted(revision for revision in revisions if first <= revision <= last):
            after = {}
            while "after" not in after or after["after"] is not None:
                args = {"limit": 100, **after}
                page = self.send("range", {**args, "revision": revision})
                wrong = differs(page, self.past(revision, **args), f"the store at {revision} of {last}")
                expect(not wrong, wrong)
                after = {"after": page["next"]}
        self.send("get", {"key": "special/empty", "revision": last + 1}, 409)
        if first > 1:
            self.send("get", {"key": "special/empty", "revision": first - 1}, 410)
        expect(self.send("status", {})["compact_revision"] == self.compacted, "compact_revision is not", self.compacted)

    def check_compaction(self):
        revision = max(self.compacted + 1, self.borders[-1] - 40)
        self.compact(revision)
        for _ in range(2):
            self.send("get", {"key": "special/empty", "revision": revision - 1}, 410)
            self.send("watch", {"from": revision}, 410)
            self.watch_all({}, revision + 1)
            for number in (revision, revision + 1, self.borders[-1]):
                wrong = differs(self.send("range", {"limit": 100, "revision": number}), self.past(number, limit=100), f"the store at {number}")
                expect(not wrong, wrong)
            self.check_keys()
            # Once more when what was given up has been cleared away.
            time.sleep(1.5)

    # Leases and locks

    def check_locks(self, before):
        names = [f"{kind}-{version}" for version, role in self.roles if role == "kept" for kind in ("old", "lock", "many")]
        for name in names:
            self.read("lock_get", {"name": name})
        shown = self.read("lock_wait", {"name": f"old-{before}", "lease": self.roles[before, "kept"]})
        expect((shown["lock"]["held"], shown["lock"]["position"]) == (False, 1), "the second in the queue:", shown)

    def check_ends(self, before):
        """Leases granted by the version before run out, and nobody sends a request but those who wait."""
        # What is due earlier ends by a request first. How long hundreds of leases may take is another promise than how soon a client hears of one.
        self.lead_clock(self.leases[self.roles[before, "soon"]]["expires_at"] - 1)
        self.read("status")
        start = self.store.revision + 1
        follower = Follower(self.server.url, {"prefix": f"leased/{before}/soon/"}, start)
        calls = [("watch", {"prefix": f"leased/{before}/soon/", "from": start, "wait_ms": 5000})]
        if self.version >= 6:
            calls.append(("lock_wait", {"name": f"old-{before}", "lease": self.roles[before, "kept"], "wait_ms": 5000}))

        def wait(call):
            return self.send(*call), time.time()

        with ThreadPoolExecutor(2) as pool:
            waiting = [pool.submit(wait, call) for call in calls]
            time.sleep(1)
            end = self.leases[self.roles[before, "twin"]]["expires_at"]
            begun = time.time()
            self.lead_clock(end)
            answers = [future.result() for future in waiting]
        for (kind, args), (body, answered) in zip(calls, answers, strict=True):
            expect(answered - begun < self.IN_TIME_S, kind, args, "was answered after", round(answered - begun, 1), "s:", body)
        # The answer can come after the first of the leases or after all of them.
        events = answers[0][0]["events"]
        every = [event for revision in range(start, self.store.revision + 1) for event in self.events[revision] if "/soon/" in event["key"]]
        wrong = differs(events, every[: len(events)], "what the watcher was told")
        expect(events and not wrong, wrong or "the watcher was told nothing")
        if self.version >= 6:
            expect(answers[1][0]["lock"]["held"], "the lock was not passed on:", answers[1][0])
        follower.catch_up(self.store.revision, self.IN_TIME_S)
        wrong = differs(follower.events, every, "what the stream sent")
        expect(not wrong and not follower.faults, wrong, *follower.faults)
        self.read("status")
        # Now all the others, many in one go.
        self.lead_clock(end + 1000 + self.MANY)
        begun = time.time()
        self.read("status")
        expect(time.time() - begun < 8, "the answer after many leases ran out took", round(time.time() - begun, 1), "s")
        self.watch_all({}, start)

    def check_going_on(self):
        self.lead_clock(self.now + 1000)
        self.side_by_side(self.some_change(100 + self.version, number) for number in range(60))
        # The platform's clock can go back, and the service's does not.
        self.server.clock(set_ms=self.now - 3_600_000)
        self.change("put", {"key": "special/empty", "value": "later"})
        self.change("delete", {"key": "base/0001"})
        self.change("put", {"key": "base/0001", "value": "once more"})
        self.server.clock(set_ms=self.now)
        self.check_keys()

    def check_new_lease(self):
        lease = self.grant(1000 + self.version, "new", 20_000, ["special/large", "new/key"])
        self.read("lease_keys", {"lease": lease})
        self.lead_clock(self.now + 19_999)
        self.read("get", {"key": "special/large"})
        self.lead_clock(self.now + 1)
        self.read("get", {"key": "special/large"}, 404)
        self.read("status")
