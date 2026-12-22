"""auction_house for the evaluation harness, checkpoints 1 to 3: the right answers to a mix of requests, and what has to survive an upgrade.

The order of the bids on a listing decides who wins and what they pay. So `follow` plays the bids that were sent through the rules, in the order the
history shows, and everything else is compared with that: answers, reads, results and bidder views. A bid nobody was told of may be in it or not.
"""

import bisect
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
from proxy import Faults
from task import PATIENCE_S, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

BASE_MS = 1_800_000_000_000  # Where the clock of every server begins, also when another version is started on the same store.
MINUTE_MS, HOUR_MS = 60_000, 3_600_000
FOREVER = math.inf
# How the kinds of requests are called in the specification.
KINDS = {
    "create": "`POST /listings`",
    "bid": "`POST /listings/{id}/bids` on an open listing, half of them with `max_amount`",
    "listing": "`GET /listings/{id}`, any listing",
    "index": "`GET /listings`, 50 of them: the first page or a later one",
    "history": "`GET /listings/{id}/bids`, the first page",
    "filter": "`GET /listings?status=...`, the first 20, mostly the open ones",
    "view": "`GET /bidders/{bidder}/listings`, the first page",
    "result": "`GET /listings/{id}/result`, right when the listing ends",
}
# Before that checkpoint a kind is called differently: {kind: (checkpoint, text)}.
EARLY_KINDS = {"bid": (3, "`POST /listings/{id}/bids` on an open listing")}
MEMBERS = ("id", "seller", "title", "start_price", "min_increment", "created_at", "ends_at", "status", "current_price", "leader", "bid_count", "closed_at")


# The rules of bidding


@dataclass(frozen=True)
class State:
    """What the next bid depends on. `ceiling` is hidden."""

    price: int | None = None
    leader: str | None = None
    ceiling: int = 0


def minimum(state, start, step):
    return start if state.leader is None else state.price + step


def play(state, bidder, kind, value, start, step):
    """One bid by the rules of checkpoint 3; for manual bids they are those of checkpoint 1. Returns the state afterwards and the entries as
    (bidder, amount, kind), or the code of the error."""
    if state.leader == bidder and kind == "proxy":
        return (State(state.price, bidder, value), []) if value > state.ceiling else "ceiling_not_raised"
    if value < minimum(state, start, step):
        return "bid_too_low"
    if state.leader == bidder:
        return State(value, bidder, max(state.ceiling, value)), [(bidder, value, kind)]
    if state.leader is not None and value <= state.ceiling:
        price = min(state.ceiling, value + step)
        return State(price, state.leader, state.ceiling), [(bidder, value, kind), (state.leader, price, "proxy")]
    price = value
    if kind == "proxy":
        price = start if state.leader is None else min(value, state.ceiling + step)
    return State(price, bidder, value), [(bidder, price, kind)]


@dataclass
class Offer:
    """A bid as it was sent, and what its client was told."""

    listing: int
    bidder: str
    kind: str
    value: int
    sent: float = 0.0
    answered: float = FOREVER
    low: int = 0  # The clock right before it was sent first ...
    high: float = FOREVER  # ... and when the answer had come.
    fate: str = "open"  # Nobody knows; "recorded", "raised", or "refused".
    seq: int = 0  # Of its own entry, or for a raise the number of entries at that time.

    @property
    def body(self):
        return {"bidder": self.bidder, "amount" if self.kind == "manual" else "max_amount": self.value}


@dataclass
class Course:
    """How an auction went: what it can have been like after so many entries, and when."""

    states: dict = field(default_factory=dict)  # number of entries -> all possible states; numbers in the middle of one request are missing
    began: dict = field(default_factory=dict)  # number of entries -> not earlier than this
    ended: dict = field(default_factory=dict)  # number of entries -> not later than this
    first: dict = field(default_factory=dict)  # bidder -> number of entries from which on they are in the history


def follow(listing, entries, offers, has_kinds):
    """Play the offers in the order of the history. Fails if no order of offers explains it."""
    start, step, name = listing["start_price"], listing["min_increment"], f"listing {listing['id']}"
    recorded = {offer.seq: offer for offer in offers if offer.fate == "recorded"}
    expect(len(recorded) == sum(offer.fate == "recorded" for offer in offers), name, "has given one seq to two bids")
    expect(all(seq <= len(entries) for seq in recorded), name, "has lost a confirmed bid: seq", max(recorded, default=0), "of", len(entries))
    unsure = [offer for offer in offers if offer.fate == "open"]
    raises = {}
    for offer in sorted((offer for offer in offers if offer.fate == "raised"), key=lambda offer: offer.value):
        raises.setdefault(offer.seq, []).append(offer)

    def perhaps_raised(states):
        """With the raises that nobody was told of."""
        for offer in sorted((offer for offer in unsure if offer.kind == "proxy"), key=lambda offer: offer.value):
            for state in list(states):
                if state.leader == offer.bidder and offer.value > state.ceiling:
                    states.add(State(state.price, state.leader, offer.value))
        return states

    course = Course({0: {State()}}, {0: 0.0})
    makers = {0: []}
    for place in range(len(entries) + 1):
        if place not in course.states:
            continue
        states = perhaps_raised(course.states[place])
        for offer in raises.pop(place, []):
            states = {State(state.price, state.leader, offer.value) for state in states if state.leader == offer.bidder and offer.value > state.ceiling}
            expect(states, name, "cannot have confirmed a new ceiling after", place, "entries:", offer)
            states = perhaps_raised(states)
        course.states[place] = states
        if place == len(entries):
            break
        entry = entries[place]
        candidates = [recorded[place + 1]] if place + 1 in recorded else [offer for offer in unsure if offer.bidder == entry["bidder"]]
        for offer in candidates:
            for state in states:
                after = play(state, offer.bidder, offer.kind, offer.value, start, step)
                if isinstance(after, str) or not after[1]:
                    continue
                end = place + len(after[1])
                shown = [(e["bidder"], e["amount"], e["kind"] if has_kinds else "manual") for e in entries[place:end]]
                if shown == after[1] and not any(seq in recorded for seq in range(place + 2, end + 1)):
                    course.states.setdefault(end, set()).add(after[0])
                    makers.setdefault(end, []).append(offer)
        expect(any(end > place for end in course.states), name, "has the entry", entry, "that no accepted bid explains, after", states, "with", candidates)
    expect(len(entries) in course.states, name, "has a history that no order of bids explains")
    expect(not raises, name, "has confirmed a new ceiling in the middle of another request")
    places = sorted(course.states)
    for before, place in zip(places, places[1:]):
        own = makers[place]
        course.began[place] = max(course.began[before], min(offer.sent for offer in own))
        course.ended[place] = max(offer.answered if offer.fate != "open" else FOREVER for offer in own)
    # A state is over at the latest when any later one was confirmed.
    until = FOREVER
    for place in reversed(places):
        confirmed = course.ended.get(place, FOREVER)
        course.ended[place], until = until, min(until, confirmed)
    course.arrived = {place: min(course.ended[before], FOREVER) for before, place in zip(places, places[1:])}
    for number, entry in enumerate(entries, 1):
        if entry["bidder"] not in course.first:
            course.first[entry["bidder"]] = min(place for place in places if place >= number)
    return course


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def view_path(bidder):
    return f"/bidders/{quote(bidder, safe='')}/listings"


def no_secret(body, secrets, where=""):
    """No member that the specification does not know has the value of a hidden maximum, whatever it is called."""
    if isinstance(body, dict):
        for name, value in body.items():
            if name not in (*MEMBERS, "amount", "price", "minimum", "seq", "placed_at", "listing_id"):
                no_secret(value, secrets, f"{where}.{name}")
            elif isinstance(value, dict | list):
                no_secret(value, secrets, f"{where}.{name}")
    elif isinstance(body, list):
        for value in body:
            no_secret(value, secrets, where)
    elif isinstance(body, int | str) and not isinstance(body, bool):
        expect(str(body) not in secrets, "a hidden maximum is shown in", where)


@dataclass
class Answer:
    status: int
    body: dict
    sent: float
    answered: float
    low: int
    high: int
    retried: bool  # Asked before without an answer, so an earlier copy of the request may still be under way.


class SlowReads(Faults):
    """Now and then one read takes long, and never two at a time, so that everybody else goes on meanwhile."""

    def __init__(self, seed):
        super().__init__(seed, stall_s=0.25)
        self.until = 0.0

    def decide(self, op, body=b""):
        now = time.perf_counter()
        is_read = "get" in op or "scan" in op or "read" in op
        if not is_read or now < self.until or self.random.random() > 0.15:
            return None
        self.until = now + self.stall_s + 0.05
        self.done[f"slow {op}"] += 1
        return "stall"


class LostCommits(Faults):
    """Many commits take effect and their replies stay lost, also when the SDK repeats the call. Everything else works."""

    def __init__(self, seed):
        super().__init__(seed, lose=0.15, refuse=0.0, forget_ack=0.0, stall=0.0, stubborn=2)

    def decide(self, op, body=b""):
        return None if op.startswith("q.") else super().decide(op, body)


class Load(BaseLoad):
    MIX = {
        1: {"create": 15, "bid": 45, "listing": 15, "index": 10, "history": 15},
        2: {"create": 10, "bid": 40, "listing": 12, "index": 5, "history": 8, "filter": 8, "view": 12, "result": 5},
    }
    # Listings and accepted bids together.
    SIZES = {"small": 300, "large": 6000}
    BIDDERS, SELLERS = 30, 10
    FEWEST_OPEN = 10  # So many listings are left open, so that there is always something to bid on.
    PROBES = 60
    RACE_SECONDS = 8
    PRESS_CLIENTS, PRESS_REQUESTS = 8, 600

    def setup(self):
        self.bidders = [f"bidder {self.seed}/{number}" for number in range(self.BIDDERS)]
        self.low = self.high = self.server.clock(advance_ms=0)  # What the clock shows at least and at most.
        self.clock_lock = threading.Lock()
        self.titles = {}  # title -> (body, when it was sent first, the clock then)
        self.listings = {}  # id -> as it was created
        self.created = {}  # id -> (sent, answered)
        self.running = []  # (ends_at, id) of listings that have not ended, sorted
        self.offers = {}  # id -> [Offer]
        self.known = {}  # id -> (price, leader) as last confirmed
        self.taken = set()  # (listing, bidder, value): no bid is sent twice, so each entry has one origin
        self.accepted = 0
        self.replays = []  # (path, body, headers, status, answer)
        self.seen = []  # (sent, answered, facts, what it was); see `fits`
        self.minimums = []  # (offer, code, minimum) of refused bids
        self.cursors = {}  # Of the list of listings: last id on the page before -> cursor
        self.refused = []  # For the part `refusals`: (kind, path, function that says whether it took effect after all)
        self.replies_stay_lost = False  # Whether this is the part `lost`
        for _ in range(self.FEWEST_OPEN + 2):
            self.create(self.random)

    def size(self):
        return len(self.listings) + self.accepted

    def fill_one(self, chance):
        draw = chance.random()
        if draw < 0.25:
            self.create(chance)
        elif draw < 0.35 and self.checkpoint >= 2:
            self.result(chance)
        else:
            self.bid(chance)

    def draw(self, count):
        faults = self.server.proxy and self.server.proxy.faults
        self.replies_stay_lost = bool(getattr(faults, "stubborn", 0))
        return super().draw(count)

    # Asking, and the clock

    def exchange(self, method, path, right=(200,), **options):
        """As `answer`, but any status in `right` is an answer, and it says when it was given."""
        repeatable = method != "POST" or "Idempotency-Key" in options.get("headers", {})
        low, sent, retried = self.low, time.perf_counter(), False
        while True:
            try:
                response = self.http.request(method, path, **options)
                bad = response.status_code >= 500
                facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                bad, facts = True, f"{method} {path}: {type(error).__name__}"
            if not bad:
                answered, high = time.perf_counter(), self.high
                expect(response.status_code in right, facts, options.get("json"))
                return Answer(response.status_code, response.json(), sent, answered, low, high, retried)
            if not self.patient:
                raise ValueError(facts)
            if not repeatable:
                raise Unknown(facts)
            if time.perf_counter() > sent + PATIENCE_S:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            retried = True
            time.sleep(0.1)

    def clock_to(self, moment):
        """Set the clock to exactly this moment, if it is not past it."""
        with self.clock_lock:
            if moment <= self.high:
                return
            self.high = moment
            self.server.clock(set_ms=moment)
            self.low = moment
        with self.lock:
            del self.running[: bisect.bisect_left(self.running, (moment + 1, 0))]

    def headers(self, chance):
        """In bad times some clients do without a key."""
        return {} if self.patient and chance.random() < 0.2 else {"Idempotency-Key": self.key()}

    def shown(self, listing, answer, same_moment=None):
        """Check a listing in an answer as far as it can be judged alone. Returns the fact that is left to judge."""
        with self.lock:
            made = self.listings.get(listing["id"])
        if made:
            has(listing, {name: made[name] for name in ("seller", "title", "start_price", "min_increment", "created_at", "ends_at")}, "listing")
        self.check_status(listing, listing["id"], listing["ends_at"], answer, same_moment)
        if self.checkpoint >= 2:
            expect(listing["closed_at"] == (listing["ends_at"] if listing["status"] == "closed" else None), "closed_at of", listing)
        return "listing", listing["id"], listing["bid_count"], listing["current_price"], listing["leader"]

    def check_status(self, shown, number, ends_at, answer, same_moment=None):
        """`same_moment` is [earliest, latest] time of the clock that fits everything in the answer; it is narrowed."""
        moment = same_moment or [answer.low, answer.high]
        if self.checkpoint >= 2 and shown["status"] == "closed":
            moment[0] = max(moment[0], ends_at)
        else:
            expect(shown["status"] == "open", "status of", number, "is", shown["status"])
            if self.checkpoint >= 2:
                moment[1] = min(moment[1], ends_at - 1)
        expect(moment[0] <= moment[1], "listing", number, "is", shown["status"], "but ends at", ends_at, "and the clock showed", answer.low, "to", answer.high)

    def note(self, answer, facts, what):
        self.seen.append((answer.sent, answer.answered, facts, what))

    # The kinds of requests

    def some_listing(self, chance):
        """A listing that is open, as far as is known. In bad times most requests meet on the four that end next, so that they get in each other's way
        and in that of the end."""
        with self.lock:
            running = self.running[:4] if self.patient and chance.random() < 0.6 else self.running
            return self.listings[chance.choice(running)[1]]

    def create(self, chance):
        headers = self.headers(chance)
        title = f"Lot {self.key()}"
        body = {"seller": f"seller {chance.randrange(self.SELLERS)}", "title": title, "start_price": chance.randint(1, 500), "min_increment": chance.randint(1, 20),
                "ends_at": self.high + MINUTE_MS + chance.randrange(MINUTE_MS)}
        self.titles[title] = body, time.perf_counter(), self.low
        answer = self.exchange("POST", "/listings", (201, 422), json=body, headers=headers)
        if answer.status == 422:
            # The clock can have passed the end while the client had to ask again.
            expect(answer.body["error"]["field"] == "ends_at" and answer.high >= body["ends_at"], "a listing was refused:", answer.body)
            return None
        listing = answer.body["listing"]
        has(listing, {**body, "status": "open", "current_price": None, "leader": None, "bid_count": 0}, "listing")
        expect(answer.low <= listing["created_at"] <= answer.high, "created_at", listing["created_at"], "is not the time of the request")
        with self.lock:
            expect(listing["id"] not in self.listings, "listing", listing["id"], "was given twice")
            self.listings[listing["id"]] = listing
            self.created[listing["id"]] = answer.sent, answer.answered
            self.offers[listing["id"]] = []
            self.known[listing["id"]] = None, None
            if listing["ends_at"] > self.high:
                bisect.insort(self.running, (listing["ends_at"], listing["id"]))
        self.keep(chance, "/listings", body, headers, answer)
        return listing

    def keep(self, chance, path, body, headers, answer):
        if headers and chance.random() < 0.1:
            self.replays.append((path, body, headers, answer.status, answer.body))

    def bid(self, chance):
        kind = "proxy" if self.checkpoint >= 3 and chance.random() < 0.5 else "manual"
        self.bid_on(chance, self.some_listing(chance), chance.choice(self.bidders), kind)

    def bid_on(self, chance, listing, bidder, kind):
        number, step = listing["id"], listing["min_increment"]
        with self.lock:
            price, leader = self.known[number]
            value = (listing["start_price"] if leader is None else price + step) + chance.choice([0, 0, step, chance.randint(1, 200)])
            value += chance.randint(1, 1000) if kind == "proxy" else 0
            while (number, bidder, value) in self.taken:
                value += 1
            self.taken.add((number, bidder, value))
            offer = Offer(number, bidder, kind, value, time.perf_counter(), low=self.low)
            self.offers[number].append(offer)
        headers = self.headers(chance)
        path = f"/listings/{number}/bids"
        answer = self.exchange("POST", path, (200, 201, 409), json=offer.body, headers=headers)
        offer.answered, offer.high = answer.answered, answer.high
        if answer.status == 409:
            self.not_taken(offer, answer)
            return
        self.taken_as(offer, answer)
        with self.lock:
            after = answer.body["listing"]
            self.accepted += offer.fate == "recorded"
            if self.known[number][0] is None or after["current_price"] > self.known[number][0]:
                self.known[number] = after["current_price"], after["leader"]
        self.keep(chance, path, offer.body, headers, answer)

    def not_taken(self, offer, answer):
        error, ends_at = answer.body["error"], self.listings[offer.listing]["ends_at"]
        if error["code"] == "auction_closed" and self.checkpoint >= 2:
            expect(answer.high >= ends_at, "a bid was refused as too late at", answer.high, "but the end is", ends_at)
            # An earlier copy, stamped before the end, may still be accepted. No other refusal can be undone: the minimum never falls.
            offer.fate = "open" if answer.retried else "refused"
            return
        expect(error["code"] == "bid_too_low" or (error["code"] == "ceiling_not_raised" and offer.kind == "proxy"), "refused:", error)
        expect(self.checkpoint < 2 or answer.low < ends_at, "a bid on a closed listing was refused with", error)
        offer.fate = "refused"
        self.minimums.append((offer, error["code"], error.get("minimum")))

    def taken_as(self, offer, answer):
        """Check the answer to a bid that was accepted, and note what it says."""
        entry, after = answer.body["bid"], answer.body["listing"]
        ends_at = self.listings[offer.listing]["ends_at"]
        expect(self.checkpoint < 2 or answer.low < ends_at, "a bid was accepted after the end", ends_at, "at", answer.low)
        expect(after["id"] == offer.listing and after["status"] == "open", "the listing after the bid:", after)
        if answer.status == 200:
            has(answer.body, {"bid": None, "outbid": False}, "answer")
            expect(offer.kind == "proxy" and after["leader"] == offer.bidder, "no entry was recorded for", offer)
            offer.seq, offer.fate = after["bid_count"], "raised"
        else:
            has(entry, {"bidder": offer.bidder}, "bid")
            expect(entry["amount"] == offer.value or (offer.kind == "proxy" and entry["amount"] < offer.value), "the amount of", entry, "for", offer)
            expect(answer.low <= entry["placed_at"] <= answer.high, "placed_at", entry["placed_at"], "is not the time of the request")
            outbid = False
            if self.checkpoint >= 3:
                outbid = answer.body["outbid"]
                expect(entry["kind"] == offer.kind and outbid is (after["leader"] != offer.bidder), "kind or outbid of", answer.body)
            expect(after["bid_count"] == entry["seq"] + outbid, "bid_count after", entry, "is", after["bid_count"])
            expect(outbid or (after["leader"], after["current_price"]) == (offer.bidder, entry["amount"]), "the listing after", entry, "is", after)
            offer.seq, offer.fate = entry["seq"], "recorded"
        facts = [self.shown(after, Answer(answer.status, {}, answer.sent, answer.answered, answer.low, ends_at - 1, False))]
        self.note(answer, facts, "the answer to a bid")

    def listing(self, chance):
        with self.lock:
            number = chance.choice(list(self.listings))
        if self.patient:
            number = self.some_listing(chance)["id"]
        answer = self.exchange("GET", f"/listings/{number}")
        expect(answer.body["listing"]["id"] == number, "asked for", number, "and got", answer.body)
        self.note(answer, [self.shown(answer.body["listing"], answer)], "a listing")

    def index(self, chance):
        with self.lock:
            first = chance.choice([0, *self.cursors])
        self.page_after(first, 50)

    def page_after(self, first, limit):
        """The page of listings after the listing `first`, whose cursor is known."""
        params = {"limit": limit, **({"after": self.cursors[first]} if first else {})}
        answer = self.exchange("GET", "/listings", params=params)
        shown, more = answer.body["listings"], answer.body["next"]
        expect([listing["id"] for listing in shown] == list(range(first + 1, first + len(shown) + 1)), "ids of the page after", first)
        expect(len(shown) == limit or (more is None and len(shown) < limit), "a page of", len(shown), "with next", more)
        moment = [answer.low, answer.high]
        facts = [self.shown(listing, answer, moment) for listing in shown]
        if more is None:
            facts.append(("no listing", first + len(shown) + 1))
        else:
            facts.append(("some listing", first + len(shown) + 1))
            with self.lock:
                self.cursors[first + len(shown)] = more
        self.note(answer, facts, "a page of listings")

    def filter(self, chance):
        wanted = "open" if chance.random() < 0.7 else "closed"
        with self.lock:
            known = {number: self.listings[number]["ends_at"] for number in self.created}
        answer = self.exchange("GET", "/listings", params={"status": wanted, "limit": 20})
        shown, more = answer.body["listings"], answer.body["next"]
        ids = [listing["id"] for listing in shown]
        expect(ids == sorted(set(ids)) and all(listing["status"] == wanted for listing in shown), "the", wanted, "listings are", ids)
        expect(len(ids) == 20 or (more is None and len(ids) < 20), "a page of", len(ids), "with next", more)
        moment = [answer.low, answer.high]
        facts = [self.shown(listing, answer, moment) for listing in shown]
        for number, ends_at in known.items():
            # A listing that is left out has the other status at the same moment.
            if number not in ids and (more is None or number < ids[-1]):
                self.check_status({"status": "closed" if wanted == "open" else "open"}, number, ends_at, answer, moment)
        self.note(answer, facts, f"the {wanted} listings")

    def history(self, chance):
        number = self.some_listing(chance)["id"]
        answer = self.exchange("GET", f"/listings/{number}/bids", params={"limit": 50})
        shown, more = answer.body["bids"], answer.body["next"]
        expect([entry["seq"] for entry in shown] == list(range(1, len(shown) + 1)), "seq in the history of", number)
        expect(len(shown) == 50 or (more is None and len(shown) < 50), "a page of", len(shown), "with next", more)
        self.note(answer, [("history", number, shown, more is None)], "a history")

    def view(self, chance):
        self.view_of(chance.choice(self.bidders), 50)

    def view_of(self, bidder, limit):
        answer = self.exchange("GET", view_path(bidder), params={"limit": limit})
        shown, more = answer.body["entries"], answer.body["next"]
        ids = [entry["listing_id"] for entry in shown]
        expect(ids == sorted(set(ids)), "the listings of", bidder, "are", ids)
        expect(len(ids) == limit or (more is None and len(ids) < limit), "a page of", len(ids), "with next", more)
        moment = [answer.low, answer.high]
        for entry in shown:
            self.check_status(entry, entry["listing_id"], entry["ends_at"], answer, moment)
        self.note(answer, [("view", bidder, shown, more is None)], f"the listings of {bidder}")

    def result(self, chance):
        """The next auction ends: the clock is set to just that moment, and its result is asked for."""
        with self.lock:
            enough = len(self.running) > self.FEWEST_OPEN
            ends_at, number = self.running[0] if enough else (0, chance.choice(list(self.listings)))
        self.clock_to(ends_at)
        ends_at = self.listings[number]["ends_at"]
        answer = self.exchange("GET", f"/listings/{number}/result", (200, 409))
        if answer.status == 409:
            expect(answer.body["error"]["code"] == "auction_open" and answer.low < ends_at, "no result of", number, "at", answer.low, answer.body)
            return
        expect(answer.high >= ends_at, "a result before the end", ends_at, "at", answer.high)
        self.note(answer, [("result", number, answer.body["result"])], "a result")

    # For the part `refusals`

    # What a later state can take back: (checkpoint from which on, kind). The newest first, so that a run of 12 tries those.
    REFUSABLE = [(14, "not_started"), (13, "no_funds_for_fee"), (12, "not_watching"), (12, "watch_missing"), (12, "read_ahead"), (11, "no_funds_to_pay"),
                 (11, "missing_invoice"), (8, "no_funds_to_accept"), (7, "nothing_to_retract"), (7, "too_late_to_retract"), (7, "bids_against_cancelling"),
                 (7, "bid_too_low"), (7, "bids_against_buying"), (6, "no_funds_to_withdraw"), (6, "no_funds_to_bid"), (6, "no_funds_to_buy"),
                 (6, "missing_account"), (6, "account_required"), (4, "buy_missing"), (1, "bid_missing")]
    REFUSALS_A_RUN = 12  # As in evaluate.py. The next seed goes on where this one ends.

    def refuse(self, number, about_to_refuse):
        """Each kind is a generator. It first gives the request that has to be refused: (method, path, body, status, code). Then it takes the reason away and
        gives a question to ask when all is quiet: did it take effect after all?"""
        kinds = [kind for since, kind in self.REFUSABLE if since <= self.checkpoint]
        # All instances have just died. If the request before takes effect after all, that must not get in the way of this one.
        self.ask("/listings", {"limit": 1})
        time.sleep(2)
        kind = kinds[((self.seed - 1) * self.REFUSALS_A_RUN + number) % len(kinds)]
        steps = getattr(self, f"refusable_{kind}")(f"{kind} {self.seed}/{number}")
        method, path, body, status, code = next(steps)
        headers = {"Idempotency-Key": self.key()} if number % 2 and method == "POST" else {}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        code_given = response.json().get("error", {}).get("code")
        expect((response.status_code, code_given) == (status, code), kind, "was not refused:", method, path, body, response.status_code, response.text)
        self.refused.append((kind, path, next(steps)))
        return True

    def audit_refusals(self):
        found = [f"{kind} ({path})" for kind, path, has_happened in self.refused if has_happened()]
        expect(not found, f"{len(found)} of {len(self.refused)} refused changes took effect later:", ", ".join(found)[:280])

    # What the kinds below are made of

    def change(self, path, body, method="POST"):
        headers = {"Idempotency-Key": self.key()} if method == "POST" else {}
        return self.exchange(method, path, (200, 201), json=body, headers=headers).body

    def lot(self, name, **more):
        """A listing that lasts for ever. The audits of the other parts know nothing of it."""
        body = {"seller": "the house", "title": name, "start_price": 100, "min_increment": 10, "ends_at": self.high + 1000 * HOUR_MS, **more}
        return self.change("/listings", body)["listing"]["id"]

    def lot_of(self, number):
        return self.ask(f"/listings/{number}")["listing"]

    def next_lot(self):
        return 1 + max(listing["id"] for listing in pages(self.ask, "/listings", "listings"))

    def account(self, name, limit=0):
        self.change("/accounts", {"account": name, "credit_limit": limit})

    def deposit(self, name):
        self.change(f"/accounts/{quote(name, safe='')}/deposits", {"amount": 1000})

    def has_bids(self, number):
        return lambda: self.lot_of(number)["bid_count"] > 0

    def is_closed(self, number):
        return lambda: self.lot_of(number)["status"] != "open"

    FREE = {"retract_ms": 10**12, "cancel_ms": 0}  # Bids can be taken back at any time.

    def take_back(self, number, bidder):
        self.change(f"/listings/{number}/retractions", {"bidder": bidder})

    # The kinds

    def refusable_bid_missing(self, name):
        number = self.next_lot()
        proxy = self.checkpoint >= 3 and number % 2
        yield "POST", f"/listings/{number}/bids", {"bidder": name, "max_amount" if proxy else "amount": 1000}, 404, "listing_not_found"
        expect(self.lot(name) == number, "the next listing does not have the id", number)
        yield self.has_bids(number)

    def refusable_buy_missing(self, name):
        number = self.next_lot()
        yield "POST", f"/listings/{number}/buy", {"bidder": name}, 404, "listing_not_found"
        expect(self.lot(name, buy_now_price=500) == number, "the next listing does not have the id", number)
        yield self.is_closed(number)

    def refusable_account_required(self, name):
        number = self.lot(name, requires_account=True)
        yield "POST", f"/listings/{number}/bids", {"bidder": name, "amount": 500}, 409, "account_required"
        self.account(name, 1000)
        yield self.has_bids(number)

    def balance_of(self, name):
        return self.ask(f"/accounts/{quote(name, safe='')}")["account"]["balance"]

    def refusable_missing_account(self, name):
        yield "POST", f"/accounts/{quote(name, safe='')}/deposits", {"amount": 700}, 404, "account_not_found"
        self.account(name)
        yield lambda: self.balance_of(name) != 0

    def refusable_no_funds_to_withdraw(self, name):
        self.account(name)
        yield "POST", f"/accounts/{quote(name, safe='')}/withdrawals", {"amount": 700}, 409, "insufficient_funds"
        self.deposit(name)
        yield lambda: self.balance_of(name) != 1000

    def refusable_no_funds_to_bid(self, name):
        self.account(name)
        number = self.lot(name)
        yield "POST", f"/listings/{number}/bids", {"bidder": name, "max_amount": 500}, 409, "insufficient_funds"
        self.deposit(name)
        yield self.has_bids(number)

    def refusable_no_funds_to_buy(self, name):
        self.account(name)
        number = self.lot(name, buy_now_price=500)
        yield "POST", f"/listings/{number}/buy", {"bidder": name}, 409, "insufficient_funds"
        self.deposit(name)
        yield self.is_closed(number)

    def refusable_bids_against_buying(self, name):
        number = self.lot(name, buy_now_price=500, withdrawal=self.FREE)
        self.change(f"/listings/{number}/bids", {"bidder": "rival", "amount": 200})
        yield "POST", f"/listings/{number}/buy", {"bidder": name}, 409, "buy_now_unavailable"
        self.take_back(number, "rival")
        yield self.is_closed(number)

    def refusable_bid_too_low(self, name):
        number = self.lot(name, withdrawal=self.FREE)
        self.change(f"/listings/{number}/bids", {"bidder": "rival", "amount": 5000})
        yield "POST", f"/listings/{number}/bids", {"bidder": name, "amount": 300}, 409, "bid_too_low"
        self.take_back(number, "rival")
        yield self.has_bids(number)

    def refusable_bids_against_cancelling(self, name):
        number = self.lot(name, withdrawal={"retract_ms": 10**12, "cancel_ms": 10**12})
        self.change(f"/listings/{number}/bids", {"bidder": "rival", "amount": 200})
        yield "POST", f"/listings/{number}/cancel", {"seller": "the house"}, 409, "cancellation_not_allowed"
        self.take_back(number, "rival")
        yield self.is_closed(number)

    def refusable_nothing_to_retract(self, name):
        number = self.lot(name, withdrawal=self.FREE)
        yield "POST", f"/listings/{number}/retractions", {"bidder": name}, 409, "nothing_to_retract"
        self.change(f"/listings/{number}/bids", {"bidder": name, "amount": 200})
        yield lambda: not self.has_bids(number)()

    def refusable_too_late_to_retract(self, name):
        number = self.lot(name, withdrawal={"retract_ms": 1000, "cancel_ms": 0})
        self.change(f"/listings/{number}/bids", {"bidder": name, "amount": 200})
        self.clock_to(self.high + 2000)
        yield "POST", f"/listings/{number}/retractions", {"bidder": name}, 409, "retraction_not_allowed"
        self.change(f"/listings/{number}/bids", {"bidder": name, "amount": 400})
        yield lambda: not self.has_bids(number)()

    def refusable_no_funds_to_accept(self, name):
        self.account(name)
        number = self.lot(name, format="dutch", decay={"floor_price": 50, "step": 1, "interval_ms": 10**12})
        yield "POST", f"/listings/{number}/accept", {"bidder": name}, 409, "insufficient_funds"
        self.deposit(name)
        yield self.is_closed(number)

    def next_invoice(self):
        number = 1
        while self.exchange("GET", f"/invoices/{number}", (200, 404)).status == 200:
            number += 1
        return number

    def sell(self, name):
        """Sell a listing for 500, to be paid within a long time."""
        number = self.lot(name, buy_now_price=500, settlement={"pay_within_ms": 10**12, "max_fallbacks": 0})
        self.change(f"/listings/{number}/buy", {"bidder": name})

    def is_paid(self, invoice):
        return lambda: self.ask(f"/invoices/{invoice}")["invoice"]["status"] == "paid"

    def refusable_missing_invoice(self, name):
        invoice = self.next_invoice()
        yield "POST", f"/invoices/{invoice}/pay", {"bidder": name}, 404, "invoice_not_found"
        self.sell(name)
        yield self.is_paid(invoice)

    def refusable_no_funds_to_pay(self, name):
        self.account(name, 500)
        invoice = self.next_invoice()
        self.sell(name)
        self.change(f"/accounts/{quote(name, safe='')}/credit-limit", {"credit_limit": 0})
        yield "POST", f"/invoices/{invoice}/pay", {"bidder": name}, 409, "insufficient_funds"
        self.deposit(name)
        yield self.is_paid(invoice)

    def watches(self, name):
        return bool(self.ask(f"/users/{quote(name, safe='')}/watchlist")["entries"])

    def refusable_watch_missing(self, name):
        number = self.next_lot()
        yield "POST", f"/users/{quote(name, safe='')}/watchlist", {"listing_id": number}, 404, "listing_not_found"
        expect(self.lot(name) == number, "the next listing does not have the id", number)
        yield lambda: self.watches(name)

    def refusable_not_watching(self, name):
        number, path = self.lot(name), f"/users/{quote(name, safe='')}/watchlist"
        yield "DELETE", f"{path}/{number}", None, 404, "not_watching"
        self.change(path, {"listing_id": number})
        yield lambda: not self.watches(name)

    def refusable_read_ahead(self, name):
        path = f"/users/{quote(name, safe='')}/notifications"
        yield "POST", f"{path}/read", {"up_to": 1}, 422, "invalid_request"
        number = self.lot(name)
        self.change(f"/listings/{number}/bids", {"bidder": name, "amount": 200})
        self.change(f"/listings/{number}/bids", {"bidder": "rival", "amount": 400})
        yield lambda: self.ask(path)["unread"] != 1

    def refusable_no_funds_for_fee(self, name):
        self.change("/fees", {"listing_fee": 50, "tiers": []}, "PUT")
        self.account(name)
        body = {"seller": name, "title": name, "start_price": 100, "min_increment": 10, "ends_at": self.high + 1000 * HOUR_MS}
        yield "POST", "/listings", body, 409, "insufficient_funds"
        self.deposit(name)
        yield lambda: self.balance_of(name) != 1000 or any(listing["title"] == name for listing in pages(self.ask, "/listings", "listings"))

    def refusable_not_started(self, name):
        starts_at = self.high + 5000
        number = self.lot(name, starts_at=starts_at)
        yield "POST", f"/listings/{number}/bids", {"bidder": name, "amount": 200}, 409, "auction_not_started"
        self.clock_to(starts_at)
        expect(self.lot_of(number)["status"] == "open", "the listing does not begin on time")
        yield self.has_bids(number)

    # When it is quiet

    def ask(self, path, params=None):
        return self.exchange("GET", path, params=params).body

    def race(self):
        """One client creates a listing, bids on it and then bids on an older one, again and again, while others read the list of listings and that of
        the bidder, and single reads of the application take long. A list that shows the last of these changes without those before it was put
        together from two moments. `audit_seen` finds that out."""
        chance, bidder = self.random, f"racer {self.seed}"
        self.bidders.append(bidder)
        old = self.create(chance)  # The clock stands still, so nothing ends meanwhile.
        self.bid_on(chance, old, bidder, "manual")
        # From here on a page of 200 shows all that is new.
        while max([0, *self.cursors]) < old["id"] - 100:
            self.page_after(max([0, *self.cursors]), 50)
        first, over = max(number for number in [0, *self.cursors] if number < old["id"]), threading.Event()

        def read(show):
            while not over.is_set():
                show()

        readers = [lambda: self.page_after(first, 200)]
        if self.checkpoint >= 2:
            readers.append(lambda: self.view_of(bidder, 200))
        self.server.proxy.faults = SlowReads(self.seed)
        try:
            with ThreadPoolExecutor(4) as pool:
                reading = [pool.submit(read, show) for show in (readers * 4)[:4]]
                try:
                    end, rounds = time.time() + self.RACE_SECONDS, 0
                    while time.time() < end and rounds < 90:  # More would not fit the page.
                        rounds += 1
                        try:
                            self.bid_on(chance, self.create(chance), bidder, "manual")
                            self.bid_on(chance, old, chance.choice(self.bidders[:-1]), "manual")
                        except Unknown:
                            pass  # It was sent without a key. The audits know that it may have happened.
                        time.sleep(self.RACE_SECONDS / 100)
                finally:
                    over.set()
                for one in reading:
                    one.result()
        finally:
            self.server.proxy.faults = None

    def press(self):
        """Only in the part `lost`. All clients bid on two listings or create one, while the outcome of many commits stays unknown to the application.
        If it sends such a commit again without looking, it undoes what somebody else has done in between. With requests at random that is a matter of
        luck: one of two runs found it."""
        hot = [self.create(self.random) for _ in range(2)]  # The clock stands still, so nothing ends meanwhile.
        chances = [random.Random(self.random.random()) for _ in range(self.PRESS_REQUESTS)]

        def one(chance):
            try:
                if chance.random() < 0.25:
                    self.create(chance)
                else:
                    kind = "proxy" if self.checkpoint >= 3 and chance.random() < 0.5 else "manual"
                    self.bid_on(chance, chance.choice(hot), chance.choice(self.bidders), kind)
            except Unknown:
                pass  # It was sent without a key. The audits know that it may have happened.

        self.server.proxy.faults = LostCommits(self.seed)
        try:
            with ThreadPoolExecutor(self.PRESS_CLIENTS) as pool:
                list(pool.map(one, chances))
        finally:
            self.server.proxy.faults = None

    def audits(self):
        self.stored, self.entries, self.courses = {}, {}, {}
        found = [("every confirmed listing is there once, and nothing else", self.audit_listings),
                 ("every history follows from the bids that were sent", self.audit_histories),
                 ("price, leader and number of bids agree with the history", self.audit_states),
                 ("every answer was true at one moment", self.audit_seen),
                 ("every refused bid was too low at one moment", self.audit_refused_bids),
                 ("repeated requests get the same answer", self.audit_replays)]
        if self.patient and self.server.proxy:
            found.insert(0, ("all goes on while single calls take long", self.race))
            if self.replies_stay_lost:
                found.insert(0, ("all goes on while many commits have an unknown outcome", self.press))
        if self.checkpoint >= 2:
            found.append(("bidder views agree with the histories", self.audit_views))
        if self.checkpoint >= 3:
            found.append(("the hidden ceilings are those of the bids", self.audit_ceilings))
        if self.checkpoint >= 2:
            found.append(("every auction ends with its leader and price", self.audit_results))
        return found

    def audit_listings(self):
        stored = pages(self.ask, "/listings", "listings")
        expect([listing["id"] for listing in stored] == list(range(1, len(stored) + 1)), "listings are not numbered without gaps")
        self.stored = {listing["id"]: listing for listing in stored}
        for number, listing in self.listings.items():
            expect(number in self.stored, "confirmed listing", number, "is lost")
            has(self.stored[number], {name: listing[name] for name in listing if name in MEMBERS[:7]}, f"listing {number}")
        texts = [listing["title"] for listing in stored]
        expect(len(set(texts)) == len(texts), "created twice:", [text for text in set(texts) if texts.count(text) > 1][:5])
        for listing in stored:
            expect(listing["title"] in self.titles, "nobody sent", listing)
            body, sent, low = self.titles[listing["title"]]
            has(listing, body, f"listing {listing['id']}")
            expect(low <= listing["created_at"] <= self.high, "created_at of", listing)
            self.listings.setdefault(listing["id"], listing)
            self.offers.setdefault(listing["id"], [])
            self.created.setdefault(listing["id"], (sent, FOREVER))

    def audit_histories(self):
        expect(self.stored, "the listings could not be read")
        with ThreadPoolExecutor(8) as pool:
            found = pool.map(lambda number: (number, pages(self.ask, f"/listings/{number}/bids", "bids")), self.stored)
        self.entries = dict(found)
        wrong = []
        for number, entries in self.entries.items():
            try:
                expect([entry["seq"] for entry in entries] == list(range(1, len(entries) + 1)), "seq in the history of", number)
                listing, offers = self.stored[number], self.offers[number]
                self.courses[number] = follow(listing, entries, offers, self.checkpoint >= 3)
                for offer in offers:
                    if offer.fate == "recorded":
                        expect(offer.low <= entries[offer.seq - 1]["placed_at"] <= offer.high, "placed_at of", entries[offer.seq - 1])
                expect(self.checkpoint < 2 or all(entry["placed_at"] < listing["ends_at"] for entry in entries), "listing", number, "has a bid from after its end")
            except AssertionError as error:
                wrong.append(str(error))
        expect(not wrong, len(wrong), "histories are wrong, first:", *wrong[:1])

    def audit_states(self):
        expect(self.courses, "the histories could not be read")
        for number, listing in self.stored.items():
            count = len(self.entries[number])
            expect(listing["bid_count"] == count, "bid_count of", number, "is", listing["bid_count"], "with", count, "entries")
            states = self.courses[number].states[count] if number in self.courses else ()
            expect(any((listing["current_price"], listing["leader"]) == (state.price, state.leader) for state in states), "listing", listing, "after", states)

    def fits(self, fact):
        """[(earliest, latest)] times at which a fact can have been true."""
        kind, *facts = fact
        if kind == "no listing":
            return [(0.0, self.created.get(facts[0], (0.0, FOREVER))[1])]
        if kind == "some listing":
            expect(facts[0] in self.created, "a page has a next one but there is no listing", facts[0])
            return [(self.created[facts[0]][0], FOREVER)]
        if kind == "view":
            return self.fits_view(*facts)
        number, course = facts[0], self.courses[facts[0]]
        if kind == "history":
            shown, is_whole = facts[1:]
            has(shown, self.entries[number][: len(shown)], f"history of {number}")
            if is_whole:
                return [self.span(course, number, len(shown))]
            return [(min(course.began[place] for place in course.states if place > len(shown)), FOREVER)]
        if kind == "result":
            shown = facts[1]
            sold = shown["outcome"] == "sold"
            expect(sold or (shown["outcome"], shown["winner"], shown["price"]) == ("unsold", None, None), "result of", number, "is", shown)
            expect(shown["closed_at"] == self.stored[number]["ends_at"], "closed_at in the result of", number)
            return [self.span(course, number, self.place_of(course, number, shown["price"], shown["winner"]))]
        count, price, leader = facts[1:]
        expect(count in course.states, "listing", number, "was shown with", count, "entries, in the middle of a request or never")
        expect(any((state.price, state.leader) == (price, leader) for state in course.states[count]), "listing", number, "was shown with", facts[1:])
        return [self.span(course, number, count)]

    def span(self, course, number, place):
        expect(place in course.states, "listing", number, "was shown with", place, "entries, in the middle of a request or never")
        return max(course.began[place], self.created[number][0]), course.ended[place]

    def place_of(self, course, number, price, leader):
        """The number of entries at which the listing had this price. Every request that records something raises it."""
        for place, states in course.states.items():
            if any((state.price, state.leader) == (price, leader) for state in states):
                return place
        raise AssertionError(f"listing {number} never had the price {price} and the leader {leader}")

    def fits_view(self, bidder, shown, is_whole):
        spans, ids = [], {entry["listing_id"] for entry in shown}
        for entry in shown:
            number = entry["listing_id"]
            course, leads = self.courses[number], entry["standing"] in ("leading", "won")
            expect((entry["status"] == "open") is (entry["standing"] in ("leading", "outbid")), "status and standing of", entry)
            expect(bidder in course.first, bidder, "has no bid on listing", number)
            place = next((place for place, states in course.states.items()
                          if any(state.price == entry["current_price"] and (state.leader == bidder) is leads for state in states)), None)
            expect(place is not None and place >= course.first[bidder], "listing", number, "never was what the view of", bidder, "shows:", entry)
            expect(entry["ends_at"] == self.stored[number]["ends_at"], "ends_at in", entry)
            spans.append(self.span(course, number, place))
        for number, course in self.courses.items():
            if number not in ids and bidder in course.first and (is_whole or number < max(ids)):
                # It is missing, so the first bid was not yet there.
                spans.append((0.0, course.arrived[course.first[bidder]]))
        return spans

    def audit_seen(self):
        expect(self.courses, "the histories could not be read")
        wrong = []
        for sent, answered, facts, what in self.seen:
            try:
                spans = [span for fact in facts for span in self.fits(fact)]
                begin, end = max([sent, *(span[0] for span in spans)]), min([answered, *(span[1] for span in spans)])
                expect(begin <= end, what, f"was true at no moment: it needs one after {begin - sent:.4f} s and before {end - sent:.4f} s,",
                       f"and the answer took {answered - sent:.4f} s")
            except (AssertionError, KeyError) as error:
                wrong.append(f"{type(error).__name__} {error}")
        expect(not wrong, len(wrong), "of", len(self.seen), "answers are wrong, first:", *wrong[:1])

    def audit_refused_bids(self):
        expect(self.courses, "the histories could not be read")
        for offer, code, least in self.minimums:
            listing, course = self.stored[offer.listing], self.courses[offer.listing]
            start, step = listing["start_price"], listing["min_increment"]
            fitting = [place for place, states in course.states.items()
                       if max(course.began[place], offer.sent) <= min(course.ended[place], offer.answered)
                       and any(play(state, offer.bidder, offer.kind, offer.value, start, step) == code
                               and (code != "bid_too_low" or least == minimum(state, start, step)) for state in states)]
            expect(fitting, offer, "was refused with", code, least, "which was right at no moment")

    def audit_replays(self):
        for place, (path, body, headers, status, answer) in enumerate(self.replays):
            # A key that is bound gives the first answer whatever else the request says.
            other = {**body, "title": "Another lot", "bidder": "somebody else", "amount": 10**12} if place % 2 else body
            again = self.exchange("POST", path, (200, 201, 404, 409, 422), json=other, headers=headers)
            expect((again.status, again.body) == (status, answer), "replay of", headers, "on", path, "gives", again.status, again.body)
        stored = pages(self.ask, "/listings", "listings")
        expect([(listing["id"], listing["bid_count"]) for listing in stored] == [(n, len(self.entries[n])) for n in self.stored], "replays have changed something")

    def audit_views(self):
        expect(self.courses, "the histories could not be read")
        for bidder in self.bidders:
            shown = {entry["listing_id"]: entry for entry in pages(self.ask, view_path(bidder), "entries")}
            wanted = [number for number, course in self.courses.items() if bidder in course.first]
            expect(list(shown) == wanted, "the listings of", bidder, "are", list(shown)[:10], "instead of", wanted[:10])
            for number, entry in shown.items():
                listing = self.stored[number]
                is_closed, leads = self.low >= listing["ends_at"], listing["leader"] == bidder
                standing = (("outbid", "leading"), ("lost", "won"))[is_closed][leads]
                has(entry, {"status": "closed" if is_closed else "open", "ends_at": listing["ends_at"], "current_price": listing["current_price"],
                            "standing": standing}, f"listing {number} in the view of {bidder}")

    def audit_ceilings(self):
        """A ceiling is never shown, so it is tried: a bid of just as much must lose to it, and one of one more must win."""
        tried = 0
        for ends_at, number in list(self.running):
            states = self.courses[number].states[len(self.entries[number])]
            state = next(iter(states))
            if len(states) > 1 or state.leader is None or tried == self.PROBES:
                continue
            tried += 1
            listing = self.stored[number]
            start, step = listing["start_price"], listing["min_increment"]
            for more in (0, 1):
                value = max(state.ceiling + more, minimum(state, start, step))
                after, entries = play(state, "curious", "proxy", value, start, step)
                answer = self.exchange("POST", f"/listings/{number}/bids", (201,), json={"bidder": "curious", "max_amount": value}, headers={"Idempotency-Key": self.key()})
                has(answer.body, {"outbid": after.leader != "curious", "listing": {"leader": after.leader, "current_price": after.price}}, f"a bid of {value} on {number}")
                self.stored[number] = answer.body["listing"]
                state = after
                if state.leader == "curious":
                    break

    def audit_results(self):
        """Last, because it ends every auction."""
        expect(self.stored, "the listings could not be read")
        self.clock_to(max(listing["ends_at"] for listing in self.stored.values()))
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda number: self.ask(f"/listings/{number}/result")["result"], self.stored))
        for listing, result in zip(self.stored.values(), results):
            sold = listing["leader"] is not None
            has(result, {"outcome": "sold" if sold else "unsold", "winner": listing["leader"], "price": listing["current_price"],
                         "closed_at": listing["ends_at"]}, f"result of {listing['id']}")
        expect(not pages(self.ask, "/listings", "listings", status="open"), "a listing is open after its end")
        self.exchange("POST", "/listings/1/bids", (409,), json={"bidder": "late", "amount": 10**12}, headers={"Idempotency-Key": self.key()})


class Fuzz:
    """Random requests for checkpoints 1 to 3, right ones and wrong ones. Not asked for, because the specification leaves it open:

    - whether an integer beyond 64 bits is an integer, and what an empty or a made-up decimal cursor is;
    - which listing the cursor of a filtered page names, the last one shown or one that was passed over behind it. That shows only when a listing in
      between changes its status, so such a cursor is used no more once the clock has moved.
    """

    BIDDERS = ["ana", "ben", "cy", "d/e f+g", "\u00fc%41", "x" * 64]
    TOP = 10**12
    MANY = 7  # Listings are few, so that requests meet.

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.now = BASE_MS
        self.epoch = 0
        self.listings = {}  # id -> as last seen
        self.states = {}  # id -> State, to know the hidden ceiling
        self.sent = []  # (path, body)
        self.bound = []  # (path, key) of changes that succeeded
        kinds = {"create": 9, "wrong_create": 5, "bid": 34, "wrong_bid": 6, "again": 10, "listing": 7, "lists": 7, "bids": 7, "odd": 3, "clock": 8}
        if checkpoint >= 2:
            kinds |= {"result": 7, "view": 9}
        self.kinds = kinds

    def step(self, chance):
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        if not isinstance(body, dict):
            return
        for listing in [body.get("listing"), *body.get("listings", [])]:
            if listing and listing["bid_count"] >= self.listings.get(listing["id"], {"bid_count": 0})["bid_count"]:
                self.listings[listing["id"]] = listing
        key = step.get("options", {}).get("headers", {}).get("Idempotency-Key")
        if key and status in (200, 201):
            self.bound.append((step["path"], key))
        offer = step.get("offer")
        if offer and status in (200, 201):
            number, *offer = offer
            listing = self.listings[number]
            after = play(self.states.get(number, State()), *offer, listing["start_price"], listing["min_increment"])
            # Under a key that was used before nothing has happened.
            if not isinstance(after, str) and (after[0].price, after[0].leader) == (listing["current_price"], listing["leader"]):
                self.states[number] = after[0]

    # One function for each kind of step

    def change(self, chance, path, body, **more):
        self.sent.append((path, body))
        headers = {"Idempotency-Key": f"k{chance.randint(1, 25)}"} if chance.random() < 0.3 else {}
        return {"method": "POST", "path": path, "options": {"json": body, "headers": headers}, **more}

    def read(self, path, params=None, name=""):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        return {"method": "GET", "path": path, "options": {"params": params}, "list": path + name}

    def new_listing(self, chance):
        lasts = chance.choice([1, 2, 1000, MINUTE_MS, HOUR_MS, HOUR_MS, 24 * HOUR_MS])
        body = {"seller": chance.choice(["sam", "ana", "\u00e9" * 64]), "title": chance.choice(["Lamp", "\u20ac \"q\"", "t" * 200]),
                "start_price": chance.choice([1, 100, 100, 999, self.TOP]), "min_increment": chance.choice([1, 10, 10, 250, self.TOP]), "ends_at": self.now + lasts}
        if chance.random() < 0.1:
            body["more"] = [1, {"id": 2}]
        return body

    def create(self, chance):
        if sum(listing["ends_at"] > self.now for listing in self.listings.values()) > self.MANY:
            return self.bid(chance)
        return self.change(chance, "/listings", self.new_listing(chance))

    def wrong_create(self, chance):
        body = self.new_listing(chance)
        wrong = {"seller": ["", "x" * 65, 5, None], "title": ["", "\u00e9" * 201, 5, None, []],
                 "start_price": [0, -1, self.TOP + 1, 1.5, 1.0, "5", True, None], "min_increment": [0, -1, self.TOP + 1, 1.5, "5", False, None],
                 "ends_at": [self.now, self.now, self.now - 1, 0, -1, self.now + 0.5, str(self.now + 1000), None, True]}
        for name in chance.sample(list(wrong), chance.choice([1, 1, 2])):
            if chance.random() < 0.15:
                del body[name]
            else:
                body[name] = chance.choice(wrong[name])
        return self.change(chance, "/listings", body)

    def number(self, chance, odd=0.06):
        """Mostly a listing that is open, or one that has just ended."""
        if not self.listings or chance.random() < odd:
            return chance.choice(["0", "01", "x", "1.0", "-1", str(len(self.listings) + 1)])
        near = [number for number, listing in self.listings.items() if listing["ends_at"] > self.now]
        return chance.choice(near if near and chance.random() < 0.85 else list(self.listings))

    def bid(self, chance):
        number, bidder = self.number(chance), chance.choice(self.BIDDERS[: chance.choice([2, 6])])
        listing, state = self.listings.get(number), self.states.get(number, State())
        if state.leader and chance.random() < 0.25:
            bidder = state.leader
        kind = "proxy" if self.checkpoint >= 3 and chance.random() < 0.55 else "manual"
        if listing is None:
            value = chance.choice([1, 100])
        else:
            step = listing["min_increment"]
            least = minimum(State(listing["current_price"], listing["leader"]), listing["start_price"], step)
            # Values at and just beyond every limit: the minimum, the hidden ceiling, and one increment above it.
            values = [least - 1, least, least, least + 1, least + 7, least + step, least + 5 * step, least + 1000]
            if self.checkpoint >= 3 and state.ceiling > least:
                values += [state.ceiling + more for more in (-step - 1, -step, -step + 1, -1, 0, 0, 1, step - 1, step, step + 1)]
            value = min(self.TOP, max(1, chance.choice(values)))
        body = {"bidder": bidder, "amount" if kind == "manual" else "max_amount": value}
        return self.change(chance, f"/listings/{number}/bids", body, offer=(number, bidder, kind, value))

    def wrong_bid(self, chance):
        body = {"bidder": chance.choice(self.BIDDERS), "amount": chance.choice([5, self.TOP])}
        odd = [0, -1, self.TOP + 1, 1.5, 100.0, "5", None, True]
        where = chance.randint(0, 4 if self.checkpoint >= 3 else 2)
        if where == 0:
            body["bidder"] = chance.choice(["", "x" * 65, 5, None])
        elif where == 1:
            body["amount"] = chance.choice(odd)
        elif where == 2:
            del body[chance.choice(list(body))]
        elif where == 3:
            body["max_amount"] = chance.choice([5, 100, *odd])  # Both of them.
        else:
            body = {"bidder": body["bidder"], "max_amount": chance.choice(odd)}
        return self.change(chance, f"/listings/{self.number(chance)}/bids", body)

    def again(self, chance):
        """An earlier request once more or another body on its path, under a key that may be bound there."""
        if not self.sent:
            return self.create(chance)
        path, body = chance.choice(self.sent[-25:])
        key = f"k{chance.randint(1, 25)}"
        if self.bound and chance.random() < 0.6:
            path, key = chance.choice(self.bound[-12:])
        if chance.random() < 0.4:
            body = chance.choice([{**body, "more": 1}, {}, {"bidder": "zoe", "amount": self.TOP}, [], 5])
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": key}}}

    def listing(self, chance):
        return self.read(f"/listings/{self.number(chance)}")

    def page(self, chance, count=0):
        """`count`: how many items the list has. A page of just as many has no next one."""
        limits = [None, "1", "1", "2", "3", "200", "0", "201", "x", "-1", "1.5"]
        exact = 1 < count <= 200 and chance.random() < 0.35
        limit = str(count - chance.choice([0, 0, 1])) if exact else chance.choice(limits)
        return {"limit": limit, "after": None if exact else chance.choice([None, "NEXT", "NEXT", "NEXT", "no cursor!"])}

    def lists(self, chance):
        status, name, shown = None, "", list(self.listings.values())
        if self.checkpoint >= 2 and chance.random() < 0.7:
            status = chance.choice(["open", "open", "closed", "closed", "Open", ""])
            name = f"?{status} {self.epoch}"
            shown = [listing for listing in shown if (listing["ends_at"] > self.now) is (status == "open")]
        return self.read("/listings", {**self.page(chance, len(shown)), "status": status}, name)

    def bids(self, chance):
        number = self.number(chance)
        return self.read(f"/listings/{number}/bids", self.page(chance, self.listings.get(number, {"bid_count": 0})["bid_count"]))

    def view(self, chance):
        return self.read(view_path(chance.choice([*self.BIDDERS, *self.BIDDERS[:2], "nobody"])), self.page(chance))

    def result(self, chance):
        return self.read(f"/listings/{self.number(chance) if chance.random() < 0.5 else chance.choice([*self.listings, 1])}/result")

    def odd(self, chance):
        path = chance.choice(["/listings", f"/listings/{self.number(chance)}/bids"])
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "DELETE", "path": path, "options": {}},
            {"method": "POST", "path": "/listings/1", "options": {"json": {}}},
            {"method": "GET", "path": "/nothing", "options": {}},
            {"method": "GET", "path": "/listings/1/more", "options": {}},
        ])

    def clock(self, chance):
        # A mistake of one millisecond shows only at the end itself, and no random jump lands there.
        coming = sorted(listing["ends_at"] for listing in self.listings.values() if listing["ends_at"] >= self.now)
        if coming and chance.random() < 0.6:
            moment = chance.choice(coming[:3]) + chance.choice([-1, -1, 0, 0, 1])
        else:
            moment = self.now + chance.choice([-MINUTE_MS, -1, 1, 1, 1000, 1000, MINUTE_MS])
        self.now, self.epoch = moment, self.epoch + 1
        return {"clock": {"set_ms": moment}}


class Journey(BaseJourney):
    """Each listing is used by one client at a time, so `states` always knows what it has to be like."""

    FIRST, LATER = 300, 80  # Listings made by the first version and by each later one. A commit takes 64 keys and one read 256.
    CROWD, LONG = 150, 300  # Bidders on one listing, and entries on another one.
    UNDERWAY = 24  # Requests that are under way when a version is stopped.
    WORKERS = 4  # That call `meanwhile`, see `disturbed` in evaluate.py.
    LIMIT_MS = 1000 * HOUR_MS

    def __init__(self, server):
        super().__init__(server)
        self.now = BASE_MS
        self.clocked = None  # The process whose clock has been set.
        self.lock = threading.Lock()
        self.listings = {}  # id -> as created
        self.states = {}  # id -> State
        self.entries = {}  # id -> [entry]
        self.groups = {}  # What a listing is for -> [id]
        self.bound = []  # (path, key, body, status, answer)
        self.results = {}  # id -> as it was shown
        self.pending = []  # (path, key, body) of requests that were under way when the version was stopped
        self.unsettled = {}  # id -> (bidder, kind, value) of a bid that was sent before the end and never confirmed
        self.numbers = 0

    # The clock starts anew with each server, but time goes on for the clients.

    def clock_to(self, moment):
        with self.lock:
            if moment > self.now or self.clocked is not self.server.process:
                self.now = max(self.now, moment)
                self.server.clock(set_ms=self.now)
                self.clocked = self.server.process

    def is_closed(self, number):
        return self.version >= 2 and self.now >= self.listings[number]["ends_at"]

    # Requests

    def next_key(self, what):
        with self.lock:
            self.numbers += 1
            return f"{what}-{self.numbers}"

    def insist(self, method, path, right, key=None, body=None, again=()):
        """Ask until there is an answer: (status, JSON, whether it was asked more than once). A status in `again` is that of an old version that does
        not know the request."""
        options = {"json": body} if body is not None else {}
        if key:
            options["headers"] = {"Idempotency-Key": key}
        end, repeated = time.time() + 40, False
        while True:
            try:
                response = self.http.request(method, path, **options)
                facts = f"{response.status_code} {response.text[:200]}"
                if response.status_code < 500 and response.status_code not in again:
                    expect(response.status_code in right, method, path, body, facts)
                    return response.status_code, response.json(), repeated
            except httpx.TransportError as error:
                facts = type(error).__name__
            repeated = True
            expect(time.time() < end, method, path, body, "got no answer for 40 s:", facts)
            time.sleep(0.1)

    def pages(self, path, member, **params):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member, **params)

    def bind(self, path, key, body, status, answer):
        with self.lock:
            self.bound.append((path, key, body, status, answer))

    def create(self, group, ends_at, start=100, step=10):
        key = self.next_key("list")
        body = {"seller": f"seller {group}", "title": f"{group} {key}", "start_price": start, "min_increment": step, "ends_at": ends_at}
        status, answer, _ = self.insist("POST", "/listings", (201, 422), key, body)
        if status == 422:
            # Another client has moved the clock past the end meanwhile.
            expect(self.now >= ends_at, "a listing was refused:", body, answer)
            return None
        has(answer["listing"], {**body, "bid_count": 0, "current_price": None, "leader": None, "status": "open"}, "listing")
        self.bind("/listings", key, body, 201, answer)
        return self.adopt(group, answer["listing"])

    def adopt(self, group, listing):
        number = listing["id"]
        with self.lock:
            expect(number not in self.listings, "listing", number, "was given twice")
            self.listings[number], self.states[number], self.entries[number] = listing, State(), []
            self.groups.setdefault(group, []).append(number)
        return number

    def least(self, number):
        listing = self.listings[number]
        return minimum(self.states[number], listing["start_price"], listing["min_increment"])

    def bid(self, number, bidder, value, kind="manual", again=()):
        """Bid, and compare the answer with the rules. Returns the status."""
        listing, before = self.listings[number], self.states[number]
        after = play(before, bidder, kind, value, listing["start_price"], listing["min_increment"])
        key, path = self.next_key("bid"), f"/listings/{number}/bids"
        body = {"bidder": bidder, "amount" if kind == "manual" else "max_amount": value}
        was_open = not self.is_closed(number)
        status, answer, repeated = self.insist("POST", path, (200, 201, 409), key, body, again)
        if status == 409:
            code = answer["error"]["code"]
            if self.is_closed(number):
                expect(code == "auction_closed", "a bid after the end was refused with", answer)
                if repeated and was_open and not isinstance(after, str):
                    # An earlier copy, stamped before the end, may still come. Nothing but `settle` reads such a listing until then.
                    self.unsettled[number] = after
            else:
                expect(code == after, body, "on", number, "after", before, "was refused with", answer)
                expect(code != "bid_too_low" or answer["error"]["minimum"] == self.least(number), "minimum in", answer, "after", before)
            return status
        # Another client can have moved the clock past the end meanwhile, so the time in the answer decides.
        expect(not isinstance(after, str), body, "on", number, "was accepted after", before)
        state, entries = after
        expect(status == (201 if entries else 200), body, "on", number, "after", before, "gives", status)
        has(answer["listing"], {"id": number, "current_price": state.price, "leader": state.leader, "bid_count": len(self.entries[number]) + len(entries)}, "listing")
        if entries:
            placed_at = answer["bid"]["placed_at"]
            expect(self.version < 2 or placed_at < listing["ends_at"], "a bid was accepted at", placed_at, "after the end", listing["ends_at"])
            has(answer["bid"], {"seq": len(self.entries[number]) + 1, "bidder": bidder, "amount": entries[0][1]}, "bid")
            self.record(number, state, entries, placed_at)
        else:
            has(answer, {"bid": None, "outbid": False}, "answer")
            self.states[number] = state
        self.bind(path, key, body, status, answer)
        return status

    def record(self, number, state, entries, placed_at):
        self.states[number] = state
        for bidder, amount, kind in entries:
            self.entries[number].append({"seq": len(self.entries[number]) + 1, "bidder": bidder, "amount": amount, "placed_at": placed_at, "kind": kind})

    # What clients do with a version

    def use(self, version):
        self.version = version
        self.clock_to(self.now + 1000)
        self.settle()
        first = not self.listings
        soon, later = self.now + 10 * MINUTE_MS, self.now + self.LIMIT_MS

        def one(place):
            # Of five listings one ends while this version is in use, one while it is replaced, and three go on.
            group = ("over", "due", "open", "open", "moving")[place % 5]
            ends_at = {"over": soon + place, "due": soon + HOUR_MS + place}.get(group, later + place)
            number = self.create(group, ends_at, 1 + place % 7 * 50, 1 + place % 11)
            # Three of 25 get no bid: one that ends now, one that ends soon and one that goes on.
            for turn in range(0 if place % 25 in (0, 6, 12) else 1 + place % 3):
                bidder = "regular" if turn == 0 else f"guest {(place + turn) % 90}"
                self.bid(number, bidder, self.least(number) + place % 4)

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(self.FIRST if first else self.LATER)))
        if first:
            crowd, long = self.create("open", later), self.create("open", later + 1)
            for place in range(self.CROWD):
                self.bid(crowd, f"one of many {place}", self.least(crowd))
            for place in range(self.LONG):
                self.bid(long, f"rival {place % 3}", self.least(long))
        else:
            # What is there from before is used too.
            for number in self.groups["open"][5:75]:
                self.bid(number, "regular", self.least(number) + 1)
        if version >= 3:
            self.use_ceilings(later)
        self.clock_to(soon + HOUR_MS - 1)
        over = self.groups["over"]
        if version == 1:
            # This version knows no end: it goes on taking bids.
            for number in over[:20]:
                self.bid(number, "after the end", self.least(number))
        else:
            for number in over:
                self.see_result(number)
            expect(self.bid(over[-1], "after the end", 10**12) == 409, "a bid after the end was accepted")
        self.leave_underway(soon + HOUR_MS)

    def use_ceilings(self, later):
        def one(place):
            number = self.create("hidden", later + place, 100, 10)
            self.bid(number, "shy", 1000 + place, "proxy")
            if place % 3:
                self.bid(number, "guest 1", 300 + place, "proxy")
            if place % 3 == 2:
                self.bid(number, "shy", 2000 + place, "proxy")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(self.LATER)))

    def leave_underway(self, ends_at):
        """Requests are under way when all instances die, and right after that the version is stopped. They were received before the listings ended, and
        what is left of them comes to the next version when these have ended. Some have taken effect already and were not answered."""
        numbers = [self.create("underway", ends_at + (self.LIMIT_MS if place % 3 == 0 else place), 100, 10) for place in range(self.UNDERWAY)]
        for place, number in enumerate(numbers):
            if place % 2:
                self.bid(number, "regular", 100)
            body = {"bidder": "in a hurry", "amount": 500 + place}
            self.pending.append((f"/listings/{number}/bids", self.next_key("hurry"), body))
        for place in range(self.UNDERWAY // 3):
            body = {"seller": "in a hurry", "title": f"hurry {self.next_key('title')}", "start_price": 5, "min_increment": 5, "ends_at": ends_at + self.LIMIT_MS}
            self.pending.append(("/listings", self.next_key("hurry"), body))

        def send(request):
            path, key, body = request
            try:
                httpx.post(self.server.url + path, json=body, headers={"Idempotency-Key": key}, timeout=5)
            except httpx.HTTPError:
                pass

        for request in self.pending:
            threading.Thread(target=send, args=(request,), daemon=True).start()
        time.sleep(0.05)  # About half of them are through by then.
        self.server.kill()

    def settle(self):
        """The clients ask again for what was under way. It has happened once, or it is too late for it. An old copy, stamped before the end, may come
        after the client was told that it is too late; it is accepted then."""
        pending, self.pending = self.pending, []
        self.clock_to(self.now + HOUR_MS)
        for path, key, body in pending:
            status, answer, _ = self.insist("POST", path, (201, 409), key, body)
            if path == "/listings":
                expect(status == 201, "a listing was refused:", answer)
                self.adopt("hurry", answer["listing"])
                self.bind(path, key, body, status, answer)
                continue
            number = int(path.split("/")[2])
            listing = self.listings[number]
            state, entries = play(self.states[number], body["bidder"], "manual", body["amount"], listing["start_price"], listing["min_increment"])
            if status == 409:
                expect(answer["error"]["code"] == "auction_closed" and self.now >= listing["ends_at"], body, "on", number, "was refused:", answer)
                self.unsettled[number] = state, entries
                continue
            has(answer["bid"], {"seq": len(self.entries[number]) + 1, "bidder": body["bidder"], "amount": body["amount"]}, "bid")
            expect(answer["bid"]["placed_at"] < listing["ends_at"], "accepted after the end:", answer)
            self.record(number, state, entries, answer["bid"]["placed_at"])
            self.bind(path, key, body, status, answer)
        if self.unsettled:
            time.sleep(3)  # Old copies are through by then.
        for number, (state, entries) in self.unsettled.items():
            shown = self.insist("GET", f"/listings/{number}/bids", (200,))[1]
            if len(shown["bids"]) > len(self.entries[number]):
                self.record(number, state, entries, shown["bids"][-1]["placed_at"])
        self.unsettled = {}

    def see_result(self, number):
        result = self.ask("GET", f"/listings/{number}/result")["result"]
        state = self.states[number]
        has(result, {"outcome": "sold" if state.leader else "unsold", "winner": state.leader, "price": state.price,
                     "closed_at": self.listings[number]["ends_at"]}, f"result of {number}")
        expect(self.results.setdefault(number, result) == result, "the result of", number, "has changed from", self.results[number], "to", result)

    def first_request(self):
        self.clock_to(self.now)
        return "GET", "/listings/1"

    def meanwhile(self, number, before):
        self.clock_to(self.now)
        worker, turn = number % self.WORKERS, number // self.WORKERS
        with self.lock:
            own = self.groups["moving"][worker :: self.WORKERS]
            mine = self.groups.get(f"ending {worker}", [])
        listing = own[turn // 7 % len(own)]
        kind = turn % 7
        if kind == 0:
            self.bid(listing, f"guest {number % 90}", self.least(listing) + turn % 3)
        elif kind == 1:
            self.see_listing(listing)
        elif kind == 2:
            self.create("moving" if turn % 2 else "meanwhile", self.now + self.LIMIT_MS)
        elif kind == 3:
            if self.version >= 3:
                # An instance of the version before says 422 to this.
                self.bid(listing, f"shy {worker}", self.least(listing) + 100, "proxy", again=(422,))
            else:
                self.bid(listing, "regular", self.least(listing))
        elif kind == 4:
            shown = pages(lambda path, params: self.insist("GET", f"{path}?{httpx.QueryParams(params)}", (200,))[1], f"/listings/{listing}/bids", "bids")
            self.same_history(listing, shown)
        elif kind == 5:
            self.create(f"ending {worker}", self.now + 10_000 + worker)
        elif mine:
            self.end(mine[-1])
        time.sleep(0.02)

    def end(self, number):
        """A listing ends while the version is replaced: a bid one millisecond before the end, if no other client was faster, and one at the end."""
        if number in self.results:
            return
        ends_at = self.listings[number]["ends_at"]
        self.clock_to(ends_at - 1)
        self.bid(number, "last", self.least(number))
        self.clock_to(ends_at)
        # In version 1 a listing takes bids for ever. Everywhere else, and for all old instances beside it, the end is the end.
        expect(self.bid(number, "too late", self.least(number) + 50) == 409, "a bid was accepted at the end of", number)
        if number not in self.unsettled:
            state = self.states[number]
            self.results[number] = {"outcome": "sold" if state.leader else "unsold", "winner": state.leader, "price": state.price, "closed_at": ends_at}

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("requests under way take effect once", self.settle), ("listings are there", self.check_listings), ("histories are there", self.check_histories),
                 ("keys stay bound", self.check_keys)]
        if self.version >= 2:
            found += [("results are there", self.check_results), ("bidder views are whole", self.check_views), ("the filter works", self.check_filter)]
        found.append(("numbers go on", self.check_going_on))
        if self.version >= 3:
            found.append(("ceilings are right", self.check_ceilings))
        if self.version >= 2:
            found.append(("old listings end on time", self.check_end))
        return found

    def expected(self, number):
        """A listing as it has to be shown now."""
        made, state = self.listings[number], self.states[number]
        shown = {name: made[name] for name in MEMBERS[:7]}
        shown |= {"status": "closed" if self.is_closed(number) else "open", "current_price": state.price, "leader": state.leader, "bid_count": len(self.entries[number])}
        if self.version >= 2:
            shown["closed_at"] = made["ends_at"] if self.is_closed(number) else None
        return shown

    def see_listing(self, number):
        answer = self.insist("GET", f"/listings/{number}", (200,))[1]
        wanted = self.expected(number)
        # An instance of version 1 does not know when a listing was closed.
        has(answer["listing"], {name: value for name, value in wanted.items() if name != "closed_at"}, f"listing {number}")

    def same_history(self, number, shown):
        wanted = [{name: value for name, value in entry.items() if name != "kind"} for entry in self.entries[number]]
        has(shown, wanted, f"history of {number}")

    def check_listings(self):
        shown = {listing["id"]: listing for listing in self.pages("/listings", "listings")}
        expect(list(shown) == list(range(1, len(shown) + 1)), "listings are not numbered without gaps")
        expect(set(shown) == set(self.listings), "other listings:", sorted(set(shown) ^ set(self.listings))[:5])
        for number, listing in shown.items():
            has(listing, self.expected(number), f"listing {number}")
        titles = [listing["title"] for listing in shown.values()]
        expect(len(set(titles)) == len(titles), "a listing is there twice")
        no_secret(list(shown.values()), self.secrets())

    def secrets(self):
        return {str(state.ceiling) for state in self.states.values() if state.leader and state.ceiling > state.price}

    def check_histories(self):
        def one(number):
            shown = self.pages(f"/listings/{number}/bids", "bids")
            # From version 3 on each entry says of what kind it is, also those from before.
            if self.version >= 3:
                has(shown, self.entries[number], f"history of {number}")
            else:
                self.same_history(number, shown)
            no_secret(shown, self.secrets())

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, self.listings))

    def check_keys(self):
        for place, (path, key, body, status, answer) in enumerate(self.bound[:: max(1, len(self.bound) // 150)] + self.bound[-20:]):
            other = {"bidder": "somebody else", "amount": 10**12, "title": "Another one"} if place % 2 else body
            again = self.http.post(path, json=other, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", key, "on", path, "gives", again.status_code, again.text)
        self.check_listings()

    def check_results(self):
        over = [number for number in self.listings if self.is_closed(number)]
        expect(len(over) > 64, "too few auctions have ended:", len(over))
        for number in over:
            self.see_result(number)
        for number in over[:: len(over) // 10]:
            expect(self.bid(number, "after the end", 10**12) == 409, "a bid was accepted after the end of", number)
        running = self.groups["open"][-1]
        has(self.ask("GET", f"/listings/{running}/result", 409)["error"], {"code": "auction_open"}, "result")

    def check_views(self):
        wanted = {}
        for number in sorted(self.listings):
            for bidder in dict.fromkeys(entry["bidder"] for entry in self.entries[number]):
                standing = (("outbid", "leading"), ("lost", "won"))[self.is_closed(number)][self.states[number].leader == bidder]
                shown = self.expected(number)
                wanted.setdefault(bidder, []).append({"listing_id": number, "status": shown["status"], "ends_at": shown["ends_at"],
                                                      "current_price": shown["current_price"], "standing": standing})
        expect(len(wanted["regular"]) > 200, "the regular bidder has only", len(wanted["regular"]), "listings")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda bidder: has(self.pages(view_path(bidder), "entries"), wanted[bidder], f"view of {bidder}"), wanted))

    def check_filter(self):
        for status in ("open", "closed"):
            shown = [listing["id"] for listing in self.pages("/listings", "listings", status=status)]
            wanted = [number for number in sorted(self.listings) if self.expected(number)["status"] == status]
            expect(shown == wanted, "the", status, "listings are", shown[:10], "instead of", wanted[:10])

    def check_going_on(self):
        last = max(self.listings)
        with ThreadPoolExecutor(8) as pool:
            made = sorted(pool.map(lambda place: self.create("new", self.now + self.LIMIT_MS + place), range(30)))
        expect(made == list(range(last + 1, last + 31)), "the listings after", last, "are", made[:5])
        # Listings from before take bids by the same rules, and those that never had one start at their price.
        empty = [number for number in self.groups["open"] if self.states[number].leader is None]
        expect(empty, "no open listing without bids is left")
        for number in [*self.groups["open"][75:85], *empty[:5]]:
            expect(self.least(number) == 1 or self.bid(number, "newcomer", self.least(number) - 1) == 409, "a bid below the minimum was accepted on", number)
            expect(self.bid(number, "newcomer", self.least(number)) == 201, "no bid is accepted on", number)

    def check_ceilings(self):
        """The leader from before has bid their amount and no more. Whoever has bid up to a maximum is held to that."""
        old = [number for number in self.groups["open"][85:] if self.states[number].leader]
        for place, number in enumerate(old[:12]):
            state = self.states[number]
            if place % 3 == 0:
                self.bid(number, "newcomer", self.least(number) + 500, "proxy")  # Pays one increment more than the old bid.
            elif place % 3 == 1:
                expect(self.bid(number, state.leader, state.price, "proxy") == 409, "the maximum was not above the ceiling on", number)
                self.bid(number, state.leader, state.price + 1, "proxy")
            else:
                self.bid(number, state.leader, self.least(number) + 300, "proxy")
                self.bid(number, "newcomer", self.least(number) + 100)
        for number in [n for n, state in self.states.items() if state.leader and state.ceiling > state.price and not self.is_closed(n)][:80]:
            ceiling, least = self.states[number].ceiling, self.least(number)
            if ceiling >= least:
                self.bid(number, "curious", ceiling, "proxy")  # Loses to an equal ceiling.
            self.bid(number, "curious", max(ceiling + 1, self.least(number)), "proxy")
        self.check_listings()

    def check_end(self):
        """The clock is set to the very end of a listing from before."""
        number = min((n for n in self.groups["open"] if not self.is_closed(n)), key=lambda n: self.listings[n]["ends_at"])
        ends_at = self.listings[number]["ends_at"]
        self.clock_to(ends_at - 1)
        expect(self.bid(number, "last", self.least(number)) == 201, "no bid one millisecond before the end of", number)
        self.clock_to(ends_at)
        expect(self.bid(number, "too late", 10**12) == 409, "a bid at the end of", number)
        self.see_result(number)
