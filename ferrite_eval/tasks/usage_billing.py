"""usage_billing for the evaluation harness: the right answers to a mix of requests, random requests, and what has to survive an upgrade.

What things cost is computed by `work/pilot/usage_billing/billing_model.py` from what was confirmed, never taken from the service.
"""

import bisect
import math
import random
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import httpx
from task import PATIENCE_S, WRONG, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

sys.path.append(str(Path(__file__).resolve().parent.parent / "usage_billing"))
from billing_model import DAY_MS, Refused, Subscription, quantity_of  # noqa: E402

T0 = 1_800_000_000_000  # The platform's clock at every start.
HOUR_MS = 3_600_000
DAILY, WEEKLY, MONTHLY = {"unit": "day", "count": 1}, {"unit": "day", "count": 7}, {"unit": "month", "count": 1}
# How the kinds of requests are called in the specification.
KINDS = {
    "customer": "`POST /customers` with a key of its own",
    "subscribe": "`POST /subscriptions` with a key of its own",
    "subscription": "`GET /subscriptions/{id}`",
    "invoice": "`GET /invoices/{id}`, any invoice",
    "invoices": "`GET /customers/{id}/invoices` or `GET /subscriptions/{id}/invoices`, the first page",
    "passes": "time passes, so that billing periods end; then `GET /subscriptions/{id}`",
    "usage": "`POST /subscriptions/{id}/usage` with 1 to 10 events and a key of its own, sometimes with events that were sent before",
    "used": "`GET /subscriptions/{id}/usage`, the current or an earlier period",
    "change": "`POST /subscriptions/{id}/changes`",
    "settle": "`POST /invoices/{id}/pay`, `/void` or `/credit-notes`",
    "review": "`POST /invoices/{id}/lines` on a draft, then sometimes `/finalize`; counted as one",
    "interrupt": "`POST /subscriptions/{id}/pause` or `/cancel`, then mostly `/resume` or `/reactivate`; counted as one",
}
METERS = {"calls": "sum", "bytes": "sum", "peak": "max", "users": "unique"}
# How what two groups of events come to is put together, see `summary`.
JOIN = {"sum": lambda one, other: one + other, "max": max, "unique": lambda one, other: one | other}


def summary(aggregation, values):
    """All that has to be known of some events to go on from them: for distinct values these themselves, not just their number."""
    return frozenset(values) if aggregation == "unique" else quantity_of(aggregation, values)


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def in_parallel(function, items, clients=16):
    with ThreadPoolExecutor(clients) as pool:
        return list(pool.map(function, items))


def plans_for(version):
    """Prime prices, so that hardly any share of them is a whole number. Plans with one interval can follow each other."""
    tiers = [{"up_to": 200, "unit_amount": 7}, {"up_to": 1000, "unit_amount": 5, "flat_amount": 31}, {"up_to": None, "unit_amount": 3}]
    calls = {"meter": "calls", "model": "graduated", "included": 50, "per": 3, "tiers": tiers}
    others = [{"meter": "peak", "model": "volume", "tiers": tiers}, {"meter": "users", "model": "per_unit", "unit_amount": 211}]
    traffic = {"meter": "bytes", "model": "per_unit", "per": 1000, "unit_amount": 499}
    plans = {"day-a": (3001, DAILY, [calls]), "day-b": (4999, DAILY, [traffic, *others]), "week-a": (20011, WEEKLY, []),
             "week-b": (17011, WEEKLY, [calls, *others]), "month-a": (99991, MONTHLY, [calls, traffic]), "month-b": (79999, MONTHLY, others)}
    for name, (amount, interval, metered) in plans.items():
        body = {"id": name, "name": f"Plan {name}", "amount": amount, "interval": interval}
        if version >= 3:
            body["metered"] = metered
        if version >= 4:
            body["seat_amount"] = amount % 97
        yield body


class Answer(NamedTuple):
    sent: float  # When it was sent first.
    answered: float
    status: int
    body: dict


class Act:
    """A request that changes something, from before it is sent. Without an answer it may have happened."""

    def __init__(self, name, body):
        self.name, self.body = name, body
        self.sent, self.answered, self.status, self.answer = time.perf_counter(), math.inf, None, None

    def done(self, answer):
        self.answered, self.status, self.answer = answer.answered, answer.status, answer.body


class Kept:
    """What the clients know of a subscription."""

    def __init__(self, act, shown):
        self.act, self.shown, self.id = act, shown, shown["id"]
        self.changes = {}  # seats -> Act; each change has a number of seats of its own
        self.acts, self.batches = [], []
        self.first = 0 if shown.get("trial_end") else 1  # The index of its first period.
        self.latest = self.first  # The highest index of a period that was seen.
        self.claimed = threading.Lock()

    def new_seats(self):
        return 1 + (self.shown.get("seats", 1) - 1 + 7919 * (len(self.changes) + 1)) % 10_000


class State(NamedTuple):
    """A subscription after one more act on it, which was carried out between `sent` and `answered`."""

    sent: float
    answered: float
    model: Subscription


class Load(BaseLoad):
    MIX = {
        1: {"customer": 10, "subscribe": 20, "subscription": 25, "invoices": 20, "invoice": 15, "passes": 10},
        2: {"usage": 40, "used": 12, "customer": 5, "subscribe": 8, "subscription": 12, "invoices": 10, "invoice": 6, "passes": 7},
        4: {"usage": 36, "used": 12, "customer": 4, "subscribe": 7, "subscription": 11, "invoices": 9, "invoice": 6, "passes": 7, "change": 8},
        5: {"usage": 32, "used": 9, "customer": 4, "subscribe": 7, "subscription": 9, "invoices": 9, "invoice": 5, "passes": 7, "change": 6,
            "settle": 8, "review": 4},
        6: {"usage": 29, "used": 9, "customer": 3, "subscribe": 7, "subscription": 9, "invoices": 9, "invoice": 5, "passes": 7, "change": 6,
            "settle": 7, "review": 4, "interrupt": 5},
    }
    # The unit is one step of `fill_one`: a new subscription or a batch of events. The local runtime keeps every message it ever carried and takes
    # longer for each request the more there are, so larger stores than this take minutes to fill.
    SIZES = {"small": 80, "large": 1600}
    FIRST = 12  # Subscriptions made by `setup`. In bad times most requests meet on some of them.
    TOGETHER = 40  # In bad times: subscriptions whose periods end together.
    RUSH = 120  # The same when the faults are over, see `rush`.
    BIG = 4  # Customers with many subscriptions.
    PAGE = 20  # Invoices on a page.
    MOST = 300  # Things that an audit looks at one by one. All of them are in the lists, which are always read whole.

    def setup(self):
        self.steps, self.stepping = [], threading.Lock()  # (begun, done, time of the platform afterwards)
        self.sent_customers, self.customers = {}, {}  # id -> body, and id -> confirmed customer
        self.sent_subscriptions, self.subscriptions = {}, {}  # (customer, anchor) -> Act, and id -> Kept
        self.bills = {}  # id -> acts on it, by one client at a time
        self.seen_bills = {}  # id -> as it was seen first
        self.pool = {"open": [], "draft": []}  # Invoices that nobody is working on.
        self.seen = {"subscription": [], "invoice": [], "usage": [], "change": []}  # Answers that `audits` judges.
        self.replays = []
        self.filled = 0
        self.refusals = []  # (what, a function that says whether it took effect after all)
        self.step(0)
        self.meters = {meter: {"aggregation": aggregation} for meter, aggregation in METERS.items()}
        for meter, aggregation in METERS.items() if self.checkpoint >= 2 else ():
            self.answer("POST", "/meters", 201, json={"id": meter, "name": meter, "aggregation": aggregation}, headers=self.keyed())
        self.plans = {}
        for body in plans_for(self.checkpoint):
            self.plans[body["id"]] = body
            self.answer("POST", "/plans", 201, json=body, headers=self.keyed())
        for _ in range(self.FIRST):
            self.customer(self.random)
        for number in range(self.FIRST):
            self.subscribe(self.random, plan=["day-a", "day-b", "week-b"][number % 3], customer=list(self.customers)[number % 6])
        if self.patient:
            # More periods that end at one moment than one commit takes. Whoever closes them loses races half way through, and what it has left behind
            # must not do any harm.
            together = self.now() + 12 * HOUR_MS
            for number in range(self.TOGETHER):
                self.subscribe(self.random, plan="day-a", customer=list(self.customers)[number % 6], together=together + number * DAY_MS)

    def size(self):
        return self.filled

    def fill_one(self, chance):
        what = chance.random()
        if what < 0.02:
            self.step(HOUR_MS)
        elif self.checkpoint >= 2 and what < 0.7:
            self.usage(chance, count=8)
        else:
            if what < 0.75:
                self.customer(chance)
            self.subscribe(chance)
        with self.lock:
            self.filled += 1

    # Requests and time

    def keyed(self):
        return {"Idempotency-Key": self.key()}

    def step(self, by_ms):
        """Time passes. The steps are noted, so that it is known what the time can have been between two moments."""
        with self.stepping:
            begun = time.perf_counter()
            now = self.server.clock(advance_ms=by_ms)
            self.steps.append((begun, time.perf_counter(), now))
            return now

    def now(self):
        return self.steps[-1][2]

    def times(self, sent, answered):
        """The earliest and the latest current time that a request can have had."""
        steps = self.steps
        first = bisect.bisect_right(steps, sent, key=lambda step: step[1]) - 1
        last = bisect.bisect_right(steps, answered, key=lambda step: step[0]) - 1
        return steps[max(0, first)][2], steps[max(0, last)][2]

    def exchange(self, method, path, again=None, **options):
        """The first answer that is not a 5xx, whatever its status. Asks as `answer` does; `again`: it is safe to send this one again."""
        if again is None:
            again = method == "GET" or "Idempotency-Key" in options.get("headers", {})
        sent, end = time.perf_counter(), time.time() + PATIENCE_S
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    return Answer(sent, time.perf_counter(), response.status_code, response.json())
                facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                facts = f"{method} {path}: {type(error).__name__}"
            if not self.patient:
                raise ValueError(facts)
            if not again:
                raise Unknown(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)

    def get(self, path, status=200, **params):
        answer = self.exchange("GET", path, params=params)
        expect(answer.status == status, "GET", path, answer.status, answer.body)
        return answer

    def post(self, chance, path, body, act=None, again=None, always_keyed=False):
        """Send a change. In bad times some clients do without a key."""
        is_keyed = always_keyed or not (self.patient and chance.random() < 0.2)
        options = {"headers": self.keyed()} if is_keyed else {}
        answer = self.exchange("POST", path, again=again or is_keyed, json=body, **options)
        if act:
            act.done(answer)
        if is_keyed and answer.status < 300 and chance.random() < 0.1:
            self.replays.append((path, body, options["headers"], answer))
        return answer

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def fits_time(self, at, sent, answered, what):
        first, last = self.times(sent, answered)
        expect(first <= at <= last, what, "is", at, "but the time was from", first, "to", last)

    def some(self, chance):
        """A subscription. In bad times most requests meet on four of them, so that they really get in each other's way."""
        with self.lock:
            known = list(self.subscriptions.values())
        return chance.choice(known[:4] if self.patient and chance.random() < 0.6 else known)

    # The kinds of requests

    def customer(self, chance):
        name = f"c-{self.key()}"
        body = {"id": name, "name": f"Customer {name}"}
        self.sent_customers[name] = body
        answer = self.post(chance, "/customers", body)
        expect(answer.status == 201, "a customer:", answer)
        shown = answer.body["customer"]
        has(shown, body, "customer")
        self.fits_time(shown["created_at"], answer.sent, answer.answered, "created_at")
        with self.lock:
            self.customers[name] = shown

    def subscribe(self, chance, plan=None, customer=None, together=None):
        """`together`: an anchor that is given."""
        if not customer:
            with self.lock:
                known = list(self.customers)
            customer = chance.choice(known[: self.BIG] if chance.random() < 0.3 else known)
        plan = plan or chance.choice(["day-a", "day-a", "day-b", "day-b", *self.plans])
        # The anchor is how a subscription is recognised whose creation was not answered.
        body = {"customer": customer, "plan": plan, "anchor": self.now() + chance.randrange(-40 * DAY_MS, 40 * DAY_MS)}
        has_default = chance.random() < 0.2
        if together:
            body["anchor"], has_default = together, False
        if has_default:
            del body["anchor"]
        if self.checkpoint >= 4:
            body["seats"] = chance.randint(1, 50)
        if self.checkpoint >= 5 and (together or chance.random() < 0.4):
            body["review_ms"] = chance.randint(1, 40) * HOUR_MS
        if self.checkpoint >= 6 and chance.random() < 0.1:
            body["trial_days"] = chance.randint(1, 2)
        act = Act("subscribe", body)
        if not has_default:
            self.sent_subscriptions[customer, body["anchor"]] = act
        answer = self.post(chance, "/subscriptions", body, act, always_keyed=has_default)
        expect(answer.status == 201, "a subscription:", answer)
        shown = answer.body["subscription"]
        self.fits_time(shown["created_at"], answer.sent, answer.answered, "created_at")
        has(shown, self.newborn(shown, body).shown(self.checkpoint), "subscription")
        with self.lock:
            expect(shown["id"] not in self.subscriptions, "subscription", shown["id"], "was given twice")
            self.subscriptions[shown["id"]] = Kept(act, shown)

    def newborn(self, shown, body):
        """The subscription that `body` asks for, made at the time and with the number that are `shown`."""
        trial = body.get("trial_days", 0) * DAY_MS
        trial_end = shown["created_at"] + trial if trial else None
        given = {**body, "id": shown["id"], "created_at": shown["created_at"], "trial_end": trial_end}
        given.setdefault("anchor", trial_end or shown["created_at"])
        return Subscription(self.plans, self.meters, given)

    def subscription(self, chance):
        kept = self.some(chance)
        answer = self.get(f"/subscriptions/{kept.id}")
        shown = answer.body["subscription"]
        has(shown, {name: kept.shown[name] for name in ("id", "customer", "created_at")}, "subscription")
        if shown["current_period"]:
            kept.latest = max(kept.latest, shown["current_period"]["index"])
        self.seen["subscription"].append((answer, kept.id))

    def passes(self, chance):
        # In bad times it goes faster, so that many periods end.
        self.step(HOUR_MS if self.patient else 600_000)
        self.subscription(chance)

    def see(self, answer, invoice):
        """An invoice was shown."""
        expect(invoice["total"] == sum(line["amount"] for line in invoice["lines"]), "total of invoice", invoice["id"])
        fixed = {name: invoice[name] for name in ("id", "customer", "subscription", "period", "issued_at")}
        with self.lock:
            known = self.seen_bills.setdefault(invoice["id"], fixed)
            if known is fixed and invoice.get("status") in self.pool:
                self.pool[invoice["status"]].append(invoice)
        expect(known == fixed, "invoice", invoice["id"], "has changed:", known, fixed)
        self.seen["invoice"].append((answer, invoice))

    def invoice(self, chance):
        with self.lock:
            known = list(self.seen_bills)
        if not known:
            return self.invoices(chance)
        number = chance.choice(known)
        answer = self.get(f"/invoices/{number}")
        expect(answer.body["invoice"]["id"] == number, "another invoice than", number)
        self.see(answer, answer.body["invoice"])

    def invoices(self, chance):
        kept, of_customer = self.some(chance), chance.random() < 0.5
        path = f"/customers/{kept.shown['customer']}/invoices" if of_customer else f"/subscriptions/{kept.id}/invoices"
        answer = self.get(path, limit=self.PAGE)
        found, following = answer.body["invoices"], answer.body["next"]
        numbers = [invoice["id"] for invoice in found]
        expect(numbers == sorted(set(numbers)), "order of", path)
        expect(following is None or len(found) == self.PAGE, "a page that is not full has a next one")
        for invoice in found:
            self.see(answer, invoice)
        if of_customer and self.checkpoint >= 5 and following is None:
            due = sum(invoice["amount_due"] for invoice in found)
            expect(answer.body["amount_due"] == due, path, "shows as due", answer.body["amount_due"], "but its invoices come to", due)

    def usage(self, chance, count=None):
        kept, path = self.some(chance), None
        old = kept.batches[: len(kept.batches) // 2 + 1] if chance.random() < 0.1 else []
        if old:
            # Sent before, perhaps in an earlier period.
            events = chance.choice(old).body
        else:
            now, name = self.now(), self.key()
            events = [self.event(chance, f"e-{name}-{number}", now) for number in range(count or chance.randint(1, 10))]
        act = Act("usage", events)
        kept.batches.append(act)
        path = f"/subscriptions/{kept.id}/usage"
        # Events are safe to send again, with a key or without.
        answer = self.post(chance, path, {"events": events}, act, again=True)
        expect(answer.status == 200, "usage:", answer)
        results = answer.body["results"]
        expect([result["id"] for result in results] == [event["id"] for event in events], "results of other events")
        counts = Counter(result["status"] for result in results)
        has(answer.body, {"recorded": counts["recorded"], "duplicates": counts["duplicate"], "rejected": counts["rejected"]}, "usage")

    def event(self, chance, name, now):
        meter = chance.choice(list(METERS))
        value = f"user-{chance.randint(1, 40)}" if meter == "users" else chance.randint(0, 1000)
        # Most have just happened; some were under way for so long that their period is over.
        age = chance.choice([0, 0, 1, chance.randint(0, 600_000), chance.randint(0, 600_000), chance.randint(0, DAY_MS // 4)])
        return {"id": name, "meter": meter, "timestamp": now - age, "value": value}

    def used(self, chance):
        kept = self.some(chance)
        params = {"period": chance.randint(kept.first, kept.latest)} if chance.random() < 0.3 else {}
        answer = self.get(f"/subscriptions/{kept.id}/usage", **params)
        has(answer.body["usage"]["period"], {"index": params["period"]} if params else {}, "usage")
        self.seen["usage"].append((answer, kept.id))

    def change(self, chance):
        kept = self.some(chance)
        with self.lock:
            body = {"seats": kept.new_seats()}
            if chance.random() < 0.3:
                interval = self.plans[kept.shown["plan"]]["interval"]
                body["plan"] = chance.choice([plan["id"] for plan in self.plans.values() if plan["interval"] == interval])
            kept.changes[body["seats"]] = act = Act("change", body)
        answer = self.post(chance, f"/subscriptions/{kept.id}/changes", body, act)
        if answer.status != 201:
            expect(answer.status == 409, "a change:", answer)
            self.seen["change"].append((answer, kept.id))

    def take(self, status):
        """An invoice of this status for one client alone, if one is known."""
        with self.lock:
            return self.pool[status].pop(0) if self.pool[status] else None

    def on_invoice(self, chance, invoice, name, body, *codes, always_keyed=False):
        """Do something with an invoice; returns it as it is afterwards, or None if that was refused with one of the `codes`."""
        act = Act(name, body)
        with self.lock:
            self.bills.setdefault(invoice["id"], []).append(act)
        answer = self.post(chance, f"/invoices/{invoice['id']}/{name}", body, act, always_keyed=always_keyed)
        if answer.status == 409 and answer.body["error"]["code"] in codes:
            return None
        expect(answer.status == (201 if name in ("lines", "credit-notes") else 200), name, "of an invoice:", answer)
        return answer.body["invoice"]

    def settle(self, chance):
        invoice, what = self.take("open"), chance.random()
        if not invoice:
            return self.invoices(chance)
        if what < 0.4:
            self.on_invoice(chance, invoice, "pay", {})
        elif what < 0.5:
            self.on_invoice(chance, invoice, "void", {})
        elif what < 0.65:
            # Two clients want different things. One of them gets it.
            with ThreadPoolExecutor(2) as pool:
                both = [pool.submit(self.on_invoice, chance, invoice, name, {}, "invoice_not_open", always_keyed=True) for name in ("pay", "void")]
            won = [one.result() for one in both]
            expect(sum(bool(one) for one in won) == 1, "invoice", invoice["id"], "was both paid and void, or neither")
        else:
            amount = invoice["amount_due"] if what > 0.95 else chance.randint(1, invoice["amount_due"])
            after = self.on_invoice(chance, invoice, "credit-notes", {"amount": amount, "reason": f"Note {self.key()}"})
            expect(after["amount_due"] == invoice["amount_due"] - amount, "amount_due after a credit note")
            if after["status"] == "open":
                with self.lock:
                    self.pool["open"].append(after)
        return None

    def review(self, chance):
        invoice = self.take("draft")
        if not invoice:
            return self.invoices(chance)
        # It can become final by itself at any time.
        amount = chance.choice([chance.randint(1, 500), -chance.randint(1, max(1, invoice["total"]))]) if invoice["total"] else 1
        body = {"description": f"Line {self.key()}", "amount": amount}
        after = self.on_invoice(chance, invoice, "lines", body, "invoice_not_draft")
        if after and chance.random() < 0.5:
            after = self.on_invoice(chance, invoice, "finalize", {}, "invoice_not_draft")
        if after and after["status"] in self.pool:
            with self.lock:
                self.pool[after["status"]].append(after)
        return None

    def interrupt(self, chance):
        kept, what = self.some(chance), chance.random()
        if not kept.claimed.acquire(blocking=False):
            return self.subscription(chance)
        try:
            if what < 0.25:
                self.act(chance, kept, "pause", {"resume_at": self.now() + chance.randint(1, 30) * HOUR_MS})
            elif what < 0.55:
                self.act(chance, kept, "pause", {})
                self.act(chance, kept, "resume", {})
            else:
                self.act(chance, kept, "cancel", {"when": chance.choice(["now", "period_end"])})
                if chance.random() < 0.8:
                    self.act(chance, kept, "reactivate", {})
        finally:
            kept.claimed.release()
        return None

    def act(self, chance, kept, name, body):
        act = Act(name, body)
        kept.acts.append(act)
        # Always with a key: without an answer nobody could say what happened after it.
        answer = self.post(chance, f"/subscriptions/{kept.id}/{name}", body, act, always_keyed=True)
        expect(answer.status in (200, 409) or "resume_at" in body and answer.status == 422, name, answer)

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before the change is sent, when everything before it is answered."""
        self.get("/plans", limit=1)  # Wait until the service is back.
        cases = [case for first, case in REFUSALS if first <= self.checkpoint][-LATEST:]
        case = cases[number % len(cases)]
        target, body, code, remedy, took_effect = case(self, f"late-{self.seed}-{number}")
        method, path = target.split(" ") if " " in target else ("POST", target)
        options = {"headers": self.keyed()} if number % 2 else {}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, **options)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.json().get("error", {}).get("code") == code, path, "was not refused with", code, response.status_code, response.text)
        self.refusals.append((code, took_effect))  # Short, as the harness cuts what is longer than 400 characters.
        remedy()
        return True

    def put(self, path, body=None, method="PUT"):
        """A `PUT` or `DELETE`, which can be sent again without a key."""
        answer = self.exchange(method, path, again=True, json=body)
        expect(answer.status == 200, method, path, answer)
        return answer.body

    def later(self, by_ms, name):
        """Time passes and something is done then, so that it is that late also for a request with an earlier stamp."""
        self.step(by_ms)
        self.make("/customers", {"id": f"{name}-later", "name": name})

    def make(self, path, body, status=201):
        [made] = [value for value in self.answer("POST", path, status, json=body, headers=self.keyed()).values()][:1]
        return made

    def new_one(self, name, **fields):
        """A customer and a subscription for one refusal."""
        self.make("/customers", {"id": name, "name": name})
        return self.make("/subscriptions", {"customer": name, "plan": "day-a", **fields})["id"]

    def new_draft(self, name):
        number = self.new_one(name, review_ms=30 * DAY_MS)
        self.step(DAY_MS)
        return self.ask(f"/subscriptions/{number}/invoices")["invoices"][0]

    def shown(self, thing, number):
        return self.ask(f"/{thing}s/{number}")[thing]

    def audit_refusals(self):
        done = [what for what, took_effect in self.refusals if took_effect()]
        expect(not done, f"{len(done)} of {len(self.refusals)} refused changes were carried out later:", done)

    # When it is quiet

    def rush(self):
        """Races that the load meets only by luck, all in a short time. Nothing fails any more, but both instances are busy.

        More periods end at one moment than one commit takes, while many ask: whoever closes them loses races half way through, and what it has left
        behind must not do any harm later. And a customer is read while its invoices are paid: they and their sum have to be of one moment."""
        chance, ends = random.Random(self.seed), self.now() + HOUR_MS
        with self.lock:
            before = set(self.customers)
        for _ in range(6):
            self.customer(chance)
        mine = sorted(set(self.customers) - before)
        numbers = range(self.RUSH)
        in_parallel(lambda n: self.subscribe(random.Random(n), plan="day-a", customer=mine[n % 6], together=ends + n * DAY_MS), numbers, 8)
        with self.lock:
            made = [kept.id for kept in self.subscriptions.values() if kept.shown["customer"] in mine]
        for _ in range(5):
            self.step(DAY_MS)
            in_parallel(lambda number: self.get(f"/subscriptions/{number}"), made[:24], 8)
        if self.checkpoint < 5:
            return
        for name in mine[:3]:
            due = [one for one in self.whole_customer(name) if one["status"] == "open"][:25]
            with ThreadPoolExecutor(4) as pool:
                looks = [pool.submit(lambda: [self.whole_customer(name) for _ in range(30)]) for _ in range(3)]
                for invoice in due:
                    self.on_invoice(chance, invoice, "pay", {}, always_keyed=True)
            for look in looks:
                look.result()

    def whole_customer(self, name):
        body = self.get(f"/customers/{name}/invoices", limit=200).body
        due = sum(one["amount_due"] for one in body["invoices"])
        expect(body["next"] is None and body["amount_due"] == due, name, "shows as due", body["amount_due"], "but its invoices come to", due)
        return body["invoices"]

    def audits(self):
        self.truth = None
        found = [("what many do and ask at once is right", self.rush)] if self.patient and self.server.proxy else []
        found += [("every customer is there once, and nobody else", self.audit_customers),
                 ("every subscription is there once and as it was left", self.audit_subscriptions),
                 ("every ended period is invoiced once, to the last unit", self.audit_invoices),
                 ("invoices are numbered in the order of their periods", self.audit_order),
                 ("every subscription that was shown was true at one moment", self.audit_seen_subscriptions),
                 ("every invoice that was shown was true at one moment", self.audit_seen_invoices),
                 ("repeated requests get the same answer", self.audit_replays)]
        if self.checkpoint >= 2:
            found += [("every event is there once or was rejected for a reason", self.audit_events),
                      ("the usage of every period agrees with its events", self.audit_usage),
                      ("all usage that was shown was true at one moment", self.audit_seen_usage)]
        if self.checkpoint >= 4:
            found.append(("every change that was refused had to be", self.audit_refused_changes))
        if self.checkpoint >= 5:
            found += [("what is due agrees with the invoices", self.audit_due),
                      ("every credit note is there once", self.audit_notes)]
        return found

    def part(self, items, most=None):
        """All of them, or if there are too many, as many as `most` from everywhere."""
        items, most = list(items), most or self.MOST
        return items if len(items) <= most else [items[place * len(items) // most] for place in range(most)]

    def audit_customers(self):
        stored = pages(self.ask, "/customers", "customers")
        ids = [customer["id"] for customer in stored]
        expect(len(set(ids)) == len(ids), "listed twice:", [name for name in ids if ids.count(name) > 1][:5])
        now = {customer["id"]: customer for customer in stored}
        expect(not set(self.customers) - set(now), "lost:", list(set(self.customers) - set(now))[:5])
        expect(set(now) <= set(self.sent_customers), "nobody sent", list(set(now) - set(self.sent_customers))[:5])
        for name, shown in now.items():
            has(shown, self.customers.get(name, self.sent_customers[name]), name)
        times = [customer["created_at"] for customer in stored]
        expect(times == sorted(times), "customers are not in the order of their creation")

    def load_truth(self):
        """Everything that is stored, and what it has to be by the model. The first audit that needs it reads it."""
        if self.truth is None:
            self.truth = Truth(self)
        return self.truth

    def audit_subscriptions(self):
        self.load_truth().check_subscriptions()

    def audit_events(self):
        self.load_truth().check_events()

    def audit_usage(self):
        self.load_truth().check_usage()

    def audit_invoices(self):
        self.load_truth().check_invoices()

    def audit_order(self):
        self.load_truth().check_order()

    def audit_due(self):
        self.load_truth().check_due()

    def audit_notes(self):
        self.load_truth().check_notes()

    def audit_seen_subscriptions(self):
        truth = self.load_truth()
        for answer, number in self.seen["subscription"]:
            shown = answer.body["subscription"]
            expect(truth.was_shown_so(number, answer, shown), "subscription", number, "was never like", shown)

    def audit_seen_invoices(self):
        truth = self.load_truth()
        for answer, shown in self.seen["invoice"]:
            truth.check_seen_invoice(answer, shown)

    def audit_seen_usage(self):
        truth = self.load_truth()
        for answer, number in self.seen["usage"]:
            truth.check_seen_usage(number, answer)

    def audit_refused_changes(self):
        truth = self.load_truth()
        for answer, number in self.seen["change"]:
            code = answer.body["error"]["code"]
            expect(truth.could_refuse(number, answer, code), "a change of", number, "was refused with", code)

    def audit_replays(self):
        for path, body, headers, answer in self.replays:
            again = self.exchange("POST", path, json=body, headers=headers)
            expect((again.status, again.body) == (answer.status, answer.body), "replay of", path, headers, "gives", again)


class Truth:
    """The stored state after a load, beside what the model makes of the confirmed requests. Problems are kept and raised by the check that is for
    them, so that one of them does not hide the others."""

    def __init__(self, load):
        self.load, self.version = load, load.checkpoint
        self.now = load.step(0)
        self.problems = defaultdict(list)
        with load.lock:
            owners = {kept.shown["customer"] for kept in load.subscriptions.values()} | {customer for customer, _ in load.sent_subscriptions}
            # Somebody without a subscription that was asked for should have none, but there can be very many of them.
            owners = [*owners, *load.part([name for name in load.customers if name not in owners], 50)]
        owned = in_parallel(lambda name: pages(load.ask, f"/customers/{name}/subscriptions", "subscriptions"), owners)
        self.stored = {one["id"]: one for some in owned for one in some}
        self.count = sum(map(len, owned))
        self.models, self.states = {}, {}
        ids = sorted(self.stored)
        listed = in_parallel(lambda n: pages(load.ask, f"/subscriptions/{n}/changes", "changes"), ids) if self.version >= 4 else [[]] * len(ids)
        for number, changes in zip(ids, listed):
            self.guard("subscriptions", lambda: self.replay(number, changes))
        self.events = {}  # (subscription, id) -> [event, acts, the index of its period or None]
        if self.version >= 2:
            self.guard("events", self.place_events)
        bills = in_parallel(lambda name: self.bills_of(name), owners)
        self.due = {name: due for name, (_, due) in zip(owners, bills)}
        self.invoices = {one["id"]: one for some, _ in bills for one in some}
        self.bill_count = sum(len(some) for some, _ in bills)
        self.places = {}  # invoice id -> (model, place)
        by_subscription = defaultdict(list)
        for number in sorted(self.invoices):
            by_subscription[self.invoices[number]["subscription"]].append(number)
        for number, model in self.models.items():
            mine = by_subscription[number]
            if len(mine) != len(model.invoices):
                self.problems["invoices"].append(f"subscription {number} has {len(mine)} invoices for {len(model.invoices)} periods")
            self.places |= {bill: (model, place) for place, bill in enumerate(mine[: len(model.invoices)])}

    def guard(self, check, function):
        try:
            function()
        except WRONG as error:
            self.problems[check].append(f"{type(error).__name__}: {error}")

    def report(self, check):
        problems = self.problems[check]
        expect(not problems, f"{len(problems)} problems, first:", *problems[:2])

    def bills_of(self, customer):
        body = self.load.ask(f"/customers/{customer}/invoices", {"limit": 200})
        found, due = body["invoices"], body.get("amount_due")
        while body["next"]:
            body = self.load.ask(f"/customers/{customer}/invoices", {"limit": 200, "after": body["next"]})
            found += body["invoices"]
        return found, due

    # What happened to each subscription

    def replay(self, number, listed):
        load, shown = self.load, self.stored[number]
        kept = load.subscriptions.get(number)
        act = kept.act if kept else load.sent_subscriptions.get((shown["customer"], shown["anchor"]))
        expect(act, "nobody asked for subscription", number, shown)
        expect(kept or act.answered == math.inf, "subscription", number, "was made twice:", shown)
        kept = kept or Kept(act, shown)
        load.fits_time(shown["created_at"], act.sent, act.answered, f"created_at of {number}")
        model = load.newborn(shown, act.body)
        states = self.states[number] = [State(act.sent, act.answered, model.fork())]
        self.models[number] = model
        acts = [one for one in kept.acts if one.status == 200]
        index = 0

        def follow():
            """The acts up to the next change: their answers show the seats, and every change has its own."""
            nonlocal index
            while index < len(acts) and acts[index].answer["subscription"].get("seats") == model.terms[1]:
                self.do(model, acts[index])
                states.append(State(acts[index].sent, acts[index].answered, model.fork()))
                index += 1

        follow()
        for change in listed:
            seats = change["to"]["seats"]
            sent = kept.changes.get(seats)
            expect(sent, "nobody asked for the change", change, "of", number)
            expect(change["to"]["plan"] == sent.body.get("plan", change["from"]["plan"]), "another change of", number, "than was asked for", change)
            expect(sent.status in (None, 201), "a change of", number, "was refused and carried out:", change)
            load.fits_time(change["at"], sent.sent, sent.answered, f"a change of {number}")
            wanted = model.change(change["at"], change["to"]["plan"], seats)
            expect(change == wanted, "a change of", number, "is", change, "and not", wanted)
            if sent.answer:
                has(sent.answer, {"change": wanted, "subscription": model.shown(self.version)}, f"answer to a change of {number}")
            states.append(State(sent.sent, sent.answered, model.fork()))
            follow()
        confirmed = sum(change.status == 201 for change in kept.changes.values())
        there = {change["to"]["seats"] for change in listed}
        lost = [seats for seats, change in kept.changes.items() if change.status == 201 and seats not in there]
        expect(not lost and len(there) == len(listed) >= confirmed, "changes of", number, "are lost or doubled:", lost)
        expect(index == len(acts), "an act on", number, "left no trace:", acts[index].name if index < len(acts) else "")
        for one in kept.acts:
            if one.status == 409:
                expect(self.could_refuse(number, one, one.answer["error"]["code"]), one.name, "of", number, "was refused:", one.answer)
        has(shown, model.advance(self.now).shown(self.version), f"subscription {number}")

    def moments(self, one, model=None):
        """Times at which a request can have been handled: more are not needed, as things only happen at these."""
        first, last = self.load.times(one.sent, one.answered)
        starts = [period["start"] for period in model.periods] if model else []
        ends = [period["end"] for period in model.periods] if model else []
        return sorted({first, last, *(at for at in [*starts, *ends] if first < at < last)})

    def do(self, model, act):
        """Carry out an act on the model at a time at which it gives the answer it got."""
        wanted = act.answer["subscription"]
        known = [wanted.get(name) for name in ("canceled_at", "paused_at")] + [(wanted["current_period"] or {}).get("start")]
        first, last = self.load.times(act.sent, act.answered)
        for at in sorted({first, last, *(at for at in known if at and first <= at <= last)}):
            attempt = model.fork()
            try:
                attempt.act(at, act.name, **act.body)
            except Refused:
                continue
            if attempt.shown(self.version) == {name: wanted.get(name) for name in attempt.shown(self.version)}:
                model.act(at, act.name, **act.body)
                return
        expect(False, act.name, "of subscription", model.id, "cannot give", wanted, "after", model.shown(self.version))

    def possible(self, number, one):
        """The states that a request can have met: not older than what was confirmed before it, and nothing that was sent after its answer."""
        states = self.states.get(number, [])
        least = max((place for place, state in enumerate(states) if state.answered <= one.sent), default=0)
        for place in range(least, len(states)):
            if place == least or states[place].sent <= one.answered:
                model = states[place].model
                for at in self.moments(one, self.models[number]):
                    yield model.fork().advance(at)

    def was_shown_so(self, number, answer, shown):
        return any(shown == {**shown, **model.shown(self.version)} for model in self.possible(number, answer))

    def could_refuse(self, number, one, code):
        def refuses(model):
            try:
                if isinstance(one, Act) and one.name != "change":
                    first, last = self.load.times(one.sent, one.answered)
                    model.act(max(first, model.period["start"]), one.name, **one.body)
                else:
                    model.change(model.period["start"], seats=10_001)
            except Refused as refused:
                return str(refused) == code
            return False

        return any(refuses(model) for model in self.possible(number, one))

    def check_subscriptions(self):
        self.report("subscriptions")
        ids = sorted(self.stored)
        expect(ids == list(range(1, len(ids) + 1)) and self.count == len(ids), "subscriptions are not numbered without gaps:", len(ids), ids[-1:])
        lost = set(self.load.subscriptions) - set(ids)
        expect(not lost, "lost subscriptions:", list(lost)[:5])
        self.load.get(f"/subscriptions/{len(ids) + 1}", status=404)

    # Events

    def place_events(self):
        """The period of every event that was recorded. Where the time leaves a doubt, and for a part of the others, the service is asked for it."""
        for number, kept in self.load.subscriptions.items():
            for act in kept.batches:
                for place, event in enumerate(act.body):
                    entry = self.events.setdefault((number, event["id"]), [event, [], None])
                    entry[1].append((act, act.answer["results"][place] if act.answer else None))
        unclear, others = [], []
        for place, ((number, name), entry) in enumerate(self.events.items()):
            event, acts, _ = entry
            results = [result for _, result in acts]
            if number not in self.models or None in results:
                continue  # Reported elsewhere: nobody got an answer, or the subscription itself is wrong.
            taken = [act for act, result in acts if result["status"] != "rejected"]
            if sum(result["status"] == "recorded" for result in results) > 1:
                self.problems["events"].append(f"event {name} of {number} was recorded twice")
            periods = self.periods_at(number, taken[0]) if taken else []
            if taken and len(periods) == 1:
                entry[2] = periods[0]["index"]
            for act, result in acts:
                self.guard("events", lambda: self.judge(number, event, act, result))
            if taken and len(periods) != 1:
                unclear.append((number, name))
            elif not taken or place % 20 == 0:
                others.append((number, name))
        unclear += self.load.part(others)
        found = in_parallel(lambda one: self.load.exchange("GET", f"/subscriptions/{one[0]}/events/{one[1]}"), unclear)
        for (number, name), answer in zip(unclear, found):
            self.guard("events", lambda: self.look_at(number, name, answer))
        for (number, _), (event, _, index) in self.events.items():
            if index is not None:
                self.models[number].use(index, event["meter"], event["value"])

    def periods_at(self, number, one):
        """The periods that can have been the current one of a request."""
        first, last = self.load.times(one.sent, one.answered)
        periods = self.models[number].periods
        # A period that was ended early can have been the current one at its very end.
        return [p for p in periods if p["start"] <= last and (p["end"] > first or p["end"] == first and p["end"] < p["planned_end"])]

    def judge(self, number, event, act, result):
        starts = [period["start"] for period in self.periods_at(number, act)]
        if result["status"] == "rejected":
            is_right = {"period_closed": any(start > event["timestamp"] for start in starts),
                        "subscription_inactive": self.version >= 6 and any(not m.is_running() for m in self.possible(number, act))}
            expect(is_right.get(result["code"]), "event", event, "of", number, "was rejected with", result["code"])
        elif result["status"] == "recorded":
            expect(any(start <= event["timestamp"] for start in starts), "event", event, "of", number, "was recorded after its period")

    def look_at(self, number, name, answer):
        event, acts, index = self.events[number, name]
        taken = [act for act, result in acts if result["status"] != "rejected"]
        expect(answer.status == (200 if taken else 404), "event", name, "of", number, "was", "taken" if taken else "rejected", "but is", answer.body)
        if not taken:
            return
        shown = answer.body["event"]
        has(shown, event if index is None else {**event, "period": index}, f"event {name} of {number}")
        expect(any(self.load.times(act.sent, act.answered)[0] <= shown["recorded_at"] <= self.load.times(act.sent, act.answered)[1]
                   for act, _ in acts), "event", name, "of", number, "recorded at", shown["recorded_at"])
        period = next((p for p in self.models[number].periods if p["index"] == shown["period"]), None)
        expect(period and period["start"] <= shown["recorded_at"] <= period["end"] and period["start"] <= event["timestamp"],
               "event", name, "of", number, "counts for period", shown["period"])
        self.events[number, name][2] = shown["period"]

    def check_events(self):
        self.report("events")

    def check_usage(self):
        wanted = self.load.part((number, period["index"]) for number, model in self.models.items() for period in model.periods)
        found = in_parallel(lambda one: self.load.ask(f"/subscriptions/{one[0]}/usage", {"period": one[1]})["usage"], wanted)
        for (number, index), shown in zip(wanted, found):
            has(shown, self.models[number].usage(index), f"usage of {number} in {index}")

    def check_seen_usage(self, number, answer):
        shown, model = answer.body["usage"], self.models[number]
        index = shown["period"]["index"]
        period = next((p for p in model.periods if p["index"] == index), None)
        expect(period and period["start"] == shown["period"]["start"] and shown["period"]["end"] in (period["end"], period["planned_end"]),
               "usage of", number, "was shown for a period it never had", shown["period"])
        certain, open_ones = defaultdict(list), defaultdict(lambda: defaultdict(list))
        for act in self.load.subscriptions[number].batches:
            for event in act.body:
                _, acts, counted = self.events[number, event["id"]]
                # An event that was sent again counts from the first time that it was taken.
                first = next((one for one, result in acts if result and result["status"] != "rejected"), None)
                if counted != index or first is not act or act.sent > answer.answered:
                    continue
                if act.answered <= answer.sent:
                    certain[event["meter"]].append(event["value"])
                else:
                    open_ones[event["meter"]][id(act)].append(event["value"])
        found = {entry["meter"]: (entry["events"], entry["quantity"]) for entry in shown["meters"]}
        for meter in {*found, *certain, *open_ones}:
            aggregation = METERS[meter]
            # Each request that was under way had recorded its first so many events. A state is their number and what decides the quantity.
            states = {(len(certain[meter]), summary(aggregation, certain[meter]))}
            for values in open_ones[meter].values():
                parts = [(count, summary(aggregation, values[:count])) for count in range(len(values) + 1)]
                states = {(count + more, JOIN[aggregation](so_far, part)) for count, so_far in states for more, part in parts}
            could_be = {(count, len(state) if aggregation == "unique" else state) for count, state in states}
            expect(found.get(meter, (0, 0)) in could_be, "usage of", number, "in", index, "was shown as", meter, found.get(meter), "and could be",
                   sorted(could_be)[:5])

    # Invoices

    def acts_on(self, number):
        """What was done with an invoice, as the model takes it: (time, name, argument), and the acts themselves."""
        shown, acts = self.invoices[number], []
        for act in self.load.bills.get(number, []):
            times = {"finalize": "finalized_at", "pay": "paid_at", "void": "voided_at"}
            if act.status is None:
                # No answer: the invoice itself says whether it happened. Nobody has touched it since.
                happened = {"lines": lambda: act.body in [{k: line.get(k) for k in ("description", "amount")} for line in shown["lines"]],
                            "credit-notes": lambda: act.body["reason"] in self.reasons(number)}
                is_done = happened.get(act.name, lambda: shown[times[act.name]] is not None)()
                if act.name == "finalize" and shown["finalized_at"] == shown["finalizes_at"]:
                    is_done = False
                if is_done:
                    at = shown[times[act.name]] if act.name in times else self.load.times(act.sent, act.answered)[0]
                    acts.append(((at, act.name, act.body), act))
            elif act.status < 300:
                after = act.answer["invoice"]
                at = after[times[act.name]] if act.name in times else self.load.times(act.sent, act.answered)[0]
                if act.name == "credit-notes":
                    at = act.answer["credit_note"]["created_at"]
                acts.append(((at, act.name, act.body), act))
        return acts

    def reasons(self, number):
        return [note["reason"] for note in pages(self.load.ask, f"/invoices/{number}/credit-notes", "credit_notes")]

    def check_invoices(self):
        self.report("invoices")
        ids = sorted(self.invoices)
        expect(ids == list(range(1, len(ids) + 1)) and self.bill_count == len(ids), "invoices are not numbered without gaps:", len(ids), ids[-1:])
        for number, (model, place) in self.places.items():
            acts = self.acts_on(number)
            for count, ((at, name, _), act) in enumerate(acts, 1):
                self.load.fits_time(at, act.sent, act.answered, f"{name} of invoice {number}")
                if act.answer:
                    wanted = model.invoice(place, self.version, [one for one, _ in acts[:count]], at)
                    has(act.answer["invoice"], wanted, f"answer to {name} of invoice {number}")
            has(self.invoices[number], model.invoice(place, self.version, [one for one, _ in acts], self.now), f"invoice {number}")
        numbers = self.load.part(self.models)
        listed = in_parallel(lambda n: pages(self.load.ask, f"/subscriptions/{n}/invoices", "invoices"), numbers)
        mine = defaultdict(list)
        for bill in ids:
            mine[self.invoices[bill]["subscription"]].append(bill)
        for number, some in zip(numbers, listed):
            expect([one["id"] for one in some] == mine[number], "invoices of subscription", number)
            expect(all(one == self.invoices[one["id"]] for one in some), "the lists show different invoices for", number)

    def check_order(self):
        check_order(self.invoices, self.places, self.version)

    def check_seen_invoice(self, answer, shown):
        number = shown["id"]
        expect(number in self.places, "invoice", number, "was shown and is not there")
        model, place = self.places[number]
        acts = self.acts_on(number)
        least = sum(act.answered <= answer.sent for _, act in acts)
        most = sum(act.sent <= answer.answered for _, act in acts)
        first, last = self.load.times(answer.sent, answer.answered)
        expect(shown["issued_at"] <= last, "invoice", number, "was shown before its period ended")
        moments = {max(first, shown["issued_at"]), last}
        for count in range(least, max(least, most) + 1):
            done = [one for one, _ in acts[:count]]
            for at in moments:
                wanted = model.invoice(place, self.version, done, max([at, *(one[0] for one in done)]))
                if shown.get("number") is not None:
                    wanted["number"] = self.invoices[number]["number"]
                if shown == {**shown, **wanted}:
                    return
        expect(False, "invoice", number, "was shown as", shown, "and is now", self.invoices[number])

    def check_due(self):
        sums = Counter()
        for one in self.invoices.values():
            sums[one["customer"]] += one["amount_due"]
        for name, due in self.due.items():
            expect(due == sums[name], name, "shows as due", due, "and owes", sums[name])

    def check_notes(self):
        sent = {act.body["reason"]: (number, act) for number, acts in self.load.bills.items() for act in acts if act.name == "credit-notes"}
        numbers = sorted({number for number, _ in sent.values()})
        listed = in_parallel(lambda n: pages(self.load.ask, f"/invoices/{n}/credit-notes", "credit_notes"), numbers)
        notes = [note for some in listed for note in some]
        expect(sorted(note["number"] for note in notes) == list(range(1, len(notes) + 1)), "credit notes are not numbered without gaps")
        reasons = Counter(note["reason"] for note in notes)
        expect(not reasons or max(reasons.values()) == 1, "a credit note is there twice")
        for note in notes:
            number, act = sent.get(note["reason"], (None, None))
            expect(act, "nobody sent the credit note", note)
            has(note, {**act.body, "invoice": number, "refunded": 0}, "credit note")
        lost = [reason for reason, (_, act) in sent.items() if act.status == 201 and reason not in reasons]
        expect(not lost, "lost credit notes:", lost[:5])


def check_order(invoices, places, version):
    """Are ids and numbers given in the order that the specification has for things that happen at one time? `places`: id -> (model, place)."""

    def ended_by(number):
        """1: the period ended by itself. 2: somebody ended it."""
        model, place = places[number]
        period = model.invoices[place]
        return 1 + int(period["end"] < period["planned_end"])

    def kind(one):
        if one["finalized_at"] < one["finalizes_at"]:
            return 2
        return 0 if one["finalizes_at"] > one["issued_at"] else ended_by(one["id"])

    def in_order(rows, what):
        for before, after in zip(rows, rows[1:]):
            # What happened by requests at one time has no order that can be known.
            is_right = before[:2] < after[:2] or before[:2] == after[:2] and (before[1] == 2 or before[2] < after[2])
            expect(is_right, what, "(time, kind, number):", before, "comes before", after)

    expect(sorted(invoices) == list(range(1, len(invoices) + 1)), "invoices are not numbered without gaps")
    in_order([(invoices[number]["issued_at"], ended_by(number), invoices[number]["subscription"]) for number in sorted(places)], "issued")
    if version >= 5:
        final = sorted((one for one in invoices.values() if one["number"] is not None), key=lambda one: one["number"])
        expect([one["number"] for one in final] == list(range(1, len(final) + 1)), "final invoices are not numbered without gaps")
        in_order([(one["finalized_at"], kind(one), one["id"]) for one in final if one["id"] in places], "finalised")


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for.

    A step can bring others with it (`self.queue`): the clock is set to a moment and then what changes at it is read, or a limit is reached by 21
    changes in a row."""

    CUSTOMERS, PLANS, METERS = ["acme", "b_2", "C-3"], ["p1", "p2", "p3", "p4", "p5", "p6"], ["m1", "m2", "m3", "M4"]
    ODD_NAMES = ["", "a b", "x" * 65, "\u00fc", 5, None]
    AMOUNTS = [0, 1, 7, 2999, 3000, 10**12]
    QUANTITIES = [0, 1, 4, 5, 6, 10, 14, 15, 16, 99, 100, 101, 104, 105, 106, 10**11]
    MOST_ENDS = 300  # The specification promises an answer in time for 500 periods that have ended since the last one.

    def __init__(self, checkpoint):
        self.checkpoint, self.now = checkpoint, T0
        self.queue = []
        self.sent = []  # (path, body) of changes, to send them again
        self.moments = {}  # time -> (path to read afterwards)
        self.running = {}  # subscription -> its current period, or None
        self.bills = {}  # invoice -> as last seen
        self.events = {}  # (subscription, event id) -> the event
        self.notes = 0
        self.is_new = True
        kinds = {"customer": 3, "plan": 7, "subscribe": 9, "read": 12, "lists": 10, "clock": 22, "again": 8, "odd": 4}
        if checkpoint >= 2:
            kinds |= {"meter": 3, "usage": 18, "used": 9, "event": 4, "flood": 1}
        if checkpoint >= 3:
            kinds["quote"] = 8
        if checkpoint >= 4:
            kinds |= {"change": 12, "many_changes": 1}
        if checkpoint >= 5:
            kinds |= {"on_invoice": 20, "credit": 10, "many_lines": 1}
        if checkpoint >= 6:
            kinds["interrupt"] = 20
        self.kinds = kinds

    def step(self, chance):
        if self.is_new:
            self.is_new = False
            self.begin(chance)
        if self.queue:
            return self.queue.pop(0)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def begin(self, chance):
        """So much that the first steps are not all in vain. Without keys, which are few and would get in each other's way."""
        steps = [self.customer(chance, name) for name in self.CUSTOMERS[:2]]
        if self.checkpoint >= 2:
            steps += [self.meter(chance, name) for name in self.METERS[:3]]
        steps += [self.plan(chance, name, sound=True) for name in self.PLANS[:4]]
        first = [{}, {"review_ms": DAY_MS} if self.checkpoint >= 5 else {}, {"trial_days": 1} if self.checkpoint >= 6 else {}, {}]
        steps += [self.subscribe(chance, sound=more) for more in first]
        if self.checkpoint >= 2 and chance.random() < 0.25:
            # One more meter than a subscription can use in a period, and then again those it uses already.
            steps += [self.meter(chance, f"n{number}") for number in range(51)]
            events = [{"id": f"n{number}", "meter": f"n{number}", "timestamp": T0, "value": "v"} for number in range(51)]
            again = [{**event, "id": f"s{event['id']}", "value": "w"} for event in events]
            steps += [self.change_of(chance, "/subscriptions/1/usage", {"events": some}) for some in (events, again)]
        for step in steps:
            step["options"].pop("headers", None)
        self.queue += steps

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        """What there is, and when something will happen by itself: no random jump of the clock lands on these moments."""
        if status not in (200, 201):
            return
        for one in [body.get("subscription"), *body.get("subscriptions", [])]:
            if one:
                path, period = f"/subscriptions/{one['id']}", one["current_period"]
                self.running[one["id"]] = period
                self.moments |= {at: path for at in [period and period["end"], one.get("resume_at")] if at}
        for one in [body.get("invoice"), *body.get("invoices", [])]:
            if one:
                self.bills[one["id"]] = one
                if one.get("status") == "draft":
                    self.moments[one["finalizes_at"]] = f"/invoices/{one['id']}"
        self.notes = max(self.notes, (body.get("credit_note") or {}).get("number", 0))
        if "results" in body:
            number = step["path"].split("/")[2]
            for event, result in zip(step["options"]["json"]["events"], body["results"]):
                if result["status"] == "recorded":
                    self.events[number, event["id"]] = event

    # Parts of requests

    def change_of(self, chance, path, body):
        """A POST, sometimes with one of a few keys."""
        options = {"json": body}
        self.sent.append((path, body))
        if chance.random() < 0.3:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 12)}"}
        return {"method": "POST", "path": path, "options": options}

    def read_of(self, path, **params):
        params = {key: value for key, value in params.items() if value is not None}
        return {"method": "GET", "path": path, "options": {"params": params}, "list": path}

    def name(self, chance, names, odd=0.04):
        return "nobody" if chance.random() < odd else chance.choice(names)

    def number(self, chance, known, odd=0.05):
        """The number of a thing, mostly of one that there is; the latest ones come more often."""
        last = max(known, default=0) if not isinstance(known, int) else known
        if chance.random() < odd or not last:
            return chance.choice([last + 1, 0, "01", "x", "1.0", "-1"])
        return chance.randint(max(1, last - 6), last) if chance.random() < 0.5 else chance.randint(1, last)

    def spoil(self, chance, body, wrong, share=0.15):
        """Now and then one member has a wrong value, or is missing."""
        if chance.random() < share:
            name = chance.choice(list(wrong))
            value = chance.choice([*wrong[name], "MISSING"])
            body[name] = value
            if value == "MISSING":
                del body[name]
        return body

    # One function for each kind of step

    def customer(self, chance, name=None):
        body = {"id": name or chance.choice(self.CUSTOMERS), "name": chance.choice(["Acme", "x" * 200, "\u00fc \"q\""])}
        return self.change_of(chance, "/customers", self.spoil(chance, body, {"id": self.ODD_NAMES, "name": ["", "x" * 201, 5, None]}, 0 if name else 0.2))

    def meter(self, chance, name=None):
        kinds = {"m1": "sum", "m2": "max", "m3": "unique", "M4": "sum"}
        is_given, name = bool(name), name or chance.choice(self.METERS)
        body = {"id": name, "name": "Meter", "aggregation": kinds.get(name, "unique")}
        if is_given:
            return self.change_of(chance, "/meters", body)
        return self.change_of(chance, "/meters", self.spoil(chance, body, {"id": self.ODD_NAMES, "name": ["", 5], "aggregation": ["Sum", "", 1, None]}, 0.1))

    def tiers(self, chance):
        tiers = [{"up_to": 10, "unit_amount": 7}, {"up_to": 100, "unit_amount": 5, "flat_amount": 3}, {"up_to": None, "unit_amount": 2, "flat_amount": 11}]
        return tiers[chance.randint(0, 2) :]

    def price(self, chance):
        price = {"meter": self.name(chance, self.METERS), "model": chance.choice(["per_unit", "graduated", "volume"])}
        if price["model"] == "per_unit" or chance.random() < 0.1:
            price["unit_amount"] = chance.choice([0, 1, 5, 333, 10**6])
        if price["model"] != "per_unit" or chance.random() < 0.1:
            price["tiers"] = self.tiers(chance)
        if chance.random() < 0.6:
            price["included"] = chance.choice([0, 5, 10**11])
        if chance.random() < 0.6:
            price["per"] = chance.choice([1, 2, 3, 10, 10**6])
        if chance.random() < 0.08:
            tiers = [{"up_to": 10, "unit_amount": 1}, {"up_to": 10, "unit_amount": 1}, {"up_to": None, "unit_amount": 1}]
            wrong = {"model": ["Volume", None], "per": [0, 10**6 + 1, None, 1.0], "included": [-1, 10**11 + 1], "unit_amount": [-1, 10**6 + 1, "1"],
                     "tiers": [[], tiers, tiers[1:2], [{"up_to": None, "unit_amount": 1}] * 2, tiers[:1] + [5], None], "meter": ["", 5]}
            name = chance.choice(list(wrong))
            price[name] = chance.choice(wrong[name])
        return price

    def plan(self, chance, name=None, sound=False):
        intervals = [DAILY, DAILY, DAILY, WEEKLY, MONTHLY, {"unit": "month", "count": 12}, {"unit": "day", "count": 365}]
        body = {"id": name or chance.choice(self.PLANS), "name": "Plan", "amount": chance.choice(self.AMOUNTS), "interval": chance.choice(intervals)}
        if self.checkpoint >= 3 and chance.random() < 0.7:
            prices = {price["meter"]: price for price in (self.price(chance) for _ in range(chance.randint(0, 3)))}
            body["metered"] = list(prices.values())
        if self.checkpoint >= 4 and chance.random() < 0.7:
            body["seat_amount"] = chance.choice(self.AMOUNTS)
        if sound:
            body["interval"] = WEEKLY if name == "p4" else DAILY
            if self.checkpoint >= 3:
                # Only with `volume` does the last unit of a tier cost something else than the next one's price would make it.
                models = ["graduated", "volume", "volume"]
                body["metered"] = [{"meter": meter, "model": model, "included": 5, "per": 3, "tiers": self.tiers(chance)}
                                   for meter, model in zip(self.METERS, models)]
        wrong = {"id": self.ODD_NAMES, "name": ["", "x" * 201], "amount": [-1, 10**12 + 1, 1.5, 1.0, "5", True, None],
                 "interval": [None, {}, {"unit": "day"}, {"unit": "day", "count": 0}, {"unit": "day", "count": 366}, {"unit": "month", "count": 13},
                              {"unit": "year", "count": 1}, {"unit": "month", "count": 1.0}, [1]]}
        if self.checkpoint >= 3:
            wrong["metered"] = [None, {}, [5], [{"meter": "m1", "model": "per_unit", "unit_amount": 1}] * 2]
        if self.checkpoint >= 4:
            wrong["seat_amount"] = [-1, 10**12 + 1, None, 1.0]
        return self.change_of(chance, "/plans", body if sound else self.spoil(chance, body, wrong))

    def subscribe(self, chance, sound=None):
        """`sound`: the members that one without mistakes has to have."""
        is_sound = sound is not None
        body = {"customer": self.name(chance, self.CUSTOMERS[: 2 if is_sound else 3], 0 if is_sound else 0.04),
                "plan": self.name(chance, self.PLANS[: 3 if is_sound else 6], 0 if is_sound else 0.04)}
        # The end of January, as the length of a month depends on it, and other times of day.
        if chance.random() < 0.6:
            body["anchor"] = chance.choice([0, 1_801_353_600_000, 1_801_440_000_000, T0 + 1, T0 - 1, self.now, self.now + HOUR_MS, 4_102_444_800_000])
        if self.checkpoint >= 4 and chance.random() < 0.6:
            body["seats"] = chance.choice([1, 2, 3, 10_000])
        if self.checkpoint >= 5 and chance.random() < 0.6:
            body["review_ms"] = chance.choice([0, 1, HOUR_MS, DAY_MS, 3 * DAY_MS, 2_592_000_000])
        if self.checkpoint >= 6 and chance.random() < 0.4:
            body["trial_days"] = chance.choice([0, 1, 2, 7, 365])
        wrong = {"customer": self.ODD_NAMES, "plan": self.ODD_NAMES, "anchor": [-1, 4_102_444_800_001, 1.0, None, "5"]}
        wrong |= {"seats": [0, 10_001, None, "2"]} if self.checkpoint >= 4 else {}
        wrong |= {"review_ms": [-1, 2_592_000_001, None]} if self.checkpoint >= 5 else {}
        wrong |= {"trial_days": [-1, 366, None, 1.0]} if self.checkpoint >= 6 else {}
        return self.change_of(chance, "/subscriptions", {**body, **sound} if is_sound else self.spoil(chance, body, wrong))

    def read(self, chance):
        things = [f"/subscriptions/{self.number(chance, self.running)}"] * 4 + [f"/invoices/{self.number(chance, self.bills)}"] * 4
        things += [f"/customers/{self.name(chance, self.CUSTOMERS)}", f"/plans/{self.name(chance, self.PLANS)}"]
        if self.checkpoint >= 2:
            things.append(f"/meters/{self.name(chance, self.METERS)}")
        if self.checkpoint >= 5:
            things += [f"/credit-notes/{self.number(chance, self.notes)}"] * 2
        return self.read_of(chance.choice(things))

    def lists(self, chance):
        owner, number = f"/customers/{self.name(chance, self.CUSTOMERS)}", self.number(chance, self.running)
        paths = ["/customers", "/plans", f"{owner}/subscriptions", *[f"{owner}/invoices"] * 3, *[f"/subscriptions/{number}/invoices"] * 3]
        if self.checkpoint >= 2:
            paths.append("/meters")
        if self.checkpoint >= 4:
            paths += [f"/subscriptions/{number}/changes"] * 2
        if self.checkpoint >= 5:
            paths += [f"/invoices/{self.number(chance, self.bills)}/credit-notes"] * 2
        limit = chance.choice([None, None, "1", "2", "3", "200", "0", "201", "x"])
        return self.read_of(chance.choice(paths), limit=limit, after=chance.choice([None, "NEXT", "NEXT"]))

    def ends_until(self, time):
        periods = [period for period in self.running.values() if period]
        return sum(max(0, time - period["end"]) // max(DAY_MS, period["end"] - period["start"]) + (time >= period["end"]) for period in periods)

    def clock(self, chance):
        self.moments = {at: path for at, path in self.moments.items() if at > self.now - 2}
        path = None
        if self.moments and chance.random() < 0.6:
            # A mistake of one millisecond shows only at the moment itself.
            at = chance.choice(sorted(self.moments)[:3])
            path, to = self.moments[at], at + chance.choice([-1, 0, 0, 1])
        elif chance.random() < 0.12:
            to = self.now - chance.choice([1, HOUR_MS, DAY_MS, 40 * DAY_MS])  # Time itself never runs backwards.
        else:
            to = self.now + chance.choice([1, 1000, HOUR_MS, 6 * HOUR_MS, DAY_MS, DAY_MS, 3 * DAY_MS, 10 * DAY_MS, 31 * DAY_MS])
        if self.ends_until(to) > self.MOST_ENDS:
            to = self.now + HOUR_MS
        is_back, self.now = to < self.now, max(0, to)
        step = {"clock": {"set_ms": self.now}}
        if is_back:
            # Whether a period that has just ended is invoiced before anybody asks is open, and the current time depends on it. So somebody asks.
            self.queue.append(step)
            return self.read_of("/customers", limit="1")
        if path:
            self.queue.append(self.read_of(path))
            if path.startswith("/subscriptions"):
                self.queue.append(self.read_of(f"{path}/invoices", limit="200"))
        return step

    def again(self, chance):
        """An earlier body once more, perhaps with its members in another order or with a small difference."""
        if not self.sent:
            return self.subscribe(chance)
        path, body = chance.choice(self.sent[-25:])
        if isinstance(body, dict):
            body = dict(chance.sample(list(body.items()), len(body)))
            if chance.random() < 0.15:
                body["extra"] = chance.choice([1, 1.0, None])
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 12)}"}}}

    def odd(self, chance):
        number = self.number(chance, self.running, 0)
        paths = ["/customers", "/plans", "/subscriptions"]
        if self.checkpoint >= 2:
            paths += ["/meters", f"/subscriptions/{number}/usage"]
        if self.checkpoint >= 4:
            paths.append(f"/subscriptions/{number}/changes")
        if self.checkpoint >= 5:
            paths += [f"/invoices/{self.number(chance, self.bills)}/{what}" for what in ("lines", "finalize", "pay", "void", "credit-notes")]
        if self.checkpoint >= 6:
            paths += [f"/subscriptions/{number}/{what}" for what in ("cancel", "pause", "resume", "reactivate")]
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": chance.choice(paths), "options": {"content": content}},
            {"method": "POST", "path": chance.choice(paths), "options": {"content": content}},
            {"method": "DELETE", "path": chance.choice(paths), "options": {}},
            {"method": "POST", "path": "/customers/acme", "options": {"json": {}}},
            {"method": "GET", "path": chance.choice(["/nothing", "/customers/acme/nothing"]), "options": {}},
        ])

    # Usage

    def an_event(self, chance, number):
        known = [event for (owner, _), event in self.events.items() if owner == str(number)]
        if known and chance.random() < 0.2:
            # The same event again, or one that differs in one thing.
            event = dict(chance.choice(known[-12:]))
            if chance.random() < 0.4:
                event |= chance.choice([{"value": 3}, {"timestamp": event["timestamp"] + 1}, {"meter": "m2"}])
            return event
        period = self.running.get(number) or {"start": self.now, "end": self.now}
        moments = [self.now] * 6 + [self.now - 1, self.now + 1, period["start"], period["start"], period["start"] - 1, period["end"] - 1, 0]
        meter = self.name(chance, self.METERS)
        is_text = meter == "m3" if chance.random() < 0.95 else meter != "m3"
        value = chance.choice(["a", "b", "c", "\u00fc", "x" * 64]) if is_text else chance.choice([0, 1, 2, 4, 5, 9, 10, 11, 95, 1000, 10**9])
        return {"id": f"e{chance.randint(1, 60)}", "meter": meter, "timestamp": max(0, chance.choice(moments)), "value": value}

    def usage(self, chance):
        number = self.number(chance, self.running)
        events = [self.an_event(chance, number) for _ in range(chance.choice([1, 1, 2, 3, 5]))]
        if chance.random() < 0.06:
            wrong = {"id": self.ODD_NAMES, "meter": self.ODD_NAMES, "timestamp": [-1, 1.0, "5", None], "value": [-1, 10**9 + 1, 1.5, "", "x" * 65, None, True]}
            self.spoil(chance, chance.choice(events), wrong, 1)
        body = {"events": events if chance.random() < 0.97 else chance.choice([None, [], {}, [5], events * 101])}
        return self.change_of(chance, f"/subscriptions/{number}/usage", body)

    def flood(self, chance):
        """As much as a period can take, in requests that need several commits, and a little more."""
        number, name = self.number(chance, self.running, 0), chance.randint(1, 999)
        events = [{"id": f"f{name}-{place}", "meter": "m1", "timestamp": self.now, "value": 10**9} for place in range(100)]
        more = [{**events[0], "id": f"f{name}-more-{value}", "value": value} for value in (1, 0)]
        path = f"/subscriptions/{number}/usage"
        self.queue += [self.change_of(chance, path, {"events": more}), self.read_of(path)]
        return self.change_of(chance, path, {"events": events})

    def used(self, chance):
        number = self.number(chance, self.running)
        latest = (self.running.get(number) or {}).get("index", 3)
        period = chance.choice([None, None, None, latest, max(1, latest - 1), 1, latest + 1, 0, "x", "01"])
        return self.read_of(f"/subscriptions/{number}/usage", period=period)

    def event(self, chance):
        number, name = chance.choice(list(self.events)) if self.events and chance.random() < 0.85 else (self.number(chance, self.running), "e61")
        return self.read_of(f"/subscriptions/{number}/events/{name}")

    def quote(self, chance):
        quantities = {meter: chance.choice(self.QUANTITIES) for meter in chance.sample(self.METERS[:3], chance.randint(1, 3))}
        body = {"quantities": quantities}
        if self.checkpoint >= 4 and chance.random() < 0.4:
            body["seats"] = chance.choice([1, 2, 10_000])
        wrong = {"quantities": [None, [], {"nobody": 1}, {"m1": -1}, {"m1": 10**11 + 1}, {"m1": "1"}]}
        wrong |= {"seats": [0, 10_001, None]} if self.checkpoint >= 4 else {}
        return self.change_of(chance, f"/plans/{self.name(chance, self.PLANS)}/quote", self.spoil(chance, body, wrong, 0.1))

    # Terms, invoices and interruptions

    def change(self, chance):
        body = {}
        if chance.random() < 0.6:
            body["plan"] = self.name(chance, self.PLANS)
        if chance.random() < 0.7:
            body["seats"] = chance.choice([1, 2, 3, 4, 10_000])
        body = self.spoil(chance, body, {"plan": self.ODD_NAMES, "seats": [0, 10_001, None, 1.0]}, 0.08)
        return self.change_of(chance, f"/subscriptions/{self.number(chance, self.running)}/changes", body)

    def many_changes(self, chance):
        running = [number for number, period in self.running.items() if period]
        path = f"/subscriptions/{chance.choice(running or [1])}/changes"
        self.queue += [self.change_of(chance, path, {"seats": 5 + place % 2}) for place in range(21)]
        return self.read_of(path)

    def bill(self, chance, *statuses):
        """An invoice, mostly one of these statuses."""
        fitting = [number for number, one in self.bills.items() if one["status"] in statuses]
        return chance.choice(fitting[-8:]) if fitting and chance.random() < 0.8 else self.number(chance, self.bills)

    def on_invoice(self, chance):
        what = chance.choice(["lines", "lines", "finalize", "pay", "void"])
        number, body = self.bill(chance, "draft" if what in ("lines", "finalize") else "open"), {}
        if what == "lines":
            total = self.bills.get(number, {}).get("total", 0)
            body = {"description": "Setup", "amount": chance.choice([1, 500, 10**12, -1, -(10**12), -total, -total - 1, 1 - total])}
            self.spoil(chance, body, {"description": ["", "x" * 201, 5], "amount": [0, 10**12 + 1, -(10**12) - 1, 1.0, None]}, 0.1)
            if isinstance(body.get("amount"), int) and abs(body["amount"]) > 10**12 + 1:
                body["amount"] = -1
        return self.change_of(chance, f"/invoices/{number}/{what}", body)

    def many_lines(self, chance):
        drafts = [number for number, one in self.bills.items() if one["status"] == "draft" and one["finalizes_at"] > self.now]
        if not drafts:
            return self.lists(chance)
        path = f"/invoices/{chance.choice(drafts)}"
        self.queue += [self.change_of(chance, f"{path}/lines", {"description": f"Line {place}", "amount": 1}) for place in range(51)]
        return self.read_of(path)

    def credit(self, chance):
        number = self.bill(chance, "open", "paid")
        one = self.bills.get(number, {"total": 1, "credited": 0})
        left = one["total"] - one["credited"]
        body = {"amount": chance.choice([1, max(1, left), max(1, left), left + 1, max(1, left // 2), max(1, left - 1)]), "reason": "Outage"}
        self.spoil(chance, body, {"amount": [0, -1, 2 * 10**18 + 1, 1.0, None], "reason": ["", "x" * 201, 5]}, 0.08)
        return self.change_of(chance, f"/invoices/{number}/credit-notes", body)

    def interrupt(self, chance):
        what = chance.choice(["cancel", "cancel", "pause", "pause", "resume", "resume", "reactivate", "reactivate"])
        body = {}
        if what == "cancel":
            body = self.spoil(chance, {"when": chance.choice(["now", "period_end", "period_end"])}, {"when": ["later", None, 5]}, 0.08)
        elif what == "pause" and chance.random() < 0.6:
            body = {"resume_at": self.now + chance.choice([1, HOUR_MS, DAY_MS, DAY_MS, 3 * DAY_MS, 0, -1])}
        return self.change_of(chance, f"/subscriptions/{self.number(chance, self.running)}/{what}", body)


# What can be refused at one time and accepted later: (path, body, code, how the reason goes away, whether it was carried out after all).


def without_customer(load, name):
    return ("/subscriptions", {"customer": name, "plan": "day-a"}, "customer_not_found", lambda: load.make("/customers", {"id": name, "name": name}),
            lambda: load.ask(f"/customers/{name}/subscriptions")["subscriptions"])


def without_plan(load, name):
    load.make("/customers", {"id": name, "name": name})
    return ("/subscriptions", {"customer": name, "plan": name}, "plan_not_found", lambda: load.make("/plans", {**load.plans["day-a"], "id": name}),
            lambda: load.ask(f"/customers/{name}/subscriptions")["subscriptions"])


def without_meter(load, name):
    body = {**load.plans["day-a"], "id": name, "metered": [{"meter": name, "model": "per_unit", "unit_amount": 1}]}
    return ("/plans", body, "meter_not_found", lambda: load.make("/meters", {"id": name, "name": name, "aggregation": "sum"}),
            lambda: load.exchange("GET", f"/plans/{name}").status == 200)


def same_terms(load, name):
    number = load.new_one(name, seats=3)
    path = f"/subscriptions/{number}/changes"
    return path, {"seats": 3}, "no_change", lambda: load.make(path, {"seats": 5}), lambda: load.shown("subscription", number)["seats"] != 5


def paid_as_draft(load, name):
    path = f"/invoices/{load.new_draft(name)['id']}"
    return (f"{path}/pay", {}, "invoice_not_open", lambda: load.make(f"{path}/finalize", {}, 200),
            lambda: load.ask(path)["invoice"]["status"] != "open")


def credited_as_draft(load, name):
    path = f"/invoices/{load.new_draft(name)['id']}"
    return (f"{path}/credit-notes", {"amount": 1, "reason": name}, "invoice_not_creditable", lambda: load.make(f"{path}/finalize", {}, 200),
            lambda: load.ask(path)["invoice"]["credited"])


def below_zero(load, name):
    draft = load.new_draft(name)
    path = f"/invoices/{draft['id']}"
    return (f"{path}/lines", {"description": name, "amount": -draft["total"] - 1}, "total_negative",
            lambda: load.make(f"{path}/lines", {"description": "Setup", "amount": 5000}), lambda: load.ask(path)["invoice"]["total"] != draft["total"] + 5000)


def acted(before, act, code, remedy, wanted):
    """An act on a subscription that has gone through `before`; when all is well it has the status `wanted` in the end."""

    def case(load, name):
        number = load.new_one(name)
        path = f"/subscriptions/{number}/"
        for one, body in before:
            load.make(path + one, body, 200)
        return (path + act[0], act[1], code, lambda: load.make(path + remedy[0], remedy[1], 200),
                lambda: (load.shown("subscription", number)["status"], load.shown("subscription", number)["seats"]) != (wanted, 1))

    return case


# The same for what came after checkpoint 6. A path is preceded by its method if that is not POST.


def correction_of_nothing(load, name):
    number = load.new_one(name)
    event = {"id": name, "meter": "calls", "timestamp": load.now(), "value": 1}
    return (f"/subscriptions/{number}/corrections", {"event": name, "value": 5}, "event_not_found",
            lambda: load.make(f"/subscriptions/{number}/usage", {"events": [event]}, 200),
            lambda: load.ask(f"/subscriptions/{number}/events/{name}")["event"]["corrected_at"] is not None)


def top_up_of_nobody(load, name):
    path = f"/customers/{name}/top-up"
    return (f"PUT {path}", {"threshold": 1, "amount": 100}, "customer_not_found", lambda: load.make("/customers", {"id": name, "name": name}),
            lambda: load.ask(path)["top_up"] is not None)


def one_grant_too_many(load, name):
    load.make("/customers", {"id": name, "name": name})
    path = f"/customers/{name}/credits"
    load.make(path, {"amount": 1, "expires_at": load.now() + HOUR_MS})
    for _ in range(19):
        load.make(path, {"amount": 1})
    return path, {"amount": 7}, "too_many_grants", lambda: load.later(HOUR_MS, name), lambda: load.ask(path)["balance"] != 19


def with_coupon(load, name):
    """A subscription, a coupon that is not attached to it, and the path of those that are."""
    path = f"/subscriptions/{load.new_one(name)}/coupons"
    load.make("/coupons", {"id": name, "kind": "percent", "percent_bps": 1000})
    return path


def without_coupon(load, name):
    path = f"/subscriptions/{load.new_one(name)}/coupons"
    return (path, {"coupon": name}, "coupon_not_found", lambda: load.make("/coupons", {"id": name, "kind": "percent", "percent_bps": 1000}),
            lambda: load.ask(path)["coupons"])


def attached_twice(load, name):
    path = with_coupon(load, name)
    load.make(path, {"coupon": name})
    return path, {"coupon": name}, "coupon_attached", lambda: load.put(f"{path}/{name}", method="DELETE"), lambda: load.ask(path)["coupons"]


def detached_before(load, name):
    path = with_coupon(load, name)
    return f"DELETE {path}/{name}", None, "coupon_not_attached", lambda: load.make(path, {"coupon": name}), lambda: not load.ask(path)["coupons"]


def without_tax_table(load, name):
    load.make("/customers", {"id": name, "name": name})
    table = {"rates": [{"name": "VAT", "bps": 1900}], "mode": "exclusive", "rounding": "line"}
    return (f"PUT /customers/{name}/tax-region", {"region": name}, "tax_table_not_found", lambda: load.put(f"/tax-tables/{name}", table),
            lambda: load.shown("customer", name)["tax_region"] is not None)


def attempt_too_early(load, name):
    load.make("/customers", {"id": name, "name": name})
    load.put(f"/customers/{name}/dunning", {"retry_after_ms": [HOUR_MS], "grace_ms": 60 * DAY_MS, "write_off_ms": 60 * DAY_MS})
    number = load.make("/subscriptions", {"customer": name, "plan": "day-a"})["id"]
    load.step(DAY_MS)
    path = f"/invoices/{load.ask(f'/subscriptions/{number}/invoices')['invoices'][0]['id']}"
    load.make(f"{path}/attempts", {"outcome": "failed"})
    return (f"{path}/attempts", {"outcome": "failed"}, "attempt_not_due", lambda: load.later(HOUR_MS, name),
            lambda: load.ask(path)["invoice"]["attempts"] != 1)


def one_alert_too_many(load, name):
    path, alert = f"/subscriptions/{load.new_one(name)}/alerts", {"kind": "spend", "threshold": 10**9}
    for _ in range(20):
        load.make(path, alert)
    return path, alert, "too_many_alerts", lambda: load.put(f"{path}/1", method="DELETE"), lambda: len(load.ask(path)["alerts"]) != 19


def alert_deleted_before(load, name):
    path = f"/subscriptions/{load.new_one(name)}/alerts"
    return (f"DELETE {path}/1", None, "alert_not_found", lambda: load.make(path, {"kind": "spend", "threshold": 10**9}),
            lambda: not load.ask(path)["alerts"])


def cap_without_meter(load, name):
    path = f"/subscriptions/{load.new_one(name)}/caps"
    return (f"PUT {path}", {"usage": {name: 5}}, "meter_not_found", lambda: load.make("/meters", {"id": name, "name": name, "aggregation": "sum"}),
            lambda: load.ask(path)["caps"]["usage"])


def correction_above_cap(load, name):
    path = f"/subscriptions/{load.new_one(name)}"
    load.put(f"{path}/caps", {"usage": {"calls": 5}})
    load.make(f"{path}/usage", {"events": [{"id": name, "meter": "calls", "timestamp": load.now(), "value": 5}]}, 200)
    return (f"{path}/corrections", {"event": name, "value": 9}, "cap_exceeded", lambda: load.put(f"{path}/caps", {}),
            lambda: load.ask(f"{path}/events/{name}")["event"]["corrected_at"] is not None)


def own_plan(load, name, **customer):
    """A customer and a plan that nobody else uses."""
    load.make("/customers", {"id": name, "name": name, **customer})
    load.make("/plans", {"id": name, "name": name, "amount": 1000, "interval": DAILY})
    return f"/plans/{name}"


def without_currency(load, name):
    plan = own_plan(load, name, currency="eur")
    return ("/subscriptions", {"customer": name, "plan": name}, "currency_unavailable",
            lambda: load.make(f"{plan}/versions", {"amount": 1000, "prices": {"eur": {"amount": 900}}}),
            lambda: load.ask(f"/customers/{name}/subscriptions")["subscriptions"])


def migration_deleted_before(load, name):
    plan = own_plan(load, name)
    load.make(f"{plan}/versions", {"amount": 1200})
    return (f"DELETE {plan}/migrations/1", None, "migration_not_found", lambda: load.make(f"{plan}/migrations", {"to": 2}),
            lambda: not load.ask(f"{plan}/migrations")["migrations"])


def family(load, name):
    """The paths of a parent that collects and of its child."""
    parent, child = f"/customers/{name}", f"/customers/{name}-child"
    for path in (parent, child):
        load.make("/customers", {"id": path.rsplit("/", 1)[1], "name": name})
    load.put(f"{parent}/consolidation", {"interval": DAILY})
    load.put(f"{child}/parent", {"parent": name})
    return parent, child


def parent_that_does_not_collect(load, name):
    child = f"/customers/{name}-child"
    for one in (name, f"{name}-child"):
        load.make("/customers", {"id": one, "name": name})
    return (f"PUT {child}/parent", {"parent": name}, "not_consolidating", lambda: load.put(f"/customers/{name}/consolidation", {"interval": DAILY}),
            lambda: load.ask(child)["customer"]["parent"] is not None)


def parent_with_children(load, name):
    parent, child = family(load, name)
    return (f"DELETE {parent}/consolidation", None, "has_children", lambda: load.put(f"{child}/parent", method="DELETE"),
            lambda: load.ask(parent)["customer"]["consolidation"] is None)


def child_that_collects(load, name):
    _, child = family(load, name)
    return (f"PUT {child}/consolidation", {"interval": DAILY}, "hierarchy_too_deep", lambda: load.put(f"{child}/parent", method="DELETE"),
            lambda: load.ask(child)["customer"]["consolidation"] is not None)


def rerated_before_the_end(load, name):
    """A field that is invalid only until the first period has been invoiced. The price is corrected then, so that it would make a credit note."""
    plan = own_plan(load, name)
    path = f"/subscriptions/{load.make('/subscriptions', {'customer': name, 'plan': name})['id']}"

    def remedy():
        load.later(DAY_MS, name)
        load.make(f"{plan}/versions/1/corrections", {"amount": 500})

    return f"{path}/rerate", {"from": 1, "to": 1}, "invalid_request", remedy, lambda: load.ask(f"{path}/invoices")["invoices"][0]["credited"]


def rerates_of_no_version(load, name):
    plan = own_plan(load, name)
    # No other request of this part makes such a job.
    return (f"{plan}/rerates", {"version": 2, "from": 0, "to": DAY_MS}, "invalid_request", lambda: load.make(f"{plan}/versions", {"amount": 1200}),
            lambda: load.exchange("GET", "/rerates/1").status == 200)


def export_of_the_future(load, name):
    return ("/exports", {"from": 0, "to": load.now() + HOUR_MS}, "invalid_request", lambda: load.later(HOUR_MS, name),
            lambda: load.exchange("GET", "/exports/1").status == 200)


CONTRACT = {"periods": 1, "years": [{"commitment": 0}]}


def contract_while_paused(load, name):
    path = f"/subscriptions/{load.new_one(name)}"
    load.make(f"{path}/pause", {}, 200)
    return (f"{path}/contracts", CONTRACT, "subscription_inactive", lambda: load.make(f"{path}/resume", {}, 200),
            lambda: load.ask(f"{path}/contracts")["contracts"])


def paused_under_contract(load, name):
    number = load.new_one(name)
    load.make(f"/subscriptions/{number}/contracts", CONTRACT)
    return (f"/subscriptions/{number}/pause", {}, "contract_running", lambda: load.later(2 * DAY_MS, name),
            lambda: load.shown("subscription", number)["status"] != "active")


def phase_without_plan(load, name):
    path = f"/subscriptions/{load.new_one(name)}/phases"
    return (f"PUT {path}", {"phases": [{"plan": name, "periods": 1}]}, "plan_not_found", lambda: load.make("/plans", {**load.plans["day-a"], "id": name}),
            lambda: load.ask(path)["schedule"] is not None)


def phases_before_the_end(load, name):
    path = f"/subscriptions/{load.new_one(name)}"
    load.make(f"{path}/cancel", {"when": "period_end"}, 200)
    return (f"PUT {path}/phases", {"phases": [{"plan": "day-b", "periods": 1}]}, "cancel_scheduled", lambda: load.make(f"{path}/reactivate", {}, 200),
            lambda: load.ask(f"{path}/phases")["schedule"] is not None)


LATEST = 12  # As many refusals as the part sends: of a later checkpoint its latest ones.
PAUSE, RESUME, REACTIVATE = ("pause", {}), ("resume", {}), ("reactivate", {})
CANCEL, CANCEL_LATER = ("cancel", {"when": "now"}), ("cancel", {"when": "period_end"})
# (from which checkpoint on, the case)
REFUSALS = [
    (1, without_customer), (1, without_plan), (3, without_meter), (4, same_terms), (5, paid_as_draft), (5, credited_as_draft), (5, below_zero),
    (6, acted([], RESUME, "subscription_not_paused", PAUSE, "paused")),
    (6, acted([], REACTIVATE, "subscription_not_canceled", CANCEL, "canceled")),
    (6, acted([PAUSE], ("changes", {"seats": 9}), "subscription_inactive", RESUME, "active")),
    (6, acted([CANCEL_LATER], PAUSE, "cancel_scheduled", REACTIVATE, "active")),
    (6, acted([CANCEL], CANCEL, "subscription_canceled", REACTIVATE, "active")),
    (7, correction_of_nothing), (8, top_up_of_nobody), (8, one_grant_too_many), (9, without_coupon), (9, attached_twice), (9, detached_before),
    (10, without_tax_table), (11, attempt_too_early), (13, one_alert_too_many), (13, alert_deleted_before), (13, cap_without_meter),
    (13, correction_above_cap), (14, without_currency), (14, migration_deleted_before), (15, parent_that_does_not_collect),
    (15, parent_with_children), (15, child_that_collects), (17, rerated_before_the_end), (17, rerates_of_no_version), (18, export_of_the_future),
    (19, contract_while_paused), (19, paused_under_contract), (20, phase_without_plan), (20, phases_before_the_end),
]


class Journey(BaseJourney):
    """Every subscription has a model that goes along with it through all versions. What was billed is compared with what was shown before, what is
    billed later with the model."""

    # More of each than fit one commit of 64 keys, of most also more than one read of 256.
    CUSTOMERS, SUBSCRIPTIONS, MANY = 270, 330, 70
    BIG = 90  # Subscriptions of the first customer.
    # What a member that a version adds has to be on a plan from before.
    PLAN_MEMBERS = {3: {"metered": []}, 4: {"seat_amount": 0}}

    def __init__(self, server):
        super().__init__(server)
        self.now = T0
        self.started = None  # The process that the clock was set for.
        self.waking = threading.Lock()
        self.lists = {}  # "customers", "plans", "meters" -> as last seen, in order
        self.plans, self.meters = {}, {}
        self.models = {}  # subscription -> its model
        self.bills = {}  # invoice -> as last seen
        self.acts = defaultdict(list)  # invoice -> what was done with it, as the model takes it
        self.bound = []  # (path, key, body, status, answer)
        self.events = {}  # (subscription, id) -> event as it is shown
        self.refused = []  # (subscription, event) that came too late
        self.late = []  # Customers whose subscription was refused before they were there.
        self.made = []  # What `meanwhile` was told: (kind, request, answer)
        self.payable = []
        self.numbers = 0
        self.used = 0  # The last version that `use` was called for.
        self.starts = 0  # How many versions have been used.

    # Requests and time

    def wake(self):
        """The platform's clock starts again with every version. For the service it was never away."""
        with self.waking:
            if self.started is not self.server.process:
                self.started = self.server.process
                self.starts += 1
                self.server.clock(set_ms=self.now)

    def passes(self, by_ms=None, until=None):
        self.now = until if until is not None else self.now + by_ms
        self.server.clock(set_ms=self.now)

    def send(self, path, body, status=201, is_keyed=True):
        """A POST with a key of its own, which is remembered with its answer."""
        with self.waking:
            self.numbers += 1
            key = f"v{self.version}-{self.numbers}"
        answer = self.ask("POST", path, status, json=body, headers={"Idempotency-Key": key} if is_keyed else {})
        if is_keyed:
            self.bound.append((path, key, body, status, answer))
        return answer

    def all_of(self, path, member):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member)

    def model(self, number):
        return self.models[number].advance(self.now)

    def next_end(self):
        """The time within a week at which most periods end."""
        ends = Counter(model.advance(self.now).due() for model in self.models.values())
        return max((at for at in ends if at <= self.now + 7 * DAY_MS), key=lambda at: (ends[at], -at))

    # What clients do

    def new_customers(self, names):
        in_parallel(lambda name: self.send("/customers", {"id": name, "name": f"Customer {name}"}), names, 8)

    def new_plans(self, version, many):
        bodies = [{**body, "id": f"{body['id']}-{version}"} for body in plans_for(version)]
        bodies += [{**bodies[number % 6], "id": f"plan-{version}-{number}"} for number in range(many)]
        for answer in in_parallel(lambda body: self.send("/plans", body), bodies, 8):
            self.plans[answer["plan"]["id"]] = answer["plan"]

    def new_subscriptions(self, bodies, is_keyed=True):
        made = in_parallel(lambda body: self.send("/subscriptions", body, is_keyed=is_keyed)["subscription"], bodies, 8)
        for shown in made:
            self.models[shown["id"]] = Subscription(self.plans, self.meters, shown)
        return [shown["id"] for shown in made]

    def record(self, number, events):
        """Events that have to be taken, and count for the current period."""
        for start in range(0, len(events), 100):
            answer = self.send(f"/subscriptions/{number}/usage", {"events": events[start : start + 100]}, 200)
            expect(answer["recorded"] == len(events[start : start + 100]), "usage of", number, answer)
        model = self.model(number)
        for event in events:
            model.use(model.period["index"], event["meter"], event["value"])
            self.events[number, event["id"]] = {**event, "period": model.period["index"], "recorded_at": self.now}

    def some_events(self, number, name, count):
        """The same few users in every period, since they count once in each."""
        meters = list(METERS)
        return [{"id": f"{name}-{place}", "meter": meters[(number + place) % 4], "timestamp": self.now,
                 "value": f"user-{place % 9}" if (number + place) % 4 == 3 else 10 + 7 * place + number % 50} for place in range(count)]

    def use_all(self, numbers, name, count=3):
        in_parallel(lambda number: self.record(number, self.some_events(number, f"{name}-{self.version}", count)), numbers, 8)

    def change(self, number, **body):
        answer = self.send(f"/subscriptions/{number}/changes", body)
        wanted = self.model(number).change(self.now, **body)
        has(answer, {"change": wanted, "subscription": self.models[number].shown(self.version)}, f"change of {number}")

    def on_invoice(self, number, name, body=None, is_keyed=True):
        answer = self.send(f"/invoices/{number}/{name}", body or {}, 201 if name in ("lines", "credit-notes") else 200, is_keyed)
        self.acts[number].append((self.now, name, body))
        self.bills[number] = answer["invoice"]
        return answer

    def on_schedule(self, interval, first, last):
        """Running subscriptions that are billed at such an interval, among those with these numbers."""
        return [number for number, model in sorted(self.models.items())
                if first <= number <= last and self.plans[model.terms[0]]["interval"] == interval and self.model(number).is_running()]

    def with_status(self, *statuses):
        return [number for number, bill in sorted(self.bills.items()) if bill.get("status") in statuses]

    def worth(self, least, numbers):
        """The last of these invoices of which so much can be credited."""
        return max(number for number in numbers if self.bills[number]["total"] - self.bills[number]["credited"] >= least)

    # What is done with each version

    def use(self, version):
        self.version = version
        self.wake()
        # The first version that is used does all that could be done with those before it as well.
        for step in range(self.used + 1, version + 1):
            getattr(self, f"use_{step}")()
        self.used = version
        self.look()
        self.leave_open()

    def use_1(self):
        self.new_customers([f"c-{number}" for number in range(self.CUSTOMERS)])
        self.new_plans(1, self.MANY)
        # Few by day, so that somebody has many invoices and all together not too many. Every third has the default anchor: their periods end together.
        plans = ["day-a-1", *["week-a-1", "week-b-1"] * 5, *["month-a-1", "month-b-1"] * 8]
        bodies = [{"customer": f"c-{max(0, number - self.BIG) % self.CUSTOMERS}", "plan": plans[number % len(plans)],
                   **({"anchor": T0 + (number * 7919 % 30_000) * 60_000} if number % 3 else {})} for number in range(self.SUBSCRIPTIONS)]
        self.new_subscriptions(bodies)
        for _ in range(8):
            self.passes(5 * DAY_MS)
            self.ask("GET", "/subscriptions/1")

    def use_2(self):
        for name, aggregation in [*METERS.items(), *((f"meter-{number}", "sum") for number in range(self.MANY))]:
            self.meters[name] = self.send("/meters", {"id": name, "name": name, "aggregation": aggregation})["meter"]
        self.new_subscriptions([{"customer": f"c-{number}", "plan": "week-a-1"} for number in range(10)])
        daily, weekly = self.on_schedule(DAILY, 1, 330), self.on_schedule(WEEKLY, 1, 400)
        self.record(daily[0], self.some_events(0, "many", 270))
        self.use_all([*daily[1:], *weekly[:80]], "first")
        self.passes(DAY_MS)
        # Stamped in the period before and too late now; the same users once more.
        event = {"id": "late", "meter": "calls", "timestamp": self.now - DAY_MS, "value": 5}
        answer = self.send(f"/subscriptions/{daily[0]}/usage", {"events": [event]}, 200)
        has(answer["results"][0], {"status": "rejected", "code": "period_closed"}, "a late event")
        self.refused.append((daily[0], event))
        self.use_all([*daily, *weekly[:80]], "second")

    def use_3(self):
        self.new_plans(3, self.MANY)
        plans = ["day-a-3", "day-b-3", "week-b-3", "month-a-3"]
        mine = self.new_subscriptions([{"customer": f"c-{number}", "plan": plans[number % 4]} for number in range(80)])
        self.use_all(mine, "third", 6)
        self.passes(DAY_MS)
        self.use_all([*mine, *self.on_schedule(WEEKLY, 1, 330)[:20]], "fourth", 6)

    def use_4(self):
        self.new_plans(4, 0)
        daily, weekly = self.on_schedule(DAILY, 1, 330), self.on_schedule(WEEKLY, 1, 330)
        mine = self.new_subscriptions([{"customer": f"c-{number}", "plan": f"{plan}-4", "seats": 1 + number}
                                       for number, plan in enumerate(["day-b", "week-b", "month-a"] * 10)])
        self.use_all([*mine, *weekly[:80]], "fifth", 6)
        in_parallel(lambda number: self.change(number, seats=2 + number % 7), weekly[:80], 8)
        # The usage of these from before is charged by what they change to.
        in_parallel(lambda number: self.change(number, plan="week-b-3"), weekly[:20], 8)
        for _ in range(3):
            for seats in range(14):
                self.change(daily[0], seats=100 + seats)
            self.passes(DAY_MS)
        self.change(daily[1], plan="day-b-4", seats=3)
        self.change(mine[0], seats=77)
        self.use_all(mine, "sixth", 6)

    def use_5(self):
        hours = [1, 30, 500, 700]
        self.new_subscriptions([{"customer": f"c-{number}", "plan": "day-b-4" if number % 4 else "week-b-4", "seats": 1 + number % 5,
                                 "review_ms": hours[number % 4] * HOUR_MS} for number in range(80)])
        for _ in range(2):
            self.use_all([number for number, model in sorted(self.models.items()) if model.review_ms], f"day-{self.now}")
            self.passes(DAY_MS)
        self.look()
        drafts, due = self.with_status("draft"), self.with_status("open")
        in_parallel(lambda number: self.on_invoice(number, "lines", {"description": f"Setup {number}", "amount": 100 + number}), drafts[:20], 8)
        for number in drafts[:5]:
            self.on_invoice(number, "finalize")
        in_parallel(lambda number: self.on_invoice(number, "pay"), due[:70], 8)
        in_parallel(lambda number: self.on_invoice(number, "void"), due[70:140], 8)
        in_parallel(lambda number: self.on_invoice(number, "credit-notes", {"amount": max(1, self.bills[number]["total"] // 3), "reason": f"Note {number}"}),
                    due[140:215], 8)
        # Money that is given back, and one invoice with more notes than a list keeps in one document.
        self.on_invoice(self.worth(1000, due[:70]), "credit-notes", {"amount": 1000, "reason": "Refund"})
        often = self.worth(1000, due[215:])
        for number in range(40):
            self.on_invoice(often, "credit-notes", {"amount": 2, "reason": f"Part {number}"})
        for model in self.models.values():
            model.advance(self.now)

    def look(self):
        """Remember all that this version shows."""
        self.lists = {name: self.all_of(f"/{name}", name) for name in (("customers", "plans", "meters") if self.version >= 2 else ("customers", "plans"))}
        self.bills = self.read_bills()
        self.payable = self.with_status("open")[-150:]

    def read_bills(self):
        owners = sorted({model.customer for model in self.models.values()})
        found = in_parallel(lambda name: self.all_of(f"/customers/{name}/invoices", "invoices"), owners, 8)
        return {bill["id"]: bill for some in found for bill in some}

    def leave_open(self):
        """Requests of which the platform does not know that they are answered, and periods that end when nobody looks."""
        proxy = self.server.attach()
        self.ask("GET", "/plans", params={"limit": 1})
        name, plan = f"late-{self.version}", "month-a-1"
        time.sleep(0.5)
        proxy.hold_next_ack_s = 60
        try:
            answer = self.http.post("/subscriptions", json={"customer": name, "plan": plan}, timeout=3)
            expect(answer.status_code == 404, "a subscription of nobody:", answer.status_code, answer.text)
            time.sleep(0.3)
            self.new_customers([name])
            self.late.append(name)
        except httpx.TimeoutException:
            pass  # It acknowledges before it answers, so nobody was told anything.
        time.sleep(0.3)
        proxy.hold_next_ack_s = 60
        if self.version >= 5:
            self.on_invoice(self.worth(1000, self.with_status("open")), "credit-notes", {"amount": 3, "reason": "Once"}, is_keyed=False)
        else:
            self.new_subscriptions([{"customer": "c-1", "plan": plan}], is_keyed=False)
        time.sleep(0.2)
        self.passes(until=self.next_end())

    # The new version

    def first_request(self):
        if self.starts < 2 and self.version > 2:
            self.wake()  # Otherwise `check_time` does it.
        return "GET", "/customers/c-0/invoices"

    def meanwhile(self, number, before):
        self.wake()
        time.sleep(0.02)
        if number % 80 == 79:
            with self.waking:
                self.passes(HOUR_MS)
        old = [one for one in sorted(self.models) if one <= self.SUBSCRIPTIONS] or sorted(self.models)
        one, kind = old[number % len(old)], number % 7
        if kind == 4 and before >= 2:
            event = {"id": f"mean-{number}", "meter": "calls", "timestamp": self.now, "value": number}
            one = self.busy(1)[number % 4]
            answer = self.insist(f"/subscriptions/{one}/usage", {"events": [event]}, 200)
            self.made.append(("usage", (one, event), answer["results"][0]))
        elif kind == 5 and before >= 4:
            one = self.busy(2)[number // 7 % 40]
            self.insist(f"/subscriptions/{one}/changes", {"seats": 1000 + number}, 201)
            self.made.append(("change", (one, 1000 + number), None))
        elif kind == 6 and before >= 5 and self.payable:
            bill = self.payable.pop()
            self.made.append(("pay", bill, self.insist(f"/invoices/{bill}/pay", {}, 200)["invoice"]))
        elif kind in (0, 4):
            name = f"mean-{number}"
            self.made.append(("customer", name, self.insist("/customers", {"id": name, "name": name}, 201)["customer"]))
        elif kind == 1:
            body = {"customer": "c-2", "plan": next(iter(self.plans))}
            self.made.append(("subscription", body, self.insist("/subscriptions", body, 201)["subscription"]))
        elif kind == 2:
            bill = self.bills[1 + number % len(self.bills)]
            fixed = {name: bill[name] for name in ("id", "customer", "subscription", "period", "issued_at")}
            has(self.insist(f"/invoices/{bill['id']}")["invoice"], fixed, f"invoice {bill['id']}")
        else:
            model = self.models[one]
            has(self.insist(f"/subscriptions/{one}")["subscription"], {"id": one, "customer": model.customer, "created_at": model.created_at}, one)

    def busy(self, group):
        """Subscriptions that `meanwhile` uses: billed by the month, so that they stay in one period mostly."""
        numbers = [number for number in sorted(self.models) if self.plans[self.models[number].terms[0]]["interval"] == MONTHLY]
        return numbers[: 4 * group * group][4 * (group - 1) :] if group == 1 else numbers[4:44]

    def insist(self, path, body=None, status=200):
        """Ask until there is an answer, a change under one key."""
        with self.waking:
            self.numbers += 1
            key = f"mean-{self.version}-{self.numbers}"
        options = {"json": body, "headers": {"Idempotency-Key": key}} if body is not None else {}
        end = time.time() + 40
        while True:
            try:
                response = self.http.request("GET" if body is None else "POST", path, **options)
                if response.status_code < 500:
                    expect(response.status_code == status, path, response.status_code, response.text)
                    return response.json()
                facts = response.status_code
            except httpx.TransportError as error:
                facts = type(error).__name__
            expect(time.time() < end, path, "got no answer for 40 s:", facts)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("the time does not run backwards", self.check_time),
                 ("customers, plans and meters are there", lambda: self.check_lists(before)),
                 ("what clients did meanwhile is there once", self.check_meanwhile),
                 ("what was billed has not changed", self.check_bills),
                 ("subscriptions are as they were left", self.check_subscriptions),
                 ("every ended period is invoiced once, to the last unit", self.check_invoices),
                 ("requests that were not acknowledged are not carried out again", self.check_unacknowledged),
                 ("keys stay bound", self.check_keys)]
        if self.version >= 2:
            found.append(("the usage of every period is there", self.check_usage))
        if before >= 2:
            found.append(("events that are sent again are known", self.check_events))
        if self.version >= 4:
            found.append(("changes are there, and old subscriptions take new ones", self.check_changes))
        if self.version >= 5:
            found.append(("old invoices are paid, void and credited", self.check_settling))
        if self.version >= 6:
            found.append(("old subscriptions are interrupted and go on", self.check_interruptions))
        found += [("numbers and time go on", self.check_going_on), ("periods that were running end at their time", self.check_ends)]
        return found

    def check_time(self):
        """After a start the platform's clock shows the time of the first day. For the service it is not earlier than the last thing it did."""
        if self.started is not self.server.process:
            name = f"early-{self.version}"
            least = max(bill["issued_at"] for bill in self.bills.values())
            shown = self.send("/customers", {"id": name, "name": name})["customer"]
            self.late.append(name)
            self.wake()
            expect(least <= shown["created_at"] <= self.now, "it is", shown["created_at"], "after an invoice was issued at", least)

    def check_lists(self, before):
        for name, old in self.lists.items():
            now = self.all_of(f"/{name}", name)
            expect([one["id"] for one in now[: len(old)]] == [one["id"] for one in old], name, "are others or in another order")
            has(now[: len(old)], old, name)
            more = {one["id"] for one in now[len(old) :]}
            known = {answer["id"] for kind, _, answer in self.made if kind == "customer"} | set(self.late)
            expect(more <= known if name == "customers" else not more, name, "that nobody made:", sorted(more - known)[:5])
        for shown in self.all_of("/plans", "plans"):
            for version, members in self.PLAN_MEMBERS.items():
                if before < version <= self.version:
                    has(shown, members, shown["id"])

    def check_meanwhile(self):
        made, self.made = self.made, []
        for kind, asked, shown in made:
            if kind == "customer":
                has(self.ask("GET", f"/customers/{asked}")["customer"], shown, asked)
            elif kind == "subscription":
                expect(shown["id"] not in self.models, "subscription", shown["id"], "was given twice")
                self.models[shown["id"]] = Subscription(self.plans, self.meters, shown)
            elif kind == "pay":
                self.acts[asked].append((shown["paid_at"], "pay", None))
                self.bills[asked] = shown
        changed = defaultdict(set)
        for number, seats in (asked for kind, asked, _ in made if kind == "change"):
            changed[number].add(seats)
        for number, seats in changed.items():
            listed = self.all_of(f"/subscriptions/{number}/changes", "changes")[len(self.models[number].changes) :]
            expect(sorted(one["to"]["seats"] for one in listed) == sorted(seats), "changes of", number, "are", listed, "instead of", sorted(seats))
            for one in listed:
                expect(one == self.models[number].change(one["at"], seats=one["to"]["seats"]), "a change of", number, "is", one)
        for number, event in (asked for kind, asked, result in made if kind == "usage" and result["status"] == "recorded"):
            shown = self.ask("GET", f"/subscriptions/{number}/events/{event['id']}")["event"]
            has(shown, event, "event")
            self.model(number).use(shown["period"], event["meter"], event["value"])
            self.events[number, event["id"]] = shown

    def check_bills(self):
        now = self.read_bills()
        for number, old in self.bills.items():
            expect(number in now, "invoice", number, "is lost")
            if old.get("status") == "draft":
                # Its time may have come since.
                old = {name: old[name] for name in ("id", "customer", "subscription", "period", "issued_at", "lines", "total", "finalizes_at")}
            has(now[number], old, f"invoice {number}")

    def check_subscriptions(self):
        owners = sorted({model.customer for model in self.models.values()})
        found = in_parallel(lambda name: self.all_of(f"/customers/{name}/subscriptions", "subscriptions"), owners, 8)
        now = {one["id"]: one for some in found for one in some}
        expect(sorted(now) == list(range(1, len(self.models) + 1)), "there are", len(now), "subscriptions, not", len(self.models))
        for number in self.models:
            has(now[number], self.model(number).shown(self.version), f"subscription {number}")

    def check_invoices(self):
        """All of them against the model: those from before, and those of periods that ended while the versions changed."""
        self.bills, places = self.read_bills(), {}
        mine = defaultdict(list)
        for number in sorted(self.bills):
            mine[self.bills[number]["subscription"]].append(number)
        for one in self.models:
            model = self.model(one)
            expect(len(mine[one]) == len(model.invoices), "subscription", one, "has", len(mine[one]), "invoices for", len(model.invoices), "periods")
            for place, number in enumerate(mine[one]):
                has(self.bills[number], model.invoice(place, self.version, self.acts.get(number, ()), self.now), f"invoice {number}")
                places[number] = model, place
        check_order(self.bills, places, self.version)
        if self.version >= 5:
            due = Counter()
            for bill in self.bills.values():
                due[bill["customer"]] += bill["amount_due"]
            for name in ["c-0", *list(due)[1:40]]:
                has(self.ask("GET", f"/customers/{name}/invoices", params={"limit": 1}), {"amount_due": due[name]}, name)

    def check_usage(self):
        used = sorted({number for number, _ in self.events})
        wanted = [(number, period["index"]) for number in used[:120] + used[-20:] for period in self.model(number).periods[-4:]]
        # Also of those who never used anything, and from before there was usage.
        wanted += [(number, period["index"]) for number in sorted(self.models)[:20] for period in self.model(number).periods[:3]]
        found = in_parallel(lambda one: self.ask("GET", f"/subscriptions/{one[0]}/usage", params={"period": one[1]})["usage"], wanted, 8)
        for (number, index), shown in zip(wanted, found):
            has(shown, self.models[number].usage(index), f"usage of {number} in {index}")

    def check_events(self):
        known = list(self.events.items())
        for (number, name), shown in known[:: max(1, len(known) // 60)]:
            has(self.ask("GET", f"/subscriptions/{number}/events/{name}")["event"], shown, f"event {name}")
            event = {member: shown[member] for member in ("id", "meter", "timestamp", "value")}
            other = {**event, "timestamp": event["timestamp"] - 1}
            answer = self.ask("POST", f"/subscriptions/{number}/usage", 200, json={"events": [event, other]})
            has(answer["results"], [{"status": "duplicate", "code": None}, {"status": "rejected", "code": "event_conflict"}], f"event {name} again")
        for number, event in self.refused:
            answer = self.ask("POST", f"/subscriptions/{number}/usage", 200, json={"events": [event]})
            has(answer["results"][0], {"status": "rejected", "code": "period_closed"}, "an event that came too late")
        self.check_usage()

    def check_unacknowledged(self):
        for name in self.late:
            expect(self.all_of(f"/customers/{name}/subscriptions", "subscriptions") == [], "a subscription that was refused was made later for", name)

    def check_keys(self):
        for path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 60)] + self.bound[-10:]:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, key, "gives", again.status_code, again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)

    def check_changes(self):
        for number in [*sorted(self.models)[:30], *[number for number, model in self.models.items() if model.changes][:30]]:
            listed = self.all_of(f"/subscriptions/{number}/changes", "changes")
            expect(listed == self.models[number].changes, "changes of", number, "are", listed)
        weekly = self.on_schedule(WEEKLY, 1, self.SUBSCRIPTIONS)
        if "week-b-4" not in self.plans:
            self.new_plans(4, 0)
        for number in weekly[-3:] + weekly[:3]:
            self.change(number, plan="week-b-4", seats=40 + number)

    def check_settling(self):
        due = self.with_status("open")
        for number, name in ((due[0], "pay"), (due[1], "void"), (due[-1], "pay")):
            bill, answer = self.bills[number], self.on_invoice(number, name)
            has(answer["invoice"], {"status": "paid" if name == "pay" else "void", "number": bill["number"], "amount_due": 0}, name)
        number = self.worth(1000, due[2:-1])
        left = self.bills[number]["amount_due"]
        has(self.on_invoice(number, "credit-notes", {"amount": left - 1, "reason": "Most"})["invoice"], {"amount_due": 1}, "credit")
        self.ask("POST", f"/invoices/{number}/credit-notes", 409, json={"amount": 2, "reason": "Too much"})
        has(self.on_invoice(number, "credit-notes", {"amount": 1, "reason": "Rest"})["invoice"], {"status": "paid"}, "credit")
        [draft] = self.with_status("draft")[:1] or [None]
        if draft:
            self.on_invoice(draft, "lines", {"description": "More", "amount": 11})
            self.on_invoice(draft, "finalize")
        self.check_invoices()

    def check_interruptions(self):
        numbers = self.on_schedule(WEEKLY, 1, self.SUBSCRIPTIONS)[5:12]

        def act(number, name, **body):
            answer = self.send(f"/subscriptions/{number}/{name}", body, 200)
            self.model(number).act(self.now, name, **body)
            has(answer["subscription"], self.models[number].shown(self.version), f"{name} of {number}")

        act(numbers[0], "cancel", when="now")
        act(numbers[1], "cancel", when="period_end")
        act(numbers[2], "pause", resume_at=self.now + DAY_MS)
        act(numbers[3], "pause")
        self.passes(HOUR_MS)
        act(numbers[3], "resume")
        act(numbers[0], "reactivate")
        self.check_invoices()

    def check_going_on(self):
        numbers = self.new_subscriptions([{"customer": "c-3", "plan": next(iter(self.plans))}] * 8)
        expect(sorted(numbers) == list(range(len(self.models) - 7, len(self.models) + 1)), "new numbers", numbers)
        expect(all(self.models[number].created_at == self.now for number in numbers), "the time is not", self.now)

    def check_ends(self):
        """At the very moment, not a millisecond before. Usage from both versions counts together."""
        if self.version >= 2:
            if not self.meters:
                for name, aggregation in METERS.items():
                    self.meters[name] = self.send("/meters", {"id": name, "name": name, "aggregation": aggregation})["meter"]
            running = [number for number in sorted(self.models) if self.model(number).is_running()]
            self.use_all(running[:40] + running[-40:], "last", 4)
        at = self.next_end()
        if self.version >= 5:
            # A draft that is finalised when periods end that an older version has begun: drafts come first.
            self.new_subscriptions([{"customer": "c-4", "plan": "day-a-1", "anchor": self.now + 1000, "review_ms": at - self.now - 1000}] * 3)
            self.passes(1000)
        ending = [number for number in self.models if self.model(number).due() == at]
        self.passes(until=at - 1)
        for number in ending[:3]:
            has(self.ask("GET", f"/subscriptions/{number}")["subscription"], self.model(number).shown(self.version), "before its end")
        self.passes(until=at)
        for number in ending[:3]:
            has(self.ask("GET", f"/subscriptions/{number}")["subscription"], self.model(number).shown(self.version), "at its end")
        self.passes(3 * DAY_MS)
        self.check_invoices()
        self.check_subscriptions()
