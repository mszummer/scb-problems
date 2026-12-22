"""webhook_dispatch for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade."""

import hashlib
import hmac
import json
import random
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from math import inf

import httpx
from task import PATIENCE_S, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

HOOK = "https://hooks.example.com/"
LONG_MS, SHORT_MS = 300_000, 1_000  # Leases: one that outlives every measurement, and one of a sender who forgets.
QUEUE_LEASE_MS = 31_000  # After this the platform delivers a request again that nobody has acknowledged. It goes by the manual clock, too.
SECRET = "correct-horse-battery-{}"
# How the kinds of requests are called in the specification.
KINDS = {
    "publish": "`POST /events` for 3 to 6 endpoints, half of them with a `source_id`; one in ten was published before",
    "wide": "`POST /events` for 40 endpoints",
    "work": "`POST /claims` for up to 4 deliveries, then a result for each; counted as one",
    "delivery": "`GET /deliveries/{id}`",
    "fanout": "`GET /events/{id}/deliveries`, mostly of a late event",
    "event": "`GET /events/{id}`, any event",
    "page": "`GET /endpoints/{id}/deliveries`, the first page",
    "change": "`PATCH /endpoints/{id}` with other `event_types`",
    "batch": "`POST /event-batches` with 7 new events and up to 2 duplicates",
    "pause": "`POST /endpoints/{id}/disable`, a look at its deliveries, and `POST /endpoints/{id}/enable`; counted as one",
}
# The texts for checkpoints that do not have everything yet: {kind: (first checkpoint at which the text above is right, the text before that)}.
EARLY_KINDS = {"publish": (5, "`POST /events` for about 3 endpoints")}


# The rules of the specification that both parts need


def outcome_of(attempt):
    """What an attempt that is over was worth."""
    code = attempt["status_code"]
    if code is None or code < 200 or code in (408, 425, 429) or 300 <= code < 400 or code >= 500:
        return "retryable"
    return "success" if code < 300 else "permanent"


def waiting_since(at):
    return {"status": "pending", "next_attempt_at": at, "finished_at": None, "failure_reason": None}


def after(attempt, retry, asked_ms=0):
    """What a delivery is after this attempt of it has ended, for an endpoint with this retry rule."""
    outcome, end = outcome_of(attempt), attempt["finished_at"]
    if outcome == "success":
        return {"status": "succeeded", "next_attempt_at": None, "finished_at": end, "failure_reason": None}
    if outcome == "retryable":
        if retry and attempt["number"] < retry["max_attempts"]:
            delay = min(retry["max_delay_ms"], retry["base_ms"] * retry["factor"] ** (attempt["number"] - 1))
            return waiting_since(end + max(delay, asked_ms if attempt["status_code"] in (429, 503) else 0))
        if not retry and attempt["status"] == "expired":
            return waiting_since(end)
    reason = "permanent" if outcome == "permanent" else "exhausted"
    return {"status": "failed", "next_attempt_at": None, "finished_at": end, "failure_reason": reason}


def states_of(delivery, attempts, retry, asked=lambda _: 0):
    """Everything a delivery has been: waiting, under way, waiting again and so on, up to now."""
    states = [{**waiting_since(delivery["created_at"]), "attempt_count": 0}]
    for number, attempt in enumerate(attempts, 1):
        begun = {"status": "in_flight", "next_attempt_at": None, "finished_at": None, "failure_reason": None, "attempt_count": number}
        states.append(begun)
        if attempt["status"] != "in_flight":
            states.append({**after(attempt, retry, asked(attempt["id"])), "attempt_count": number})
    return states


def trailing_failures(attempts):
    """How many attempts failed since the last success, at least and at most: which of two came first at one time is not shown."""
    ended = [a for a in attempts if a["status"] != "in_flight"]
    last = max((a["finished_at"] for a in ended if a["status"] == "succeeded"), default=-1)
    failures = [a["finished_at"] for a in ended if a["status"] != "succeeded"]
    return sum(at > last for at in failures), sum(at >= last for at in failures)


def sign(secret, headers, body):
    content = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.{body}"
    return "v1=" + hmac.new(secret.encode(), content.encode(), hashlib.sha256).hexdigest()


def check_request(claim, event, url, secret, version):
    """The request of a claim tells about this event, and is signed if there is a secret."""
    attempt, request = claim["attempt"], claim["request"]
    expect((request["method"], request["url"]) == ("POST", url), "request", request["method"], request["url"], "instead of", url)
    expect(json.loads(request["body"]) == {name: event[name] for name in ("id", "type", "created_at", "payload")}, "body", request["body"])
    if version >= 2:
        headers = {"content-type": "application/json", "webhook-id": str(event["id"]), "webhook-attempt": str(attempt["number"]),
                   "webhook-timestamp": str(attempt["claimed_at"] // 1000)}
        if secret:
            headers["webhook-signature"] = sign(secret, headers, request["body"])
        expect(request["headers"] == headers, "headers", request["headers"], "instead of", headers)


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, cursor = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **cursor})
        items += body[member]
        if body["next"] is None:
            return items
        cursor = {"after": body["next"]}


def side_by_side(function, items, workers=8):
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(function, items))


class Stall:
    """Faults for the proxy: one call to the store takes effect, but its reply comes late. So the instance that asked is stuck. `before` is how many
    calls go through first."""

    def __init__(self, seconds, before=0):
        self.stall_s, self.before, self.met = seconds, before, threading.Event()

    def decide(self, op, body=b""):
        if self.met.is_set() or op.startswith(("q.", "group.")):
            return None
        if self.before:
            self.before -= 1
            return None
        self.met.set()
        return "stall"


class Mute:
    """Faults for the proxy: everything is stored, but no answer and no acknowledgement gets out."""

    stall_s = 0.0

    def decide(self, op, body=b""):
        return "refuse" if op in ("q.publish", "q.ack") else None


class Killer:
    """Faults for the proxy: all instances are killed at some of the first changes of the store. The change has taken effect or not, in turn. Random
    kills hardly ever land between two commits that belong together."""

    stall_s = 0.0
    AT = {1: "lose", 2: "refuse", 4: "lose", 7: "refuse"}

    def __init__(self, server):
        self.server, self.changes = server, 0

    def decide(self, op, body=b""):
        if not op.startswith(("a.commit", "s.put", "s.add", "s.delete", "l.append")):
            return None
        self.changes += 1
        verdict = self.AT.get(self.changes)
        if verdict:
            self.server.kill()
        return verdict


class Store:
    """Everything that is stored, read at a quiet time."""

    def __init__(self, ask):
        self.endpoints = {e["id"]: e for e in pages(ask, "/endpoints", "endpoints")}
        self.events = {e["id"]: e for e in pages(ask, "/events", "events")}
        lists = side_by_side(lambda number: pages(ask, f"/endpoints/{number}/deliveries", "deliveries"), self.endpoints)
        self.lists = dict(zip(self.endpoints, lists))
        for number, own in self.lists.items():
            expect(all(d["endpoint_id"] == number for d in own), "foreign deliveries in the list of endpoint", number)
            ids = [d["id"] for d in own]
            expect(ids == sorted(set(ids)), "the deliveries of endpoint", number, "are not in order")
        self.deliveries = dict(sorted((d["id"], d) for own in lists for d in own))
        begun = [d for d in self.deliveries.values() if d["attempt_count"]]
        found = side_by_side(lambda d: pages(ask, f"/deliveries/{d['id']}/attempts", "attempts"), begun)
        self.attempts_of = defaultdict(list) | {d["id"]: own for d, own in zip(begun, found)}
        self.attempts = dict(sorted((a["id"], a) for own in found for a in own))
        self.of_event = defaultdict(list)
        for delivery in self.deliveries.values():
            self.of_event[delivery["event_id"]].append(delivery)
        self.of_endpoint = defaultdict(list)
        for attempt in self.attempts.values():
            self.of_endpoint[attempt["endpoint_id"]].append(attempt)

    def check_numbers(self):
        """Things are numbered in the order in which they were made, without gaps, and time never ran backwards meanwhile."""
        for name, things, at in (("events", self.events, "created_at"), ("deliveries", self.deliveries, "created_at"),
                                 ("attempts", self.attempts, "claimed_at")):
            expect(list(things) == list(range(1, len(things) + 1)), "the numbers of the", name, "have gaps, there are", len(things))
            times = [thing[at] for thing in things.values()]
            expect(times == sorted(times), "the times of the", name, "are not in the order of their numbers")
        places = [(d["event_id"], d["endpoint_id"]) for d in self.deliveries.values()]
        expect(places == sorted(places), "deliveries are not numbered by event and then by endpoint")

    def check_rules(self, rules, version, asked=lambda _: 0, closing=(), skip=()):
        """Every delivery has exactly the attempts that the rules give, and is what the last of them made of it. Endpoints that are
        `closing` may hold or skip it; those to `skip` have had several rules."""
        for number, delivery in self.deliveries.items():
            if delivery["endpoint_id"] in skip:
                continue
            own = self.attempts_of[number]
            expect([a["number"] for a in own] == list(range(1, delivery["attempt_count"] + 1)), "delivery", number, "has other attempts than",
                   delivery["attempt_count"], "in a row")
            states = states_of(delivery, own, rules.get(delivery["endpoint_id"]), asked)
            waited = iter(state for state in states if state["status"] == "pending")
            for attempt in own:
                state = next(waited, None)
                expect(state, "delivery", number, "was attempted after it was over, by attempt", attempt["id"])
                expect(attempt["claimed_at"] >= state["next_attempt_at"], "attempt", attempt["id"], "came before", state["next_attempt_at"])
                if attempt["status"] == "expired":
                    expect(attempt["finished_at"] == attempt["lease_expires_at"], "attempt", attempt["id"], "did not expire on time")
                if version >= 3:
                    outcome = None if attempt["status"] == "in_flight" else outcome_of(attempt)
                    expect(attempt["outcome"] == outcome, "attempt", attempt["id"], "has the outcome", attempt["outcome"], "not", outcome)
            last = dict(states[-1])
            if version < 3:
                del last["failure_reason"]
            if delivery["endpoint_id"] in closing and last["status"] == "pending":
                expect(delivery["status"] in ("pending", "held", "skipped"), "delivery", number, "is", delivery["status"])
                last["status"] = delivery["status"]
                if delivery["status"] == "skipped":
                    last |= {"next_attempt_at": None, "finished_at": delivery["finished_at"]}
                    expect(delivery["finished_at"] is not None, "delivery", number, "was skipped at no time")
            has(delivery, last, f"delivery {number}")

    def waiting(self):
        """The deliveries that can be claimed from some time on, in the order in which claims take them."""
        return sorted((d for d in self.deliveries.values() if d["status"] == "pending"), key=lambda d: (d["next_attempt_at"], d["id"]))


class Load(BaseLoad):
    MIX = {
        1: {"publish": 26, "wide": 4, "work": 34, "delivery": 12, "fanout": 10, "event": 7, "page": 7},
        2: {"publish": 25, "wide": 4, "work": 34, "delivery": 11, "fanout": 10, "event": 6, "page": 7, "change": 3},
        5: {"publish": 21, "wide": 4, "batch": 3, "work": 35, "delivery": 11, "fanout": 10, "event": 6, "page": 7, "change": 3},
        6: {"publish": 21, "wide": 4, "batch": 3, "work": 34, "delivery": 10, "fanout": 10, "event": 6, "page": 7, "change": 3, "pause": 2},
    }
    # Events. For every four there is one more endpoint, whose type nobody publishes. The measured requests publish about 700 more in each
    # half. With more than this the local runtime, which rewrites its whole state all the time, is slower than any solution.
    SIZES = {"small": 50, "large": 1000}
    TOPICS, WIDTH = 8, 40
    RETRIES = (None, {"max_attempts": 3, "base_ms": 400, "factor": 2, "max_delay_ms": 5_000},
               {"max_attempts": 2, "base_ms": 0, "factor": 1, "max_delay_ms": 0})

    def setup(self):
        if self.patient:
            # A change that is delivered again must not undo a later one. That needs enough of them to be seen.
            self.MIX = {since: {**mix, "change": 10} if since >= 2 else mix for since, mix in self.MIX.items()}
        self.next_leap = 0.0  # When the clock may leap again, see `work`.
        self.endpoints = {}  # id -> what is known of it: types (patterns), least (its filter), secret, retry, role
        self.sent = {}  # text of an event -> (when it was sent first, the body)
        self.events = {}  # id -> confirmed event
        self.told = {}  # event id -> (sent, answered)
        self.sources = []  # (body, event) of confirmed events with a source_id
        self.bodies = {}  # event id -> the body that its requests have
        self.claims = []  # (sent, answered, endpoint id or None, max, ids of the attempts)
        self.attempts = {}  # id -> {claimed: (sent, answered), shown, report, asked, reported: (sent, answered), closed}
        self.known = []  # ids of deliveries
        self.replays = []  # (path, options, status, answer)
        self.seen = []  # (sent, answered, delivery)
        self.fanouts = []  # (event id, its deliveries)
        self.first_pages = []  # (sent, answered, endpoint id, ids, whether that was all)
        self.changes = defaultdict(list)  # endpoint id -> [(sent, answered, types)]
        self.doubtful = defaultdict(list)  # endpoint id -> types of changes that were sent again, so an early copy may still come
        self.pauses = defaultdict(list)  # endpoint id -> [(disabling sent, answered, enabling sent, answered, missed)]
        self.turns = {}  # endpoint id -> a lock: one client at a time changes it
        self.refused = []  # (what was refused, a function that says what it has changed after all, or nothing)
        for topic in range(self.TOPICS):
            for place in range(3):
                self.add_endpoint([f"topic.t{topic}"], self.RETRIES[place], signed=place == 1)
        for place in range(self.WIDTH):
            self.add_endpoint(["wide.all"], self.RETRIES[place % 3])
        if self.checkpoint >= 2:
            for place in range(2):
                number = self.add_endpoint(["turn.a"], role="turning")
                self.changes[number].append((0.0, 0.0, ["turn.a"]))
        if self.checkpoint >= 4:
            self.add_endpoint(["topic.*"], least=250)
            self.add_endpoint(["topic.t1", "topic.**", "*.t1"], self.RETRIES[1], least=100)
        if self.checkpoint >= 6:
            for place in range(2):
                self.add_endpoint([f"topic.t{place}"], role="pausing")
                rule = {"max_attempts": 20, "base_ms": 0, "factor": 1, "max_delay_ms": 0}
                self.add_endpoint([f"topic.t{place + 2}"], rule, role="sick", health={"max_failures": 5, "window_ms": 0})

    def add_endpoint(self, types, retry=None, signed=False, least=None, role="plain", health=None):
        body = {"url": f"{HOOK}{role}/{len(self.endpoints)}", "event_types": types}
        secret = SECRET.format(len(self.endpoints)) if signed and self.checkpoint >= 2 else None
        retry = retry if self.checkpoint >= 3 else None
        if secret:
            body["secret"] = secret
        if retry:
            body["retry"] = retry
        if least is not None:
            body["filter"] = {"path": "order.amount", "op": "gte", "value": least}
        if health:
            body["health"] = health
        shown = self.answer("POST", "/endpoints", 201, json=body, headers={"Idempotency-Key": self.key()})["endpoint"]
        has(shown, {name: value for name, value in body.items() if name != "secret"}, "endpoint")
        with self.lock:
            self.endpoints[shown["id"]] = {"types": types, "least": least, "secret": secret, "retry": retry, "role": role, "url": body["url"]}
            self.turns[shown["id"]] = threading.Lock()
        return shown["id"]

    def size(self):
        return len(self.events)

    def fill_one(self, chance):
        if chance.random() < 0.25:
            self.add_endpoint([f"cold.{self.key().replace('-', '_')}"])
        self.publish(chance, "wide.all" if chance.random() < 0.05 else None)
        if chance.random() < 0.4:
            self.work(chance)

    # Asking

    def draw(self, count):
        faults = self.server.proxy.faults if self.patient and self.server.proxy else None
        if faults and not getattr(faults, "stubborn", 0):
            # The SDK sends a call again whose connection breaks, once and without a word. So an application only sees a failure when two
            # calls in a row fail, and with the harness's own rates that hardly ever happens. The part `lost` sees to that by itself.
            faults.lose, faults.refuse = 0.06, 0.05
        return super().draw(count)

    def ask_until(self, method, path, repeatable, **options):
        """The answer, and whether it took more than one request. Without patience there is only one."""
        end, again = time.time() + PATIENCE_S, False
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    return response, again
                facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                facts = f"{method} {path}: {type(error).__name__}"
            if not self.patient:
                raise ValueError(facts)
            if not repeatable:
                raise Unknown(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            again = True
            time.sleep(0.1)

    def change_by(self, chance, path, body, statuses=(200,), repeatable=False):
        """A POST. Most clients send a key; in bad times some do without one, and then may not learn what came of it."""
        key = None if self.patient and chance.random() < 0.2 else self.key()
        options = {"json": body, **({"headers": {"Idempotency-Key": key}} if key else {})}
        response, _ = self.ask_until("POST", path, bool(key) or repeatable, **options)
        expect(response.status_code in statuses, "POST", path, response.status_code, response.text)
        if key and chance.random() < 0.1:
            self.replays.append((path, options, response.status_code, response.json()))
        return response.json(), response.status_code

    # What an event is for

    def some(self, chance, things):
        """One of these. In bad times most requests meet on the first three, so that they really get in each other's way."""
        return chance.choice(things[:3] if self.patient and chance.random() < 0.6 else things)

    def served(self):
        """The endpoints that get anything."""
        with self.lock:
            return [number for number, endpoint in self.endpoints.items() if not endpoint["types"][0].startswith("cold.")]

    def types_during(self, number, sent, answered):
        """Every set of types that a changing endpoint can have had at some moment between these two."""
        found = list(self.doubtful[number])
        for change_sent, change_answered, types in self.changes[number]:
            if change_answered < sent:
                found = list(self.doubtful[number])
            if change_sent <= answered:
                found.append(types)
        return found

    def recipients(self, body, sent, answered):
        """The endpoints that have to get this event, and those that may."""
        must, may = set(), set()
        kind, amount = body["type"], body["payload"]["order"]["amount"]
        with self.lock:
            endpoints = list(self.endpoints.items())
        for number, endpoint in endpoints:
            if endpoint["role"] == "turning":
                with self.lock:
                    wanted = [kind in types for types in self.types_during(number, sent, answered)]
                (must if all(wanted) else may if any(wanted) else set()).add(number)
            elif kind in endpoint["types"] if endpoint["least"] is None else kind.startswith("topic.") and amount >= endpoint["least"]:
                must.add(number)
        return must, may | must

    def event_body(self, chance, kind=None):
        text = f"Event {self.key()}"
        topic = 0 if self.patient and chance.random() < 0.5 else chance.randrange(self.TOPICS)
        kind = kind or (f"turn.{chance.choice('ab')}" if self.checkpoint >= 2 and chance.random() < 0.15 else f"topic.t{topic}")
        order = {"amount": chance.randint(1, 500), "lines": [{"sku": f"sku-{chance.randrange(999)}", "count": n} for n in range(chance.randint(1, 6))]}
        body = {"type": kind, "payload": {"text": text, "order": order}}
        if self.checkpoint >= 5 and chance.random() < 0.5:
            body["source_id"] = text
        self.sent[text] = time.perf_counter(), body
        return body

    def confirm(self, event, body, sent):
        answered = time.perf_counter()
        has(event, {name: value for name, value in body.items() if name != "payload"}, "event")
        event = {**event, "payload": body["payload"]}
        with self.lock:
            expect(event["id"] not in self.events, "event", event["id"], "was given to two publications")
            self.events[event["id"]] = event
            self.told[event["id"]] = sent, answered
            if "source_id" in body:
                self.sources.append((body, event))
        least, most = map(len, self.recipients(body, sent, answered))
        expect(least <= event["delivery_count"] <= most, "event", event["id"], "of type", body["type"], "has", event["delivery_count"], "deliveries, not", most)

    # The kinds of requests

    def publish(self, chance, kind=None):
        if kind is None and self.sources and chance.random() < 0.1:
            return self.publish_again(chance)
        body = self.event_body(chance, kind)
        sent = time.perf_counter()
        # With a source_id an event can be sent again without a key: then it is a duplicate if it had arrived.
        sourced = "source_id" in body
        answer, status = self.change_by(chance, "/events", body, (200, 201) if sourced and self.patient else (201,), repeatable=sourced)
        expect(answer["event"]["payload"] == body["payload"], "payload of event", answer["event"]["id"])
        if self.checkpoint >= 5:
            expect(answer["duplicate"] is (status == 200), "duplicate is", answer["duplicate"], "with the status", status)
        self.confirm(answer["event"], body, sent)

    def publish_again(self, chance):
        """The producer does not know whether the event had arrived."""
        with self.lock:
            body, event = chance.choice(self.sources)
        shuffled = {**body, "payload": dict(reversed(body["payload"].items()))}
        answer, _ = self.change_by(chance, "/events", shuffled, (200,), repeatable=True)
        expect(answer["duplicate"] is True, "an event with a known source_id is no duplicate")
        has(answer["event"], event, "the event published first")

    def wide(self, chance):
        self.publish(chance, "wide.all")

    def batch(self, chance):
        """New events, one that repeats another one of them, and one that was there before."""
        bodies = [self.event_body(chance) for _ in range(7)]
        bodies[0].setdefault("source_id", bodies[0]["payload"]["text"])
        with self.lock:
            old = [chance.choice(self.sources)] if self.sources else []
        sent = time.perf_counter()
        entries = [*bodies, bodies[0], *(body for body, _ in old)]
        answer, _ = self.change_by(chance, "/event-batches", {"events": entries}, (201,))
        results = answer["results"]
        expect([r["duplicate"] for r in results] == [False] * 7 + [True] * (1 + len(old)), "duplicates in a batch")
        first = results[0]["event"]["id"]
        expect([r["event"]["id"] for r in results[:8]] == [*range(first, first + 7), first], "ids in a batch")
        for (_, event), result in zip(old, results[8:]):
            has(event, result["event"], "the event published first")
        for body, result in zip(bodies, results):
            self.confirm(result["event"], body, sent)

    def work(self, chance):
        """A sender takes some deliveries and reports what came of them. One in ten forgets about them."""
        body = {"max": chance.randint(1, 4), "lease_ms": LONG_MS}
        wanted = self.some(chance, self.served()) if chance.random() < 0.5 else None
        if wanted:
            body["endpoint_id"] = wanted
        forgets = chance.random() < 0.1
        if forgets:
            body["lease_ms"] = SHORT_MS
        reports = [self.report(chance) for _ in range(body["max"])]
        if chance.random() < 0.3:
            self.server.clock(advance_ms=chance.randint(20, 120))  # Retries fall due, and forgotten leases end.
        if self.patient and self.server.proxy:
            self.leap()
        sent = time.perf_counter()
        answer, _ = self.change_by(chance, "/claims", body)
        answered = time.perf_counter()
        claims = answer["claims"]
        ids = [claim["attempt"]["id"] for claim in claims]
        expect(len(ids) <= body["max"] and ids == sorted(set(ids)), "attempts", ids, "for a claim of", body["max"])
        with self.lock:
            self.claims.append((sent, answered, wanted, body["max"], ids))
            for claim in claims:
                attempt = claim["attempt"]
                expect(attempt["id"] not in self.attempts, "attempt", attempt["id"], "was given to two senders")
                self.attempts[attempt["id"]] = {"claimed": (sent, answered), "shown": attempt, "report": None, "asked": 0, "closed": None}
                self.known.append(attempt["delivery_id"])
        for claim in claims:
            self.judge_claim(claim, wanted, body["lease_ms"])
        if not forgets:
            for claim, report in zip(claims, reports):
                self.conclude(chance, claim["attempt"], report)

    def leap(self):
        """Now and then the clock leaps so far that every request under way counts as given up, and is delivered to another instance as well.
        Seldom enough that no lease of an attempt ends before its sender has reported, even if that takes a minute."""
        with self.lock:
            if time.perf_counter() < self.next_leap:
                return
            self.next_leap = time.perf_counter() + 8
        self.server.clock(advance_ms=QUEUE_LEASE_MS)

    def report(self, chance):
        draw = chance.random()
        if draw < 0.70:
            return {"status_code": chance.choice((200, 204))}
        if draw < 0.78:
            return {"status_code": 404}
        if draw < 0.86:
            return {"error": "connection refused"}
        if draw < 0.92 and self.checkpoint >= 3:
            return {"status_code": 429, "retry_after_ms": 700}
        return {"status_code": 500}

    def judge_claim(self, claim, wanted, lease_ms):
        attempt = claim["attempt"]
        endpoint = self.endpoints[attempt["endpoint_id"]]
        expect(wanted in (None, attempt["endpoint_id"]), "a claim for endpoint", wanted, "got", attempt["endpoint_id"])
        has(attempt, {"status": "in_flight", "lease_expires_at": attempt["claimed_at"] + lease_ms, "finished_at": None, "status_code": None,
                      "error": None}, "attempt")
        told = json.loads(claim["request"]["body"])
        sent, body = self.sent[told["payload"]["text"]]
        event = {"id": attempt["event_id"], "created_at": told["created_at"], "type": body["type"], "payload": body["payload"]}
        check_request(claim, event, endpoint["url"], endpoint["secret"], self.checkpoint)
        with self.lock:
            first = self.bodies.setdefault(attempt["event_id"], claim["request"]["body"])
        expect(first == claim["request"]["body"], "event", attempt["event_id"], "was told in two ways")

    def conclude(self, chance, attempt, report):
        number, endpoint = attempt["id"], self.endpoints[attempt["endpoint_id"]]
        if endpoint["role"] == "sick":
            report = {"status_code": 500}
        known = self.attempts[number]
        known |= {"report": report, "asked": report.get("retry_after_ms", 0), "reported": (time.perf_counter(), inf)}
        answer, _ = self.change_by(chance, f"/attempts/{number}/result", report)
        known["reported"] = known["reported"][0], time.perf_counter()
        known["closed"] = answer["attempt"]
        success = 200 <= report.get("status_code", 0) < 300
        has(answer["attempt"], {**attempt, "status": "succeeded" if success else "failed", "status_code": report.get("status_code"),
                                "error": report.get("error"), "finished_at": answer["attempt"]["finished_at"]}
            | ({"outcome": outcome_of({"status_code": report.get("status_code")})} if self.checkpoint >= 3 else {}), "attempt")
        wanted = after(answer["attempt"], endpoint["retry"], known["asked"])
        if self.checkpoint < 3:
            del wanted["failure_reason"]
        if endpoint["role"] in ("sick", "pausing") and wanted["status"] == "pending":
            del wanted["status"]
        has(answer["delivery"], {"id": attempt["delivery_id"], "attempt_count": attempt["number"], **wanted}, "delivery")

    def look_at(self, path, sent, deliveries):
        answered = time.perf_counter()
        with self.lock:
            self.seen += [(sent, answered, delivery) for delivery in deliveries]
        return answered

    def delivery(self, chance):
        if not self.known:
            return self.event(chance)
        # In bad times the late ones, since something is happening to them.
        number = chance.choice(self.known[-20:] if self.patient and chance.random() < 0.6 else self.known)
        sent = time.perf_counter()
        shown = self.ask(f"/deliveries/{number}")["delivery"]
        expect(shown["id"] == number, "delivery", shown["id"], "instead of", number)
        self.look_at("delivery", sent, [shown])

    def fanout(self, chance):
        """All deliveries of an event. One time in four it is an event that may be on its way just now: it is there as a whole or not at all."""
        with self.lock:
            last = max(self.events)
        number = last + chance.randint(1, 2) if chance.random() < 0.25 else max(1, last - chance.randrange(40))
        expected = number in self.told
        sent = time.perf_counter()
        response, _ = self.ask_until("GET", f"/events/{number}/deliveries", True, params={"limit": 200})
        if response.status_code == 404 and not expected:
            return
        expect(response.status_code == 200, "deliveries of event", number, response.status_code, response.text)
        shown = response.json()["deliveries"]
        self.look_at("fanout", sent, shown)
        with self.lock:
            self.fanouts.append((number, [(d["id"], d["endpoint_id"]) for d in shown]))
            self.known += [d["id"] for d in shown[:3]]

    def event(self, chance):
        with self.lock:
            wanted = self.events[chance.choice(list(self.events))]
        has(self.ask(f"/events/{wanted['id']}")["event"], wanted, "event")

    def page(self, chance):
        number = self.some(chance, self.served())
        sent = time.perf_counter()
        answer = self.ask(f"/endpoints/{number}/deliveries", {"limit": 50})
        shown = answer["deliveries"]
        answered = self.look_at("page", sent, shown)
        expect(answer["next"] is None or len(shown) == 50, "a page that is not full has a next one")
        self.first_pages.append((sent, answered, number, [d["id"] for d in shown], answer["next"] is None))

    def change(self, chance):
        """The owner of an endpoint wants other events. Nobody else changes it at the same time."""
        number = chance.choice([n for n, e in self.endpoints.items() if e["role"] == "turning"])
        with self.turns[number]:
            types = chance.choice((["turn.a"], ["turn.b"], ["turn.a", "turn.b"]))
            sent = time.perf_counter()
            with self.lock:
                place = len(self.changes[number])
                self.changes[number].append((sent, inf, types))
            response, again = self.ask_until("PATCH", f"/endpoints/{number}", True, json={"event_types": types})
            with self.lock:
                self.changes[number][place] = sent, time.perf_counter(), types
                if again:
                    self.doubtful[number].append(types)
            expect(response.status_code == 200, "PATCH", response.status_code, response.text)
            has(response.json()["endpoint"], {"id": number, "event_types": types, "url": self.endpoints[number]["url"]}, "endpoint")

    def pause(self, chance):
        """Disable an endpoint by hand and enable it again. Meanwhile nothing of it can be claimed."""
        number = chance.choice([n for n, e in self.endpoints.items() if e["role"] == "pausing"])
        missed = chance.choice(("send", "skip"))
        path = f"/endpoints/{number}"
        with self.turns[number]:
            times = [time.perf_counter()]
            for step, wanted in (("disable", {"status": "disabled", "disabled_reason": "manual"}),
                                 ("enable", {"status": "active", "disabled_reason": None, "disabled_at": None, "consecutive_failures": 0})):
                if step == "enable":
                    shown = self.ask(f"{path}/deliveries", {"limit": 200})["deliveries"]
                    expect(all(d["status"] != "pending" for d in shown), "a delivery of a disabled endpoint is pending")
                    times.append(time.perf_counter())
                answer = self.answer("POST", f"{path}/{step}", 200, json={"missed": missed}, headers={"Idempotency-Key": self.key()})
                has(answer["endpoint"], {"id": number, **wanted}, step)
                times.append(time.perf_counter())
            self.pauses[number].append((*times, missed))

    # Refusals. Each function below makes a situation in which a change has to be refused, and returns the request, the status and code of the
    # refusal, a function that takes the reason away, and one that says whether the change was made after all.

    REFUSALS = (  # (from which checkpoint on, function), the latest first
        (13, "of_unknown_app"), (13, "of_full_app"), (13, "of_taken_source"), (9, "of_skipping"), (8, "of_rotating"), (8, "of_ending_secret"),
        (7, "of_resending"), (6, "of_disabling"), (1, "of_result"), (1, "of_claim"), (1, "of_patch"),
    )

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before, when everything before it is answered. All kinds that the checkpoint has take turns."""
        self.ask_until("GET", "/endpoints/1", True)  # Wait until the service is back.
        kinds = [name for since, name in self.REFUSALS if since <= self.checkpoint]
        (method, path, body, app), status, code, allow, happened = getattr(self, kinds[number % len(kinds)])(f"refused.r{number}")
        headers = {"Idempotency-Key": self.key()} if method == "POST" and number // len(kinds) % 2 == number % 2 else {}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, headers=headers | ({"X-App": app} if app else {}))
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code == status and response.json()["error"]["code"] == code, method, path, "was not refused with", code, "but got",
               response.status_code, response.text)
        allow()
        self.refused.append((f"{method} {path} ({code})", happened))
        return True

    def do(self, path, body, status=200, app=None):
        """A change that has to succeed."""
        headers = {"Idempotency-Key": self.key()} | ({"X-App": app} if app else {})
        return self.answer("POST", path, status, json=body, headers=headers)

    def look(self, path, app=None):
        [item] = self.answer("GET", path, 200, headers={"X-App": app} if app else {}).values()
        return item

    def take(self, endpoint, app=None):
        """Claim the next attempt for an endpoint."""
        [claim] = self.do("/claims", {"endpoint_id": endpoint, "lease_ms": LONG_MS}, app=app)["claims"]
        return claim["attempt"]

    def send_one(self, kind, app=None, **more):
        return self.do("/events", {"type": kind, "payload": {}, **more}, 201, app)["event"]

    def last_endpoint(self):
        return self.add_endpoint(["refused.last"], role="pausing")

    def only_delivery(self, endpoint):
        [delivery] = pages(self.ask, f"/endpoints/{endpoint}/deliveries", "deliveries")
        return delivery

    def of_result(self, kind):
        """A sender mistakes the number of its attempt. Then another one begins the attempt with this number. If the first result still counts,
        a delivery that nobody has sent is over."""
        endpoint = self.add_endpoint([kind], role="pausing")
        for _ in range(2):
            self.send_one(kind)
        number = self.take(endpoint)["id"] + 1

        def allow():
            expect(self.take(endpoint)["id"] == number, "another attempt than", number, "was begun")

        return (("POST", f"/attempts/{number}/result", {"status_code": 200}, None), 404, "attempt_not_found", allow,
                lambda: self.look(f"/attempts/{number}")["status"] != "in_flight")

    def of_claim(self, kind):
        """A claim for an endpoint that is there a moment later. If it still counts, a delivery is under way that nobody has."""
        number = self.last_endpoint() + 1

        def allow():
            expect(self.add_endpoint([kind], role="pausing") == number, "another endpoint than", number, "was made")
            self.send_one(kind)

        return (("POST", "/claims", {"endpoint_id": number, "lease_ms": LONG_MS}, None), 404, "endpoint_not_found", allow,
                lambda: self.only_delivery(number)["attempt_count"] != 0)

    def of_patch(self, kind):
        """A change of an endpoint that is there a moment later, and belongs to somebody else."""
        number = self.last_endpoint() + 1
        return (("PATCH", f"/endpoints/{number}", {"description": "refused"}, None), 404, "endpoint_not_found",
                lambda: self.add_endpoint([kind], role="pausing"), lambda: self.look(f"/endpoints/{number}")["description"] == "refused")

    def of_disabling(self, kind):
        """Disabling an endpoint that is disabled; then it is enabled, and has to stay so."""
        path = f"/endpoints/{self.add_endpoint([kind], role='pausing')}"
        self.do(f"{path}/disable", {})
        return (("POST", f"{path}/disable", {}, None), 409, "endpoint_disabled", lambda: self.do(f"{path}/enable", {}),
                lambda: self.look(path)["status"] != "active")

    def of_resending(self, kind):
        """Resending a delivery that waits; then it is delivered. Resent all the same, the receiver would get it twice."""
        endpoint = self.add_endpoint([kind], role="pausing")
        self.send_one(kind)
        path = f"/deliveries/{self.only_delivery(endpoint)['id']}"
        return (("POST", f"{path}/resend", {}, None), 409, "delivery_active",
                lambda: self.do(f"/attempts/{self.take(endpoint)['id']}/result", {"status_code": 200}), lambda: self.look(path)["status"] != "succeeded")

    def rotate(self, path):
        return self.do(f"{path}/secrets", {"secret": SECRET.format(self.key())}, 201)["secret"]["version"]

    def versions(self, path):
        return [secret["version"] for secret in self.look(f"{path}/secrets")]

    def of_rotating(self, kind):
        """A fourth secret; then the first one is ended. The client keeps to the third, and its receiver knows no fourth."""
        path = f"/endpoints/{self.add_endpoint([kind], role='pausing', signed=True)}"
        for _ in range(2):
            self.rotate(path)
        return (("POST", f"{path}/secrets", {"secret": SECRET.format("refused")}, None), 409, "too_many_secrets",
                lambda: self.ask_until("DELETE", f"{path}/secrets/1", True), lambda: self.versions(path) != [3, 2])

    def of_ending_secret(self, kind):
        """Ending the primary secret; then there is a new one, and the old one has to live on beside it."""
        path = f"/endpoints/{self.add_endpoint([kind], role='pausing', signed=True)}"
        return (("DELETE", f"{path}/secrets/1", None, None), 409, "secret_in_use", lambda: self.rotate(path), lambda: self.versions(path) != [2, 1])

    def of_skipping(self, kind):
        """Skipping a delivery that is under way; then its attempt fails, and it has to be tried again."""
        endpoint = self.add_endpoint([kind], self.RETRIES[1], role="pausing")
        self.send_one(kind)
        attempt = self.take(endpoint)
        path = f"/deliveries/{attempt['delivery_id']}"
        return (("POST", f"{path}/skip", {}, None), 409, "delivery_not_skippable",
                lambda: self.do(f"/attempts/{attempt['id']}/result", {"status_code": 500}), lambda: self.look(path)["status"] != "pending")

    def app(self, kind, **settings):
        """An application with one endpoint."""
        name = kind.replace(".", "-")
        self.do("/apps", {"name": name, **settings}, 201)
        self.do("/endpoints", {"url": HOOK, "event_types": [kind]}, 201, name)
        return name

    def count_events(self, app):
        return len(self.answer("GET", "/events", 200, headers={"X-App": app})["events"])

    def of_unknown_app(self, kind):
        """An event for an application that is there a moment later."""
        name = kind.replace(".", "-")
        return (("POST", "/events", {"type": kind, "payload": {}}, name), 404, "app_not_found", lambda: self.app(kind),
                lambda: self.count_events(name) != 0)

    def of_full_app(self, kind):
        """An event beyond a quota; then there is room."""
        name = self.app(kind, quotas={"max_waiting": 1})
        self.send_one(kind, name)
        return (("POST", "/events", {"type": kind, "payload": {"late": True}}, name), 429, "quota_exceeded",
                lambda: self.do(f"/attempts/{self.take(1, name)['id']}/result", {"status_code": 200}, app=name), lambda: self.count_events(name) != 1)

    def of_taken_source(self, kind):
        """Another event with a source_id that is taken; then the first one expires, and the source_id is free."""
        name = self.app(kind, retention_ms=5_000)
        self.send_one(kind, name, source_id="taken")

        def allow():
            self.server.clock(advance_ms=5_000)
            self.do("/claims", {}, app=name)  # The time of the service has come that far, too.

        return (("POST", "/events", {"type": kind, "payload": {"other": True}, "source_id": "taken"}, name), 409, "source_id_conflict", allow,
                lambda: self.send_one(kind, name)["id"] != 2)  # A late one can have expired as well. The next number tells.

    def audit_refusals(self):
        late = [what for what, happened in self.refused if happened()]
        expect(not late, f"{len(late)} of {len(self.refused)} refused requests took effect later:", "; ".join(late))

    # When it is quiet

    def audits(self):
        self.store = None
        found = [
            ("repeated requests get the same answer", self.audit_replays),
            ("every event is there once as it was sent, and nothing else", self.audit_events),
            ("every event went once to each endpoint it was for", self.audit_fanout),
            ("every attempt is there as it was told", self.audit_attempts),
            ("every delivery has the attempts that the rules give", self.audit_rules),
            ("each endpoint is served in order", self.audit_order),
            ("claims gave out what was there", self.audit_claims),
            ("every answer was true at one moment", self.audit_history),
        ]
        if self.checkpoint >= 2:
            found.append(("endpoints are as they were changed last", self.audit_changes))
        if self.checkpoint >= 6:
            found.append(("endpoints are disabled when the rules say so", self.audit_health))
        found.append(("what waits is given out in order", self.audit_rest))
        if self.patient and self.server.proxy:
            found.insert(1, ("a request that is delivered twice happens once", self.audit_twice))
            found.insert(2, ("an answer is from one moment, whenever something changes", self.audit_moment))
        return found

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def stored(self):
        expect(self.store, "what is stored could not be read")
        return self.store

    def closing(self):
        return {n for n, e in self.endpoints.items() if e["role"] in ("sick", "pausing")}

    def audit_replays(self):
        for path, options, status, answer in self.replays:
            response, _ = self.ask_until("POST", path, True, **options)
            expect((response.status_code, response.json()) == (status, answer), "replay of", options, "on", path, "gives", response.text)

    def twice(self, method, path, body, status=200, then=None):
        """Send a request without a key. The instance that gets it is stuck until the platform has delivered it to the other one as well. That one
        answers, the client goes on with `then`, and only then the first one wakes up and goes on with what it had begun."""
        self.server.proxy.faults = stall = Stall(4.0)
        try:
            with ThreadPoolExecutor(1) as pool:
                asked = pool.submit(self.http.request, method, path, json=body)
                expect(stall.met.wait(10), method, path, "was handled without a call to the store")
                awake = time.time() + stall.stall_s + 0.7
                time.sleep(0.3)
                self.server.clock(advance_ms=QUEUE_LEASE_MS)
                response = asked.result()
            if then:
                then()
            time.sleep(max(0.0, awake - time.time()))
        finally:
            self.server.proxy.faults = None
        expect(response.status_code == status, method, path, response.status_code, response.text)
        return response.json()

    def audit_twice(self):
        chance, number = random.Random(self.seed), self.add_endpoint(["twice.a"])
        path = f"/endpoints/{number}"
        body, sent = self.event_body(chance, "twice.a"), time.perf_counter()
        body.pop("source_id", None)  # It would do by itself.
        self.confirm(self.twice("POST", "/events", body, 201)["event"], body, sent)
        self.publish(chance, "twice.a")
        shown = pages(self.ask, f"{path}/deliveries", "deliveries")
        expect(len(shown) == 2, "an event that was delivered twice was published", len(shown) - 1, "times")
        [claim] = self.twice("POST", "/claims", {"endpoint_id": number, "lease_ms": LONG_MS})["claims"]
        shown = pages(self.ask, f"{path}/deliveries", "deliveries")
        begun = [d["id"] for d in shown if d["status"] == "in_flight"]
        expect(begun == [claim["attempt"]["delivery_id"]], "a claim that was delivered twice took", begun)
        done = self.twice("POST", f"/attempts/{claim['attempt']['id']}/result", {"status_code": 500})
        expect(done["attempt"]["status"] == "failed", "a result that was delivered twice left", done["attempt"])
        if self.checkpoint >= 2:
            self.twice("PATCH", path, {"description": "first"}, then=lambda: self.ask_until("PATCH", path, True, json={"description": "second"}))
            shown = self.ask(path)["endpoint"]["description"]
            expect(shown == "second", "a change that was delivered twice has undone a later one: the description is", shown)
        if self.checkpoint >= 6:
            self.endpoints[number]["role"] = "pausing"
            self.twice("POST", f"{path}/disable", {}, then=lambda: self.ask_until("POST", f"{path}/enable", True, json={}))
            shown = self.ask(path)["endpoint"]["status"]
            expect(shown == "active", "disabling that was delivered twice has undone enabling: the endpoint is", shown)

    def read_during(self, path, place, meanwhile):
        """The answer to a GET whose call number `place` to the store gets its reply only after `meanwhile`, or nothing if there are fewer calls."""
        self.server.proxy.faults = stall = Stall(1.5, place)
        try:
            with ThreadPoolExecutor(1) as pool:
                asked = pool.submit(self.ask, path)
                while not asked.done() and not stall.met.wait(0.02):
                    pass
                if not stall.met.is_set():
                    return None
                meanwhile()
                return asked.result()
        finally:
            self.server.proxy.faults = None

    def audit_moment(self):
        """A read may take several calls to the store. Whichever of them comes late, the answer is that of one moment."""
        chance = random.Random(self.seed + 1)
        for place in range(8):
            kind = f"moment.m{place}"
            number = self.add_endpoint([kind], role="pausing")
            path = f"/endpoints/{number}"
            for _ in range(2):
                self.publish(chance, kind)

            def ask(what, body, status=200):
                return self.answer("POST", what, status, json=body, headers={"Idempotency-Key": self.key()})

            def publish_and_claim():
                self.publish(chance, kind)
                ask("/claims", {"endpoint_id": number, "lease_ms": LONG_MS})

            def claim_and_disable():
                ask("/claims", {"endpoint_id": number, "lease_ms": LONG_MS})
                ask(f"{path}/disable", {})

            page = self.read_during(f"{path}/deliveries", place, publish_and_claim)
            shown = page and [d["status"] for d in page["deliveries"]]
            expect(shown in (None, ["pending"] * 2, ["pending"] * 3, ["in_flight", "pending", "pending"]), "a page shows", shown,
                   "although the third event was published before the claim, with call", place, "held back")
            single = None
            if self.checkpoint >= 6:
                waiting = next(d for d in pages(self.ask, f"{path}/deliveries", "deliveries") if d["status"] == "pending")
                single = self.read_during(f"/deliveries/{waiting['id']}", place, claim_and_disable)
                if single:
                    ask(f"{path}/enable", {})
                    status = single["delivery"]["status"]
                    expect(status in ("pending", "in_flight"), "a delivery is shown as", status, "but was claimed before its endpoint was disabled")
            if not page and not single:
                break

    def audit_events(self):
        self.server.clock(advance_ms=LONG_MS + 100_000)  # Every lease ends, and every retry is due.
        store = Store(self.ask)
        store.check_numbers()
        self.store = store
        full = dict(zip(store.events, side_by_side(lambda number: self.ask(f"/events/{number}")["event"], store.events)))
        for number, event in self.events.items():
            expect(number in full, "confirmed event", number, "is lost")
            has(full[number], event, f"event {number}")
        self.full = full
        texts = [event["payload"]["text"] for event in full.values()]
        expect(len(set(texts)) == len(texts), "published twice:", [t for t in set(texts) if texts.count(t) > 1][:5])
        expect(set(texts) <= set(self.sent), "nobody sent", list(set(texts) - set(self.sent))[:5])
        for event in full.values():
            body = self.sent[event["payload"]["text"]][1]
            has(event, {name: value for name, value in body.items() if name != "payload"}, f"event {event['id']}")
            expect(event["payload"] == body["payload"], "payload of event", event["id"])

    def audit_fanout(self):
        store = self.stored()
        for number, event in self.full.items():
            own = store.of_event[number]
            ends = [d["endpoint_id"] for d in own]
            expect(len(set(ends)) == len(ends), "event", number, "went twice to an endpoint:", ends)
            sent, body = self.sent[event["payload"]["text"]]
            # Nobody knows when a publication without an answer took effect, but only a changing endpoint cares.
            must, may = self.recipients(body, sent, self.told.get(number, (0, inf))[1])
            expect(must <= set(ends) <= may, "event", number, "of type", body["type"], "went to", ends, "instead of", sorted(must))
            expect(event["delivery_count"] == len(ends), "event", number, "has a delivery_count of", event["delivery_count"], "for", len(ends))
            expect(all(d["created_at"] == event["created_at"] for d in own), "deliveries of event", number, "are from another time")
        for number, shown in self.fanouts:
            whole = [(d["id"], d["endpoint_id"]) for d in store.of_event[number]]
            expect(shown == whole, "event", number, "was shown with", len(shown), "of its", len(whole), "deliveries")

    def audit_attempts(self):
        store = self.stored()
        for number, known in self.attempts.items():
            expect(number in store.attempts, "attempt", number, "is lost")
            stored = store.attempts[number]
            unchanged = {name: value for name, value in known["shown"].items() if name not in ("status", "finished_at", "status_code", "error", "outcome")}
            has(stored, known["closed"] or unchanged, f"attempt {number}")
            if known["closed"] is None:
                # Nobody reported, or nobody knows whether the report arrived.
                report = known["report"] or {}
                arrived = known["report"] and (stored["status_code"], stored["error"]) == (report.get("status_code"), report.get("error"))
                expect(arrived or stored["status"] == "expired", "attempt", number, "is", stored["status"], "but was never reported so")
        if not self.patient:
            expect(set(store.attempts) == set(self.attempts), len(store.attempts), "attempts for", len(self.attempts), "claimed ones")

    def audit_rules(self):
        rules = {number: endpoint["retry"] for number, endpoint in self.endpoints.items()}
        self.stored().check_rules(rules, self.checkpoint, self.asked, self.closing())

    def asked(self, number):
        return self.attempts.get(number, {"asked": 0})["asked"]

    def waits(self):
        """Each time a delivery waited: (id, endpoint, since when, from when on it could be claimed, the attempt that ended it, which wait)."""
        store, closing = self.stored(), self.closing()
        for number, delivery in store.deliveries.items():
            if delivery["endpoint_id"] in closing:
                continue
            own = store.attempts_of[number]
            states = states_of(delivery, own, self.endpoints[delivery["endpoint_id"]]["retry"], self.asked)
            since = [delivery["created_at"], *(a["finished_at"] for a in own)]
            for place, state in enumerate(s for s in states if s["status"] == "pending"):
                ended = own[place]["id"] if place < len(own) else inf
                yield number, delivery["endpoint_id"], since[place], state["next_attempt_at"], ended, place

    def audit_order(self):
        """Attempts are numbered in the order in which they were claimed. None may have been claimed while something waited that comes before it."""
        store, by_endpoint = self.stored(), defaultdict(list)
        waits = list(self.waits())
        for wait in waits:
            by_endpoint[wait[1]].append(wait)
        for own in by_endpoint.values():
            self.in_order([wait[4] for wait in own if wait[4] < inf], own)
        among_all = [number for claim in self.claims if claim[2] is None for number in claim[4]]
        closing = self.closing()
        self.in_order([n for n in among_all if store.attempts[n]["endpoint_id"] not in closing], waits)

    def in_order(self, attempts, waits):
        ended_by = {wait[4]: wait for wait in waits if wait[4] < inf}
        firsts = [wait for wait in waits if wait[5] == 0]
        later = [wait for wait in waits if wait[5] > 0]
        place = 0
        for number in sorted(attempts):
            delivery, _, _, since, _, _ = ended_by[number]
            at = self.store.attempts[number]["claimed_at"]
            # New deliveries wait in the order of their numbers, so the first one not taken yet is the one that counts.
            while place < len(firsts) and firsts[place][4] <= number:
                place += 1
            for other in (*firsts[place : place + 1], *later):
                # What began to wait in the same millisecond may have come after the claim.
                was_there = other[2] < at or (other[5] == 0 and other[0] < delivery)
                expect(not (other[4] > number and was_there and other[3] <= at and (other[3], other[0]) < (since, delivery)), "attempt", number,
                       "took delivery", delivery, "while", other[0], "waited since", other[3])

    def audit_claims(self):
        """A claim that got less than it asked for left nothing behind that had been there before."""
        firsts = [wait for wait in self.waits() if wait[5] == 0]
        events = {number: self.told.get(d["event_id"], (0, inf))[1] for number, d in self.stored().deliveries.items()}
        for sent, answered, wanted, most, ids in self.claims:
            if len(ids) == most:
                continue
            for number, endpoint, _, _, ended, _ in firsts:
                if wanted in (None, endpoint) and events[number] < sent:
                    taken = self.attempts[ended]["claimed"][0] if ended in self.attempts else (inf if ended == inf else 0)
                    expect(taken <= answered, "a claim for", wanted or "all", "got", len(ids), "of", most, "while delivery", number, "waited")

    def audit_history(self):
        """A delivery that was shown was in that state at some moment between the request and the answer."""
        store, closing, known = self.stored(), self.closing(), {}
        for sent, answered, shown in self.seen:
            number = shown["id"]
            expect(number in store.deliveries, "delivery", number, "was shown and is lost")
            if shown["endpoint_id"] in closing:
                continue
            if number not in known:
                known[number] = self.moments(store.deliveries[number])
            states = known[number]
            first = max(place for place, (_, _, told) in enumerate(states) if told < sent or place == 0)
            possible = []
            for state, begun, _ in states[first:]:
                if begun > answered and possible:
                    break
                possible.append(state)
            expect(any(all(shown[name] == value for name, value in state.items() if name in shown) for state in possible), "delivery", number,
                   "was shown as", {name: shown[name] for name in ("status", "attempt_count", "next_attempt_at", "finished_at")}, "instead of", possible)
        for sent, _, number, ids, whole in self.first_pages:
            final = [d["id"] for d in store.lists[number]]
            expect(final[: len(ids)] == ids, "the first page of endpoint", number, "had other deliveries")
            missing = [n for n in final[len(ids) :] if self.told.get(store.deliveries[n]["event_id"], (0, inf))[1] < sent]
            expect(not (whole and missing), "the page of endpoint", number, "lacked", missing[:5])

    def moments(self, delivery):
        """The states of a delivery, with when the request that led to each was sent and answered, as far as anybody knows."""
        own = self.store.attempts_of[delivery["id"]]
        causes = [(0.0, 0.0)]
        for attempt in own:
            mine = self.attempts.get(attempt["id"], {})
            causes.append(mine.get("claimed", (0.0, inf)))
            causes.append(mine["reported"] if mine.get("closed") else (0.0, inf))
        states = states_of(delivery, own, self.endpoints[delivery["endpoint_id"]]["retry"], self.asked)
        return [(state, *cause) for state, cause in zip(states, causes)]

    def audit_changes(self):
        for number, changes in self.changes.items():
            allowed = [changes[-1][2], *self.doubtful[number]]
            shown = self.stored().endpoints[number]["event_types"]
            expect(shown in allowed, "endpoint", number, "has the types", shown, "instead of", changes[-1][2])

    def audit_health(self):
        store = self.stored()
        for number, shown in store.endpoints.items():
            role = self.endpoints[number]["role"]
            least, most = trailing_failures(store.of_endpoint[number])
            if role != "pausing":
                expect(least <= shown["consecutive_failures"] <= most, "endpoint", number, "has", shown["consecutive_failures"], "failures, not", least)
            if role != "sick":
                has(shown, {"status": "active", "disabled_at": None, "disabled_reason": None}, f"endpoint {number}")
                continue
            ends = sorted(a["finished_at"] for a in store.of_endpoint[number])
            at = ends[4] if len(ends) >= 5 else None
            has(shown, {"status": "disabled" if at else "active", "disabled_at": at, "disabled_reason": "failures" if at else None}, f"endpoint {number}")
            late = [a["id"] for a in store.of_endpoint[number] if at and a["claimed_at"] > at]
            expect(not late, "attempts", late, "were claimed after endpoint", number, "was disabled")
        for number, pauses in self.pauses.items():
            for attempt in store.of_endpoint[number]:
                sent, answered = self.attempts.get(attempt["id"], {"claimed": (0, inf)})["claimed"]
                during = [p for p in pauses if p[1] < sent and answered < p[2]]
                expect(not during, "attempt", attempt["id"], "was claimed while endpoint", number, "was disabled")
            skips = [p for p in pauses if p[4] == "skip"]
            for delivery in store.lists[number]:
                sent, answered = self.told.get(delivery["event_id"], (0, inf))
                if delivery["attempt_count"] == 0:
                    skipped = delivery["status"] == "skipped"
                    expect(skipped or not any(answered < p[2] for p in skips), "delivery", delivery["id"], "waited and was not skipped")
                    expect(not skipped or any(sent < p[3] for p in skips), "delivery", delivery["id"], "was skipped by nobody")

    def audit_rest(self):
        """Claims give out everything that waits, by the time from which on it can be claimed and then by number."""
        wanted = [d["id"] for d in self.stored().waiting()]
        most = 3000 if self.patient else 600
        for start in range(0, min(len(wanted), most) + 20, 20):
            headers = {"Idempotency-Key": self.key()}
            claims = self.answer("POST", "/claims", 200, json={"max": 20}, headers=headers)["claims"]
            got = [claim["attempt"]["delivery_id"] for claim in claims]
            expect(got == wanted[start : start + 20], "claims gave", got, "instead of", wanted[start : start + 20])


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for: numbers written as
    cursors, integers beyond 2^53, payloads that differ only as 1 and 1.0 do."""

    BASE = 1_800_000_000_000
    TYPES = ["a.x", "a.y", "a.x.z", "b"]
    PATTERNS = ["a.*", "*.x", "a.**", "**", "*", "*.*.z", "a.x.**"]
    ODD_TYPES = ["", "a.", ".a", "a..b", "A.x", "a-b", "a b", "x" * 65, 5, None, "**.a", "a.b*", "***"]
    SOURCES = ["s1", "s2", "\u00fc \"q\""]
    TEXTS = ["", "ab", "abc", "b", "\u00e9", "ab\U0001f600"]
    # Wrong values for the fields of an endpoint. In a retry or health rule one member at a time is wrong, see `rule`.
    WRONG = {
        "url": [None, 5, "", "https://hooks.example.com", "http://hooks.example.com/a", HOOK + "a/../b", HOOK + "./a", HOOK + "a b", HOOK + "a#b",
                HOOK + "%41", HOOK + "x" * 475, "https://sink.example.net/out/", "https://hooks.example.com.evil.org/"],
        "event_types": [None, [], "a.x", {}, ["a.x"] * 21],
        "description": [None, 5, "x" * 201, ["a"]],
        "secret": ["x" * 15, "x" * 129, "with a space here", "umlaut-\u00fc-in-here-x", 5, ""],
        "retry": [5, [], {}, "x"],
        "filter": [5, [], {}, "x", {"all": []}, {"any": [{}]}, {"not": []}, {"path": "n", "op": "eq"}, {"path": "", "op": "eq", "value": 1},
                   {"path": "a..b", "op": "eq", "value": 1}, {"path": "n", "op": "EQ", "value": 1}, {"path": "n", "op": "eq", "value": [1]},
                   {"path": "n", "op": "exists", "value": 1}, {"path": "n", "op": "in", "value": []}, {"path": "n", "op": "in", "value": [1] * 51},
                   {"path": "n", "op": "gt", "value": None}, {"path": "s", "op": "prefix", "value": ""}, {"path": "p" * 201, "op": "eq", "value": 1},
                   {"all": [{"path": "n", "op": "eq", "value": 1}] * 21}, {"all": [], "any": []}, {"op": {"eq": 1}, "path": "n", "value": 1}],
        "health": [5, [], {}, "x"],
    }
    RETRY = {"max_attempts": [1, 2, 3, 20], "base_ms": [0, 1000, 3_600_000], "factor": [1, 3, 10], "max_delay_ms": [0, 20_000, 604_800_000]}
    HEALTH = {"max_failures": [1, 2, 3, 100], "window_ms": [0, 5000, 604_800_000]}
    LIMITS = {"max_attempts": (1, 20), "base_ms": (0, 3_600_000), "factor": (1, 10), "max_delay_ms": (0, 604_800_000), "max_failures": (1, 100),
              "window_ms": (0, 604_800_000)}
    CODES = [200, 204, 299, 100, 199, 300, 399, 400, 404, 408, 410, 425, 429, 499, 500, 503, 599]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.last = dict.fromkeys(("endpoint", "event", "delivery", "attempt"), 0)
        self.under_way = []  # (id, end of its lease) of attempts
        self.claimed = []  # (endpoint id, headers, body) of claims
        self.sent = []  # (path, body) of changes, to send them again
        self.due = set()  # moments at which something happens
        self.sourced = 0  # events with a source_id so far
        self.now = self.near = self.BASE
        kinds = {"endpoint": 7, "patch": 7, "publish": 16, "claim": 16, "result": 16, "read": 10, "lists": 10, "again": 8, "odd": 3, "clock": 9}
        if checkpoint >= 2:
            kinds["verify"] = 5
        if checkpoint >= 4:
            kinds["matches"] = 5
        if checkpoint >= 5:
            kinds["batch"] = 6
        if checkpoint >= 6:
            kinds["switch"] = 7
        self.kinds = kinds

    def step(self, chance):
        if self.near > self.now and chance.random() < 0.3:
            return self.set_clock(self.near)  # From one millisecond before to the moment itself.
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        """The text of a message is open, and so is how the body for a receiver is written, on which its signature depends."""
        if not isinstance(body, dict):
            return body
        if isinstance(body.get("error"), dict):
            return {**body, "error": {name: value for name, value in body["error"].items() if name != "message"}}
        if isinstance(body.get("claims"), list):
            return {**body, "claims": [self.normal_claim(claim) for claim in body["claims"]]}
        return body

    def normal_claim(self, claim):
        request = dict(claim["request"], body=json.loads(claim["request"]["body"]))
        if "webhook-signature" in request.get("headers", {}):
            request["headers"] = {**request["headers"], "webhook-signature": len(request["headers"]["webhook-signature"])}
        return {**claim, "request": request}

    def learn(self, step, status, body):
        if status >= 300:
            return
        found = [body, *body.get("claims", []), *body.get("results", [])]
        found += [{"delivery": delivery} for delivery in body.get("deliveries", [])]
        for item in found:
            for name in self.last:
                if isinstance(item.get(name), dict):
                    self.last[name] = max(self.last[name], item[name]["id"])
            attempt, delivery = item.get("attempt") or {}, item.get("delivery") or {}
            if attempt.get("status") == "in_flight":
                self.under_way.append((attempt["id"], attempt["lease_expires_at"]))
                self.due.add(attempt["lease_expires_at"])
                if "request" in item and "headers" in item["request"]:
                    self.claimed.append((attempt["endpoint_id"], item["request"]["headers"], item["request"]["body"]))
                    self.due.add((attempt["claimed_at"] // 1000 + 2) * 1000)  # Beyond a tolerance of one second.
            if attempt.get("finished_at"):
                self.due.add(attempt["finished_at"] + 5000)  # The window of a health rule.
            if delivery.get("next_attempt_at"):
                self.due.add(delivery["next_attempt_at"])
        # Every delivery of an event is new.
        for item in found:
            self.last["delivery"] += (item.get("event") or {}).get("delivery_count", 0) if step["path"] in ("/events", "/event-batches") else 0

    # Parts of requests

    def change(self, chance, path, body, method="POST", **options):
        options = options or {"json": body}
        if method == "POST":
            self.sent.append((path, body))
            if chance.random() < 0.12:
                options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 8)}"}
        return {"method": method, "path": path, "options": options}

    def ask(self, path, params=None):
        params = {name: value for name, value in (params or {}).items() if value is not None}
        name = path + json.dumps({name: value for name, value in params.items() if name not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def number(self, chance, kind):
        last = self.last[kind]
        if chance.random() < 0.85:
            return chance.randint(max(1, last - 25), max(1, last))
        return chance.choice([1, last + 1, last + 1, 0, "01", "x", "1.0", "-1"])

    def rule(self, chance, members):
        rule = {name: chance.choice(values) for name, values in members.items()}
        if chance.random() < 0.15:
            name = chance.choice(list(rule))
            least, most = self.LIMITS[name]
            rule[name] = chance.choice([least - 1, most + 1, 1.5, float(least + 1), "1", None, True])
        elif chance.random() < 0.1:
            del rule[chance.choice(list(rule))]
        elif chance.random() < 0.2:
            rule["more"] = 1
        return rule

    def filter(self, chance, levels=3):
        """Mostly filters that are true for some payloads and false for others. A few are as deep or as large as they can be, or just beyond."""
        draw = chance.random()
        if levels == 3 and draw < 0.1:
            leaf = {"path": "n", "op": "gte", "value": 1}
            for _ in range(chance.choice([4, 5])):
                leaf = {"not": leaf}
            return leaf
        if levels == 3 and draw < 0.3:
            parts = [{"any": [{"path": "n", "op": "eq", "value": n} for n in range(count)]} for count in (20, 20, chance.choice([6, 7]))]
            return {"any": parts}  # 50 or 51 of them.
        if levels > 1 and draw < 0.4:
            form = chance.choice(["all", "any", "not"])
            parts = [self.filter(chance, levels - 1) for _ in range(chance.randint(1, 3))]
            return {form: parts[0] if form == "not" else parts}
        op = chance.choice(["exists", "eq", "ne", "in", "gt", "gte", "lt", "lte", "prefix"])
        scalars = [0, 1, 1.0, 1.5, -1, 2**53, True, None, *self.TEXTS]
        value = {"exists": chance.random() < 0.5, "in": chance.sample(scalars, chance.randint(1, 3)),
                 "prefix": chance.choice(self.TEXTS[1:])}.get(op, chance.choice(scalars))
        test = {"path": chance.choice(["n", "s", "o", "o.k", "l.0", "l.1", "l.01", "l.9", "none", "o.k.x"]), "op": op, "value": value}
        return {**test, "more": 1} if chance.random() < 0.05 else test

    def payload(self, chance):
        payload = {"n": chance.choice([0, 1, 1.5, -1, 2**53, "1", None]), "s": chance.choice(self.TEXTS), "o": {"k": chance.choice([None, True, "ab"])},
                   "l": [chance.choice([1, "x"]), 0]}
        return dict(chance.sample(list(payload.items()), chance.randint(0, 4)))

    def settings(self, chance, often):
        """Fields of an endpoint, each of them with this chance."""
        make = {
            "url": lambda: chance.choice([HOOK, HOOK + "a?b=c&d=..", "https://sink.example.net/in/x", HOOK + "x" * 474]),
            "event_types": lambda: chance.sample(self.TYPES + (self.PATTERNS if self.checkpoint >= 4 else []), chance.randint(1, 3)),
            "description": lambda: chance.choice(["", "Caf\u00e9", "\U0001f600" * 200]),
        }
        if self.checkpoint >= 2:
            make["secret"] = lambda: chance.choice(["x" * 16, "correct-horse-battery-staple", "~!" * 64])
        if self.checkpoint >= 3:
            make["retry"] = lambda: self.rule(chance, self.RETRY)
        if self.checkpoint >= 4:
            make["filter"] = lambda: self.filter(chance)
        if self.checkpoint >= 6:
            make["health"] = lambda: self.rule(chance, self.HEALTH)
        body = {name: value() for name, value in make.items() if chance.random() < often.get(name, 0.35)}
        if chance.random() < 0.15:
            name = chance.choice(list(make))
            body[name] = chance.choice(self.WRONG[name])
        if chance.random() < 0.06:
            body["event_types"] = ["a.x", chance.choice(self.ODD_TYPES)]
        if chance.random() < 0.12 and self.checkpoint >= 2:
            body[chance.choice([name for name in make if name not in ("url", "event_types", "description")])] = None
        return body

    # One function for each kind of step

    def endpoint(self, chance):
        return self.change(chance, "/endpoints", self.settings(chance, {"url": 0.98, "event_types": 0.98, "retry": 0.6, "health": 0.5}))

    def patch(self, chance):
        return self.change(chance, f"/endpoints/{self.number(chance, 'endpoint')}", self.settings(chance, {}), "PATCH")

    def event(self, chance):
        body = {"type": chance.choice(self.TYPES), "payload": self.payload(chance)}
        if self.checkpoint >= 5 and chance.random() < 0.4:
            # Few payloads, so that an equal one comes again, and every sixth time a source_id that nobody has used yet.
            self.sourced += 1
            body = {"type": chance.choice(self.TYPES[:2]), "payload": chance.choice([{}, {"s": "ab", "n": 1}, {"n": 1, "s": "ab"}]),
                    "source_id": chance.choice([*self.SOURCES[-1:], *[f"late{self.sourced // 6}"] * 5])}
        if chance.random() < 0.1:
            name = chance.choice(list(body))
            body[name] = chance.choice({"type": [*self.ODD_TYPES, "a.*"], "payload": [None, [], "x", 5], "source_id": [None, "", 5, "x" * 129]}[name])
        if chance.random() < 0.04:
            del body[chance.choice(list(body))]
        return body

    def publish(self, chance):
        if chance.random() < 0.03:
            # Exactly as large as a payload can be, or one byte more.
            text = "\u00e9" + "x" * (65_536 - len(b'{"t":""}') - 2 + chance.choice([0, 1]))
            return self.change(chance, "/events", {"type": "b", "payload": {"t": text}})
        return self.change(chance, "/events", self.event(chance))

    def claim(self, chance):
        body = {}
        if chance.random() < 0.7:
            body["max"] = chance.choice([1, 2, 3, 20])
        if chance.random() < 0.6:
            body["lease_ms"] = chance.choice([1000, 5000, 30_000, 300_000])
        if chance.random() < 0.4:
            body["endpoint_id"] = chance.randint(1, self.last["endpoint"] + 1)
        if chance.random() < 0.1:
            name = chance.choice(["max", "lease_ms", "endpoint_id"])
            body[name] = chance.choice({"max": [0, 21], "lease_ms": [999, 300_001], "endpoint_id": [0, -1]}[name] + [None, "1", 1.5, 1.0, True])
        return self.change(chance, "/claims", body)

    def result(self, chance):
        number = self.number(chance, "attempt")
        self.under_way = [(number, end) for number, end in self.under_way if end > self.now or chance.random() < 0.05]
        if self.under_way and chance.random() < 0.9:
            number, _ = self.under_way.pop(chance.randrange(len(self.under_way)))
        body = chance.choice([{"status_code": chance.choice(self.CODES)}, {"status_code": chance.choice(self.CODES)}, {"error": chance.choice(["x", "\u00e9" * 200])}])
        if self.checkpoint >= 3 and chance.random() < 0.3:
            body["retry_after_ms"] = chance.choice([0, 1500, 86_400_000])
        if chance.random() < 0.12:
            body = chance.choice([{}, {"status_code": 200, "error": "x"}, {"status_code": 99}, {"status_code": 600}, {"status_code": "200"}, {"error": ""},
                                  {"error": "x" * 201}, {"error": None}, {"status_code": None}, {"status_code": 200.0}, {"status_code": 500, "error": None}]
                                 + [{"status_code": 503, "retry_after_ms": wrong} for wrong in (-1, 86_400_001, None, "1")] * (self.checkpoint >= 3))
        return self.change(chance, f"/attempts/{number}/result", body)

    def read(self, chance):
        kind = chance.choice(["endpoint", "event", "delivery", "delivery", "attempt", "attempt"])
        path = {"endpoint": "endpoints", "event": "events", "delivery": "deliveries", "attempt": "attempts"}[kind]
        return self.ask(f"/{path}/{self.number(chance, kind)}")

    def lists(self, chance):
        path = chance.choice(["/endpoints", "/events", f"/endpoints/{self.number(chance, 'endpoint')}/deliveries",
                              f"/endpoints/{self.number(chance, 'endpoint')}/deliveries", f"/events/{self.number(chance, 'event')}/deliveries",
                              f"/deliveries/{self.number(chance, 'delivery')}/attempts"])
        params = {"limit": chance.choice([None, "1", "2", "3", "200", "0", "201", "x", "01"]), "after": chance.choice([None, "NEXT", "NEXT", "NEXT", "?!"])}
        if path == "/events" and self.checkpoint >= 5 and chance.random() < 0.6:
            params["source_id"] = chance.choice([*self.SOURCES, *[f"late{self.sourced // 6}"] * 3, "nobody", "", "x" * 128, "x" * 129])
            params["after"] = None
        return self.ask(path, params)

    def again(self, chance):
        """An earlier body once more under one of a few keys, sometimes with a small difference."""
        if not self.sent:
            return self.endpoint(chance)
        path, body = chance.choice(self.sent[-20:])
        if isinstance(body, dict) and chance.random() < 0.2:
            body = {**body, "extra": chance.choice([1, None])}
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 8)}"}}}

    def odd(self, chance):
        content = chance.choice(["", "{", "[]", "5", "null", '"x"', '{"a": 1,}'])
        path = chance.choice(["/endpoints", "/events", "/claims", f"/attempts/{self.number(chance, 'attempt')}/result"])
        number = self.number(chance, "endpoint")
        method, other = chance.choice([("DELETE", "/endpoints/1"), ("PUT", "/events"), ("GET", "/claims"), ("PATCH", "/endpoints"), ("GET", "/nothing"),
                                       ("POST", "/deliveries/1"), ("GET", "/attempts/1/result"), ("GET", "/endpoints/1/nothing"), ("GET", "/deliveries")])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "PATCH", "path": f"/endpoints/{number}", "options": {"content": content}},
            {"method": method, "path": other, "options": {}},
        ])

    def set_clock(self, at):
        self.now = max(self.now, at)
        return {"clock": {"set_ms": at}}

    def clock(self, chance):
        """Random leaps never land on the moment at which something falls due, so go to one millisecond before one."""
        ahead = sorted(at for at in self.due if at > self.now)
        self.due = set(ahead)
        if ahead and chance.random() < 0.75:
            self.near = chance.choice(ahead[:3])
            return self.set_clock(self.near - 1)
        return self.set_clock(self.now + chance.choice([1, 1000, 60_000, 0, -1, -5000]))

    def verify(self, chance):
        if not self.claimed:
            return self.claim(chance)
        number, headers, content = chance.choice(self.claimed[-8:])
        headers, right = dict(headers), headers.get("webhook-signature", "v1=" + "0" * 64)
        headers["webhook-signature"] = chance.choice([right] * 5 + [f"v0=x {right}", f"{right} ", right.upper(), right[:-1], "", f"{right},{right}"])
        if chance.random() < 0.3:
            headers = {name.upper(): value for name, value in headers.items()}
        if chance.random() < 0.25:
            name = chance.choice(list(headers))
            headers[name] = chance.choice(["0", "01", "-5", "x", "9007199254740992", "1800000001", ""])
        elif chance.random() < 0.15:
            del headers[chance.choice(list(headers))]
        body = {"headers": headers, "body": content if chance.random() < 0.9 else content + " "}
        if chance.random() < 0.7:
            body["tolerance_s"] = chance.choice([0, 1, 1, 86_400])
        if chance.random() < 0.1:
            name = chance.choice(["headers", "body", "tolerance_s"])
            body[name] = chance.choice({"headers": [None, [], {"a": 1}, {"webhook-id": "1", "Webhook-Id": "1"}], "body": [None, 5, {}],
                                        "tolerance_s": [-1, 86_401, None, 1.5]}[name])
        number = number if chance.random() < 0.9 else self.number(chance, "endpoint")
        return self.change(chance, f"/endpoints/{number}/verify", body)

    def matches(self, chance):
        return self.change(chance, "/matches", self.event(chance))

    def batch(self, chance):
        entries = [self.event(chance) for _ in range(chance.choice([1, 2, 3, 6]))]
        if chance.random() < 0.3:
            # Two that share a source_id which is new to all: the second is a duplicate of the first, or in conflict with it.
            self.sourced += 1
            first = {"type": "a.x", "payload": {"s": "ab", "n": 1}, "source_id": f"pair{self.sourced}"}
            entries += [first, {**first, **chance.choice([{}, {"payload": {"n": 1, "s": "ab"}}, {"payload": {"n": 1}}, {"type": "a.y"}])}]
        draw = chance.random()
        if draw < 0.08:
            entries[chance.randrange(len(entries))] = chance.choice([5, None, [], "x"])
        elif draw < 0.14:
            entries = chance.choice([[], None, {}, [{"type": "b", "payload": {}}] * 101, [{"type": "b", "payload": {}}] * 100])
        if draw > 0.98:
            # Exactly as large as a body can be, or one byte more.
            entry = '{"type":"b","payload":{}}'
            content = '{"events":[' + entry + "]," + '"more":"%s"}'
            return {"method": "POST", "path": "/event-batches",
                    "options": {"content": content % ("x" * (262_144 - len(content) + 2 + chance.choice([0, 1])))}}
        return self.change(chance, "/event-batches", {"events": entries})

    def switch(self, chance):
        path = f"/endpoints/{self.number(chance, 'endpoint')}/"
        if chance.random() < 0.45:
            return self.change(chance, path + "disable", {})
        return self.change(chance, path + "enable", chance.choice([{}, {"missed": "send"}, {"missed": "skip"}, {"missed": "skip"}, {"missed": chance.choice([None, "no", 1])}]))


class Journey(BaseJourney):
    """Each version leaves the same kinds of things behind, under names with its number, and those that it was the first to have."""

    HUB, FIRST_EVENTS, LATER_EVENTS = 40, 50, 10
    CROWDS = 6  # Groups of as many endpoints, so that there are more than 256 of some things before an upgrade.
    GAP_MS = QUEUE_LEASE_MS + 4_000  # What passes while one version is replaced by the next.
    RULE = {"max_attempts": 3, "base_ms": 60_000, "factor": 2, "max_delay_ms": 600_000}
    FILTER = {"path": "order.amount", "op": "gte", "value": 10}
    HEALTH = {"max_failures": 3, "window_ms": 0}
    # What a member that a version adds has to be on an endpoint from before.
    ENDPOINT_DEFAULTS = {2: {"signed": False}, 3: {"retry": None}, 4: {"filter": None},
                         6: {"health": None, "status": "active", "disabled_at": None, "disabled_reason": None}}

    def __init__(self, server):
        super().__init__(server)
        self.names = {}  # name of an endpoint -> id
        self.since = {}  # endpoint id -> the version that made it
        self.retries = {}  # endpoint id -> its rule
        self.secrets = {}  # endpoint id -> its secret
        self.endpoints, self.events, self.deliveries, self.attempts = {}, {}, {}, {}  # As last seen.
        self.bound = []  # (path, key, body, status, answer)
        self.used = []  # versions
        self.now = 0  # The time of the service.
        self.latest = 0  # The latest time that anything was shown with.
        self.begun = threading.Event()  # Set when `meanwhile` may send requests.
        self.numbers = 0
        self.lock = threading.Lock()
        self.disturbed = False
        self.patched, self.skipping = set(), set()  # Endpoints that `checks` has given another retry rule, or disabled.
        self.unanswered = {}  # text of an event -> its request (key, body), of those that a version could not answer

    # Asking, and remembering the answers

    def ask_page(self, path, params):
        return self.ask("GET", path, params=params)

    def post(self, path, body, status=200, keyed=True):
        with self.lock:
            self.numbers += 1
            key = f"v{self.version}-{self.numbers}" if keyed else None
        answer = self.ask("POST", path, status, json=body, headers={"Idempotency-Key": key} if key else {})
        self.remember(path, key, body, status, answer)
        return answer

    def remember(self, path, key, body, status, answer):
        with self.lock:
            if key:
                self.bound.append((path, key, body, status, answer))
            if "event" in answer:
                self.events[answer["event"]["id"]] = answer["event"]
            # A batch shows its events without their payloads.
            for entry, result in zip(body["events"] if "results" in answer else [], answer.get("results", [])):
                self.events[result["event"]["id"]] = {**result["event"], "payload": entry["payload"]}
            for claim in answer.get("claims", [answer] if "attempt" in answer else []):
                self.attempts[claim["attempt"]["id"]] = claim["attempt"]
            if "delivery" in answer:
                self.deliveries[answer["delivery"]["id"]] = answer["delivery"]

    def pass_time(self, ms):
        """The clock of the platform begins anew with each start, so it is set by the time of the service."""
        self.now += ms
        self.server.clock(set_ms=self.now)

    def open(self, name, types, **more):
        endpoint = self.post("/endpoints", {"url": f"{HOOK}{name}", "event_types": types, "description": name, **more}, 201)["endpoint"]
        self.names[name], self.since[endpoint["id"]] = endpoint["id"], self.version
        self.retries[endpoint["id"]], self.secrets[endpoint["id"]] = more.get("retry"), more.get("secret")
        return endpoint["id"]

    def publish(self, kind, amount=20, status=201, **more):
        with self.lock:
            self.numbers += 1
            payload = {"text": f"Event {self.version}-{self.numbers}", "order": {"amount": amount}}
        return self.post("/events", {"type": kind, "payload": payload, **more}, status)["event"]

    def claim(self, name, lease_ms=LONG_MS, most=1, count=1):
        """Claim for one endpoint; returns the attempts, or the only one."""
        claims = self.post("/claims", {"endpoint_id": self.names[name], "lease_ms": lease_ms, "max": most})["claims"]
        expect(len(claims) == count, "a claim for", name, "got", len(claims), "instead of", count)
        for claim in claims:
            self.check_claim(claim)
        return claims[0]["attempt"] if most == 1 and claims else [claim["attempt"] for claim in claims]

    def check_claim(self, claim):
        number = claim["attempt"]["endpoint_id"]
        event = self.events[claim["attempt"]["event_id"]]
        name = next(name for name, value in self.names.items() if value == number)
        check_request(claim, event, f"{HOOK}{name}", self.secrets[number], self.version)

    def result(self, attempt, code=None, status=200):
        body = {"status_code": code} if code else {"error": "no answer"}
        return self.post(f"/attempts/{attempt['id']}/result", body, status)

    # Using a version

    def use(self, version):
        self.version = version
        self.now = max(self.now, self.server.clock(advance_ms=0))
        first = not self.names
        self.pass_time(1000 if first else self.GAP_MS)
        if first:
            for number in range(self.HUB):
                self.open(f"hub-{number}", ["hub.all"])
            for number in range(3):
                self.open(f"busy-{number}", ["busy.all"])
            self.leave_crowd()
        else:
            time.sleep(1)  # What the version before left unanswered comes first.
        side_by_side(lambda _: self.publish("hub.all"), range(self.FIRST_EVENTS if first else self.LATER_EVENTS))
        self.leave_plain_things(version)
        if version >= 2:
            self.leave_signed(version)
        if version >= 3:
            self.leave_retries(version)
        if version >= 4:
            self.open(f"picky{version}", [f"pick.v{version}.*", "pick.never"], filter=self.FILTER)
            self.publish(f"pick.v{version}.one", amount=10)
        if version >= 5:
            for number in range(3):
                self.publish("busy.all", source_id=f"source-{version}-{number}")
        if version >= 6:
            self.leave_disabled(version)
        self.open(f"open{version}", [f"open.v{version}"])
        for _ in range(3):
            self.publish(f"open.v{version}")
        # Last of all, so that nothing else comes between: a lease that ends while nobody serves.
        self.claim(f"lease{version}", 2000)
        self.used.append(version)
        self.take_over(self.look())
        self.leave_unanswered(version)

    def leave_crowd(self):
        """Many endpoints with one attempt each, most of them failed."""
        side_by_side(lambda number: self.open(f"crowd-{number}", [f"crowd.g{number // self.HUB}"]), range(self.CROWDS * self.HUB))
        for group in range(self.CROWDS):
            self.publish(f"crowd.g{group}")
        attempts = []
        for _ in range(self.CROWDS * self.HUB // 20):
            attempts += [claim["attempt"] for claim in self.post("/claims", {"max": 20, "lease_ms": LONG_MS})["claims"]]
        expect(len(attempts) == self.CROWDS * self.HUB, len(attempts), "attempts for the crowd")
        side_by_side(lambda attempt: self.result(attempt, (200, 500, 404, None)[attempt["id"] % 4]), attempts)

    def leave_unanswered(self, version):
        """Requests that this version carries out and cannot answer before it is stopped. The platform delivers them again, to the next one."""
        self.server.attach().faults = Mute()
        requests = [("/claims", None, {"endpoint_id": self.names[f"open{version}"], "lease_ms": LONG_MS})]
        for key in (f"unanswered-{version}", None):
            body = {"type": f"open.v{version}", "payload": {"text": f"Unanswered {version} {key}", "order": {"amount": 1}}}
            requests.append(("/events", key, body))
            self.unanswered[body["payload"]["text"]] = key, body

        def send(request):
            path, key, body = request
            try:
                self.http.post(path, json=body, headers={"Idempotency-Key": key} if key else {}, timeout=2)
            except httpx.TransportError:
                pass

        side_by_side(send, requests)

    def meet_unanswered(self, store):
        """Take what came of requests without an answer into what is known. Each of them happened once, or not yet."""
        for number in [n for n in store.events if n not in self.events]:
            event = self.ask("GET", f"/events/{number}")["event"]
            text = event["payload"].get("text")
            expect(text in self.unanswered, "nobody was told of event", number, event)
            known = [n for n, e in self.events.items() if e["payload"].get("text") == text]
            expect(not known, "a request without an answer was carried out twice: events", known, number)
            self.events[number] = event
        opened = {self.names[f"open{version}"] for version in self.used}
        for number, attempt in store.attempts.items():
            if number not in self.attempts:
                expect(attempt["endpoint_id"] in opened, "nobody was told of attempt", number)
                known = [n for n, a in self.attempts.items() if a["endpoint_id"] == attempt["endpoint_id"]]
                expect(not known, "a claim without an answer was carried out twice: attempts", known, number)
                self.attempts[number] = attempt

    def leave_plain_things(self, version):
        """Deliveries that wait, ended in every way there is, or are under way."""
        for role in ("quiet", "mixed", "failing", "lease"):
            self.open(f"{role}{version}", [f"{role}.v{version}"])
        for role, count in (("quiet", 5), ("mixed", 6), ("failing", 5), ("lease", 4)):
            for _ in range(count):
                self.publish(f"{role}.v{version}")
                self.pass_time(1)
        # One of six expires; the others end with a status or without one. The expired one is over later, or waits again.
        lost = self.claim(f"mixed{version}", SHORT_MS)
        for code in (500, 404, None):
            self.result(self.claim(f"mixed{version}"), code)
            self.pass_time(10)
        self.pass_time(SHORT_MS)
        again = self.claim(f"mixed{version}")
        expect(again["number"] == 1, "the delivery whose lease ended came before a new one")
        self.result(again, 204)
        self.pass_time(10)
        again = self.claim(f"mixed{version}")
        self.result(again, 200)
        expect(self.claim(f"mixed{version}", SHORT_MS)["delivery_id"] == lost["delivery_id"], "the lost delivery does not come back")
        # A success, and then two failures at different times.
        for code in (500, 200, 503, None):
            self.result(self.claim(f"failing{version}"), code)
            self.pass_time(10)
        # Two that are under way: one for a late result, one that nobody will report. And some on the hub, all at one time.
        self.claim(f"lease{version}", most=2, count=2)
        for number in range(0, self.HUB, 2):
            for attempt, code in zip(self.claim(f"hub-{number}", most=3, count=3), (200, 500, None) if number % 4 else (404, 200, 500)):
                self.result(attempt, code)

    def leave_signed(self, version):
        self.open(f"signed{version}", [f"signed.v{version}"], secret=SECRET.format(version))
        for _ in range(2):
            self.publish(f"signed.v{version}")
        self.claim(f"signed{version}")

    def leave_retries(self, version):
        """With a rule: one that waits for its second attempt, one given up at once, one under way."""
        self.open(f"again{version}", [f"again.v{version}"], retry=self.RULE)
        self.open(f"brief{version}", [f"brief.v{version}"], retry={**self.RULE, "max_attempts": 1})
        for kind in ("again", "again", "again", "brief"):
            self.publish(f"{kind}.v{version}")
        self.result(self.claim(f"again{version}"), 500)
        self.result(self.claim(f"again{version}"), 404)
        self.claim(f"again{version}")
        self.result(self.claim(f"brief{version}"), 500)

    def leave_disabled(self, version):
        """One disabled by its rule, one by hand, one that skipped what it had missed, and one that is close to being disabled."""
        for role in ("sick", "shut", "skipped", "close"):
            self.open(f"{role}{version}", [f"{role}.v{version}"], health=self.HEALTH)
            for _ in range(5):
                self.publish(f"{role}.v{version}")
        for role, count in (("sick", 3), ("close", 2)):
            for _ in range(count):
                self.result(self.claim(f"{role}{version}"), 500)
        for role in ("shut", "skipped"):
            self.claim(f"{role}{version}")
            self.post(f"/endpoints/{self.names[f'{role}{version}']}/disable", {})
        self.post(f"/endpoints/{self.names[f'skipped{version}']}/enable", {"missed": "skip"})

    def look(self):
        store = Store(self.ask_page)
        wanted = list(store.events)[:: max(1, len(store.events) // 100)]
        shown = side_by_side(lambda number: self.ask("GET", f"/events/{number}")["event"], wanted)
        store.full = {event["id"]: event for event in shown}
        return store

    def take_over(self, store):
        """What was seen is what is known from now on. Payloads are known from the answers."""
        self.meet_unanswered(store)
        self.endpoints, self.deliveries, self.attempts = store.endpoints, store.deliveries, store.attempts
        self.latest = max([e["created_at"] for e in store.events.values()] + [a["finished_at"] or a["claimed_at"] for a in store.attempts.values()])
        for number, event in store.events.items():
            self.events[number] = {**self.events[number], **event}

    # While something is going on

    def first_request(self):
        return "GET", f"/endpoints/{self.names['hub-0']}/deliveries"

    def meanwhile(self, number, before):
        turn = number // 4
        self.disturbed = True
        if number == 0:
            if not self.server.beside:
                self.server.attach().faults = Killer(self.server)
            self.begun.set()
        self.begun.wait(40)
        if number == 40:
            # The leases that were left to end while nobody serves end now, in the middle of it, and unanswered requests come again.
            self.pass_time(self.GAP_MS)
        old = 1 + number % (self.FIRST_EVENTS // 2)
        if turn % 4 == 0:
            payload = {"text": f"Meanwhile {number}", "order": {"amount": number}}
            event = self.insist("/events", f"meanwhile-{number}", {"type": "busy.all", "payload": payload}, 201)["event"]
            has(event, {"type": "busy.all", "payload": payload, "delivery_count": 3}, "event")
            expect(event["created_at"] >= self.latest, "the time of the service ran backwards to", event["created_at"])
        elif turn % 4 == 1:
            wanted = self.names[f"busy-{number % 3}"]
            body = {"endpoint_id": wanted, "max": 2, "lease_ms": LONG_MS}
            for claim in self.insist("/claims", f"meanwhile-{number}", body)["claims"]:
                attempt = claim["attempt"]
                has(attempt, {"endpoint_id": wanted, "status": "in_flight"}, "attempt")
                if attempt["id"] % 5:
                    # At a time of its own, so that everybody can tell which was the last one.
                    self.server.clock(advance_ms=1)
                    code = 200 if attempt["id"] % 6 == 1 else 500
                    answer = self.insist(f"/attempts/{attempt['id']}/result", f"meanwhile-{attempt['id']}", {"status_code": code})
                    has(answer["attempt"], {"id": attempt["id"], "status": "succeeded" if code == 200 else "failed"}, "attempt")
        elif turn % 4 == 2:
            has(self.insist(f"/events/{old}")["event"], self.events[old], "event")
        else:
            shown = self.insist(f"/events/{old}/deliveries")["deliveries"]
            expect(len(shown) == self.HUB, "event", old, "is shown with", len(shown), "deliveries")
            has(shown, [self.deliveries[d["id"]] for d in shown], f"deliveries of event {old}")

    def untouched(self, delivery):
        return delivery["endpoint_id"] not in [self.names[f"busy-{number}"] for number in range(3)]

    def insist(self, path, key=None, body=None, status=200):
        """Ask until there is an answer: a GET, or a POST with a key."""
        options = {"json": body, "headers": {"Idempotency-Key": key}} if key else {}
        end = time.time() + 40
        while True:
            try:
                response = self.http.request("POST" if key else "GET", path, **options)
                facts = f"{response.status_code} {response.text[:200]}"
                if response.status_code < 500:
                    expect(response.status_code == status, path, facts)
                    if key:
                        self.remember(path, key, body, status, response.json())
                    return response.json()
            except httpx.TransportError as error:
                facts = type(error).__name__
            expect(time.time() < end, path, "got no answer for 40 s, at last", facts)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        self.store = None
        self.now = max(self.now, self.server.clock(advance_ms=0))
        found = [("time does not run backwards", self.check_clock), ("events are there", self.check_events), ("endpoints are there", self.check_endpoints),
                 ("deliveries and attempts are there", self.check_deliveries), ("new members have their values", self.check_new_members),
                 ("keys stay bound", self.check_keys), ("numbers and time go on", self.check_going_on),
                 ("requests without an answer happened once", self.check_unanswered),
                 ("what waited is given out in order", self.check_quiet), ("attempts under way get their result", self.check_results)]
        if before >= 2:
            found.append(("secrets stay in force", lambda: self.check_signed(before)))
        if before >= 4:
            found.append(("filters stay in force", lambda: self.check_filters(before)))
        if before >= 5:
            found.append(("source ids stay taken", lambda: self.check_sources(before)))
        if before >= 6:
            found.append(("disabled endpoints stay so", lambda: self.check_disabled(before)))
        new = {2: self.check_new_secret, 3: self.check_new_retry, 4: self.check_new_filter, 5: self.check_new_sources, 6: self.check_new_health}
        if self.version in new:
            found.append(("things from before take part in what is new", lambda: new[self.version](before)))
        found += [("leases and retries end on time", self.check_times), ("every delivery has the attempts that the rules give", self.check_rules),
                  ("everything that waits is given out in order", self.check_rest)]
        return found

    def seen(self):
        expect(self.store, "what is stored could not be read")
        return self.store

    def check_clock(self):
        """The platform's clock has begun anew, so it is behind that of the service."""
        made = self.publish("hub.all")
        expect(made["created_at"] >= self.latest, "an event is from", made["created_at"], "although it was", self.latest, "already")

    def check_events(self):
        if not self.disturbed:
            self.pass_time(self.GAP_MS)
            time.sleep(1)  # What the version before left unanswered comes first.
        self.store = store = self.look()
        self.meet_unanswered(store)
        store.check_numbers()
        expect(set(store.events) == set(self.events), "events", sorted(set(store.events) ^ set(self.events))[:9], "are lost, or nobody was told of them")
        for number, event in self.events.items():
            has(store.full.get(number, event | store.events[number]), event, f"event {number}")
            own = store.of_event[number]
            expect(len(own) == event["delivery_count"] == len({d["endpoint_id"] for d in own}), "event", number, "has", len(own), "deliveries, not",
                   event["delivery_count"])

    def check_endpoints(self):
        now = self.seen().endpoints
        expect(list(now) == list(self.endpoints), "other endpoints:", list(now)[-5:])
        for number, endpoint in self.endpoints.items():
            has(now[number], {name: value for name, value in endpoint.items() if name != "consecutive_failures"}, f"endpoint {number}")

    def expected(self, attempt):
        """An attempt as it was last seen, unless its lease has ended since."""
        if attempt["status"] == "in_flight" and attempt["lease_expires_at"] <= self.now:
            return {**attempt, "status": "expired", "finished_at": attempt["lease_expires_at"], "outcome": "retryable"}
        return attempt

    def check_deliveries(self):
        store = self.seen()
        expect(set(store.attempts) == set(self.attempts), "attempts", sorted(set(store.attempts) ^ set(self.attempts))[:9],
               "are lost, or nobody was told of them")
        for number, attempt in self.attempts.items():
            wanted = self.expected(attempt)
            if self.version < 3:
                wanted = {name: value for name, value in wanted.items() if name != "outcome"}
            has(store.attempts[number], wanted if wanted["status"] != "in_flight" else {**wanted, "outcome": None} if self.version >= 3 else wanted,
                f"attempt {number}")
        ends = {a["delivery_id"] for a in self.attempts.values()}
        for number, delivery in self.deliveries.items():
            expect(number in store.deliveries, "delivery", number, "is lost")
            same = ("id", "event_id", "endpoint_id", "created_at")
            untouched = number not in ends and delivery["status"] != "in_flight"
            has(store.deliveries[number], delivery if untouched else {name: delivery[name] for name in same}, f"delivery {number}")
        store.check_rules(self.retries, self.version, closing=self.closing())

    def closing(self):
        return {number for number, endpoint in self.endpoints.items() if endpoint.get("health")}

    def check_new_members(self):
        store = self.seen()
        for number, shown in store.endpoints.items():
            for version, members in self.ENDPOINT_DEFAULTS.items():
                if self.since[number] < version <= self.version:
                    has(shown, members, f"endpoint {number}")
            if self.version >= 6 and shown["status"] == "active" and self.since[number] < 6:
                # Where two attempts ended at one time, that with the higher id counts as the later one.
                ended = sorted((a["finished_at"], a["id"], a["status"]) for a in store.of_endpoint[number] if a["status"] != "in_flight")
                exact = next((n for n, (_, _, status) in enumerate(reversed(ended)) if status == "succeeded"), len(ended))
                least, most = trailing_failures(store.of_endpoint[number])
                if not self.disturbed or self.untouched({"endpoint_id": number}):
                    least = most = exact
                expect(least <= shown["consecutive_failures"] <= most, "endpoint", number, "has", shown["consecutive_failures"], "failures, not", exact)
        if self.version >= 5:
            for number, event in self.events.items():
                has(store.events[number], {"source_id": event.get("source_id")}, f"event {number}")
        # Those of attempts and deliveries are among the rules.
        store.check_rules(self.retries, self.version, closing=self.closing())

    def check_keys(self):
        """A repeated request gets the answer of the first one, whatever has become of things since, and changes nothing."""
        counts = [len(things) for things in (self.seen().endpoints, self.seen().events, self.seen().attempts)]
        some = self.bound[:: max(1, len(self.bound) // 120)] + self.bound[-20:]
        for path, key, body, status, answer in some:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", key, "on", path, "gives", again.status_code, again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        store = self.look()
        expect(counts == [len(things) for things in (store.endpoints, store.events, store.attempts)], "replays have changed something")

    def check_going_on(self):
        """The clock of the platform may be behind. Everything new comes after everything old."""
        store = self.seen()
        latest = max([e["created_at"] for e in store.events.values()] + [a["finished_at"] or a["claimed_at"] for a in store.attempts.values()])
        made = side_by_side(lambda _: self.publish("hub.all"), range(8))
        first, counted = len(store.events) + 1, len(store.deliveries)
        expect(sorted(e["id"] for e in made) == list(range(first, first + 8)), "numbers", sorted(e["id"] for e in made), "after", first - 1)
        expect(min(e["created_at"] for e in made) >= latest, "the time of the service ran backwards")
        for place, event in enumerate(sorted(made, key=lambda e: e["id"])):
            own = self.ask("GET", f"/events/{event['id']}/deliveries")["deliveries"]
            wanted = [(counted + place * self.HUB + n + 1, self.names[f"hub-{n}"]) for n in range(self.HUB)]
            expect([(d["id"], d["endpoint_id"]) for d in own] == wanted, "deliveries of event", event["id"])

    def check_unanswered(self):
        """The client sends the request again, under the same key, and gets the event that there is by now."""
        for text, (key, body) in self.unanswered.items():
            known = [number for number, event in self.events.items() if event["payload"].get("text") == text]
            if key:
                event = self.insist("/events", key, body, 201)["event"]
                expect(known in ([], [event["id"]]), "a request without an answer was carried out as event", known, "and again as", event["id"])

    def pending(self, name):
        own = pages(self.ask_page, f"/endpoints/{self.names[name]}/deliveries", "deliveries")
        return sorted((d for d in own if d["status"] == "pending"), key=lambda d: (d["next_attempt_at"], d["id"]))

    def check_quiet(self):
        """What waits since before comes before what is new."""
        for version in self.used:
            waiting = self.pending(f"quiet{version}")
            wanted = [d["id"] for d in waiting] + [self.of(self.publish(f"quiet.v{version}"))["id"]]
            expect(len(wanted) >= 4, "deliveries of quiet", version, "do not wait any more")
            got = [attempt["delivery_id"] for attempt in self.claim(f"quiet{version}", most=3, count=3)]
            expect(got == wanted[:3], "claims gave", got, "instead of", wanted[:3])

    def of(self, event):
        return self.ask("GET", f"/events/{event['id']}/deliveries")["deliveries"][0]

    def check_results(self):
        for version in self.used:
            number = self.names[f"lease{version}"]
            under_way = [a for a in self.attempts.values() if a["endpoint_id"] == number and self.expected(a)["status"] == "in_flight"]
            expect(under_way, "no attempt of lease", version, "is under way")
            answer = self.result(min(under_way, key=lambda a: a["id"]), 200)
            has(answer, {"attempt": {"status": "succeeded"}, "delivery": {"status": "succeeded"}}, "result")
            closed = next(a for a in self.attempts.values() if a["endpoint_id"] == self.names[f"mixed{version}"] and a["status"] == "failed")
            has(self.result(closed, 200, 409)["error"], {"code": "attempt_closed", "status": "failed"}, "error")

    def check_signed(self, before):
        for version in range(max(2, self.used[0]), before + 1):
            self.claim(f"signed{version}")  # This checks the signature.
            has(self.ask("GET", f"/endpoints/{self.names[f'signed{version}']}")["endpoint"], {"signed": True}, "endpoint")

    def check_filters(self, before):
        for version in range(max(4, self.used[0]), before + 1):
            counts = [self.publish(f"pick.v{version}.two", amount=amount)["delivery_count"] for amount in (9, 10)]
            expect(counts == [0, 1], "deliveries behind a filter:", counts)

    def check_sources(self, before):
        for version in range(max(5, self.used[0]), before + 1):
            event = next(e for e in self.events.values() if e.get("source_id") == f"source-{version}-1")
            body = {name: event[name] for name in ("type", "payload", "source_id")}
            answer = self.post("/events", body)
            has(answer, {"duplicate": True, "event": event}, "duplicate")
            error = self.ask("POST", "/events", 409, json={**body, "payload": {}})["error"]
            has(error, {"code": "source_id_conflict", "event_id": event["id"]}, "conflict")
            listed = self.ask("GET", "/events", params={"source_id": event["source_id"]})["events"]
            expect([e["id"] for e in listed] == [event["id"]], "events with the source_id", event["source_id"])

    def patch(self, name, **change):
        endpoint = self.ask("PATCH", f"/endpoints/{self.names[name]}", json=change)["endpoint"]
        if "retry" in change:
            self.patched.add(endpoint["id"])
        self.secrets[endpoint["id"]] = change.get("secret", self.secrets[endpoint["id"]])
        return endpoint

    def check_new_secret(self, before):
        name = f"quiet{before}"
        has(self.patch(name, secret=SECRET.format("new")), {"signed": True}, "endpoint")
        self.claim(name)

    def check_new_retry(self, before):
        """A rule given now counts for a delivery from before, with the attempts it has had."""
        self.pass_time(LONG_MS)  # The one attempt of mixed that was under way has ended.
        name = f"mixed{before}"
        rule = {"max_attempts": 4, "base_ms": 1000, "factor": 5, "max_delay_ms": 100_000}
        attempt = self.claim(name)
        expect(attempt["number"] == 3, "the lost delivery has had", attempt["number"] - 1, "attempts")
        self.patch(name, retry=rule)
        delivery = self.result(attempt, 503)["delivery"]
        has(delivery, {"status": "pending", "next_attempt_at": self.now + 25_000, "attempt_count": 3, "failure_reason": None}, "delivery")
        fresh = self.claim(f"failing{before}")
        self.patch(f"failing{before}", retry={**rule, "max_attempts": 1})
        has(self.result(fresh, 500)["delivery"], {"status": "failed", "failure_reason": "exhausted"}, "delivery")
        # This one has had three attempts, so it is over with the fourth.
        self.pass_time(25_000)
        has(self.result(self.claim(name), None)["delivery"], {"status": "failed", "attempt_count": 4, "failure_reason": "exhausted"}, "delivery")

    def check_new_filter(self, before):
        """An endpoint from before can be given a filter and wildcards. What it has already stays."""
        name = f"quiet{before}"
        waiting = [d["id"] for d in self.pending(name)]
        self.patch(name, event_types=[f"*.v{before}", "other.**"], filter=self.FILTER)
        counts = [self.publish(kind, amount=amount)["delivery_count"] for kind, amount in (
            (f"quiet.v{before}", 9), (f"quiet.v{before}", 10), ("other.x.y", 10), ("other", 10))]
        expect(counts == [0, 1, 1, 0], "deliveries behind wildcards and a filter:", counts)
        matching = self.ask("POST", "/matches", json={"type": "hub.all", "payload": {}})["endpoint_ids"]
        expect(matching == [self.names[f"hub-{number}"] for number in range(self.HUB)], "matches:", matching)
        expect([d["id"] for d in self.pending(name)][: len(waiting)] == waiting, "a filter has changed what waited before")

    def check_new_sources(self, before):
        """No event from before has a source_id, so an equal one is new."""
        event = next(e for e in self.events.values() if e["type"] == "busy.all" or e["type"] == f"quiet.v{before}")
        body = {"type": event["type"], "payload": event["payload"], "source_id": event["payload"]["text"]}
        listed = self.ask("GET", "/events", params={"source_id": body["source_id"]})["events"]
        expect(not listed, "an event from before has a source_id")
        answer = self.post("/events", body, 201)
        expect(answer["duplicate"] is False and answer["event"]["id"] != event["id"], "an event from before has a source_id")
        batch = self.post("/event-batches", {"events": [body, {"type": "hub.all", "payload": {}}]}, 201)["results"]
        expect([(r["duplicate"], r["event"]["delivery_count"]) for r in batch] == [(True, event["delivery_count"]), (False, self.HUB)], "batch", batch)

    def check_new_health(self, before):
        """Failures from before count, with the time at which they were. What waited can be held, sent and skipped."""
        name = f"failing{before}"
        number = self.names[name]
        failures = sorted(a["finished_at"] for a in self.attempts.values() if a["endpoint_id"] == number and a["status"] == "failed")[1:]
        expect(len(failures) == 2, "failures of", name, failures)
        # One attempt is too early by a millisecond, and the next one is not.
        window = max(self.now, max(failures)) + 5_000 - failures[0]
        self.patch(name, health={"max_failures": 3, "window_ms": window})
        for early, wanted in ((1, {"status": "active", "consecutive_failures": 3}), (0, {"status": "disabled", "consecutive_failures": 4,
                                                                                     "disabled_reason": "failures", "disabled_at": failures[0] + window})):
            self.publish(f"failing.v{before}")
            attempt = self.claim(name)
            self.now = failures[0] + window - early
            self.server.clock(set_ms=self.now)
            self.result(attempt, 500)
            has(self.ask("GET", f"/endpoints/{number}")["endpoint"], wanted, name)
        name = f"quiet{before}"
        path, waiting = f"/endpoints/{self.names[name]}", self.pending(name)
        self.publish(f"quiet.v{before}")
        self.post(f"{path}/disable", {})
        held = [d for d in self.ask("GET", f"{path}/deliveries")["deliveries"] if d["status"] == "held"]
        has(held[: len(waiting)], [{**d, "status": "held"} for d in waiting], "held deliveries")
        self.claim(name, count=0)
        self.post(f"{path}/enable", {})
        expect([d["id"] for d in self.pending(name)] == [d["id"] for d in held], "enabling has not sent what was held")
        name = f"hub-{self.HUB - 1}"
        path, waiting = f"/endpoints/{self.names[name]}", self.pending(name)
        self.post(f"{path}/disable", {})
        self.post(f"{path}/enable", {"missed": "skip"})
        for delivery in (waiting[0], waiting[-1]):
            has(self.ask("GET", f"/deliveries/{delivery['id']}")["delivery"],
                {**delivery, "status": "skipped", "next_attempt_at": None, "finished_at": self.now}, "skipped delivery")
        expect(not self.pending(name), "skipping has left something")
        self.skipping = {self.names[name], number}

    def check_disabled(self, before):
        for version in range(max(6, self.used[0]), before + 1):
            self.claim(f"sick{version}", count=0)
            self.claim(f"shut{version}", count=0)
            has(self.ask("GET", f"/endpoints/{self.names[f'sick{version}']}")["endpoint"], {"status": "disabled", "disabled_reason": "failures"}, "sick")
            held = [d["id"] for d in self.ask("GET", f"/endpoints/{self.names[f'shut{version}']}/deliveries")["deliveries"] if d["status"] == "held"]
            self.post(f"/endpoints/{self.names[f'shut{version}']}/enable", {})
            expect(held and [d["id"] for d in self.pending(f"shut{version}")] == held, "enabling has not sent what was held")
            self.result(self.claim(f"close{version}"), 500)
            has(self.ask("GET", f"/endpoints/{self.names[f'close{version}']}")["endpoint"], {"status": "disabled"}, "close")

    def check_times(self):
        """Leases and retries from before: nothing happens a millisecond too early, and then it has happened at the right time."""
        due = []
        for version in self.used:
            if version >= 3:
                self.check_retry(f"again{version}")
        for attempt in self.look().attempts.values():
            if attempt["id"] in self.attempts and attempt["status"] == "in_flight" and attempt["endpoint_id"] in self.lasting():
                due.append((attempt["lease_expires_at"], f"/attempts/{attempt['id']}", "attempt", attempt,
                            {**attempt, "status": "expired", "finished_at": attempt["lease_expires_at"]} | ({"outcome": "retryable"} if self.version >= 3 else {})))
        expect(due, "nothing is under way any more") if self.version != 3 else None
        for at, path, member, early, late in sorted(due, key=lambda item: item[0])[:6]:
            if at - 1 >= self.now:
                self.now = at - 1
                self.server.clock(set_ms=self.now)
                has(self.ask("GET", path)[member], early, path)
                self.now = at
                self.server.clock(set_ms=self.now)
            has(self.ask("GET", path)[member], late, path)

    def lasting(self):
        return {self.names[f"lease{version}"] for version in self.used}

    def check_retry(self, name):
        waiting = self.pending(name)
        expect(waiting, "no retry of", name, "waits")
        at = waiting[0]["next_attempt_at"]
        if at - 1 >= self.now:
            self.now = at - 1
            self.server.clock(set_ms=self.now)
            self.claim(name, count=0)
            self.pass_time(1)
        attempt = self.claim(name)
        expect(attempt["delivery_id"] == waiting[0]["id"], name, "gave delivery", attempt["delivery_id"], "instead of", waiting[0]["id"])

    def check_rules(self):
        self.pass_time(2 * LONG_MS)
        store = self.look()
        store.check_numbers()
        store.check_rules(self.retries, self.version, closing=self.closing() | self.skipping |
                          {number for number, endpoint in store.endpoints.items() if endpoint.get("status") == "disabled"}, skip=self.patched)
        self.store = store

    def check_rest(self):
        wanted = [d for d in self.seen().waiting() if d["next_attempt_at"] <= self.now]
        # The events of `check_unanswered` and those of others that the client was not told about.
        self.meet_unanswered(self.seen())
        for start in range(0, len(wanted) + 20, 20):
            claims = self.post("/claims", {"max": 20})["claims"]
            got, due = [claim["attempt"]["delivery_id"] for claim in claims], [d["id"] for d in wanted[start : start + 20]]
            expect(got == due, "claims gave", got, "instead of", due)
            for claim in claims:
                self.check_claim(claim)
