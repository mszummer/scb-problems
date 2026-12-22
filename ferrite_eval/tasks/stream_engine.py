"""stream_engine for the evaluation harness: a mix of requests with live viewers beside it, and what has to survive an upgrade.

Everything a client can see is a function of the log, the definitions and the time. So the audits read the log back, let the batch model of the tests
compute what follows from it, and compare every table, every change and every live stream that was seen meanwhile with that.

Two things run beside the requests, which the harness knows nothing of: the platform's clock goes on at its usual pace, so that partitions fall idle, and
two viewers watch live changes. Both belong to one server process and end with it.
"""

import json
import random
import sys
import threading
import time
from bisect import bisect_left, insort
from collections import Counter, deque
from pathlib import Path

import httpx
from task import WRONG, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

sys.path.append(str(Path(__file__).resolve().parents[2] / "stream_engine/tests"))

from _model import Model, place_of, ranks, typed  # noqa: E402

CLOCK_MS = 1_800_000_000_000
TICK_S = 0.1
SILENCE_S = 6.0  # After so long without an event a viewer opens a new connection. Promised is one every 5 s.
CATCH_UP_S = 15.0  # How long a viewer may need when all is quiet, with a new connection.

KINDS = {
    "append": "`POST /sources/{source}/batches` with 1 to 3 events, from a producer",
    "flood": "the same with 40 events",
    "rows": "`GET /pipelines/{pipeline}/table` with a `key`",
    "table": "`GET /pipelines/{pipeline}/table`, the first page",
    "changes": "`GET /pipelines/{pipeline}/changes` after the last known `seq`",
    "source": "`GET /sources/{source}`",
}
EARLY_KINDS = {}


def count(name="n"):
    return {"name": name, "op": "count"}


def over(field, op):
    return {"name": f"{op}_{field}", "op": op, "field": field}


def tumbling(size):
    return {"type": "tumbling", "size_ms": size}


def hopping(size, hop):
    return {"type": "hopping", "size_ms": size, "hop_ms": hop}


def session(gap):
    return {"type": "session", "gap_ms": gap}


SOURCES = {
    1: [
        {"source": "clicks", "partitions": 4, "max_delay_ms": 150, "idle_after_ms": 1000},
        {"source": "orders", "partitions": 2, "max_delay_ms": 100, "idle_after_ms": 700},
    ],
    2: [
        {"source": "payments", "partitions": 2, "max_delay_ms": 100, "idle_after_ms": 700},
        {"source": "teams", "partitions": 1, "max_delay_ms": 50, "idle_after_ms": 500},
    ],
}
PIPELINES = {
    1: [
        {"pipeline": "pages", "source": "clicks", "key": ["page"], "window": tumbling(1000), "allowed_lateness_ms": 200,
         "aggregates": [count(), over("v", "sum"), over("id", "last")]},
        {"pipeline": "users", "source": "clicks", "key": ["user"], "window": hopping(2000, 500), "emit": "close",
         "aggregates": [count(), over("v", "max"), over("page", "first")]},
        {"pipeline": "high", "source": "clicks", "key": [], "window": tumbling(500), "emit": "close", "allowed_lateness_ms": 500,
         "steps": [{"set": {"field": "half", "op": "div", "left": {"field": "v"}, "right": {"value": 2}}},
                   {"filter": {"field": "half", "op": "ge", "value": 20}}],
         "aggregates": [count(), over("half", "min")]},
        {"pipeline": "sales", "source": "orders", "key": ["page"], "window": tumbling(2000), "aggregates": [count(), over("v", "sum")]},
    ],
    2: [
        {"pipeline": "visits", "source": "clicks", "key": ["user"], "window": session(150), "allowed_lateness_ms": 200,
         "aggregates": [count(), over("page", "first"), over("v", "max")]},
        {"pipeline": "paid", "source": "orders", "key": ["p_by"], "window": tumbling(1000), "allowed_lateness_ms": 300,
         "join": {"kind": "interval", "source": "payments", "on": [{"field": "ref", "partner": "ref"}], "type": "outer", "before_ms": 100,
                  "after_ms": 300, "prefix": "p_"},
         "aggregates": [count(), over("p_v", "sum"), over("v", "min")]},
        {"pipeline": "by_team", "source": "orders", "key": ["p_team"], "window": session(250), "emit": "close", "allowed_lateness_ms": 400,
         "join": {"kind": "version", "source": "teams", "on": [{"field": "page", "partner": "page"}], "type": "outer", "prefix": "p_"},
         "aggregates": [count(), over("v", "max"), over("id", "last")]},
    ],
}
WATCHED = {1: ("users", "sales"), 2: ("visits", "paid")}
PAGES = [f"/p{n}" for n in range(12)]
USERS = [f"u{n}" for n in range(8)]
TEAMS = ["red", "blue", "green"]
WAYS = ["card", "cash"]
# What a field by which a pipeline groups can be.
KEY_VALUES = {"page": PAGES, "user": USERS, "p_by": [*WAYS, None], "p_team": [*TEAMS, None]}
# Where appended events go, of 100: {checkpoint from which on: {source: share}}
SHARES = {1: {"clicks": 70, "orders": 30}, 2: {"clicks": 40, "orders": 30, "payments": 22, "teams": 8}}


def up_to(table, checkpoint):
    return [item for first, items in sorted(table.items()) if first <= checkpoint for item in items]


def newest(table, checkpoint):
    return table[max(first for first in table if first <= checkpoint)]


class Beside:
    """A thread that belongs to one server process and ends with it: the next part of an evaluation uses the same port."""

    def __init__(self, server):
        self.server, self.process, self.is_over = server, server.process, False
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def goes_on(self):
        return not self.is_over and self.server.process is self.process and self.process.poll() is None

    def end(self):
        self.is_over = True
        self.thread.join(30)


class Ticker(Beside):
    """Lets the platform's clock go on."""

    def __init__(self, server):
        super().__init__(server)
        self.now = server.clock(advance_ms=0)

    def run(self):
        last = time.monotonic()
        while self.goes_on():
            time.sleep(TICK_S)
            spent = int((time.monotonic() - last) * 1000)
            last += spent / 1000
            try:
                self.now = self.server.clock(advance_ms=spent)
            except (httpx.HTTPError, ValueError, KeyError):
                pass


class Viewer(Beside):
    """Watches the live changes of a pipeline and comes again when the stream ends or falls silent. Looks at the numbers at once."""

    def __init__(self, server, pipeline):
        super().__init__(server)
        self.pipeline = pipeline
        self.changes, self.wrong = [], []
        self.connections = 0

    def run(self):
        while self.goes_on():
            self.connections += 1
            try:
                self.watch()
            except (httpx.HTTPError, ValueError, KeyError) as error:
                self.last_end = type(error).__name__
            time.sleep(0.1)

    def watch(self):
        params = {"pipeline": self.pipeline, "after": len(self.changes)}
        # The platform sends comments all the time, so no read ever times out. Silence is a lack of events.
        heard = time.monotonic()
        with httpx.Client(timeout=5) as http, http.stream("GET", f"{self.server.url}/live/changes", params=params) as response:
            name, data = "", ""
            for line in response.iter_lines():
                if not self.goes_on() or time.monotonic() - heard > SILENCE_S:
                    return
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    data += line[5:].strip()
                elif not line and name:
                    heard = time.monotonic()
                    self.take(name, json.loads(data))
                    name, data = "", ""

    def take(self, name, data):
        if name == "changes":
            for change in data["changes"]:
                if change["seq"] != len(self.changes) + 1:
                    self.wrong.append(f"{change['seq']} after {len(self.changes)}")
                else:
                    self.changes.append(change)
        elif name != "ping" or data["seq"] != len(self.changes):
            self.wrong.append(f"{name} {data} after {len(self.changes)}"[:200])


class Producer:
    def __init__(self, source, name):
        self.source, self.name = source, name
        self.epoch = self.sequence = 0
        # Whether a registration got no answer. It can still take effect, after a later one that was answered, and shut this producer out.
        self.is_unsure = False


class Load(BaseLoad):
    MIX = {1: {"append": 50, "flood": 5, "rows": 15, "table": 10, "changes": 15, "source": 5}}
    # In batches. The local runtime keeps every byte that was ever sent and becomes slow with some hundred MB.
    SIZES = {"small": 150, "large": 3000}
    PRODUCERS = 24  # For each source. More than there are clients, so nobody waits for one.

    def setup(self):
        self.sources = {d["source"]: d for d in up_to(SOURCES, self.checkpoint)}
        self.pipelines = {d["pipeline"]: d for d in up_to(PIPELINES, self.checkpoint)}
        self.sent = {}  # id of an event -> (when it was sent first, the event)
        self.batches = 0
        self.receipts = []  # (receipt, events) of confirmed batches
        self.unsure = []  # (source, partition, events) of batches whose clients got no answer
        self.never = {}  # id of an event that was refused -> why
        self.replays = []  # (path, body, receipt)
        self.seen = []  # (sent, answered, least position, pipeline, key or None, answer)
        self.pages = []  # The same for pages of changes, with `after` in place of the key.
        self.confirmed = 0  # The highest position in a receipt.
        self.known = Counter()  # pipeline -> highest seq seen
        self.created = {}
        for definition in self.sources.values():
            self.created[definition["source"]] = self.answer("POST", "/sources", 201, json=definition)["source"]["created_at"]
        for definition in self.pipelines.values():
            self.answer("POST", "/pipelines", 201, json=definition)
        self.free = {name: deque() for name in self.sources}
        self.producers = []
        for name in self.sources:
            for number in range(self.PRODUCERS):
                producer = Producer(name, f"w{number}")
                self.register(producer)
                self.producers.append(producer)
                self.free[name].append(producer)
        self.refused_pipelines = []
        self.ticker = Ticker(self.server).start()
        self.viewers = [Viewer(self.server, name).start() for name in newest(WATCHED, self.checkpoint)]

    def size(self):
        return self.batches

    def fill_one(self, chance):
        expect(self.append(chance) is not False, "the log could not be filled")

    # Sending

    def try_once(self, method, path, **options):
        """The answer, or None if there is none or a 5xx."""
        try:
            response = self.http.request(method, path, **options)
        except httpx.TransportError:
            return None
        return None if response.status_code >= 500 else response

    def insist(self, method, path, **options):
        """Ask until there is an answer, if clients are patient. Says how often it took."""
        end, tries = time.time() + 60, 1
        while (response := self.try_once(method, path, **options)) is None:
            if not self.patient or time.time() > end:
                with self.lock:
                    self.gave_up += self.patient
                raise ValueError(f"no answer to {method} {path} after {tries} tries")
            tries += 1
            time.sleep(0.1)
        return response, tries

    def register(self, producer):
        path = f"/sources/{producer.source}/producers"
        response, tries = self.insist("POST", path, json={"producer": producer.name})
        expect(response.status_code == 200, "registering", response.status_code, response.text)
        found = response.json()["producer"]
        expect(found["epoch"] > producer.epoch, "the epoch went from", producer.epoch, "to", found)
        if tries == 1 and not producer.is_unsure:
            expect(found["epoch"] == producer.epoch + 1, "one request took the epoch from", producer.epoch, "to", found)
        producer.is_unsure |= tries > 1
        producer.epoch = found["epoch"]
        return found

    def event(self, chance, source, number):
        """Times follow the platform's clock, mostly a little behind it and sometimes too late."""
        behind = chance.choice([0, 20, 50, 100, 140, 300, 900]) + chance.randint(0, 9)
        data = {"id": number, "page": chance.choice(PAGES), "user": chance.choice(USERS), "v": chance.randint(0, 99)}
        now = self.ticker.now - CLOCK_MS + 1000
        if self.checkpoint >= 2:
            # Orders and payments of the same time meet, most of them.
            data["ref"] = (now // 100 + chance.randint(0, 3)) % 50
        if source == "payments":
            data["by"] = chance.choice(WAYS)
        elif source == "teams":
            data["team"] = chance.choice(TEAMS)
        return {"time": max(0, now - behind), "data": data}

    def events(self, chance, source, size):
        with self.lock:
            first, self.numbers = self.numbers + 1, self.numbers + size
        events = [self.event(chance, source, f"e{number}") for number in range(first, first + size)]
        for event in events:
            self.sent[event["data"]["id"]] = time.perf_counter(), event
        return events

    def some_partition(self, chance, source):
        """The last partition gets little, so that it falls idle and wakes up again."""
        partitions = self.sources[source]["partitions"]
        return partitions - 1 if partitions == 1 or chance.random() < 0.06 else chance.randrange(partitions - 1)

    def confirm(self, receipt, events, source, partition):
        has(receipt, {"source": source, "partition": partition}, "receipt")
        expect(receipt["last_position"] - receipt["first_position"] + 1 == len(events), "positions of", receipt)
        with self.lock:
            self.receipts.append((receipt, events))
            self.confirmed = max(self.confirmed, receipt["last_position"])
            self.batches += 1

    # The kinds of requests

    def append(self, chance, size=None):
        shares = newest(SHARES, self.checkpoint)
        [source] = chance.choices(list(shares), list(shares.values()))
        partition = self.some_partition(chance, source)
        events = self.events(chance, source, size or chance.randint(1, 3))
        path, body = f"/sources/{source}/batches", {"partition": partition, "events": events}
        if self.patient and chance.random() < 0.15:
            return self.append_once(path, body, source)
        with self.lock:
            producer = self.free[source].popleft()
        try:
            if self.patient and chance.random() < 0.08:
                self.replace(chance, producer)
            return self.append_as(producer, path, body, chance.random() < 0.1)
        finally:
            with self.lock:
                self.free[source].append(producer)

    def append_once(self, path, body, source):
        """Without a producer nobody can ask again."""
        response = self.try_once("POST", path, json=body)
        if response is None:
            with self.lock:
                self.unsure.append((source, body["partition"], body["events"]))
            raise Unknown(path)
        expect(response.status_code == 201, path, response.status_code, response.text)
        self.confirm(response.json()["batch"], body["events"], source, body["partition"])

    def append_as(self, producer, path, body, is_replayed):
        for _ in range(10):
            sent = {**body, "producer": producer.name, "epoch": producer.epoch, "sequence": producer.sequence + 1}
            response, _ = self.insist("POST", path, json=sent)
            if response.status_code == 409 and producer.is_unsure and response.json()["error"]["code"] == "wrong_epoch":
                # An earlier registration without an answer took effect after all. The batch may be in already, under the same sequence.
                self.register(producer)
                continue
            expect(response.status_code == 201, path, response.status_code, response.text)
            receipt = response.json()["batch"]
            producer.sequence += 1
            self.confirm(receipt, body["events"], producer.source, body["partition"])
            if is_replayed:
                with self.lock:
                    self.replays.append((path, sent, producer, receipt))
            return
        raise ValueError(f"{producer.name} is shut out again and again")

    def replace(self, chance, producer):
        """A successor registers; then the predecessor tries to get one more batch in, with the next sequence."""
        old = producer.epoch
        found = self.register(producer)
        expect(found["last_sequence"] == producer.sequence, "last sequence", found, "instead of", producer.sequence)
        events = self.events(chance, producer.source, 1)
        with self.lock:
            self.never[events[0]["data"]["id"]] = "its producer had been replaced"
        body = {"partition": 0, "events": events, "producer": producer.name, "epoch": old, "sequence": producer.sequence + 1}
        response = self.try_once("POST", f"/sources/{producer.source}/batches", json=body)
        if response is not None:
            expect(response.status_code == 409 and response.json()["error"]["code"] == "wrong_epoch", "a batch of an old epoch got", response.text)

    def flood(self, chance):
        return self.append(chance, 40)

    def read(self, path, params):
        """(when it was sent, when it was answered, the least position it has to show, the answer)"""
        with self.lock:
            least = self.confirmed
        sent = time.perf_counter()
        response, tries = self.insist("GET", path, params=params)
        expect(response.status_code == 200, path, response.status_code, response.text)
        return sent, time.perf_counter(), least, response.json()

    def read_table(self, name, key, params):
        if key is not None:
            params = {**params, "key": json.dumps(key)}
        sent, answered, least, answer = self.read(f"/pipelines/{name}/table", params)
        expect(answer["position"] >= least, name, "is at", answer["position"], "and", least, "was confirmed before")
        self.seen.append((sent, answered, name, key, answer))

    def rows(self, chance):
        name = chance.choice([name for name, d in self.pipelines.items() if d["key"]])
        [field] = self.pipelines[name]["key"]
        self.read_table(name, [chance.choice(KEY_VALUES[field])], {})

    def table(self, chance):
        self.read_table(chance.choice(list(self.pipelines)), None, {"limit": 50})

    def changes(self, chance):
        name = chance.choice(list(self.pipelines))
        after = max(0, self.known[name] - chance.choice([0, 0, 5, 50]))
        sent, answered, least, answer = self.read(f"/pipelines/{name}/changes", {"after": after})
        expect(answer["position"] >= least, name, "is at", answer["position"], "and", least, "was confirmed before")
        numbers = [change["seq"] for change in answer["changes"]]
        expect(numbers == list(range(after + 1, min(answer["seq"], after + 100) + 1)), name, "has changes", numbers[:3], "to", answer["seq"], "after", after)
        with self.lock:
            self.known[name] = max(self.known[name], *numbers, 0)
        self.pages.append((sent, answered, name, answer))

    def source(self, chance):
        name = chance.choice(list(self.sources))
        sent, answered, least, answer = self.read(f"/sources/{name}", None)
        has(answer["source"], {"partitions": self.sources[name]["partitions"], "created_at": self.created[name]}, name)

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known."""
        self.answer("GET", "/sources", 200)  # Wait until the service is back.
        kinds = [self.refuse_gap, self.refuse_source, self.refuse_taken, self.refuse_epoch, self.refuse_ninth]
        if self.checkpoint >= 2:
            kinds.append(self.refuse_partner)
        path, body, status, code, take_away = kinds[number % len(kinds)](f"late{number}")
        about_to_refuse()
        response = self.try_once("POST", path, json=body)
        if response is None:
            return False
        expect(response.status_code == status and response.json()["error"]["code"] == code, "not refused:", path, response.status_code, response.text)
        take_away()
        return True

    def do(self, method, path, body=None):
        """A change that is part of the scene. Asked for again without an answer, it can find that it is done."""
        response, _ = self.insist(method, path, **({"json": body} if body is not None else {}))
        expect(response.status_code < 400 or response.status_code in (404, 409), method, path, response.status_code, response.text)
        return response

    def lone_event(self, late):
        self.never[late] = "it was refused"
        return [{"time": 1, "data": {"id": late}}]

    def refuse_gap(self, late):
        """A batch whose predecessor is missing."""
        producer = Producer("orders", late)
        self.register(producer)
        first = {"partition": 0, "producer": late, "epoch": producer.epoch, "sequence": 1, "events": [{"time": 1, "data": {}}]}
        body = {**first, "sequence": 2, "events": self.lone_event(late)}
        return "/sources/orders/batches", body, 409, "sequence_gap", lambda: self.do("POST", "/sources/orders/batches", first)

    def refuse_source(self, late):
        """A source that is not there yet."""
        self.sources[late] = {"source": late, "partitions": 1, "max_delay_ms": 0}
        body = {"partition": 0, "events": self.lone_event(late)}
        return f"/sources/{late}/batches", body, 404, "source_not_found", lambda: self.do("POST", "/sources", self.sources[late])

    def refuse_taken(self, late):
        """The id of a pipeline that is deleted afterwards."""
        definition = {**self.pipelines["sales"], "pipeline": late}
        self.do("POST", "/pipelines", definition)
        self.refused_pipelines.append(late)
        return "/pipelines", {**definition, "emit": "close"}, 409, "pipeline_exists", lambda: self.do("DELETE", f"/pipelines/{late}")

    def refuse_epoch(self, late):
        """An epoch that is given only later."""
        producer = Producer("orders", late)
        self.register(producer)
        body = {"partition": 0, "producer": late, "epoch": producer.epoch + 1, "sequence": 1, "events": self.lone_event(late)}
        return "/sources/orders/batches", body, 409, "wrong_epoch", lambda: self.register(producer)

    def refuse_ninth(self, late):
        """A ninth pipeline, when there will be room afterwards."""
        source = f"full-{late}"
        self.do("POST", "/sources", {"source": source, "partitions": 1, "max_delay_ms": 0})
        definition = {**self.pipelines["sales"], "source": source}
        for number in range(8):
            self.do("POST", "/pipelines", {**definition, "pipeline": f"{late}-{number}"})
        self.refused_pipelines.append(late)
        return "/pipelines", {**definition, "pipeline": late}, 409, "too_many_pipelines", lambda: self.do("DELETE", f"/pipelines/{late}-3")

    def refuse_partner(self, late):
        """A join with a source that is not there yet."""
        source = f"side-{late}"
        definition = {**self.pipelines["paid"], "pipeline": late}
        definition["join"] = {**definition["join"], "source": source}
        self.refused_pipelines.append(late)
        return "/pipelines", definition, 404, "source_not_found", lambda: self.do("POST", "/sources", {"source": source, "partitions": 1, "max_delay_ms": 0})

    def audit_refusals(self):
        self.ticker.end()
        found = [e["data"].get("id") for name in self.sources for e in self.log_of(name) if e["data"].get("id") in self.never]
        pipelines = [name for name in self.refused_pipelines if self.http.get(f"/pipelines/{name}").status_code != 404]
        total = len(self.never) + len(self.refused_pipelines)
        expect(not found and not pipelines, f"{len(found) + len(pipelines)} of {total} refused changes were carried out later:", found, pipelines)

    # When it is quiet

    def audits(self):
        self.ticker.end()
        self.final = self.server.clock(advance_ms=0)
        self.model = None
        return [
            ("every confirmed batch is in the log once, and nothing else", self.audit_log),
            ("sources are as their logs say", self.audit_sources),
            ("tables and changes are those of the log", self.audit_pipelines),
            ("every table that was shown was true at one moment", self.audit_tables),
            ("changes that were shown stayed", self.audit_pages),
            ("viewers got every change once", self.audit_viewers),
            ("producers have their epochs, and repeated batches their first answer", self.audit_producers),
        ]

    def log_of(self, source):
        items, params = [], {"limit": 200}
        while True:
            page = self.answer("GET", f"/sources/{source}/events", 200, params=params)
            items += page["events"]
            if page["next"] is None:
                return items
            params = {"limit": 200, "after": page["next"]}

    def audit_log(self):
        logs = {name: self.log_of(name) for name in self.sources}
        whole = sorted((event["position"], name, event) for name, log in logs.items() for event in log)
        expect([position for position, _, _ in whole] == list(range(1, len(whole) + 1)), "positions have gaps or come twice")
        for name, log in logs.items():
            expect([e["position"] for e in log] == sorted(e["position"] for e in log), "order of the log of", name)
            for partition in range(self.sources[name]["partitions"]):
                offsets = [e["offset"] for e in log if e["partition"] == partition]
                expect(offsets == list(range(len(offsets))), "offsets of", name, partition)
        times = [event["at"] for _, _, event in whole]
        expect(times == sorted(times), "the time ran backwards")
        ids = Counter(event["data"]["id"] for _, _, event in whole)
        expect(max(ids.values(), default=1) == 1, "twice in the log:", [i for i, n in ids.items() if n > 1][:5])
        expect(not self.never.keys() & ids.keys(), "in the log although", [(i, self.never[i]) for i in self.never.keys() & ids.keys()][:5])
        at = {position: (name, event) for position, name, event in whole}
        for receipt, events in self.receipts:
            for place, event in enumerate(events):
                expect(receipt["first_position"] + place in at, "lost:", receipt)
                name, found = at[receipt["first_position"] + place]
                wanted = {**event, "partition": receipt["partition"], "offset": receipt["first_offset"] + place, "at": receipt["at"]}
                expect(name == receipt["source"], "event of", receipt, "in", name)
                has(found, wanted, f"position {receipt['first_position'] + place}")
        confirmed = {event["data"]["id"] for _, events in self.receipts for event in events}
        self.spans = {(receipt["first_position"], receipt["last_position"]) for receipt, _ in self.receipts}
        others = ids.keys() - confirmed - self.whole_or_not_at_all(whole)
        expect(not others, "nobody was told of", sorted(others)[:5])
        self.arrival = [self.sent[event["data"]["id"]][0] for _, _, event in whole]
        self.build(whole)

    def whole_or_not_at_all(self, whole):
        """The ids of all events of batches without an answer. Such a batch is there as it was sent, in one piece, or no part of it is."""
        places = {event["data"]["id"]: place for place, (_, _, event) in enumerate(whole)}
        for source, partition, events in self.unsure:
            found = [places.get(event["data"]["id"]) for event in events]
            if found == [None] * len(events):
                continue
            expect(None not in found and found == list(range(found[0], found[0] + len(events))), "only a part is in the log, or torn apart:", found, events)
            at = whole[found[0]][2]["at"]
            for place, event in zip(found, events):
                expect(whole[place][1] == source, "event of", source, "in", whole[place][1])
                has(whole[place][2], {**event, "partition": partition, "at": at}, "an unconfirmed event")
            self.spans.add((whole[found[0]][0], whole[found[-1]][0]))
        return {event["data"]["id"] for _, _, events in self.unsure for event in events}

    def build(self, whole):
        """Run the model over the log, batch by batch: somebody may have looked between two batches, but not within one."""
        model = Model()
        for name, definition in self.sources.items():
            model.create_source(definition, self.created[name])
        for definition in self.pipelines.values():
            model.create_pipeline(definition, max(self.created.values()))
        for first, last in sorted(self.spans):
            part = whole[first - 1 : last]
            _, name, event = part[0]
            model.append(name, event["partition"], [{"time": e["time"], "data": e["data"]} for _, _, e in part], event["at"])
        expect(model.position == len(whole), "the batches make up", model.position, "of", len(whole), "events")
        model.advance(self.final)
        self.model = model

    def need_model(self):
        expect(self.model, "the log could not be read")
        return self.model

    def audit_sources(self):
        for name, source in self.need_model().sources.items():
            has(self.answer("GET", f"/sources/{name}", 200)["source"], source.shown(), name)

    def audit_pipelines(self):
        for name, view in self.need_model().pipelines.items():
            changes, after = [], 0
            while True:
                page = self.answer("GET", f"/pipelines/{name}/changes", 200, params={"after": after, "limit": 500})
                changes += page["changes"]
                after = len(changes)
                if after >= page["seq"] or not page["changes"]:
                    break
            for found, wanted in zip(changes, view.changes):
                has(found, wanted, f"{name}, change {wanted['seq']}")
            expect(len(changes) == len(view.changes), name, "has", len(changes), "changes instead of", len(view.changes))
            rows, params = [], {"limit": 200}
            while True:
                page = self.answer("GET", f"/pipelines/{name}/table", 200, params=params)
                rows += page["rows"]
                if page["next"] is None:
                    break
                params = {"limit": 200, "after": page["next"]}
            has(rows, view.table(), name)
            has(self.answer("GET", f"/pipelines/{name}", 200)["pipeline"], self.model.shown(name), name)

    def audit_tables(self):
        """Each answer names its moment. It has to be one at which somebody could look, and the rows those of the changes up to then."""
        for name, view in self.need_model().pipelines.items():
            moments, order = set(view.moments), view.definition["key"]
            rows, places, done = {}, [], 0
            for sent, answered, _, key, answer in sorted((s for s in self.seen if s[2] == name), key=lambda s: s[4]["seq"]):
                moment = answer["position"], answer["seq"], answer["watermark"]
                expect(moment in moments, name, "was never at (position, seq, watermark)", moment)
                for change in view.changes[done : answer["seq"]]:
                    place = place_of(change, order)
                    if change["after"] is None:
                        del rows[place]
                        places.pop(bisect_left(places, place))
                    else:
                        if place not in rows:
                            insort(places, place)
                        rows[place] = change["after"]
                done = answer["seq"]
                wanted = [p for p in places if key is None or p[0] == ranks(key)][:50]
                found = [(place_of(row, order), typed(row["values"])) for row in answer["rows"]]
                expect(found == [(p, typed(rows[p])) for p in wanted], name, "at", moment, "was shown as", found[:3])
                last = answer["position"]
                expect(not last or self.arrival[last - 1] <= answered, name, "was shown with an event that nobody had sent yet")

    def audit_pages(self):
        for _, _, name, answer in self.pages:
            view = self.need_model().pipelines[name]
            moment = answer["position"], answer["seq"], answer["watermark"]
            expect(moment in set(view.moments[-1:]) or moment in self.moments_of(name), name, "was never at (position, seq, watermark)", moment)
            for change in answer["changes"]:
                has(change, view.changes[change["seq"] - 1], f"{name}, change {change['seq']}")

    def moments_of(self, name):
        if not hasattr(self, "moments"):
            self.moments = {name: set(view.moments) for name, view in self.model.pipelines.items()}
        return self.moments[name]

    def audit_viewers(self):
        """Also after deaths: whoever comes again with their last number goes on from there."""
        end = time.monotonic() + CATCH_UP_S
        for viewer in self.viewers:
            wanted = self.need_model().pipelines[viewer.pipeline].changes
            while len(viewer.changes) < len(wanted) and time.monotonic() < end:
                time.sleep(0.1)
        for viewer in self.viewers:
            viewer.is_over = True
        for viewer in self.viewers:
            wanted = self.model.pipelines[viewer.pipeline].changes
            expect(not viewer.wrong, viewer.pipeline, "was sent", viewer.wrong[:3], "on", viewer.connections, "connections")
            expect(len(viewer.changes) == len(wanted), viewer.pipeline, "was sent", len(viewer.changes), "of", len(wanted), "changes")
            has(viewer.changes, wanted, viewer.pipeline)

    def audit_producers(self):
        for producer in self.producers:
            found = self.answer("GET", f"/sources/{producer.source}/producers/{producer.name}", 200)["producer"]
            expect(found["last_sequence"] == producer.sequence, producer.name, "has", found, "instead of", producer.sequence)
            fits = found["epoch"] >= producer.epoch if producer.is_unsure else found["epoch"] == producer.epoch
            expect(fits, producer.name, "has", found, "instead of the epoch", producer.epoch)
            producer.epoch = found["epoch"]
        for path, body, producer, receipt in self.replays[-200:]:
            response, _ = self.insist("POST", path, json={**body, "epoch": producer.epoch})
            expect(response.status_code == 201 and response.json()["batch"] == receipt, "a repeated batch got", response.text, "instead of", receipt)


class Fuzz:
    """Random requests, right ones and wrong ones, on few things that meet each other. Live streams are left to the tests: a stream does not end."""

    SOURCES = ["s", "t", "A.b_c-9"]
    PIPELINES = ["p", "q", "r", "x-1"]
    PRODUCERS = ["w1", "w2"]
    ODD_IDS = ["nobody", "-x", "", "a b", "x" * 65, 5, None]
    VALUES = [None, False, True, -3, 0, 1, 7, 10**12, "", "1", "a", "\u00e9", "x" * 200]
    ODD_VALUES = [1.5, 1.0, 10**12 + 1, "x" * 201, [], {}]
    ODD_NUMBERS = [None, "5", 1.0, 2.5, True, -1, 10**15]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.next = deque()  # Steps that have to follow at once.
        self.sources = {}  # source -> its definition
        self.pipelines = {}
        self.producers = {}  # (source, producer) -> [epoch, last sequence]
        self.sent = deque(maxlen=20)
        self.moments = deque(maxlen=12)  # Times at which partitions fall idle.
        self.now = CLOCK_MS
        self.front = 100
        self.kinds = {"open": 3, "batch": 38, "odd_batch": 6, "again": 8, "register": 4, "pipeline": 5, "odd_pipeline": 3, "delete": 1,
                      "table": 12, "changes": 6, "look": 5, "log": 3, "odd": 2, "clock": 14}

    def step(self, chance):
        if self.next:
            return self.next.popleft()
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        if status >= 400:
            return
        sent = step["options"].get("json")
        if "batch" in body and step["method"] == "POST":
            source = body["batch"]["source"]
            if sent.get("producer"):
                state = self.producers[source, sent["producer"]]
                state[1] = max(state[1], sent["sequence"])
            self.remember(source, body["batch"]["at"])
            self.front = max(self.front, *(event["time"] for event in sent["events"]))
        elif "producer" in body:
            found = body["producer"]
            self.producers[step["path"].split("/")[2], found["producer"]] = [found["epoch"], found["last_sequence"]]
        elif "source" in body and status == 201:
            self.sources[body["source"]["source"]] = body["source"]
            self.remember(body["source"]["source"], body["source"]["created_at"])
        elif "pipeline" in body and status == 201:
            self.pipelines[body["pipeline"]["pipeline"]] = body["pipeline"]
        elif "deleted" in body:
            self.pipelines.pop(body["deleted"], None)

    def remember(self, source, at):
        if self.sources[source]["idle_after_ms"]:
            self.moments.append(at + self.sources[source]["idle_after_ms"])

    # One function for each kind of step

    def post(self, path, body):
        return {"method": "POST", "path": path, "options": {"json": body}}

    def read(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def some(self, chance, known, names, odd=0.04):
        """Mostly something that is there."""
        if chance.random() < odd:
            return chance.choice(names)
        return chance.choice(list(known) or names)

    def spoil(self, chance, body, fields):
        """One field gets a wrong value, or goes away."""
        name = chance.choice(list(fields))
        if chance.random() < 0.2:
            body.pop(name, None)
        else:
            body[name] = chance.choice(fields[name])
        return body

    def open(self, chance):
        body = {"source": chance.choice(self.SOURCES), "partitions": chance.choice([1, 2, 2, 3]), "max_delay_ms": chance.choice([0, 0, 5, 20]),
                "idle_after_ms": chance.choice([None, 100, 100, 250])}
        if chance.random() < 0.3:
            self.spoil(chance, body, {"source": self.ODD_IDS[1:], "partitions": [0, 17, *self.ODD_NUMBERS], "max_delay_ms": [86_400_001, *self.ODD_NUMBERS],
                                      "idle_after_ms": [0, 99, 86_400_001, *self.ODD_NUMBERS[1:]]})
        return self.post("/sources", body)

    def event(self, chance):
        spread = chance.choice([2, 10, 10, 30, 90])
        data = {"k": chance.choice(["a", "b", "b", 1, True, None])}
        for name in ("v", "w"):
            if chance.random() < 0.8:
                data[name] = chance.choice(self.VALUES if chance.random() < 0.4 else [-7, 0, 2, 3, 40])
        return {"time": max(0, self.front + chance.randint(-spread, spread // 2)), "data": data}

    def batch(self, chance):
        if not self.sources:
            return self.open(chance)
        source = self.some(chance, self.sources, self.SOURCES)
        partitions = self.sources.get(source, {}).get("partitions", 1)
        body = {"partition": chance.randrange(partitions), "events": [self.event(chance) for _ in range(chance.choice([1, 1, 2, 3, 6]))]}
        mine = [name for where, name in self.producers if where == source]
        if mine and chance.random() < 0.6:
            name = chance.choice(mine)
            epoch, last = self.producers[source, name]
            epoch += chance.choice([0] * 12 + [-1, 1])
            body |= {"producer": name, "epoch": max(1, epoch), "sequence": max(1, last + chance.choice([1] * 10 + [0, 2, 3]))}
        step = self.post(f"/sources/{source}/batches", body)
        self.sent.append(step)
        return step

    def odd_batch(self, chance):
        step = json.loads(json.dumps(self.batch(chance)))
        body = step["options"]["json"]
        if "events" not in body:
            return step
        event = chance.choice(body["events"])
        where = chance.randint(0, 3)
        if where == 0:
            self.spoil(chance, event, {"time": [10**13 + 1, *self.ODD_NUMBERS[:-1]], "data": [None, [], 5, {"9": 1}, {"a-b": 1}, {"x" * 65: 1}]})
        elif where == 1:
            event["data"]["v"] = chance.choice(self.ODD_VALUES)
        elif where == 2:
            body["events"] = chance.choice([None, [], {}, [5], body["events"] * 201, [*body["events"], None]])
        else:
            self.spoil(chance, body, {"partition": [3, 16, *self.ODD_NUMBERS], "producer": self.ODD_IDS, "epoch": [0, *self.ODD_NUMBERS],
                                      "sequence": [0, *self.ODD_NUMBERS]})
        return step

    def again(self, chance):
        """An earlier batch once more, with its members in another order, or with a small difference."""
        if not self.sent:
            return self.batch(chance)
        step = json.loads(json.dumps(chance.choice(self.sent)))
        body, source = step["options"]["json"], step["path"].split("/")[2]
        if body.get("producer") and chance.random() < 0.7:
            body["epoch"] = self.producers.get((source, body["producer"]), [1])[0]
        event = body["events"][0]
        event["data"] = dict(reversed(event["data"].items()))
        difference = chance.random()
        if difference < 0.1:
            event["time"] += 1
        elif difference < 0.2:
            event["data"]["k"] = chance.choice([1, True, None])
        elif difference < 0.3:
            event["note"] = 1
        elif difference < 0.35:
            body["partition"] = 0
        return step

    def register(self, chance):
        source = self.some(chance, self.sources, self.SOURCES)
        if chance.random() < 0.3:
            return self.read(f"/sources/{source}/producers/{chance.choice(self.PRODUCERS + ['w3'])}")
        name = chance.choice(self.ODD_IDS[1:]) if chance.random() < 0.1 else chance.choice(self.PRODUCERS)
        return self.post(f"/sources/{source}/producers", {"producer": name})

    def steps(self, chance):
        steps = []
        for _ in range(chance.choice([0, 0, 1, 2, 3])):
            if chance.random() < 0.5:
                op = chance.choice(["eq", "ne", "lt", "le", "gt", "ge"])
                steps.append({"filter": {"field": chance.choice("kvw"), "op": op, "value": chance.choice(self.VALUES)}})
            else:
                left, right = (chance.choice([{"field": "v"}, {"field": "w"}, {"value": chance.choice([0, 3, -2, 10**12])}]) for _ in range(2))
                op = chance.choice(["add", "sub", "mul", "div", "mod"])
                steps.append({"set": {"field": chance.choice(["v", "w", "k", "z"]), "op": op, "left": left, "right": right}})
        return steps

    def definition(self, chance):
        ops = ["count", "sum", "min", "max", "first", "last"]
        aggregates = []
        for number, op in enumerate(chance.sample(ops, chance.choice([1, 2, 3]))):
            item = {"name": f"a{number}", "op": op}
            if op != "count" or chance.random() < 0.3:
                item["field"] = chance.choice("vwk")
            aggregates.append(item)
        body = {
            "pipeline": chance.choice(self.PIPELINES), "source": self.some(chance, self.sources, self.SOURCES), "steps": self.steps(chance),
            "key": chance.choice([["k"], ["k"], [], ["v", "k"], ["none"]]), "aggregates": aggregates,
            "window": chance.choice([tumbling(10), tumbling(40), hopping(20, 5), hopping(30, 20), hopping(24, 2), tumbling(1)]),
        }
        for name, choices in (("start", ["earliest", "latest", "earliest", None]), ("emit", ["update", "close", "close", None]),
                              ("allowed_lateness_ms", [0, 5, 30, None])):
            if chance.random() < 0.7:
                body[name] = chance.choice(choices)
        if self.checkpoint >= 2:
            self.join_up(chance, body)
        return body

    def join_up(self, chance, body):
        """Sessions, and joins of what is there, mostly with a second source."""
        if chance.random() < 0.5:
            body["window"] = session(chance.choice([1, 4, 12, 30]))
        others = [name for name in self.sources if name != body["source"]] or self.SOURCES
        if chance.random() < 0.6:
            pairs = [{"field": "k", "partner": "k"}, {"field": "v", "partner": "w"}]
            body["join"] = {
                "kind": chance.choice(["interval", "version"]), "source": chance.choice(others) if chance.random() < 0.95 else body["source"],
                "on": pairs[: chance.choice([1, 1, 1, 2])], "type": chance.choice(["inner", "outer", "outer"]),
                "before_ms": chance.choice([0, 3, 20]), "after_ms": chance.choice([0, 3, 20]), "prefix": chance.choice(["p_", "p_", "_"]),
            }
            body["key"] = chance.choice([["k"], [], ["p_v"], ["k", "p_w"]])
            for item in body["aggregates"]:
                if "field" in item and chance.random() < 0.6:
                    item["field"] = chance.choice(["p_v", "p_w", "p_k"])

    def pipeline(self, chance):
        if not self.sources:
            return self.open(chance)
        return self.post("/pipelines", self.definition(chance))

    def odd_pipeline(self, chance):
        body = self.definition(chance)
        windows = [None, 5, {}, {"type": "x"}, tumbling(0), tumbling(604_800_001), tumbling(None), hopping(60, 61), hopping(60, 4), hopping(60, None), hopping(0, 1)]
        steps = [5, {}, [5], [{}], [{"filter": {}}], [{"filter": {"field": "9"}}], [{"filter": {"field": "k", "op": "eq"}}], [{"set": {"field": "k", "op": "eq"}}],
                 [{"set": {"field": "k", "op": "add", "left": {"field": "k", "value": 1}}}], [{"filter": {}, "set": {}}]]
        aggregates = [None, [], {}, [5], [{}], [{"name": "a", "op": "avg"}], [{"name": "a", "op": "sum"}], [{"name": "a", "op": "count"}] * 2]
        if self.checkpoint >= 2:
            windows += [session(0), session(86_400_001), session("5"), {"type": "session"}]
            if isinstance(body.get("join"), dict) and chance.random() < 0.6:
                self.spoil(chance, body["join"], {
                    "kind": ["x", 5, None], "source": self.ODD_IDS, "type": ["left", None], "before_ms": [86_400_001, *self.ODD_NUMBERS],
                    "after_ms": [86_400_001, *self.ODD_NUMBERS], "prefix": ["", "1", "p" * 33, 5, None],
                    "on": [None, [], {}, [5], [{}], [{"field": "k"}], [{"field": "k", "partner": "9"}], [{"field": "k", "partner": "k"}] * 4]})
                return self.post("/pipelines", body)
            if chance.random() < 0.1:
                body["join"] = chance.choice([5, [], "x", {}])
                return self.post("/pipelines", body)
        return self.post("/pipelines", self.spoil(chance, body, {
            "pipeline": self.ODD_IDS[1:], "source": self.ODD_IDS, "start": ["now", 5, ""], "steps": steps, "key": [None, {}, ["k", "k"], [5], list("abcd")],
            "window": windows, "aggregates": aggregates, "allowed_lateness_ms": [86_400_001, *self.ODD_NUMBERS[1:]], "emit": ["x", 1]}))

    def delete(self, chance):
        return {"method": "DELETE", "path": f"/pipelines/{self.some(chance, self.pipelines, self.PIPELINES)}", "options": {}}

    def page(self, chance):
        return {"limit": chance.choice([None, "1", "2", "3", "200", "0", "201", "x"]), "after": chance.choice([None, "NEXT", "NEXT", "NEXT"])}

    def table(self, chance):
        name = self.some(chance, self.pipelines, self.PIPELINES)
        params = self.page(chance)
        if chance.random() < 0.4:
            length = len(self.pipelines.get(name, {}).get("key", ["k"]))
            key = [chance.choice(["a", "b", 1, True, None]) for _ in range(length if chance.random() < 0.9 else length + 1)]
            params["key"] = chance.choice(["x", "", "5"]) if chance.random() < 0.05 else json.dumps(key)
        return self.read(f"/pipelines/{name}/table", params)

    def changes(self, chance):
        name = self.some(chance, self.pipelines, self.PIPELINES)
        after = chance.choice([None, "0", "1", "5", "30", "200", "1000000000000000", "1000000000000001", "-1", "01", "x"])
        # `after` is a number here and no cursor, so it must not go through the list of cursors.
        params = {"after": after, "limit": chance.choice([None, None, "1", "3", "500", "501", "0"])}
        return self.read(f"/pipelines/{name}/changes", params)

    def look(self, chance):
        name = chance.choice(["/sources", "/pipelines", "source", "pipeline", "pipeline"])
        if name.startswith("/"):
            return self.read(name, self.page(chance))
        known, names = (self.sources, self.SOURCES) if name == "source" else (self.pipelines, self.PIPELINES)
        return self.read(f"/{name}s/{self.some(chance, known, names)}")

    def log(self, chance):
        return self.read(f"/sources/{self.some(chance, self.sources, self.SOURCES)}/events", self.page(chance))

    def odd(self, chance):
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": chance.choice(["/sources", "/pipelines", "/sources/s/batches", "/sources/s/producers"]), "options": {"content": content}},
            {"method": chance.choice(["DELETE", "PUT", "POST"]), "path": chance.choice(["/sources/s", "/sources/s/events", "/pipelines/p/table"]), "options": {}},
            {"method": "GET", "path": chance.choice(["/nothing", "/sources/s/batches", "/sources/s/more", "/pipelines/p/rows"]), "options": {}},
        ])

    def clock(self, chance):
        """Often to just the moment at which something falls due. When the clock has gone on, a read follows: it makes sure that whatever fell due has
        happened. Before that, going back would leave open whether the service had noticed."""
        ahead = [moment for moment in self.moments if moment >= self.now - 1]
        if ahead and chance.random() < 0.7:
            to = chance.choice(ahead) + chance.choice([-1, 0, 0, 1])
        elif chance.random() < 0.15:
            to = self.now - chance.choice([1, 60, 200, 5000])
        else:
            to = self.now + chance.choice([1, 1, 40, 100, 250, 1000])
        if to > self.now:
            self.next.append(self.read("/sources", {"limit": "200"}))
        self.now = to
        return {"clock": {"set_ms": to}}


class Journey(BaseJourney):
    """One version after the other on the same store. Clients keep every receipt and every change they were shown. What has to hold then follows from
    these alone, by the model. There is no ticker here: the clock moves only when a check moves it, and each start sets it back to where it began."""

    MANY = 70  # More sources, producers and pipelines than one commit has keys.
    BULK_BATCHES, BULK_EVENTS = 200, 200
    WORKERS = 4
    IDLE_MS = 40_000
    DEFINITIONS = [
        # Windows that stay open over the change of version, with everything that has to be known of their rows.
        {"pipeline": "open", "source": "clicks", "key": ["page"], "window": tumbling(100_000), "allowed_lateness_ms": 50_000,
         "aggregates": [count(), over("v", "sum"), over("v", "min"), over("v", "max"), over("id", "first"), over("id", "last")]},
        {"pipeline": "closing", "source": "clicks", "key": ["user"], "window": hopping(3000, 1000), "emit": "close", "allowed_lateness_ms": 2000,
         "aggregates": [count(), over("v", "max"), over("page", "first")]},
        {"pipeline": "bulk", "source": "bulk", "key": ["k"], "window": tumbling(1000), "emit": "close", "aggregates": [count(), over("n", "sum")]},
    ]
    # What version 2 adds, over things that version 1 stored.
    JOINED = [
        {"pipeline": "visits", "source": "clicks", "start": "earliest", "key": ["user"], "window": session(120), "allowed_lateness_ms": 1000,
         "aggregates": [count(), over("v", "min")]},
        {"pipeline": "matched", "source": "clicks", "start": "earliest", "key": ["p_page"], "window": session(400), "allowed_lateness_ms": 1000,
         "join": {"kind": "interval", "source": "orders", "on": [{"field": "user", "partner": "user"}], "type": "outer", "before_ms": 50,
                  "after_ms": 50, "prefix": "p_"},
         "aggregates": [count(), over("p_v", "max")]},
        {"pipeline": "latest_of", "source": "clicks", "start": "latest", "key": ["p_page"], "window": tumbling(100_000), "allowed_lateness_ms": 50_000,
         "join": {"kind": "version", "source": "orders", "on": [{"field": "user", "partner": "user"}], "type": "inner", "prefix": "p_"},
         "aggregates": [count(), over("p_id", "last")]},
    ]

    def __init__(self, server):
        super().__init__(server)
        self.sources = {}  # source -> as it was shown when it was created
        self.pipelines = {}  # pipeline -> as it was shown when it was created
        self.batches = []  # (receipt, events)
        self.shown = {}  # pipeline -> changes that clients have seen
        self.producers = {}  # (source, producer) -> [epoch, last sequence]
        self.replays = []  # (path, body, receipt)
        self.numbers = 0
        self.lock = threading.Lock()
        self.chance = random.Random(7)

    # What clients do

    def create_source(self, name, **options):
        body = {"source": name, "partitions": 1, "max_delay_ms": 100, "idle_after_ms": None, **options}
        self.sources[name] = self.ask("POST", "/sources", 201, json=body)["source"]

    def create_pipeline(self, definition):
        self.pipelines[definition["pipeline"]] = self.ask("POST", "/pipelines", 201, json=definition)["pipeline"]

    def register(self, source, name):
        found = self.ask("POST", f"/sources/{source}/producers", json={"producer": name})["producer"]
        self.producers[source, name] = [found["epoch"], found["last_sequence"]]
        return found

    def events(self, chance, size, around):
        with self.lock:
            first, self.numbers = self.numbers, self.numbers + size
        return [{"time": max(0, around + chance.randint(-300, 100)), "data": {"id": f"j{first + n}", "page": chance.choice(PAGES),
                 "user": chance.choice(USERS), "v": chance.randint(0, 999)}} for n in range(size)]

    def append(self, source, events, partition=0, producer=None):
        path, body = f"/sources/{source}/batches", {"partition": partition, "events": events}
        if producer:
            state = self.producers[source, producer]
            body |= {"producer": producer, "epoch": state[0], "sequence": state[1] + 1}
        response = self.insist("POST", path, json=body) if producer else self.http.post(path, json=body)
        expect(response.status_code == 201, path, response.status_code, response.text)
        receipt = response.json()["batch"]
        self.batches.append((receipt, events))
        if producer:
            state[1] += 1
            self.replays.append((path, body, receipt))
        return receipt

    def insist(self, method, path, **options):
        """Ask until there is an answer."""
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    return response
                facts = f"{response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                facts = type(error).__name__
            expect(time.time() < end, method, path, "got no answer for 40 s, at last", facts)
            time.sleep(0.1)

    def use(self, version):
        self.version = version
        if not self.sources:
            self.begin()
        for number in range(40):
            source = "orders" if number % 4 == 3 else "clicks"
            events = self.events(self.chance, 3, 2000 + 60 * number)
            self.append(source, events, number % 2 if source == "clicks" else 0, f"w{number % 5}")
            if number % 10 == 0:
                self.server.clock(advance_ms=150)
        for name in self.pipelines:
            self.shown[name] = self.changes_of(name)

    def begin(self):
        """The first version: many small things, one long log, and things that are not finished."""
        # The partition 2 of the clicks gets no events. It holds back until it falls idle, long after the change of version.
        self.create_source("clicks", partitions=3, idle_after_ms=self.IDLE_MS)
        self.create_source("orders")
        self.create_source("bulk", max_delay_ms=0)
        for definition in self.DEFINITIONS:
            self.create_pipeline(definition)
        # Two ids that were used before; one of them is in use again.
        for name in ("gone", "anew"):
            self.create_pipeline({**self.DEFINITIONS[0], "pipeline": name})
        self.append("clicks", self.events(self.chance, 5, 1000))
        for name in ("gone", "anew"):
            self.ask("DELETE", f"/pipelines/{name}")
            del self.pipelines[name]
        self.create_pipeline({**self.DEFINITIONS[0], "pipeline": "anew"})
        for source in ("clicks", "orders"):
            for number in range(5):
                self.register(source, f"w{number}")
        for number in range(self.WORKERS):
            self.register("clicks", f"m{number}")
        for number in range(self.MANY):
            self.create_source(f"many-{number}")
            self.create_pipeline({**self.DEFINITIONS[0], "pipeline": f"many-{number}", "source": f"many-{number}"})
            self.append(f"many-{number}", self.events(self.chance, 2, 500))
            self.register("orders", f"x{number}")
        self.register("bulk", "loader")
        for batch in range(self.BULK_BATCHES):
            events = [{"time": batch * 200 + n, "data": {"k": n % 40, "n": n}} for n in range(self.BULK_EVENTS)]
            self.append("bulk", events, 0, "loader")

    def changes_of(self, name):
        changes = []
        while True:
            response = self.insist("GET", f"/pipelines/{name}/changes", params={"after": len(changes), "limit": 500})
            expect(response.status_code == 200, name, response.status_code, response.text)
            page = response.json()
            changes += page["changes"]
            if len(changes) >= page["seq"] or not page["changes"]:
                return changes

    def pages(self, path, member):
        items, params = [], {"limit": 200}
        while True:
            page = self.ask("GET", path, params=params)
            items += page[member]
            if page["next"] is None:
                return items
            params = {"limit": 200, "after": page["next"]}

    def first_request(self):
        return "GET", "/pipelines/bulk/table"

    def meanwhile(self, number, before):
        """Each worker has a producer, so that it can ask again, and nobody else sends under its name."""
        worker, kind = number % self.WORKERS, number // self.WORKERS % 3
        chance = random.Random(number)
        if kind == 0:
            self.append("clicks", self.events(chance, 2, 4000 + 10 * number), worker % 2, f"m{worker}")
        elif kind == 1:
            name = chance.choice(["open", "closing", "bulk"])
            response = self.insist("GET", f"/pipelines/{name}/changes", params={"limit": 20})
            expect(response.status_code == 200, name, response.status_code, response.text)
            has(response.json()["changes"], self.shown[name][:20], name)
        else:
            path, body, receipt = self.replays[chance.randrange(40)]
            response = self.insist("POST", path, json=body)
            expect(response.status_code == 201 and response.json()["batch"] == receipt, "a repeated batch got", response.text, "instead of", receipt)

    # What has to hold

    def model(self):
        """What follows from everything that clients were told, at the present time."""
        model = Model()
        sources = deque(sorted(self.sources.values(), key=lambda shown: shown["created_at"]))
        latest = [shown for shown in self.pipelines.values() if shown["start"] == "latest"]
        latest = deque(sorted(latest, key=lambda shown: (shown["starts_after"], shown["created_at"])))

        def create(last_position, until):
            while sources and sources[0]["created_at"] <= until:
                shown = sources.popleft()
                model.create_source(shown, shown["created_at"])
            while latest and latest[0]["starts_after"] <= last_position:
                shown = latest.popleft()
                model.create_pipeline(shown, shown["created_at"])

        for receipt, events in sorted(self.batches, key=lambda batch: batch[0]["first_position"]):
            create(receipt["first_position"] - 1, receipt["at"])
            expect(model.position == receipt["first_position"] - 1, "no client was told of the positions before", receipt)
            model.append(receipt["source"], receipt["partition"], events, receipt["at"])
        now = max(self.server.clock(advance_ms=0), model.clock)
        create(model.position, now)
        model.advance(now)
        for shown in self.pipelines.values():
            if shown["start"] == "earliest":
                model.create_pipeline(shown, shown["created_at"])
        return model

    def checks(self, before):
        found = [("logs are there", self.check_logs), ("tables and changes are there", self.check_pipelines),
                 ("new members have their values", self.check_members), ("producers go on", self.check_producers),
                 ("open windows go on", self.check_going_on), ("partitions fall idle when it is time", self.check_idle),
                 ("ids of deleted pipelines are free", self.check_deleted)]
        if self.version >= 2:
            found.append(("new pipelines over old logs", self.check_joined))
        return found

    def check_logs(self):
        model = self.model()
        for name in ["clicks", "orders", "bulk", "many-0", f"many-{self.MANY - 1}"]:
            has(self.pages(f"/sources/{name}/events", "events"), model.sources[name].log, name)
        listed = self.pages("/sources", "sources")
        expect([source["source"] for source in listed] == list(self.sources), "other sources or another order")
        for source in listed:
            has(source, model.sources[source["source"]].shown(), source["source"])

    def check_pipelines(self):
        self.compare(self.model(), self.pipelines)

    def compare(self, model, names):
        for name in names:
            view, changes = model.pipelines[name], self.changes_of(name)
            earlier = self.shown.get(name, [])
            has(changes[: len(earlier)], earlier, f"earlier changes of {name}")
            has(changes, view.changes, f"changes of {name}")
            has(self.pages(f"/pipelines/{name}/table", "rows"), view.table(), f"table of {name}")
            has(self.ask("GET", f"/pipelines/{name}")["pipeline"], model.shown(name), name)
            self.shown[name] = changes

    def check_members(self):
        listed = self.pages("/pipelines", "pipelines")
        expect([pipeline["pipeline"] for pipeline in listed] == list(self.pipelines), "other pipelines or another order")
        for pipeline in listed:
            members = ("source", "start", "key", "window", "aggregates", "emit", "created_at")
            has(pipeline, {name: self.pipelines[pipeline["pipeline"]][name] for name in members}, pipeline["pipeline"])
            expect(self.version < 2 or "join" in pipeline, pipeline["pipeline"], "has no member join")

    def check_producers(self):
        for (source, name), state in self.producers.items():
            found = self.ask("GET", f"/sources/{source}/producers/{name}")["producer"]
            has(found, {"epoch": state[0], "last_sequence": state[1]}, name)
        for path, body, receipt in self.replays[:30] + self.replays[-30:]:
            expect(self.ask("POST", path, 201, json=body)["batch"] == receipt, "a repeated batch got another answer")
            other = {**body, "events": [{"time": 1, "data": {}}]}
            has(self.ask("POST", path, 409, json=other)["error"], {"code": "sequence_reused"}, "another batch under the same sequence")
        old = self.producers["clicks", "w0"][:]
        found = self.register("clicks", "w0")
        has(found, {"epoch": old[0] + 1, "last_sequence": old[1]}, "registering again")
        body = {"partition": 0, "events": [{"time": 1, "data": {}}], "producer": "w0", "epoch": old[0], "sequence": old[1] + 1}
        refused = self.ask("POST", "/sources/clicks/batches", 409, json=body)["error"]
        has(refused, {"code": "wrong_epoch", "epoch": old[0] + 1}, "the old epoch")
        self.replays = [replay for replay in self.replays if (replay[0], replay[1]["producer"]) != ("/sources/clicks/batches", "w0")]

    def check_going_on(self):
        """Rows for windows that the version before has begun, also before their first row and behind their last one."""
        for number, around in enumerate((300, 3000, 9000, 700, 20_000)):
            self.append("clicks", self.events(self.chance, 6, around), number % 2, f"w{number % 5}")
        self.append("bulk", [{"time": 60_000, "data": {"k": 0, "n": 1}}], 0, "loader")
        self.compare(self.model(), ["open", "closing", "bulk", "anew"])

    def check_idle(self):
        """The last partition of the clicks has no events. It falls idle on time, and a viewer hears of it although nobody asks."""
        shown = self.ask("GET", "/sources/clicks")["source"]
        expect(not shown["progress"][2]["idle"], "the partition was idle before its time")
        viewer = Viewer(self.server, "closing").start()
        due = shown["created_at"] + self.IDLE_MS
        self.server.clock(set_ms=due - 1)
        expect(not self.ask("GET", "/sources/clicks")["source"]["progress"][2]["idle"], "the partition fell idle too early")
        self.server.clock(set_ms=due)
        # The model tells what has to come, without a request to the service.
        wanted = self.model().pipelines["closing"].changes
        expect(wanted[-1]["at"] == due, "this check needs a change at the idle moment")
        end = time.time() + 8
        while len(viewer.changes) < len(wanted) and time.time() < end:
            time.sleep(0.1)
        viewer.end()
        expect(not viewer.wrong, "a viewer was sent", viewer.wrong[:3])
        has(viewer.changes, wanted, "live changes")

    def check_deleted(self):
        self.ask("GET", "/pipelines/gone", 404)
        self.create_pipeline({**self.DEFINITIONS[0], "pipeline": "gone"})
        self.append("clicks", self.events(self.chance, 3, 30_000), 1)
        self.compare(self.model(), ["gone"])
        self.ask("DELETE", "/pipelines/gone")
        del self.pipelines["gone"], self.shown["gone"]

    def check_joined(self):
        for definition in self.JOINED:
            self.create_pipeline(definition)
        names = [definition["pipeline"] for definition in self.JOINED]
        self.compare(self.model(), names)
        for number in range(12):
            self.append(("clicks", "orders")[number % 2], self.events(self.chance, 3, 30_000 + 50 * number), 0)
        self.compare(self.model(), names)


__all__ = ["EARLY_KINDS", "KINDS", "WRONG", "Fuzz", "Journey", "Load"]
