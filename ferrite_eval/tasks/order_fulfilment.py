"""order_fulfilment for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade."""

import bisect
import copy
import itertools
import json
import math
import random
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import httpx
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import expect, has

LEVEL = ("on_hand", "reserved", "picked")
STATUSES = {3: ("pending", "confirmed", "cancelled"), 4: ("lapsed",), 6: ("partially_shipped", "shipped")}
ORDERS = "#orders"  # Stands where a sku does for the numbers of orders in each status. No sku has a "#".
HOUR_MS = 3_600_000
# How the kinds of requests are called in the specification.
KINDS = {
    "adjust": "`POST /stock/adjustments` for a product of which there is plenty",
    "product": "`POST /products`, then its first adjustment; counted as one",
    "stock": "`GET /products/{sku}/stock`",
    "availability": "`GET /availability` for 6 to 14 products",
    "shelf": "`GET /warehouses/{code}/stock`, the first page",
    "list_adjustments": "`GET /products/{sku}/adjustments`, the first page",
    "order": "`POST /orders` with 1 to 4 lines",
    "settle": "`POST /orders`, then its confirmation, its cancellation or both; counted as one",
    "scramble": "`POST /orders` for one of the last units of a product, which is often refused; then a new delivery, or the order's confirmation or "
                "cancellation; counted as one",
    "hold": "`POST /orders` with `hold_ms`, and for some its extension or confirmation; counted as one",
    "tick": "the clock goes on by 7 seconds, and holds end",
    "ship": "`POST /orders`, its confirmation, its shipments and their way out; counted as one",
    "show": "`GET /orders/{id}`, any order",
    "list_orders": "`GET /orders`, the first page: all, by `customer` or by `status`",
    "list_shipments": "`GET /shipments` by `warehouse` and `status`, the first page",
    "counts": "`GET /orders/counts`",
}
# The same where a kind is asked for before all of that is there: {kind: (first checkpoint at which the text above is right, the text before that)}.
EARLY_KINDS = {
    "scramble": (3, "`POST /orders` for one of the last units of a product, which is often refused; then a new delivery; counted as one"),
    "list_orders": (3, "`GET /orders`, the first page: all, or by `customer`"),
}


def fields_of(checkpoint):
    """The members of a level of stock, besides `available`."""
    return LEVEL[: 1 if checkpoint < 2 else 2 if checkpoint < 6 else 3]


def statuses_of(checkpoint):
    """The statuses that an order can have."""
    return [status for since, names in STATUSES.items() if since <= checkpoint for status in names]


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def available(level):
    return level["on_hand"] - level.get("reserved", 0) - level.get("picked", 0)


def allocated(order):
    """(sku, warehouse, quantity) of everything that is set aside for an order."""
    for line in order["lines"]:
        for part in line.get("allocations", [{"warehouse": order["warehouse"], "quantity": line["quantity"]}]):
            yield line["sku"], part["warehouse"], part["quantity"]


class OneOf:
    """Equal to each of these statuses: `Load.answer` compares with one."""

    def __init__(self, *statuses):
        self.statuses = statuses

    def __eq__(self, other):
        return other in self.statuses

    __hash__ = None


def in_common(old, new):
    """`old` without the members that `new` lacks."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {name: in_common(value, new[name]) for name, value in old.items() if name in new}
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return list(map(in_common, old, new))
    return old


def merged(old, new):
    """`new`, and what only `old` tells."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **{name: merged(old.get(name), value) for name, value in new.items()}}
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return list(map(merged, old, new))
    return new


def fail_again(faults, seed):
    """The SDK sends a call that fails once more, by itself. So of the acknowledgements that the harness refuses, 5 of 100, the application misses 1 in
    400, and it hardly ever learns that a commit has failed. With this, a refused acknowledgement stays refused for five deliveries of the request, in
    which others go on. And every other commit whose first answer did not come fails for good: then nobody knows whether that has happened."""
    decide, chance, again = faults.decide, random.Random(seed), Counter()
    # In the part `lost` the harness itself sees to it that lost replies stay lost.
    commits = 0 if getattr(faults, "stubborn", 0) else 0.5

    def decision(op, body=b""):
        if again[op]:
            again[op] -= 1
            faults.done[f"refuse {op} again"] += 1
            return "refuse"
        verdict = decide(op, body)
        if verdict == "refuse" and op == "q.ack":
            again[op] = 9
        elif verdict in ("refuse", "lose") and op == "a.commit_n_if" and chance.random() < commits:
            again[op] = 1
        return verdict

    faults.decide = decision


class Silence:
    """Stands where the harness has its faults: no acknowledgement gets through until it is `over`."""

    stall_s = 0

    def __init__(self):
        self.met, self.over = threading.Event(), threading.Event()

    def decide(self, op, body=b""):
        if op != "q.ack" or self.over.is_set():
            return None
        self.met.set()
        return "refuse"


class Death:
    """Stands there too: all instances die between two calls of the program. That is after it has written `after` times, or before the reply goes out if it
    writes less often. The next call does not happen any more, also if it would write more."""

    stall_s = 0
    WRITES = ("a.commit", "s.put", "s.add", "s.delete", "l.append")

    def __init__(self, server, after):
        self.server, self.after, self.written, self.done = server, after, 0, False

    def decide(self, op, body=b""):
        if self.done or "poll" in op:
            return None
        if self.written >= self.after or self.written and op.startswith("q."):
            self.done = True
            self.server.kill()
            return "refuse"
        self.written += op.startswith(self.WRITES)
        return None


class Tries:
    """Counts how often each thread has sent a request. If a refusal was not the first answer, an earlier sending may still have taken effect: it got a
    5xx, or none, so nobody knows."""

    def __init__(self, http):
        self.mine, self.request = threading.local(), http.request
        http.request = self.count

    def count(self, *arguments, **options):
        self.mine.number = getattr(self.mine, "number", 0) + 1
        return self.request(*arguments, **options)

    def begin(self):
        self.mine.number = 0

    def was_first(self):
        return self.mine.number <= 1


class Sent:
    """When a change was sent first, and when it was confirmed: never, if its outcome stayed unknown."""

    def __init__(self, sent=math.inf, answered=math.inf):
        self.sent, self.answered = sent, answered


class Timeline:
    """What was changed and when, so that a read can be judged.

    A change took effect at some moment between its sending and its answer. So a read has to show all that was confirmed before it was sent, nothing
    that was sent after its answer, and of what was under way meanwhile any part, but each change as a whole: one selection of these changes has to
    explain everything that the read shows."""

    MOST_STEPS = 200_000

    def __init__(self):
        self.changes = defaultdict(list)  # sku -> [(sent, answered, {(sku, place, field): how much more}, number in the sku's list or None)]
        self.undecided = 0

    def add(self, when, effects, number=None):
        effects = {cell: amount for cell, amount in effects.items() if amount}
        change = (when.sent, when.answered, effects, number)
        for sku in {cell[0] for cell in effects}:
            self.changes[sku].append(change)

    def ready(self):
        """Sort the changes and add them up, for reads to be judged quickly."""
        self.by_answer, self.sums, self.longest = {}, {}, {}
        for sku, changes in self.changes.items():
            changes.sort(key=lambda change: change[0])
            self.longest[sku] = max((c[1] - c[0] for c in changes if c[1] < math.inf), default=0)
            confirmed = sorted((c for c in changes if c[1] < math.inf), key=lambda change: change[1])
            total, sums = Counter(), [{}]
            for change in confirmed:
                for cell, amount in change[2].items():
                    if cell[0] == sku:
                        total[cell] += amount
                sums.append(dict(total))
            self.by_answer[sku], self.sums[sku] = [change[1] for change in confirmed], sums
        self.total = Counter()  # What it all comes to.
        for sku, changes in self.changes.items():
            for change in changes:
                self.total.update({cell: amount for cell, amount in change[2].items() if cell[0] == sku})
        self.never = {sku: [c for c in changes if c[1] == math.inf] for sku, changes in self.changes.items()}
        self.sent = {sku: [change[0] for change in changes] for sku, changes in self.changes.items()}

    def under_way(self, sku, sent, answered):
        changes, place = self.changes.get(sku, []), bisect.bisect_right(self.sent.get(sku, []), answered)
        while place and changes[place - 1][0] >= sent - self.longest[sku]:
            place -= 1
            if sent <= changes[place][1] < math.inf:
                yield changes[place]
        yield from (change for change in self.never.get(sku, []) if change[0] <= answered)

    def explains(self, sent, answered, parts, numbers=None):
        """Whether what was shown was true at one moment. `parts` is [(sku, place or None for all of them, {field: value})], and `numbers` tells of a
        sku which of its numbered changes had happened: those up to that number."""
        numbers = numbers or {}
        wanted, reading = [], defaultdict(list)  # What is left to explain, and which places of it a cell counts for.
        for sku, place, shown in parts:
            for field, value in shown.items():
                cells = [(name, 1 if name == "on_hand" else -1) for name in LEVEL] if field == "available" else [(field, 1)]
                for name, sign in cells:
                    reading[sku].append((place, name, sign, len(wanted)))
                wanted.append(value)

        def share(effects):
            """What a change does to the numbers shown."""
            found = Counter()
            for (sku, place, field), amount in effects.items():
                for where, name, sign, number in reading.get(sku, ()):
                    if name == field and where in (None, place):
                        found[number] += sign * amount
            return {number: amount for number, amount in found.items() if amount}

        open_changes = {}
        for sku in reading:
            done = bisect.bisect_left(self.by_answer.get(sku, []), sent)
            for number, amount in share(self.sums[sku][done] if done else {}).items():
                wanted[number] -= amount
            open_changes |= {id(change): change for change in self.under_way(sku, sent, answered)}
        choices = []
        for change in open_changes.values():
            effects, own = share(change[2]), change[3]
            if own and own[0] in numbers:
                if own[1] <= numbers[own[0]]:
                    for number, amount in effects.items():
                        wanted[number] -= amount
            elif effects:
                choices.append(effects)
        return self.choose(wanted, choices)

    def choose(self, wanted, choices):
        """Whether some of the choices add up to what is wanted."""
        choices.sort(key=min)
        last = {}  # number -> the last choice that changes it
        for place, effects in enumerate(choices):
            last |= dict.fromkeys(effects, place)
        if any(value and number not in last for number, value in enumerate(wanted)):
            return False
        ending = defaultdict(list)
        for number, place in last.items():
            ending[place].append(number)
        states = {tuple(wanted)}
        for place, effects in enumerate(choices):
            more = set()
            for state in states:
                taken = list(state)
                for number, amount in effects.items():
                    taken[number] -= amount
                more.add(tuple(taken))
            states = {state for state in states | more if not any(state[number] for number in ending[place])}
            if len(states) > self.MOST_STEPS:
                self.undecided += 1
                return True
        return bool(states)


class Case:
    """A request that is refused with `code`. `undo` takes the reason away, and `nothing_happened` says whether the refusal still holds."""

    def __init__(self, path, body, code, undo, nothing_happened, method="POST", headers=None):
        self.method, self.path, self.body, self.code, self.headers = method, path, body, code, headers or {}
        self.undo, self.nothing_happened = undo, nothing_happened


class Refusable:
    """One request of each kind that can be refused for a reason that goes away, in a world of its own."""

    # kind -> the checkpoint from which on there is such a request
    KINDS = {"storefront": 16, "transfer": 16, "amendment": 14, "count": 13, "receipt": 12, "coupon": 11, "price_list": 11, "lot": 10, "bundle": 9,
             "give_back": 8, "beside_queue": 7, "cancel": 6, "order": 2, "adjustment": 1}
    LATER_MS = 1_900_000_000_000

    def __init__(self, load, name):
        self.load, self.name = load, name

    def do(self, path, body=None, status=201):
        return self.load.answer("POST", path, status, json=body or {}, headers={"Idempotency-Key": self.load.key()})

    def get(self, path, status=200, **headers):
        return self.load.answer("GET", path, status, headers=headers)

    def product(self, units=0, **more):
        sku = f"none-{self.name}"
        self.do("/products", {"sku": sku, "name": "Refused", **more})
        if units:
            self.bring(sku, units)
        return sku

    def bring(self, sku, units, **more):
        self.do("/stock/adjustments", {"sku": sku, "warehouse": "north", "reason": "found", "delta": units, **more})

    def wish(self, sku, quantity, **more):
        return {"customer": f"Refused {self.name}", "warehouse": "north", "lines": [{"sku": sku, "quantity": quantity}], **more}

    def placed(self, sku, quantity, confirmed=False, **more):
        number = self.do("/orders", self.wish(sku, quantity, **more))["order"]["id"]
        if confirmed:
            self.do(f"/orders/{number}/confirm", status=200)
        return number

    def holds(self, path, member, **wanted):
        """A function that says whether these members are as they were."""
        return lambda: {name: self.get(path)[member][name] for name in wanted} == wanted

    def adjustment(self):
        sku = self.product(1)
        body = {"sku": sku, "warehouse": "north", "reason": "lost", "delta": -3}
        return Case("/stock/adjustments", body, "insufficient_stock", lambda: self.bring(sku, 10), self.holds(f"/products/{sku}/stock", "stock", on_hand=11))

    def order(self):
        sku = self.product(1)
        unchanged = self.holds(f"/products/{sku}/stock", "stock", on_hand=11, available=11)
        return Case("/orders", self.wish(sku, 3), "insufficient_stock", lambda: self.bring(sku, 10), unchanged)

    def cancel(self):
        number = self.placed(self.product(5), 5, confirmed=True)
        shipment = self.do(f"/orders/{number}/shipments", {"warehouse": "north"})["shipment"]["id"]
        return Case(f"/orders/{number}/cancel", {}, "shipment_in_progress", lambda: self.do(f"/shipments/{shipment}/cancel", status=200),
                    self.holds(f"/orders/{number}", "order", status="confirmed"))

    def beside_queue(self):
        """Somebody waits for units already. When they come, those who wait get theirs, and nobody else."""
        sku = self.product()
        self.placed(sku, 2, on_shortage="backorder")
        unchanged = self.holds(f"/products/{sku}/stock", "stock", on_hand=10, reserved=2, backordered=0)
        return Case("/orders", self.wish(sku, 3), "insufficient_stock", lambda: self.bring(sku, 10), unchanged)

    def give_back(self):
        sku = self.product(5)
        number = self.placed(sku, 5, confirmed=True)

        def ship():
            shipment = self.do(f"/orders/{number}/shipments", {"warehouse": "north"})["shipment"]["id"]
            for action, body in (("pick", {}), ("pack", {}), ("ship", {"carrier": "C", "tracking": "T"})):
                self.do(f"/shipments/{shipment}/{action}", body, 200)

        path = f"/orders/{number}/returns"
        body = {"lines": [{"sku": sku, "quantity": 1}], "reason": "too small"}
        return Case(path, body, "invalid_transition", ship, lambda: self.get(path)["returns"] == [])

    def bundle(self):
        part, sku = f"none-{self.name}", f"set-{self.name}"
        body = {"sku": sku, "name": "Set", "components": [{"sku": part, "quantity": 2}]}
        return Case("/products", body, "product_not_found", self.product, lambda: "error" in self.get(f"/products/{sku}", OneOf(200, 404)))

    def lot(self):
        sku = self.product(lot_tracked=True)
        body = {"sku": sku, "warehouse": "north", "reason": "found", "delta": 5, "lot": "L"}
        return Case("/stock/adjustments", body, "expiry_required", lambda: self.bring(sku, 2, lot="L", expires_at=self.LATER_MS),
                    self.holds(f"/products/{sku}/stock", "stock", on_hand=2))

    def price_list(self):
        path, sku = f"/price-lists/list-{self.name}", f"none-{self.name}"
        body = {"entries": [{"sku": sku, "breaks": [{"min_quantity": 1, "unit_price": 5}]}]}
        return Case(path, body, "product_not_found", self.product, lambda: "error" in self.get(path, OneOf(200, 404)), method="PUT")

    def coupon(self):
        sku, code = self.product(10), f"coupon-{self.name}"
        self.do("/coupons", {"code": code, "kind": "percent", "value": 1000, "max_uses": 1})
        number = self.placed(sku, 1, coupons=[code])
        return Case("/orders", self.wish(sku, 1, coupons=[code]), "coupon_used_up", lambda: self.do(f"/orders/{number}/cancel", status=200),
                    self.holds(f"/coupons/{code}", "coupon", uses=0))

    def receipt(self):
        sku = self.product(lot_tracked=True)
        ordered = self.do("/purchase-orders", {"supplier": "S", "warehouse": "north", "lines": [{"sku": sku, "quantity": 9}]})
        path = f"/purchase-orders/{ordered['purchase_order']['id']}"
        body = {"lines": [{"sku": sku, "accepted": 3, "damaged": 0, "lot": "L"}]}
        return Case(f"{path}/receipts", body, "expiry_required", lambda: self.bring(sku, 2, lot="L", expires_at=self.LATER_MS),
                    self.holds(path, "purchase_order", status="open"))

    def count(self):
        """Units are missing that are set aside for an order. The count cannot be approved until they are free."""
        sku = self.product(5)
        number = self.placed(sku, 5)
        path = f"/counts/{self.do('/counts', {'warehouse': 'north', 'lines': [{'sku': sku, 'counted': 2}]})['count']['id']}"
        return Case(f"{path}/approve", {}, "insufficient_stock", lambda: self.do(f"/orders/{number}/cancel", status=200),
                    self.holds(path, "count", status="pending_approval"))

    def amendment(self):
        sku = self.product(3)
        number = self.placed(sku, 1)
        return Case(f"/orders/{number}/amendments", {"lines": [{"sku": sku, "quantity": 5}]}, "insufficient_stock", lambda: self.bring(sku, 10),
                    self.holds(f"/orders/{number}", "order", revision=1))

    def transfer(self):
        sku = self.product(1)
        body = {"from": "north", "to": "south", "lines": [{"sku": sku, "quantity": 3}]}
        return Case("/transfers", body, "insufficient_stock", lambda: self.bring(sku, 10),
                    self.holds(f"/products/{sku}/stock", "stock", on_hand=11, in_transit=0))

    def storefront(self):
        sku, shop = self.product(5), {"X-Storefront": f"shop-{self.name}"}
        return Case("/orders", self.wish(sku, 1), "storefront_not_found",
                    lambda: self.do("/storefronts", {"code": shop["X-Storefront"], "warehouses": ["north"]}),
                    lambda: self.get("/orders", **shop)["orders"] == [], headers=shop)


class Load(BaseLoad):
    MIX = {
        1: {"adjust": 45, "stock": 20, "availability": 15, "shelf": 10, "list_adjustments": 5, "product": 5},
        2: {"order": 38, "scramble": 12, "adjust": 10, "stock": 10, "availability": 8, "shelf": 5, "show": 10, "list_orders": 7},
        3: {"order": 15, "settle": 23, "scramble": 12, "adjust": 8, "stock": 10, "availability": 8, "shelf": 5, "show": 8, "list_orders": 7, "counts": 4},
        4: {"order": 12, "settle": 15, "hold": 13, "tick": 2, "scramble": 12, "adjust": 7, "stock": 10, "availability": 7, "shelf": 5, "show": 7,
            "list_orders": 7, "counts": 3},
        6: {"order": 10, "settle": 10, "ship": 14, "hold": 10, "tick": 2, "scramble": 11, "adjust": 6, "stock": 10, "availability": 6, "shelf": 4,
            "show": 6, "list_orders": 5, "counts": 2, "list_shipments": 4},
    }
    # Orders, or adjustments at checkpoint 1. The local runtime becomes slow with all it has to keep, and an order takes several requests.
    SIZES = {"small": 150, "large": 3000}
    WAREHOUSES = ("north", "south")
    COMMON = [f"lamp-{number:02}" for number in range(30)]
    SCARCE = [f"rare-{number}" for number in range(4)]
    REGULARS = [f"regular {number}" for number in range(5)]
    HOLD_MS, TICK_MS = 60_000, 7_000

    # What is known

    def setup(self):
        self.tries = Tries(self.http)
        self.refusals = set()  # Notes and customers of what clients were told was refused, for good
        self.told_no = []  # (kind, a function that says whether nothing has happened) of what was refused, see `refuse`
        self.products = {}  # sku -> as created
        self.adjusted = {}  # note -> (Sent, sku, warehouse, reason, delta)
        self.adjustments = {}  # note -> as confirmed
        self.placed = {}  # customer -> Sent, for customers with one order
        self.bodies = {}  # customer -> what was sent, for the same customers
        self.placements = {}  # order id -> Sent
        self.orders = {}  # order id -> as last confirmed
        self.settled = []  # ids of orders that nobody changes any more
        self.moves = {}  # (order id, action) -> Sent
        self.shipments = {}  # shipment id -> as last confirmed
        self.shipping = {}  # (shipment id, action) -> Sent
        self.started = defaultdict(int)  # order id -> shipments asked for
        self.ticks = []  # (Sent, the time after it)
        self.replays = []  # (path, body, headers, answer)
        self.seen = []  # (sent, answered, what, parts, numbers), see Timeline.explains
        self.fields, self.statuses = fields_of(self.checkpoint), statuses_of(self.checkpoint)
        chance = self.random
        for number, code in enumerate(self.WAREHOUSES):
            more = {"priority": 10 * (number + 1)} if self.checkpoint >= 5 else {}
            self.answer("POST", "/warehouses", 201, json={"code": code, "name": code, **more})
        for sku in self.COMMON + self.SCARCE:
            self.add_product(chance, sku)
            for code in self.WAREHOUSES:
                self.move_stock(chance, sku, code, 100_000 if sku in self.COMMON else 4)

    def size(self):
        return len(self.orders) if self.checkpoint >= 2 else len(self.adjustments)

    def draw(self, count):
        """In bad times calls really fail, and more clients than usual want the last units. In the part `pause` only instances die, without a proxy."""
        requests = super().draw(count)
        if self.patient and self.server.proxy and self.server.proxy.faults:
            fail_again(self.server.proxy.faults, self.seed)
            if self.checkpoint >= 2:
                requests = [("scramble" if self.random.random() < 0.3 else kind, chance) for kind, chance in requests]
        return requests

    def fill_one(self, chance):
        draw = chance.random()
        if draw < 0.1 or self.checkpoint == 1 and draw < 0.25:
            self.product(chance)
        if self.checkpoint == 1:
            self.adjust(chance)
        elif self.checkpoint >= 6 and draw < 0.2:
            self.ship(chance)
        elif self.checkpoint >= 3 and draw < 0.6:
            self.settle(chance)
        else:
            self.order(chance)

    # Changes

    def change(self, chance, path, body, status, when, always_keyed=False):
        """Send a change. In bad times some clients do without a key; then nobody may ever know whether it happened."""
        keyed = always_keyed or not (self.patient and chance.random() < 0.2)
        options = {"headers": {"Idempotency-Key": self.key()}} if keyed else {}
        when.sent = time.perf_counter()
        self.tries.begin()
        answer = self.answer("POST", path, status, json=body, **options)
        when.answered = time.perf_counter()
        if keyed and "error" not in answer and chance.random() < 0.1:
            self.replays.append((path, body, options["headers"], answer))
        return answer

    def add_product(self, chance, sku):
        body = {"sku": sku, "name": f"Product {sku}"}
        answer = self.change(chance, "/products", body, 201, Sent(), always_keyed=True)
        has(answer["product"], body, "product")
        with self.lock:
            self.products[sku] = answer["product"]

    def move_stock(self, chance, sku, warehouse, delta, may_fail=False):
        note, when = f"Note {self.key()}", Sent()
        reason = "correction" if chance.random() < 0.3 else "received" if delta > 0 else "lost"
        self.adjusted[note] = (when, sku, warehouse, reason, delta)
        body = {"sku": sku, "warehouse": warehouse, "reason": reason, "delta": delta, "note": note}
        answer = self.change(chance, "/stock/adjustments", body, OneOf(201, 409) if may_fail else 201, when)
        if "error" in answer:
            left = answer["error"]["available"]
            expect(answer["error"]["code"] == "insufficient_stock" and 0 <= left < -delta, "refused:", answer)
            self.seen.append((when.sent, when.answered, f"refusal of {note}", [(sku, warehouse, {"available": left})], None))
            self.note_refusal(note, when)
            return
        has(answer["adjustment"], body, "adjustment")
        parts = self.levels_of(sku, answer["stock"])
        [own] = [shown for _, place, shown in parts if place == warehouse]
        expect(own["on_hand"] == answer["adjustment"]["on_hand"], "two numbers on hand after", note)
        self.seen.append((when.sent, when.answered, f"stock after {note}", parts, {sku: answer["adjustment"]["seq"]}))
        with self.lock:
            self.adjustments[note] = answer["adjustment"]

    def note_refusal(self, name, when):
        """An error changes nothing. But if an earlier sending of the same request got no answer, that one may have changed something."""
        if self.tries.was_first():
            self.refusals.add(name)
        when.answered = math.inf

    def lines(self, chance, skus):
        return [{"sku": sku, "quantity": chance.randint(1, 4)} for sku in skus]

    def place(self, chance, lines, status=201, regular=False, **more):
        """Place an order. Returns it, or None if it was refused for good reason."""
        when, customer = Sent(), chance.choice(self.REGULARS) if regular else f"Customer {self.key()}"
        if self.checkpoint < 5 or not more and chance.random() < 0.5:
            more["warehouse"] = chance.choice(self.WAREHOUSES)
        body = {"customer": customer, "lines": lines, **more}
        if not regular:
            self.placed[customer], self.bodies[customer] = when, body
        answer = self.change(chance, "/orders", body, status, when, always_keyed=regular)
        if "error" in answer:
            self.refused(body, answer["error"], when)
            if not regular:
                self.note_refusal(customer, when)
            return None
        order = answer["order"]
        has(order, {"customer": customer, "status": "pending", "lines": lines, "warehouse": body.get("warehouse")}, "order")
        if self.checkpoint >= 5:
            self.check_allocations(order)
        with self.lock:
            expect(order["id"] not in self.placements, "order", order["id"], "was given twice")
            self.placements[order["id"]] = when
            self.orders[order["id"]] = order
        return order

    def refused(self, body, error, when):
        if error["code"] == "split_required":
            expect(body.get("allow_split") is False, "this order may be split:", body)
            return
        short, asked = error.get("shortages"), {line["sku"]: line["quantity"] for line in body["lines"]}
        expect(error["code"] == "insufficient_stock" and short, "refused:", error)
        for entry in short:
            expect(asked[entry["sku"]] == entry["requested"] > entry["available"] >= 0, "not short:", entry)
        parts = [(entry["sku"], body.get("warehouse"), {"available": entry["available"]}) for entry in short]
        self.seen.append((when.sent, when.answered, f"refusal of {body['customer']}", parts, None))

    def check_allocations(self, order):
        for line in order["lines"]:
            places = [part["warehouse"] for part in line["allocations"]]
            expect(places == [code for code in self.WAREHOUSES if code in places], "not in the order of preference:", line)
            expect(sum(part["quantity"] for part in line["allocations"]) == line["quantity"], "not all is allocated:", line)
            expect(all(part["quantity"] > 0 for part in line["allocations"]), "nothing is allocated:", line)
            expect(order["warehouse"] is None or places == [order["warehouse"]], "another warehouse:", line)

    def move(self, chance, order, action, body=None, status=200):
        """Take an order further. Returns it, or None if it has lapsed."""
        when = self.moves[order["id"], action] = Sent()
        answer = self.change(chance, f"/orders/{order['id']}/{action}", body or {}, status, when)
        if "error" in answer:
            has(answer["error"], {"code": "invalid_transition", "status": "lapsed"}, f"{action} of order {order['id']}")
            del self.moves[order["id"], action]
            return None
        moved = answer["order"]
        expect(moved["id"] == order["id"], "another order")
        self.orders[order["id"]] = moved
        return moved

    def settle_order(self, chance, order, cancelled=0.4):
        """Confirm or cancel it, or first the one and then the other."""
        if chance.random() < 1 - cancelled / 2:
            order = self.move(chance, order, "confirm")
            expect(order["status"] == "confirmed" and order["confirmed_at"], "not confirmed:", order)
        if order["status"] == "pending" or chance.random() < cancelled / 2:
            reason = f"Reason {self.key()}"
            order = self.move(chance, order, "cancel", {"reason": reason})
            has(order, {"status": "cancelled", "cancel_reason": reason}, "order")
        self.settled.append(order["id"])
        return order

    # The kinds of requests

    def some(self, chance, count):
        """Products of which there is plenty. In bad times most requests meet on four of them, so that they really get in each other's way."""
        hot = self.patient and count <= 4 and chance.random() < 0.6
        return chance.sample(self.COMMON[:4] if hot else self.COMMON, count)

    def adjust(self, chance):
        self.move_stock(chance, *self.some(chance, 1), chance.choice(self.WAREHOUSES), chance.choice((-7, -3, 5, 12)))

    def product(self, chance):
        """A new product, and what came of it."""
        sku = f"new-{self.key()}"
        self.add_product(chance, sku)
        self.move_stock(chance, sku, chance.choice(self.WAREHOUSES), chance.randint(1, 50))

    def order(self, chance):
        """An order for things of which there is enough. Nobody goes on with it."""
        lines = self.lines(chance, self.some(chance, chance.randint(1, 4)))
        self.settled.append(self.place(chance, lines, regular=chance.random() < 0.2)["id"])

    def settle(self, chance):
        self.settle_order(chance, self.place(chance, self.lines(chance, self.some(chance, chance.randint(1, 3)))))

    def scramble(self, chance):
        """Many want the last units of a few products. Who comes too late is refused, and sometimes brings new ones."""
        skus = chance.sample(self.SCARCE, chance.choice((1, 1, 2)))
        more = {"allow_split": chance.random() < 0.7} if self.checkpoint >= 5 and chance.random() < 0.7 else {}
        lines = self.lines(chance, skus)
        order = self.place(chance, lines, OneOf(201, 409), **more)
        if order is None and self.patient and chance.random() < 0.6:
            # At once what was missing. A request that is delivered again, although its client was told that it is refused, would succeed now.
            for line in lines:
                self.move_stock(chance, line["sku"], chance.choice(self.WAREHOUSES), line["quantity"])
        elif order is None:
            if chance.random() < 0.4:
                self.move_stock(chance, skus[0], chance.choice(self.WAREHOUSES), chance.randint(1, 5))
            elif chance.random() < 0.3:
                self.move_stock(chance, skus[0], chance.choice(self.WAREHOUSES), -1, may_fail=True)
        elif self.checkpoint >= 3:
            self.settle_order(chance, order, cancelled=0.8)
        else:
            self.settled.append(order["id"])

    def hold(self, chance):
        """An order with little time: it is confirmed, given more time, or left to lapse."""
        skus = self.some(chance, 1) + ([chance.choice(self.SCARCE)] if chance.random() < 0.5 else [])
        lasts = chance.randint(self.TICK_MS // 2, self.HOLD_MS)
        order = self.place(chance, self.lines(chance, skus), OneOf(201, 409), hold_ms=lasts)
        if order is None:
            return
        expect(order["expires_at"] == order["created_at"] + lasts and order["lapsed_at"] is None, "end of the hold:", order)
        draw, either = chance.random(), OneOf(200, 409)
        if draw < 0.3:
            moved = self.move(chance, order, "extend", {"hold_ms": self.HOLD_MS * 2}, either)
            expect(moved is None or moved["expires_at"] > order["expires_at"], "not extended:", moved)
        elif draw < 0.6 and self.move(chance, order, "confirm", status=either):
            self.settled.append(order["id"])

    def tick(self, chance):
        """Time passes, and holds end."""
        when = Sent(time.perf_counter())
        now = self.server.clock(advance_ms=self.TICK_MS)
        when.answered = time.perf_counter()
        self.ticks.append((when, now))

    def ship(self, chance):
        """Everything an order goes through until it has left, or a part of that."""
        order = self.place(chance, self.lines(chance, self.some(chance, chance.randint(1, 3))))
        order = self.move(chance, order, "confirm")
        path, first = f"/orders/{order['id']}/shipments", order["lines"][0]
        for warehouse in dict.fromkeys(part["warehouse"] for line in order["lines"] for part in line["allocations"]):
            # Sometimes one unit goes ahead of the others.
            bodies = [{"warehouse": warehouse}]
            if chance.random() < 0.3 and first["quantity"] > 1:
                bodies.insert(0, {"warehouse": warehouse, "lines": [{"sku": first["sku"], "quantity": 1}]})
            for body in bodies:
                self.started[order["id"]] += 1
                shipment = self.change(chance, path, body, 201, Sent())["shipment"]
                has(shipment, {**body, "order_id": order["id"], "status": "picking"}, "shipment")
                self.shipments[shipment["id"]] = shipment
                self.send_off(chance, shipment)
        shown = self.answer("GET", f"/orders/{order['id']}", 200)["order"]
        self.orders[order["id"]] = shown
        self.settled.append(order["id"])

    def send_off(self, chance, shipment):
        ways = (("pick", "pack", "ship"),) * 6 + (("cancel",), ("pick", "cancel"), ("pick", "pack", "cancel"), ("pick",))
        for action in chance.choice(ways):
            when = self.shipping[shipment["id"], action] = Sent()
            body = {"carrier": "Carrier", "tracking": f"T {self.key()}"} if action == "ship" else {}
            shipment = self.change(chance, f"/shipments/{shipment['id']}/{action}", body, 200, when)["shipment"]
            status = {"pick": "picked", "pack": "packed", "ship": "shipped", "cancel": "cancelled"}[action]
            has(shipment, {**body, "status": status}, "shipment")
            expect(shipment[f"{status}_at"], "without its time:", shipment)
            self.shipments[shipment["id"]] = shipment

    # Reads

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def look(self, path, what, parts_of, params=None):
        """Read something whose numbers are judged at the end, when it is known what was changed meanwhile."""
        sent = time.perf_counter()
        body = self.ask(path, params)
        self.seen.append((sent, time.perf_counter(), what, parts_of(body), None))
        return body

    def shown(self, level):
        expect(level["available"] == available(level) >= 0, "available:", level)
        return {field: level[field] for field in self.fields}

    def levels_of(self, sku, stock):
        """The parts of the stock of a product."""
        expect(stock["sku"] == sku, "stock of another product")
        rows = stock["warehouses"]
        expect([row["warehouse"] for row in rows] == sorted({row["warehouse"] for row in rows}), "order of the warehouses of", sku)
        for field in (*self.fields, "available"):
            expect(stock[field] == sum(row[field] for row in rows), "total", field, "of", sku)
        self.shown(stock)
        return [(sku, row["warehouse"], self.shown(row)) for row in rows]

    def stock(self, chance):
        sku = chance.choice(self.some(chance, 1) + self.SCARCE[:1] if chance.random() < 0.7 else self.SCARCE)
        self.look(f"/products/{sku}/stock", f"stock of {sku}", lambda body: self.levels_of(sku, body["stock"]))

    def availability(self, chance):
        skus = chance.sample(self.COMMON, chance.randint(2, 10)) + self.SCARCE
        only = {"warehouse": chance.choice(self.WAREHOUSES)} if chance.random() < 0.4 else {}

        def parts_of(body):
            expect([entry["sku"] for entry in body["availability"]] == skus, "availability of other products")
            return [(entry["sku"], only.get("warehouse"), {"available": entry["available"]}) for entry in body["availability"]]

        self.look("/availability", "availability", parts_of, {"skus": ",".join(skus), **only})

    def shelf(self, chance):
        """The first products of a warehouse, which are the common ones."""
        code = chance.choice(self.WAREHOUSES)

        def parts_of(body):
            skus = [row["sku"] for row in body["stock"]]
            expect(skus == sorted(set(skus)) and set(self.COMMON) <= set(skus), "products of", code, skus)
            return [(row["sku"], code, self.shown(row)) for row in body["stock"]]

        self.look(f"/warehouses/{code}/stock", f"stock of {code}", parts_of, {"limit": 50})

    def list_page(self, path, member, key, before, params=None):
        """The first page of a list, in ascending order of `key`, with all of `before` that belong on it."""
        body = self.ask(path, {"limit": 50, **(params or {})})
        items = {item[key]: item for item in body[member]}
        expect(list(items) == sorted(items) and len(items) == len(body[member]), "order of", path)
        expect(body["next"] is None or len(items) == 50, "a page that is not full has a next one")
        last = max(items, default=0)
        for number, wanted in before.items():
            if body["next"] is None or number <= last:
                has(items.get(number), wanted, f"{member} {number}")
        return items

    def list_adjustments(self, chance):
        [sku] = self.some(chance, 1)
        with self.lock:
            mine = {entry["seq"]: entry for entry in self.adjustments.values() if entry["sku"] == sku}
        items = self.list_page(f"/products/{sku}/adjustments", "adjustments", "seq", mine)
        expect(list(items) == list(range(1, len(items) + 1)), "numbers of the adjustments of", sku)

    def show(self, chance):
        with self.lock:
            number = chance.choice(self.settled)
        has(self.ask(f"/orders/{number}")["order"], self.orders[number], f"order {number}")

    def list_orders(self, chance):
        draw = chance.random()
        with self.lock:
            known = {number: self.orders[number] for number in self.settled}
        if draw < 0.4:
            name = chance.choice(self.REGULARS)
            mine = {number: order for number, order in known.items() if order["customer"] == name}
            items = self.list_page("/orders", "orders", "id", mine, {"customer": name})
            expect(all(order["customer"] == name for order in items.values()), "orders of others than", name)
        elif draw < 0.7 and self.checkpoint >= 3:
            status = chance.choice(self.statuses)
            mine = {number: order for number, order in known.items() if order["status"] == status}
            items = self.list_page("/orders", "orders", "id", mine, {"status": status})
            expect(all(order["status"] == status for order in items.values()), "orders that are not", status)
        else:
            items = self.list_page("/orders", "orders", "id", known)
            expect(list(items) == list(range(1, len(items) + 1)), "ids of the first page")

    def list_shipments(self, chance):
        code, status = chance.choice(self.WAREHOUSES), chance.choice(("picked", "shipped", "cancelled"))
        for shipment in self.list_page("/shipments", "shipments", "id", {}, {"warehouse": code, "status": status}).values():
            has(shipment, {"warehouse": code, "status": status}, "shipment")

    def counts(self, chance):
        def parts_of(body):
            expect(set(body["counts"]) == set(self.statuses), "statuses that are counted:", body)
            return [(ORDERS, status, {"on_hand": body["counts"][status]}) for status in self.statuses]

        self.look("/orders/counts", "numbers of orders", parts_of)

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a request that is refused for a reason that goes away, then take the reason away. Says whether it was refused; without an answer nothing
        is known. The kinds that came last have their turn first, and another seed begins with another kind."""
        self.ask("/products", {"limit": 1})  # Wait until the service is back.
        kinds = [kind for kind, since in Refusable.KINDS.items() if since <= self.checkpoint]
        kind = kinds[(number + self.seed - 1) % len(kinds)]
        case = getattr(Refusable(self, f"{self.seed}-{number}"), kind)()
        headers = {**case.headers, **({"Idempotency-Key": self.key()} if number % 2 else {})}
        about_to_refuse()
        try:
            response = self.http.request(case.method, case.path, json=case.body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        facts = (kind, case.path, response.status_code, response.text)
        expect(400 <= response.status_code and response.json()["error"]["code"] == case.code, "this was not refused as expected:", *facts)
        self.told_no.append((kind, case.nothing_happened))
        case.undo()
        return True

    def audit_refusals(self):
        """Nothing that was refused has happened, although each of it could happen by now."""
        done = [kind for kind, nothing_happened in self.told_no if not nothing_happened()]
        expect(not done, f"{len(done)} of {len(self.told_no)} refused changes took effect later:", done)

    # When it is quiet

    def audits(self):
        self.entries = self.found = self.sendings = self.timeline = None
        checks = [("the products are those that were made", self.audit_products),
                  ("every confirmed adjustment is there once, and nothing else", self.audit_adjustments)]
        if self.checkpoint >= 2:
            checks.append(("every confirmed order is there once, and nothing else", self.audit_orders))
        if self.checkpoint >= 4:
            checks.append(("orders have lapsed when their time was over, and no others", self.audit_holds))
        if self.checkpoint >= 6:
            checks.append(("no unit is in two shipments, and none is lost", self.audit_shipments))
        checks.append(("the stock is what adjustments, orders and shipments make of it", self.audit_stock))
        if self.checkpoint >= 3:
            checks.append(("lists and counts agree with the orders", self.audit_lists))
        checks += [("every number that was shown was true at one moment", self.audit_history),
                   ("repeated requests get the same answer", self.audit_replays)]
        # These two make calls fail at a certain moment, which takes the proxy.
        if self.patient and self.server.proxy and self.checkpoint >= 2:
            checks.append(("what was refused stays refused", self.audit_told_no))
        if self.patient and self.server.proxy:
            checks.append(("nothing is half done when all instances die after a write", self.audit_deaths))
        return checks

    def audit_products(self):
        stored = pages(self.ask, "/products", "products")
        expect(sorted(p["sku"] for p in stored) == sorted(self.products), len(stored), "products instead of", len(self.products))
        for product in stored:
            expect(product == self.products[product["sku"]], "product", product)

    def audit_adjustments(self):
        entries, notes = {}, Counter()
        for sku in self.products:
            listed = pages(self.ask, f"/products/{sku}/adjustments", "adjustments")
            expect([e["seq"] for e in listed] == list(range(1, len(listed) + 1)), "adjustments of", sku, "are not numbered without gaps")
            expect([e["at"] for e in listed] == sorted(e["at"] for e in listed), "time runs backwards for", sku)
            entries[sku] = listed
            notes.update(e["note"] for e in listed)
            on_hand = Counter()
            for entry in listed:
                expect(entry["note"] in self.adjusted, "nobody sent", entry)
                expect(entry["note"] not in self.refusals, "the client was told that this was refused:", entry)
                _, *wanted = self.adjusted[entry["note"]]
                expect([entry[name] for name in ("sku", "warehouse", "reason", "delta")] == wanted, "adjustment", entry)
                on_hand[entry["warehouse"]] += entry["delta"]
                expect(self.checkpoint >= 6 or entry["on_hand"] == on_hand[entry["warehouse"]], "on hand after", entry)
        expect(max(notes.values()) == 1, "done twice:", [note for note, count in notes.items() if count > 1][:5])
        for note, entry in self.adjustments.items():
            expect(notes[note], "confirmed adjustment", entry, "is lost")
            expect(entries[entry["sku"]][entry["seq"] - 1] == entry, "adjustment", entry, "has changed")
        self.entries = entries

    def sending(self, order):
        return self.placements.get(order["id"]) or self.placed.get(order["customer"])

    def audit_orders(self):
        found = pages(self.ask, "/orders", "orders")
        expect([o["id"] for o in found] == list(range(1, len(found) + 1)), "orders are not numbered without gaps")
        expect([o["created_at"] for o in found] == sorted(o["created_at"] for o in found), "time runs backwards for orders")
        stored, settled = {o["id"]: o for o in found}, set(self.settled)
        for number, order in self.orders.items():
            expect(number in stored, "confirmed order", number, "is lost")
            fixed = [name for name in order if number in settled or name in ("customer", "created_at", "warehouse", "allow_split")]
            has(stored[number], {name: order[name] for name in fixed}, f"order {number}")
            for line, old in zip(stored[number]["lines"], order["lines"], strict=True):
                has(line, {name: old[name] for name in old if name != "shipped"}, f"line of order {number}")
        once = Counter(o["customer"] for o in found if o["customer"] not in self.REGULARS)
        expect(max(once.values(), default=1) == 1, "placed twice:", [name for name, count in once.items() if count > 1][:5])
        for number, order in stored.items():
            expect(self.sending(order), "nobody sent", order)
            expect(order["customer"] not in self.refusals, "the client was told that this was refused:", order)
            # Also an order whose answer was lost is there as it was sent, or not at all.
            body = self.bodies.get(order["customer"], {})
            has(order, {name: body[name] for name in ("lines", "warehouse") if name in body}, f"order {number}")
            if self.checkpoint >= 3:
                for action, member in (("confirm", "confirmed_at"), ("cancel", "cancelled_at")):
                    when = self.moves.get((number, action))
                    expect(when or order[member] is None, "nobody asked to", action, order)
                    expect(when is None or when.answered == math.inf or order[member] is not None, "lost:", action, "of", order)
        self.found = stored

    def audit_holds(self):
        expect(self.found is not None, "the orders could not be read")
        now = self.server.clock(advance_ms=0)
        for number, order in self.found.items():
            ends, end = order["expires_at"], self.moves.get((number, "extend"))
            over = ends is not None and ends <= now and order["confirmed_at"] is None and order["cancelled_at"] is None
            expect((order["status"] == "lapsed") == over, "at", now, "this is wrong:", order)
            expect(order["lapsed_at"] == (ends if over else None), "time of lapsing:", order)
            if number in self.orders and (end is None or end.answered < math.inf):
                expect(ends == self.orders[number]["expires_at"], "end of the hold of", order, "instead of", self.orders[number]["expires_at"])
        for number in [number for number, order in self.found.items() if order["status"] == "lapsed"][::20]:
            steps = self.ask(f"/orders/{number}/history")["history"]
            order = self.found[number]
            wanted = [("pending", order["created_at"]), ("lapsed", order["expires_at"])]
            expect([(step["status"], step["at"]) for step in steps] == wanted, "history of", order, steps)

    def audit_shipments(self):
        expect(self.found is not None, "the orders could not be read")
        found = pages(self.ask, "/shipments", "shipments")
        expect([s["id"] for s in found] == list(range(1, len(found) + 1)), "shipments are not numbered without gaps")
        stored = {s["id"]: s for s in found}
        for number, shipment in self.shipments.items():
            expect(number in stored, "confirmed shipment", number, "is lost")
            unknown = any(when.answered == math.inf for (other, _), when in self.shipping.items() if other == number)
            has(stored[number], {name: shipment[name] for name in (("lines", "created_at") if unknown else shipment)}, f"shipment {number}")
        taken, gone, made = Counter(), Counter(), Counter()
        for shipment in found:
            made[shipment["order_id"]] += 1
            for line in shipment["lines"]:
                cell = shipment["order_id"], line["sku"], shipment["warehouse"]
                taken[cell] += line["quantity"] * (shipment["status"] != "cancelled")
                gone[cell[:2]] += line["quantity"] * (shipment["status"] == "shipped")
            for action, member in (("pick", "picked_at"), ("ship", "shipped_at"), ("cancel", "cancelled_at")):
                expect(shipment[member] is None or (shipment["id"], action) in self.shipping, "nobody asked to", action, shipment)
        for number, order in self.found.items():
            expect(made[number] <= self.started[number], "more shipments than anybody asked for:", order)
            for sku, warehouse, quantity in allocated(order):
                expect(taken.pop((number, sku, warehouse), 0) <= quantity, "more is in shipments than was set aside:", order)
            shipped = [gone[number, line["sku"]] for line in order["lines"]]
            expect([line["shipped"] for line in order["lines"]] == shipped, "shipped are", shipped, "of", order)
            whole = shipped == [line["quantity"] for line in order["lines"]]
            wanted = "shipped" if whole else "partially_shipped" if any(shipped) else order["status"]
            expect(order["status"] == wanted, "after its shipments this is wrong:", order)
        expect(not +taken, "units in shipments that no order has:", list(+taken)[:5])
        self.sendings = found

    def tell_story(self):
        """All that was changed according to what is stored, and when."""
        expect(self.entries is not None and (self.checkpoint < 2 or self.found is not None), "not all could be read")
        expect(self.checkpoint < 6 or self.sendings is not None, "the shipments could not be read")
        story, never = Timeline(), Sent()
        for sku, entries in self.entries.items():
            for entry in entries:
                story.add(self.adjusted[entry["note"]][0], {(sku, entry["warehouse"], "on_hand"): entry["delta"]}, (sku, entry["seq"]))
        left = defaultdict(list)  # order id -> when each of its shipments left
        for shipment in self.sendings or ():
            when = {action: self.shipping.get((shipment["id"], action), never) for action in ("pick", "ship", "cancel")}

            def effects(shelf, table, house, shipment=shipment):
                units = Counter()
                for line in shipment["lines"]:
                    for field, sign in (("reserved", shelf), ("picked", table), ("on_hand", house)):
                        units[line["sku"], shipment["warehouse"], field] += sign * line["quantity"]
                return units

            if shipment["picked_at"] is not None:
                story.add(when["pick"], effects(-1, 1, 0))
                if shipment["status"] == "cancelled":
                    story.add(when["cancel"], effects(1, -1, 0))
            if shipment["status"] == "shipped":
                story.add(when["ship"], effects(0, -1, -1))
                left[shipment["order_id"]].append(when["ship"])
        for number, order in (self.found or {}).items():
            units = Counter()
            for sku, warehouse, quantity in allocated(order):
                units[sku, warehouse, "reserved"] += quantity
            story.add(self.sending(order), {**units, (ORDERS, "pending", "on_hand"): 1})
            self.tell_moves(story, number, order, {cell: -amount for cell, amount in units.items()}, left[number])
        story.ready()
        self.timeline = story

    def tell_moves(self, story, number, order, freed, left):
        """What became of an order after it was placed."""
        steps = []
        if order.get("confirmed_at"):
            steps.append((self.moves[number, "confirm"], "confirmed", {}))
        if order.get("cancelled_at"):
            steps.append((self.moves[number, "cancel"], "cancelled", freed))
        if order.get("lapsed_at"):
            passed = [when for when, now in self.ticks if now >= order["expires_at"]]
            steps.append((Sent(min(w.sent for w in passed), min(w.answered for w in passed)), "lapsed", freed))
        if left:
            left.sort(key=lambda when: when.sent)
            if len(left) > 1 or order["status"] == "partially_shipped":
                steps.append((left[0], "partially_shipped", {}))
            if order["status"] == "shipped":
                steps.append((left[-1], "shipped", {}))
        status = "pending"
        for when, following, effects in steps:
            story.add(when, {**effects, (ORDERS, status, "on_hand"): -1, (ORDERS, following, "on_hand"): 1})
            status = following

    def audit_stock(self):
        self.tell_story()
        total = self.timeline.total
        for sku in self.products:
            parts = self.levels_of(sku, self.ask(f"/products/{sku}/stock")["stock"])
            expect({place for _, place, _ in parts} == {e["warehouse"] for e in self.entries[sku]}, "warehouses of", sku)
            for _, place, shown in parts:
                wanted = {field: total[sku, place, field] for field in self.fields}
                expect(shown == wanted, "stock of", sku, "in", place, "is", shown, "instead of", wanted)
        for code in self.WAREHOUSES:
            rows = pages(self.ask, f"/warehouses/{code}/stock", "stock")
            wanted = sorted(sku for sku in self.products if any(e["warehouse"] == code for e in self.entries[sku]))
            expect([row["sku"] for row in rows] == wanted, "products of", code)
            for row in rows:
                expect(self.shown(row) == {field: total[row["sku"], code, field] for field in self.fields}, "stock of", code, row)

    def audit_lists(self):
        expect(self.found is not None, "the orders could not be read")
        for status in self.statuses:
            listed = pages(self.ask, "/orders", "orders", status=status)
            expect(listed == [o for o in self.found.values() if o["status"] == status], "the list of orders that are", status)
        for name in self.REGULARS:
            listed = pages(self.ask, "/orders", "orders", customer=name)
            expect(listed == [o for o in self.found.values() if o["customer"] == name], "the list of orders of", name)
        counted = Counter(order["status"] for order in self.found.values())
        shown = self.ask("/orders/counts")["counts"]
        expect(shown == {status: counted[status] for status in self.statuses}, "counts are", shown, "instead of", dict(counted))
        for code in self.WAREHOUSES if self.sendings is not None else ():
            listed = pages(self.ask, "/shipments", "shipments", warehouse=code)
            expect(listed == [s for s in self.sendings if s["warehouse"] == code], "the list of shipments of", code)

    def audit_history(self):
        expect(self.timeline is not None, "it is not known what was changed")
        wrong = [what for sent, answered, what, parts, numbers in self.seen if not self.timeline.explains(sent, answered, parts, numbers)]
        expect(not wrong, len(wrong), "of", len(self.seen), "were never true:", wrong[:8])
        expect(self.timeline.undecided * 20 <= len(self.seen), self.timeline.undecided, "of", len(self.seen), "could not be decided")

    def audit_replays(self):
        for path, body, headers, answer in self.replays:
            again = self.answer("POST", path, OneOf(200, 201), json=body, headers=headers)
            expect(again == answer, "replay of", path, body, "gives", again)

    def audit_told_no(self):
        """An error changes nothing, also if the request is delivered again and could succeed by then. An order is refused for lack of stock, and no
        acknowledgement gets through until there is enough. In the busy time before, this happens too, but seldom at the right moment."""
        chance, told = random.Random(self.seed), {}
        for _ in range(8):
            sku, customer = f"late-{self.key()}", f"Customer {self.key()}"
            self.add_product(chance, sku)
            self.move_stock(chance, sku, "north", 1)
            silence = Silence()
            self.server.proxy.faults = silence
            try:
                with ThreadPoolExecutor(1) as other:
                    body = {"customer": customer, "warehouse": "north", "lines": [{"sku": sku, "quantity": 3}]}
                    asked = other.submit(self.http.post, "/orders", json=body)
                    was_refused = silence.met.wait(10)
                    self.move_stock(chance, sku, "north", 5)
                    silence.over.set()
                    told[customer] = asked.result().status_code
            finally:
                self.server.proxy.faults = None
            expect(was_refused, "nobody tried to acknowledge the order of", customer)
        # A request comes again within some milliseconds here. Whatever still comes has this time.
        time.sleep(5)
        for customer, status in told.items():
            stored = len(self.ask("/orders", {"customer": customer})["orders"])
            # After a 5xx nobody knows, so both are right.
            good = (status, stored) in ((409, 0), (201, 1)) or status >= 500 and stored <= 1
            expect(good, "the client got", status, "and", stored, "orders are stored for", customer)

    def audit_deaths(self):
        for after in (1, 2):
            self.die_after(after)

    def die_after(self, writes):
        """Each kind of change once, and all instances die in the middle of it. In the end the change is there once and whole."""
        chance, sku, customer = random.Random(self.seed), f"dead-{self.key()}", f"Dying {self.key()}"
        self.add_product(chance, sku)

        def change(path, body, status=200):
            death = self.server.proxy.faults = Death(self.server, writes)
            try:
                answer = self.answer("POST", path, status, json=body, headers={"Idempotency-Key": self.key()})
            finally:
                self.server.proxy.faults = None
            expect(death.done, "no instance died at", path)
            return answer

        def order(**more):
            body = {"customer": customer, "warehouse": "north", "lines": [{"sku": sku, "quantity": 2}], **more}
            return change("/orders", body, 201)["order"]["id"]

        level = Counter(on_hand=9)
        change("/stock/adjustments", {"sku": sku, "warehouse": "north", "reason": "found", "delta": 9}, 201)
        wanted = {}  # order -> its status in the end
        if self.checkpoint >= 2:
            wanted[order()] = "pending"
            level["reserved"] += 2
        if self.checkpoint >= 3:
            number = order()
            change(f"/orders/{number}/confirm", {})
            change(f"/orders/{number}/cancel", {})
            wanted[number] = "cancelled"
        if self.checkpoint >= 4:
            wanted[order(hold_ms=1000)] = wanted[order(hold_ms=1000)] = "lapsed"
        if self.checkpoint >= 6:
            number = order()
            change(f"/orders/{number}/confirm", {})
            shipment = change(f"/orders/{number}/shipments", {"warehouse": "north"}, 201)["shipment"]["id"]
            for action, body in (("pick", {}), ("pack", {}), ("ship", {"carrier": "C", "tracking": "T"})):
                change(f"/shipments/{shipment}/{action}", body)
            wanted[number] = "shipped"
            level["on_hand"] -= 2
        self.server.clock(advance_ms=1000)
        shown = self.shown(self.ask(f"/products/{sku}/stock")["stock"])
        expect(shown == {field: level[field] for field in self.fields}, "stock is", shown, "instead of", dict(level))
        expect(len(self.ask(f"/products/{sku}/adjustments")["adjustments"]) == 1, "the adjustment was made more than once")
        if wanted:
            stored = {item["id"]: item["status"] for item in self.ask("/orders", {"customer": customer})["orders"]}
            expect(stored == wanted, "orders are", stored, "instead of", wanted)


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for:

    - what a request finds that is stamped before the end of a hold but handled after it, if there were only reads meanwhile. So the clock is set
      back only right after a change;
    - which strings are cursors. Only strings that no list can have given are sent, besides those that were given;
    - whether 1 and 1.0 are the same body under a key, and how a number such as 007 in a query is read."""

    BASE = 1_800_000_000_000
    SKUS = ["A-1", "a-1", "B.2", "c_3", "9", "Z" * 40]
    CODES = ["north", "South", "n", "0.x"]
    NO_CODES = ["", "-x", ".a", "a b", "x" * 41, "\u00fc", 5, None, True, ["a"]]
    NO_NUMBERS = [0, -1, 1.5, 1.0, "5", True, None, 10**30]
    CUSTOMERS = ["ana", "Ana", "\u00fc \"q\" %", "x" * 64]
    TEXTS = ["", "x" * 201, 5, None, {}]
    HOLDS = [1, 1000, 60_000, 3_600_000, 2_592_000_000]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.now, self.back = self.BASE, None  # The clock, and to when it is set back in the next step.
        self.numbers = itertools.count(1)
        self.sent = []  # (path, body, key) of changes, to send them again
        self.orders, self.shipments = {}, {}  # as last shown by the reference
        # Something to start with, so that a session does not spend itself on finding nothing.
        # Between the warehouses time passes (None). Their age, their code and the order in which they were made all differ.
        self.first = [("/products", {"sku": sku, "name": "First"}) for sku in self.SKUS[:5]]
        for code in self.CODES[:3]:
            self.first += [("/warehouses", {"code": code, "name": "First"}), None]
        self.first += [("/stock/adjustments", {"sku": sku, "warehouse": code, "reason": "received", "delta": 5 + 3 * place})
                       for place, sku in enumerate(self.SKUS[:5]) for code in self.CODES[place % 2 : 3]]
        self.first.reverse()
        kinds = {"adjust": 14, "create": 3, "wrong": 9, "again": 9, "stock": 9, "shelf": 4, "availability": 5, "lists": 6, "one": 2, "odd": 3, "clock": 4,
                 "clock_back": 2}
        if checkpoint >= 2:
            kinds |= {"order": 22, "list_orders": 6, "show": 4}
        if checkpoint >= 3:
            kinds |= {"confirm": 9, "cancel": 7, "history": 4, "counts": 3}
        if checkpoint >= 4:
            kinds |= {"extend": 5, "clock": 7}
        if checkpoint >= 5:
            kinds |= {"priority": 3}
        if checkpoint >= 6:
            kinds |= {"ship": 12, "further": 24, "list_shipments": 5}
        self.kinds = kinds

    def step(self, chance):
        if self.back:
            self.now, self.back = self.back, None
            return {"clock": {"set_ms": self.now}}
        if self.first:
            request = self.first.pop()
            if request:
                return self.change(chance, *request)
            self.now += 1
            return {"clock": {"set_ms": self.now}}
        return getattr(self, chance.choices(list(self.kinds), list(self.kinds.values()))[0])(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        if status in (200, 201):
            for member, known in (("order", self.orders), ("shipment", self.shipments)):
                for item in [body[member]] if member in body else body.get(member + "s", ()):
                    known[item["id"]] = item

    # Building blocks

    def change(self, chance, path, body):
        """Many changes have a key of their own, and some one that others have used."""
        draw = chance.random()
        key = f"own {next(self.numbers)}" if draw < 0.4 else f"k{chance.randint(1, 15)}" if draw < 0.5 else None
        self.sent.append((path, body, key))
        return self.post(path, body, key)

    def post(self, path, body, key=None):
        return {"method": "POST", "path": path, "options": {"json": body, **({"headers": {"Idempotency-Key": key}} if key else {})}}

    def read(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit")}, sort_keys=True)
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def page(self, chance):
        return {"limit": chance.choice([None, "1", "2", "3", "3", "200", *(["0", "201", "x", "-1", "1.5", ""] if chance.random() < 0.3 else [])]),
                "after": chance.choice([None, None, "NEXT", "NEXT", "NEXT", *(["!!", "999999999"] if chance.random() < 0.3 else [])])}

    def sku(self, chance, unknown=0.03):
        return "unknown" if chance.random() < unknown else self.mostly_there(chance, self.SKUS)

    def code(self, chance, unknown=0.03):
        return "unknown" if chance.random() < unknown else self.mostly_there(chance, self.CODES)

    def mostly_there(self, chance, names):
        """The last name is that of something that comes late or never."""
        return chance.choice(names if chance.random() < 0.2 else names[:-1])

    def lines(self, chance, quantities):
        skus = chance.sample(self.SKUS if chance.random() < 0.1 else self.SKUS[:-1], chance.choice((1, 1, 2, 2, 3, 5)))
        if chance.random() < 0.03:
            skus[-1] = "unknown"
        return [{"sku": sku, "quantity": chance.choice(quantities)} for sku in skus]

    def number(self, chance, known, wanted=lambda item: True):
        """Mostly the number of something for which the request makes sense."""
        fitting = [number for number, item in known.items() if wanted(item)]
        last = max(known, default=0)
        if fitting and chance.random() < 0.8:
            return chance.choice(fitting[-6:])
        return chance.choice([chance.randint(1, max(1, last)), chance.randint(1, max(1, last)), last + 1, 0, "01", "x", "+1", "1.0", 10**30])

    # Changes

    def create(self, chance):
        if chance.random() < 0.6:
            return self.change(chance, "/products", {"sku": self.sku(chance, 0), "name": chance.choice(["x", "\u20ac" * 200])})
        body = {"code": self.code(chance, 0), "name": chance.choice(["x", "y" * 200])}
        if self.checkpoint >= 5 and chance.random() < 0.7:
            body["priority"] = chance.choice([0, 50, 100, 1000])
        return self.change(chance, "/warehouses", body)

    def adjust(self, chance):
        reason = chance.choice(["received", "received", "found", "damaged", "lost", "correction"])
        amount = chance.choice([1, 2, 3, 5, 8, 13, *([1_000_000] if chance.random() < 0.03 else [])])
        body = {"sku": self.sku(chance), "warehouse": self.code(chance), "reason": reason,
                "delta": -amount if reason in ("damaged", "lost") or reason == "correction" and chance.random() < 0.5 else amount}
        if chance.random() < 0.3:
            body["note"] = chance.choice(["a note", "\u00fc" * 200])
        return self.change(chance, "/stock/adjustments", body)

    def order(self, chance):
        body = {"customer": chance.choice(self.CUSTOMERS), "warehouse": self.code(chance), "lines": self.lines(chance, [1, 1, 2, 3, 4, 6])}
        if self.checkpoint >= 4 and chance.random() < 0.4:
            body["hold_ms"] = chance.choice(self.HOLDS)
        if self.checkpoint >= 5 and chance.random() < 0.6:
            del body["warehouse"]
            if chance.random() < 0.6:
                body["allow_split"] = chance.random() < 0.6
        return self.change(chance, "/orders", body)

    def wrong(self, chance):
        """A request with one or two wrong fields: the first of them has to be named."""
        odd = {"sku": self.NO_CODES, "code": self.NO_CODES, "warehouse": self.NO_CODES, "name": self.TEXTS, "note": self.TEXTS, "reason": ["Lost", "", 1, None],
               "delta": [*self.NO_NUMBERS[:1], *self.NO_NUMBERS[2:], 1_000_001, -1_000_001], "customer": ["", "x" * 65, 5, None],
               "hold_ms": [*self.NO_NUMBERS, 2_592_000_001], "allow_split": [None, 1, "true"], "priority": [*self.NO_NUMBERS[1:], 1001]}
        body = {}
        path = chance.choice(["/products", "/warehouses", "/stock/adjustments", "/stock/adjustments"] + ["/orders"] * 4 * (self.checkpoint >= 2))
        if path == "/products":
            body = {"sku": "unknown", "name": "x"}
        elif path == "/warehouses":
            body = {"code": "unknown", "name": "x", **({"priority": 5} if self.checkpoint >= 5 else {})}
        elif path == "/orders":
            body = {"customer": "ana", "warehouse": self.code(chance, 0.2), "lines": self.lines(chance, [1])}
            body |= {"hold_ms": 1000} if self.checkpoint >= 4 else {}
            body |= {"allow_split": True} if self.checkpoint >= 5 else {}
        else:
            body = {"sku": self.sku(chance, 0.2), "warehouse": self.code(chance, 0.2), "reason": "lost", "delta": -1, "note": "x"}
        for field in chance.sample(list(body), chance.choice((1, 1, 2))):
            if field == "lines":
                line = body[field][-1]
                again = [dict(line), dict(line)]
                many = [{"sku": f"s{number}", "quantity": 1} for number in range(21)]
                bad = [{**line, "sku": chance.choice(self.NO_CODES)}, {**line, "quantity": chance.choice([*self.NO_NUMBERS, 1_000_001])}, {"sku": "9"}, 5, None]
                body[field] = chance.choice([None, [], {}, "x", again, many, [chance.choice(bad)], [chance.choice(bad)], [line, chance.choice(bad)]])
            elif chance.random() < 0.25 and field not in ("note", "priority", "hold_ms", "allow_split", "warehouse"):
                del body[field]
            else:
                body[field] = chance.choice(odd[field])
        return self.change(chance, path, body)

    def again(self, chance):
        """An earlier request once more under its key: the same, with its members in another order, or with a small difference."""
        keyed = [request for request in self.sent[-40:] if request[2]]
        if not keyed:
            return self.adjust(chance)
        path, body, key = chance.choice(keyed)
        body = dict(chance.sample(list(body.items()), len(body)))
        if chance.random() < 0.2:
            body["extra"] = chance.choice([1, None, "x"])
        return self.post(path, body, key)

    def move(self, chance, action, body, wanted):
        if not self.orders:
            return self.order(chance)
        number = self.number(chance, self.orders, wanted)
        return self.change(chance, f"/orders/{number}/{action}", body)

    def confirm(self, chance):
        return self.move(chance, "confirm", {}, lambda order: order["status"] == "pending")

    def cancel(self, chance):
        body = {} if chance.random() < 0.5 else {"reason": chance.choice(["too slow", "\u20ac" * 200, *(self.TEXTS if chance.random() < 0.2 else [])])}
        return self.move(chance, "cancel", body, lambda order: order["status"] in ("pending", "confirmed"))

    def extend(self, chance):
        body = {"hold_ms": chance.choice([*self.HOLDS, *([*self.NO_NUMBERS, 2_592_000_001] if chance.random() < 0.2 else [])])}
        return self.move(chance, "extend", {} if chance.random() < 0.05 else body, lambda order: order["status"] == "pending" and order["expires_at"])

    def priority(self, chance):
        body = {"priority": chance.choice([0, 50, 100, 1000, *([*self.NO_NUMBERS[1:], 1001] if chance.random() < 0.2 else [])])}
        return self.change(chance, f"/warehouses/{self.code(chance, 0.1)}/priority", {} if chance.random() < 0.05 else body)

    def ship(self, chance):
        """Units of an order, from a warehouse that has some of them, most of the time."""
        if not any(order["confirmed_at"] for order in self.orders.values()):
            return self.confirm(chance)
        number = self.number(chance, self.orders, lambda order: order["status"] in ("confirmed", "partially_shipped"))
        parts = list(allocated(self.orders[number])) if number in self.orders else []
        body = {"warehouse": chance.choice(parts)[1] if parts and chance.random() < 0.9 else self.code(chance)}
        if chance.random() < 0.6:
            lines = [{"sku": sku, "quantity": chance.randint(1, quantity)} for sku, code, quantity in parts if code == body["warehouse"]]
            lines = chance.sample(lines, chance.randint(1, len(lines))) if lines else self.lines(chance, [1, 2])
            if chance.random() < 0.15:
                lines[0] = {"sku": self.sku(chance, 0.3), "quantity": chance.choice([1, 50, 0, None])}
            body["lines"] = lines
        elif chance.random() < 0.05:
            body = chance.choice([{}, {"warehouse": None}, {**body, "lines": []}, {**body, "lines": None}])
        return self.change(chance, f"/orders/{number}/shipments", body)

    def further(self, chance):
        if not self.shipments:
            return self.ship(chance)
        number = self.number(chance, self.shipments, lambda shipment: shipment["status"] in ("picking", "picked", "packed"))
        status = self.shipments[number]["status"] if number in self.shipments else None
        action = {"picking": "pick", "picked": "pack", "packed": "ship"}.get(status, "pick")
        if chance.random() < 0.25:
            action = chance.choice(["pick", "pack", "ship", "cancel", "cancel"])
        body = {}
        if action == "ship" and chance.random() < 0.9:
            body = {"carrier": "c" * 64, "tracking": "T 1"}
            if chance.random() < 0.1:
                body[chance.choice(list(body))] = chance.choice(["", "x" * 65, 5, None])
        return self.change(chance, f"/shipments/{number}/{action}", body)

    # Time

    def clock(self, chance):
        """Forward, and often to just before the end of a hold, right to it, or just after it."""
        ends = [order["expires_at"] for order in self.orders.values() if order["status"] == "pending" and order.get("expires_at")]
        soon = [end + after for end in ends for after in (-1, 0, 1) if self.now < end + after <= self.now + HOUR_MS]
        self.now = min(soon) if soon and chance.random() < 0.7 else self.now + chance.choice([1, 1000, 60_000, HOUR_MS])
        return {"clock": {"set_ms": self.now}}

    def clock_back(self, chance):
        """First a change that nothing can stand in the way of. Then it is certain what has lapsed."""
        self.back = self.now - chance.choice([1, 1000, 60_000])
        return self.post("/products", {"sku": f"tick-{next(self.numbers)}", "name": "Tick"})

    # Reads

    def stock(self, chance):
        return self.read(f"/products/{self.sku(chance)}/stock")

    def shelf(self, chance):
        return self.read(f"/warehouses/{self.code(chance)}/stock", self.page(chance))

    def availability(self, chance):
        skus = chance.sample(self.SKUS, chance.randint(1, 6))
        text = ",".join(skus)
        if chance.random() < 0.2:
            text = chance.choice([None, "", ",", text + ",", text + "," + skus[0], text + ",unknown", "a b", ",".join(f"s{number}" for number in range(51))])
        where = chance.choice([None, None, self.code(chance), *(["", "-x"] if chance.random() < 0.2 else [])])
        return self.read("/availability", {"skus": text, "warehouse": where})

    def lists(self, chance):
        path = chance.choice(["/products", "/warehouses", f"/products/{self.sku(chance)}/adjustments", f"/products/{self.sku(chance)}/adjustments"])
        return self.read(path, self.page(chance))

    def one(self, chance):
        return self.read(chance.choice([f"/products/{self.sku(chance, 0.2)}", f"/warehouses/{self.code(chance, 0.2)}", "/products/-x"]))

    def odd(self, chance):
        """No JSON, no such path, no such method."""
        paths = ["/products", "/warehouses", "/stock/adjustments"]
        wrong = [("DELETE", "/products"), ("POST", "/products/A-1"), ("POST", "/products/A-1/stock"), ("GET", "/stock/adjustments"), ("POST", "/availability"),
                 ("GET", "/nothing"), ("GET", "/products/A-1/nothing"), ("GET", "/stock")]
        if self.checkpoint >= 2:
            paths += ["/orders"]
            wrong += [("PUT", "/orders"), ("POST", "/orders/1")]
        if self.checkpoint >= 3:
            paths += ["/orders/1/confirm", "/orders/1/cancel", "/orders/999/cancel"]
            wrong += [("POST", "/orders/counts"), ("GET", "/orders/1/confirm"), ("POST", "/orders/1/history")]
        if self.checkpoint >= 6:
            paths += ["/orders/1/shipments", "/shipments/1/pick", "/shipments/1/ship"]
            wrong += [("POST", "/shipments"), ("DELETE", "/shipments/1"), ("GET", "/shipments/1/pick")]
        if chance.random() < 0.5:
            method, path = chance.choice(wrong)
            return {"method": method, "path": path, "options": {}}
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        headers = {"Idempotency-Key": f"k{chance.randint(1, 15)}"} if chance.random() < 0.3 else {}
        return {"method": "POST", "path": chance.choice(paths), "options": {"content": content, "headers": headers}}

    def show(self, chance):
        return self.read(f"/orders/{self.number(chance, self.orders)}")

    def list_orders(self, chance):
        filters = {}
        if chance.random() < 0.5:
            filters["customer"] = chance.choice([*self.CUSTOMERS, "nobody", *(["", "x" * 65] if chance.random() < 0.2 else [])])
        if self.checkpoint >= 3 and chance.random() < 0.6:
            filters["status"] = chance.choice([*statuses_of(self.checkpoint), *(["Pending", ""] if chance.random() < 0.2 else [])])
        return self.read("/orders", {**filters, **self.page(chance)})

    def history(self, chance):
        return self.read(f"/orders/{self.number(chance, self.orders)}/history", self.page(chance))

    def counts(self, chance):
        return self.read("/orders/counts")

    def list_shipments(self, chance):
        draw = chance.random()
        if draw < 0.3:
            return self.read(f"/orders/{self.number(chance, self.orders)}/shipments", self.page(chance))
        if draw < 0.4:
            return self.read(f"/shipments/{self.number(chance, self.shipments)}")
        filters = {"warehouse": chance.choice([None, self.code(chance), *(["", "-x"] if chance.random() < 0.2 else [])]),
                   "status": chance.choice([None, "picking", "picked", "packed", "shipped", "cancelled", *(["Picked"] if chance.random() < 0.2 else [])])}
        return self.read("/shipments", {**filters, **self.page(chance)})


class Journey(BaseJourney):
    """Keeps books of its own: what every product, order and shipment has to look like after all that was asked for and answered. When a version adds
    members, `catch_up` writes into the books what its section "Upgrade" says they are. So one comparison finds what is lost and what is wrong.

    There is more than one commit can take (64 keys) of everything, and more than one read (256 keys) of products, orders and adjustments. With less
    a version passes that takes everything over in one commit."""

    ITEMS = [f"item-{number:03}" for number in range(260)]
    ORDERED = 240  # So many of them are in orders.
    SPLIT, EMPTIED = ITEMS[-5], ITEMS[-1]
    HALLS = [f"hall-{number:02}" for number in range(66)]
    RUSH = 5  # Products that are all set aside for orders which lapse while the service is replaced.
    RUSH_ORDERS, RUSH_STEP_MS = 70, 100

    def __init__(self, server):
        super().__init__(server)
        self.lock = threading.Lock()
        self.serial = itertools.count(1)
        self.rough = False  # Whether a 5xx is something to be expected.
        self.tries = Tries(self.http)
        self.open = []  # Customers whose order was refused after a 5xx: an earlier sending of it may have been placed.
        self.now = 0  # The latest time the clock was set to.
        self.products, self.warehouses = {}, {}
        self.stock = defaultdict(dict)  # sku -> {warehouse: level}
        self.entries = defaultdict(dict)  # sku -> {seq: adjustment}
        self.orders, self.shipments = {}, {}
        self.named = {}  # What some orders and shipments are for -> id
        self.quiet = []  # ids of orders that nobody touches while a version is replaced
        self.soon = []  # ids of orders whose time is over when the next version is looked at
        self.bound = []  # (path, key, body, status, answer)
        self.cursors = []  # (path, params, member, name, cursor, names of what follows)

    # Requests, and what they do to the books

    def insist(self, method, path, statuses, key=None, body=None, params=None):
        """The response. In rough times a request is sent again until the application has answered it. An instance of the old version answers a path
        that only the new one has with its `not_found`. Then the client asks again as well."""
        options = {"params": params} if method == "GET" else {"json": body, "headers": {"Idempotency-Key": key}}
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, **options)
                facts = f"{response.status_code} {response.text[:300]}"
                is_old = response.status_code == 404 and '"not_found"' in response.text
                if not self.rough or response.status_code < 500 and not is_old:
                    expect(response.status_code in statuses, method, path, body or params or "", "gives", facts)
                    return response
            except httpx.TransportError as error:
                facts = type(error).__name__
                expect(self.rough, method, path, facts)
            expect(time.time() < end, method, path, "got no answer for 40 s, at last", facts)
            time.sleep(0.1)

    def get(self, path, params=None):
        return self.insist("GET", path, (200,), params=params).json()

    def all_of(self, path, member, **params):
        return pages(self.get, path, member, **params)

    def post(self, path, body, *statuses):
        """The answer to a change, a copy of which stays bound to a key."""
        key = f"key {self.version}-{next(self.serial)}"
        response = self.insist("POST", path, statuses, key, body)
        if response.status_code < 300:
            self.bound.append((path, key, body, response.status_code, response.json()))
        return response.json()

    def compare(self, new, old, what):
        """In rough times an instance of the old version can answer, which does not show members it does not know."""
        has(new, in_common(old, new) if self.rough else old, what)
        return merged(old, new) if self.rough else new

    def shift(self, sku, warehouse, **more):
        with self.lock:
            level = self.stock[sku].setdefault(warehouse, dict.fromkeys(fields_of(self.version), 0))
            for field, amount in more.items():
                level[field] = level.get(field, 0) + amount

    def add_warehouse(self, code, **more):
        self.warehouses[code] = self.post("/warehouses", {"code": code, "name": f"Hall {code}", **more}, 201)["warehouse"]

    def add_product(self, sku, **levels):
        self.products[sku] = self.post("/products", {"sku": sku, "name": f"Thing {sku}"}, 201)["product"]
        for warehouse, quantity in levels.items():
            self.adjust(sku, warehouse, quantity)

    def adjust(self, sku, warehouse, delta):
        body = {"sku": sku, "warehouse": warehouse, "reason": "correction", "delta": delta, "note": f"Note {next(self.serial)}"}
        entry = self.post("/stock/adjustments", body, 201)["adjustment"]
        has(entry, body, "adjustment")
        with self.lock:
            expect(entry["seq"] not in self.entries[sku], "number", entry["seq"], "of", sku, "was given twice")
            self.entries[sku][entry["seq"]] = entry
        self.shift(sku, warehouse, on_hand=delta)

    def order(self, lines, *statuses, name=None, customer="Client", **more):
        """Place an order for {sku: quantity}. Returns it as it is in the books, or the error."""
        body = {"customer": customer, "lines": [{"sku": sku, "quantity": quantity} for sku, quantity in lines.items()], **more}
        answer = self.post("/orders", body, *statuses or (201,))
        if "error" in answer:
            return answer["error"]
        order = copy.deepcopy(answer["order"])
        has(order, {"status": "pending", "lines": body["lines"]}, "order")
        with self.lock:
            expect(order["id"] not in self.orders, "order", order["id"], "was given twice")
            self.orders[order["id"]] = order
        for sku, warehouse, quantity in allocated(order):
            self.shift(sku, warehouse, reserved=quantity)
        if name:
            self.named[name] = order["id"]
        return order

    def free(self, order):
        for sku, warehouse, quantity in allocated(order):
            self.shift(sku, warehouse, reserved=-quantity)

    def move(self, number, action, body=None, *statuses):
        """Confirm, cancel or extend an order. Returns it, or the error."""
        answer = self.post(f"/orders/{number}/{action}", body or {}, *statuses or (200,))
        if "error" in answer:
            return answer["error"]
        old, order = self.orders[number], copy.deepcopy(answer["order"])
        changing = {"confirm": ("status", "confirmed_at"), "cancel": ("status", "cancelled_at", "cancel_reason"), "extend": ("expires_at",)}[action]
        self.compare(order, {name: value for name, value in old.items() if name not in changing}, f"order {number}")
        expect(order["status"] == {"confirm": "confirmed", "cancel": "cancelled"}.get(action, old["status"]), "after", action, order)
        self.orders[number] = merged(old, order) if self.rough else order
        if action == "cancel":
            self.free(old)
        return order

    def start_shipment(self, number, warehouse, units=None, name=None):
        body = {"warehouse": warehouse}
        if units:
            body["lines"] = [{"sku": sku, "quantity": quantity} for sku, quantity in units.items()]
        shipment = copy.deepcopy(self.post(f"/orders/{number}/shipments", body, 201)["shipment"])
        has(shipment, {**body, "order_id": number, "status": "picking"}, "shipment")
        self.shipments[shipment["id"]] = shipment
        if name:
            self.named[name] = shipment["id"]
        return shipment["id"]

    def move_shipment(self, number, *actions):
        for action in actions:
            old = self.shipments[number]
            body = {"carrier": "Carrier", "tracking": f"T {number}"} if action == "ship" else {}
            shipment = copy.deepcopy(self.post(f"/shipments/{number}/{action}", body, 200)["shipment"])
            status = {"pick": "picked", "pack": "packed", "ship": "shipped", "cancel": "cancelled"}[action]
            changing = ("status", f"{status}_at", *body)
            self.compare(shipment, {name: value for name, value in old.items() if name not in changing}, f"shipment {number}")
            has(shipment, {**body, "status": status}, f"shipment {number}")
            self.shipments[number] = merged(old, shipment) if self.rough else shipment
            self.book_shipment(action, old)

    def book_shipment(self, action, old):
        units = {line["sku"]: line["quantity"] for line in old["lines"]}
        effects = {"pick": {"reserved": -1, "picked": 1}, "ship": {"picked": -1, "on_hand": -1}}.get(action, {})
        if action == "cancel" and old["status"] in ("picked", "packed"):
            effects = {"reserved": 1, "picked": -1}
        for sku, quantity in units.items():
            self.shift(sku, old["warehouse"], **{field: sign * quantity for field, sign in effects.items()})
        if action == "ship":
            order = self.orders[old["order_id"]]
            for line in order["lines"]:
                line["shipped"] = line.get("shipped", 0) + units.get(line["sku"], 0)
            whole = all(line["shipped"] == line["quantity"] for line in order["lines"])
            order["status"] = "shipped" if whole else "partially_shipped"

    # Time

    def pass_time(self):
        """Write into the books which orders have lapsed by now."""
        for order in self.orders.values():
            if order["status"] == "pending" and (order.get("expires_at") or math.inf) <= self.now:
                order |= {"status": "lapsed", "lapsed_at": order["expires_at"]}
                self.free(order)

    def let_holds_end(self):
        """Set the clock to when all holds are over that were to end by now. Without such the clock stays as it is, which may be set back."""
        if self.soon:
            self.now = max(self.now, *(self.orders[number]["expires_at"] for number in self.soon))
            self.server.clock(set_ms=self.now)
            self.soon = []
        self.pass_time()

    def catch_up(self):
        """What the members that were added since are on things from before."""
        for level in [level for levels in self.stock.values() for level in levels.values()]:
            for field in fields_of(self.version):
                level.setdefault(field, 0)
        for warehouse in self.warehouses.values() if self.version >= 5 else ():
            warehouse.setdefault("priority", 100)
        added = {3: ("confirmed_at", "cancelled_at", "cancel_reason"), 4: ("expires_at", "lapsed_at"), 5: ("allow_split",)}
        for order in self.orders.values():
            for member in itertools.chain(*(names for since, names in added.items() if since <= self.version)):
                order.setdefault(member, None)
            for line in order["lines"]:
                if self.version >= 5:
                    line.setdefault("allocations", [{"warehouse": order["warehouse"], "quantity": line["quantity"]}])
                if self.version >= 6:
                    line.setdefault("shipped", 0)

    # Using a version

    def use(self, version):
        self.version, self.rough = version, False
        first = not self.products
        if first:
            self.now = self.server.clock(advance_ms=1_000_000)
        else:
            self.let_holds_end()
            self.catch_up()
        self.named, self.quiet = {}, []
        self.fill_shelves(version, first)
        if version >= 2:
            self.place_orders(version, 300 if first or version == 2 else 60)
        if version >= 5:
            self.put_together(version)
        if version >= 6:
            self.send_parcels(version)
        if version >= 4:
            self.make_holds(version)
        self.take_stock(version)

    def at_once(self, do, things):
        with ThreadPoolExecutor(8) as pool:
            return list(pool.map(do, things))

    def fill_shelves(self, version, first):
        if first:
            for code in ("west", "east", *self.HALLS):
                self.add_warehouse(code)
            self.at_once(lambda sku: self.add_product(sku, east=150, west=150), self.ITEMS)
            self.add_product("bare")
        self.add_warehouse(f"new-{version}", **({"priority": 20 * version} if version >= 5 else {}))
        self.add_product(f"last-{version}", east=5)
        self.add_product(f"rare-{version}", east=3)
        self.add_product(f"both-{version}", east=5, west=5)
        self.add_product(f"few-{version}", east=4, west=3)
        for number in range(3):
            self.add_product(f"busy-{version}-{number}", east=10_000, west=10_000)
        # A level of nothing is still a level.
        self.adjust(self.EMPTIED, f"new-{version}", 8)
        self.adjust(self.EMPTIED, f"new-{version}", -8)

        def change(number):
            place = self.HALLS[number % 66] if number % 10 == 9 else ("east", "west")[number // len(self.ITEMS) % 2]
            self.adjust(self.ITEMS[number % len(self.ITEMS)], place, 1 if number % 10 == 9 else (7, -3, 2, -5, 1)[number % 5])

        self.at_once(change, range(900 if first else 90))

    def place_orders(self, version, count):
        """Orders of which some are confirmed or cancelled. They stay as they are until the next version is there."""

        def one(number):
            skus = [self.ITEMS[(number * 7 + step * 11) % self.ORDERED] for step in range(1 + number % 3)]
            where = {} if version >= 5 and number % 4 == 0 else {"warehouse": ("east", "west")[number % 2]}
            customer = f"Client {number % 7}" if number % 2 else f"Guest {version}-{number}"
            order = self.order(dict.fromkeys(skus, 1 + number % 2), customer=customer, **where)
            if version >= 3 and number % 3:
                self.move(order["id"], "confirm")
            if version >= 3 and number % 5 == 0:
                self.move(order["id"], "cancel", {"reason": f"Reason {number}"} if number % 2 else {})
            return order["id"]

        self.quiet = self.at_once(one, range(count))
        self.order({f"last-{version}": 4}, warehouse="east", name="last")

    def put_together(self, version):
        """An order from two warehouses, by priorities that were changed."""
        for code, priority in (("west", 10 + version), ("east", 30 + version)):
            self.set_priority(code, priority)
        self.order({f"few-{version}": 6}, name="two places", allow_split=True)
        self.move(self.named["two places"], "confirm")

    def set_priority(self, code, priority):
        shown = self.post(f"/warehouses/{code}/priority", {"priority": priority}, 200)["warehouse"]
        has(shown, {**self.warehouses[code], "priority": priority}, "warehouse")
        self.warehouses[code] = shown

    def send_parcels(self, version):
        """Orders whose way out ends at each of its stations."""
        sku = f"parcel-{version}"
        self.add_product(sku, east=100, west=100)
        for name, actions in (("picking", ()), ("picked", ("pick",)), ("packed", ("pick", "pack")), ("given up", ("pick", "cancel")),
                              ("part", ("pick", "pack", "ship")), ("whole", ("pick", "pack", "ship"))):
            number = self.order({sku: 10, "item-001": 1}, warehouse="east", name=f"order {name}")["id"]
            self.move(number, "confirm")
            units = None if name == "whole" else {sku: 4}
            self.move_shipment(self.start_shipment(number, "east", units, name=f"shipment {name}"), *actions)
        self.move_shipment(self.start_shipment(self.named["order part"], "east", {sku: 3}, name="shipment second"), "pick")

        def many(number):
            order = self.order({"item-002": 1}, warehouse="east", customer="Many")["id"]
            self.move(order, "confirm")
            self.move_shipment(self.start_shipment(order, "east"), *("pick", "pack")[: number % 3])

        self.at_once(many, range(70))

    def make_holds(self, version):
        self.now = max(self.now, self.server.clock(advance_ms=0))
        self.add_product(f"hold-{version}", east=20)
        self.order({f"hold-{version}": 1}, hold_ms=1000, warehouse="east", name="gone")
        self.now = self.server.clock(set_ms=self.orders[self.named["gone"]]["expires_at"])
        self.pass_time()
        hold = {"warehouse": "east", "hold_ms": HOUR_MS}
        self.order({f"hold-{version}": 2}, name="late", **{**hold, "hold_ms": 50 * HOUR_MS})
        self.order({f"hold-{version}": 3}, name="longer", **hold)
        self.move(self.named["longer"], "extend", {"hold_ms": 49 * HOUR_MS})
        self.order({f"hold-{version}": 4}, name="in time", **hold)
        self.move(self.named["in time"], "confirm")
        rush = [f"rush-{version}-{number}" for number in range(self.RUSH)]
        for sku in rush:
            self.add_product(sku, east=self.RUSH_ORDERS)

        def one(number):
            lasts = HOUR_MS + number * self.RUSH_STEP_MS
            return self.order(dict.fromkeys(rush, 1), warehouse="east", hold_ms=lasts, customer="Rush")["id"]

        self.soon = self.at_once(one, range(self.RUSH_ORDERS))
        if version >= 5:
            self.soon.append(self.order({f"both-{version}": 8}, hold_ms=HOUR_MS, name="apart")["id"])
        self.named["rush"] = self.soon[0]

    def take_stock(self, version):
        """Start the books anew from what this version shows, so that the next one answers only for itself. And begin some lists."""
        for sku in self.products:
            rows = self.get(f"/products/{sku}/stock")["stock"]["warehouses"]
            self.stock[sku] = {row["warehouse"]: {field: row[field] for field in fields_of(version)} for row in rows}
            self.entries[sku] = {entry["seq"]: entry for entry in self.all_of(f"/products/{sku}/adjustments", "adjustments")}
        self.products = {product["sku"]: product for product in self.all_of("/products", "products")}
        if version >= 2:
            self.orders = {order["id"]: order for order in self.all_of("/orders", "orders")}
        if version >= 6:
            self.shipments = {shipment["id"]: shipment for shipment in self.all_of("/shipments", "shipments")}
        lists = [("/products", {}, "products", "sku"), ("/products/item-000/adjustments", {}, "adjustments", "seq"),
                 ("/warehouses", {}, "warehouses", "code"), ("/warehouses/east/stock", {}, "stock", "sku")]
        if version >= 2:
            lists += [("/orders", {}, "orders", "id"), ("/orders", {"customer": "Client 1"}, "orders", "id")]
        if version >= 3:
            lists += [("/orders", {"status": "cancelled"}, "orders", "id")]
        if version >= 6:
            lists += [("/shipments", {}, "shipments", "id")]
        self.cursors = []
        for path, params, member, name in lists:
            cursor = self.get(path, {**params, "limit": 3})["next"]
            following = self.get(path, {**params, "after": cursor, "limit": 20})[member]
            self.cursors.append((path, params, member, name, cursor, [item[name] for item in following]))

    # While a version is replaced

    def meanwhile(self, number, before):
        self.rough = True
        kinds = [self.some_adjustment, self.some_adjustment, self.some_look, self.something_new]
        if before >= 2:
            kinds += [self.some_order, self.some_order, self.last_units]
        if before >= 4:
            kinds += [self.some_hold, self.some_time]
        if before >= 6:
            kinds += [self.some_parcel]
        chance = random.Random(number)
        chance.choice(kinds)(chance, before)

    def something_new(self, chance, before):
        """What only the new version can do. Whatever comes of it must not be destroyed by an instance of the old one, which does not know of it."""
        lines = {self.busy(chance, before): chance.randint(1, 3)}
        more = {"customer": "New", "warehouse": chance.choice(("east", "west"))}
        if before == 3:
            # An old instance ignores the field, as it does with all that it does not know.
            order = self.order(lines, hold_ms=chance.randint(200, 3000), **more)
            if order.get("expires_at"):
                self.soon.append(order["id"])
        elif before == 4:
            end = time.time() + 40
            while "id" not in (order := self.order(lines, 201, 422, customer="New", allow_split=chance.random() < 0.5)):
                expect(time.time() < end, "nobody takes an order without a warehouse for 40 s, at last", order)
                time.sleep(0.1)
        else:
            order = self.order(lines, **more)
        if before == 2:
            self.move(order["id"], chance.choice(("confirm", "cancel")))
        if before == 5:
            self.move(order["id"], "confirm")
            self.move_shipment(self.start_shipment(order["id"], more["warehouse"]), *("pick", "pack", "ship")[: chance.randint(0, 3)])

    def busy(self, chance, before):
        return f"busy-{before}-{chance.randrange(3)}"

    def some_adjustment(self, chance, before):
        self.adjust(self.busy(chance, before), chance.choice(("east", "west")), chance.choice((-4, -1, 3, 6)))

    def some_look(self, chance, before):
        """At something that nobody changes now. Members that the new version adds may be there or not."""
        sku = chance.choice(self.ITEMS)
        rows = {row["warehouse"]: row for row in self.get(f"/products/{sku}/stock")["stock"]["warehouses"]}
        has(rows, self.stock[sku], f"stock of {sku}")
        if self.quiet:
            number = chance.choice(self.quiet)
            has(self.get(f"/orders/{number}")["order"], self.orders[number], f"order {number}")

    def some_order(self, chance, before):
        where = {} if before >= 5 and chance.random() < 0.4 else {"warehouse": chance.choice(("east", "west"))}
        order = self.order({f"busy-{before}-{number}": chance.randint(1, 3) for number in chance.sample(range(3), 2)}, customer="Meanwhile", **where)
        if before >= 3 and chance.random() < 0.6:
            self.move(order["id"], "confirm")
        if before >= 3 and chance.random() < 0.4:
            self.move(order["id"], "cancel")

    def last_units(self, chance, before):
        """Three units for all who want some."""
        sku, wanted = f"rare-{before}", chance.randint(1, 2)
        customer = f"Rare {next(self.serial)}"
        self.tries.begin()
        answer = self.order({sku: wanted}, 201, 409, customer=customer, warehouse="east")
        if "code" in answer:
            [short] = answer["shortages"]
            expect(answer["code"] == "insufficient_stock" and 0 <= short["available"] < wanted, "refused:", answer)
            if not self.tries.was_first():
                self.open.append(customer)
        elif before >= 3:
            self.move(answer["id"], "cancel")

    def some_hold(self, chance, before):
        order = self.order({self.busy(chance, before): 1}, customer="Meanwhile", warehouse="east", hold_ms=chance.randint(200, 3000))
        self.soon.append(order["id"])
        if chance.random() < 0.4:
            refusal = self.move(order["id"], "confirm", None, 200, 409)
            expect("code" not in refusal or refusal["status"] == "lapsed", "not confirmed:", refusal)

    def some_time(self, chance, before):
        """The holds from before end one after the other."""
        with self.lock:
            self.now = max(self.now + 150, self.orders[self.named["rush"]]["expires_at"] - 1000)
            self.server.clock(set_ms=self.now)

    def some_parcel(self, chance, before):
        order = self.order({self.busy(chance, before): 3}, customer="Meanwhile", warehouse="west")
        self.move(order["id"], "confirm")
        shipment = self.start_shipment(order["id"], "west")
        self.move_shipment(shipment, *chance.choice((("pick", "pack", "ship"), ("pick", "pack", "ship"), ("pick", "cancel"), ("pick",))))

    # The promises of the section "Upgrade"

    def first_request(self):
        self.rough = False
        for customer in self.open:
            for order in self.get("/orders", {"customer": customer})["orders"]:
                self.orders[order["id"]] = order
                for sku, warehouse, quantity in allocated(order):
                    self.shift(sku, warehouse, reserved=quantity)
        self.let_holds_end()
        self.catch_up()
        return "GET", f"/products/{next(reversed(self.products))}/stock"

    def checks(self, before):
        found = [("products and warehouses are there", self.check_catalog), ("the stock is there to the last unit", self.check_stock),
                 ("adjustments are there", self.check_adjustments)]
        if before >= 2:
            found.append(("orders are there", self.check_orders))
        if before >= 2 and self.version >= 3:
            found += [("orders are listed and counted by status", self.check_statuses), ("orders have their history", self.check_histories)]
        if before >= 6:
            found.append(("shipments are there", self.check_shipments))
        found += [("lists go on where they were left", self.check_cursors), ("keys stay bound", self.check_keys),
                  ("numbers and time go on", lambda: self.check_going_on(before)),
                  ("the last units are sold once", lambda: self.check_last_units(before))]
        if before >= 2 and self.version >= 3:
            found.append(("orders from before go on", self.check_moves))
        if before >= 2 and self.version >= 4:
            found.append(("an order without a hold gets none", self.check_no_hold))
        if self.version >= 5:
            found.append(("old stock is found by preference", lambda: self.check_preference(before)))
        if before >= 3 and self.version >= 6:
            found.append(("confirmed orders from before are shipped", self.check_shipping))
        if before >= 6:
            found.append(("shipments go on from where they were", lambda: self.check_parcels(before)))
        if before >= 4:
            found.append(("holds go on", lambda: self.check_holds(before)))
        found.append(("it all adds up in the end", self.check_end))
        return found

    def check_catalog(self):
        for path, member, name, known in (("/products", "products", "sku", self.products), ("/warehouses", "warehouses", "code", self.warehouses)):
            listed = self.all_of(path, member)
            expect([item[name] for item in listed] == list(known), "other", member, "or another order:", [item[name] for item in listed][:12])
            has(listed, list(known.values()), member)
            some = next(iter(known))
            has(self.get(f"{path}/{some}")[member[:-1]], known[some], some)

    def check_stock(self):
        shelves, totals = defaultdict(dict), {}
        for sku in self.products:
            shown = self.get(f"/products/{sku}/stock")["stock"]
            wanted = [{"warehouse": code, **level, "available": available(level)} for code, level in sorted(self.stock[sku].items())]
            has(shown["warehouses"], wanted, f"stock of {sku}")
            names = (*fields_of(self.version), "available")
            has(shown, {name: sum(row[name] for row in wanted) for name in names}, f"stock of {sku}")
            totals[sku] = shown["available"]
            for row in wanted:
                shelves[row["warehouse"]][sku] = {name: row[name] for name in names}
        for code in self.warehouses:
            rows = self.all_of(f"/warehouses/{code}/stock", "stock")
            has(rows, [{"sku": sku, **level} for sku, level in sorted(shelves[code].items())], f"stock of {code}")
        skus = list(self.products)[-50:]
        shown = self.get("/availability", {"skus": ",".join(skus)})["availability"]
        has(shown, [{"sku": sku, "available": totals[sku]} for sku in skus], "availability")

    def check_adjustments(self):
        for sku in self.products:
            listed = self.all_of(f"/products/{sku}/adjustments", "adjustments")
            expect([entry["seq"] for entry in listed] == list(range(1, len(self.entries[sku]) + 1)), len(listed), "adjustments of", sku)
            has(listed, [entry for _, entry in sorted(self.entries[sku].items())], f"adjustments of {sku}")

    def check_orders(self):
        listed = self.all_of("/orders", "orders")
        known = [order for _, order in sorted(self.orders.items())]
        expect([order["id"] for order in known] == list(range(1, len(known) + 1)), "the orders that were confirmed are not numbered without gaps")
        expect(len(listed) == len(known), len(listed), "orders instead of", len(known))
        has(listed, known, "orders")
        for name in ("Client 1", "Rush"):
            mine = [order for order in known if order["customer"] == name]
            has(self.all_of("/orders", "orders", customer=name), mine, f"orders of {name}")
        has(self.get(f"/orders/{known[0]['id']}")["order"], known[0], "the first order")

    def check_statuses(self):
        counted = Counter(order["status"] for order in self.orders.values())
        for status in statuses_of(self.version):
            listed = [order["id"] for order in self.all_of("/orders", "orders", status=status)]
            wanted = [number for number, order in sorted(self.orders.items()) if order["status"] == status]
            expect(listed == wanted, len(listed), "orders are listed as", status, "instead of", len(wanted), listed[:8], wanted[:8])
        shown = self.get("/orders/counts")["counts"]
        expect(shown == {status: counted[status] for status in statuses_of(self.version)}, "counts are", shown, "instead of", dict(counted))

    def check_histories(self):
        for number in sorted({*list(self.orders)[::12], *(id_ for name, id_ in self.named.items() if not name.startswith("shipment"))}):
            order = self.orders[number]
            wanted = [{"status": "pending", "at": order["created_at"], "reason": None}]
            for status, member in (("confirmed", "confirmed_at"), ("cancelled", "cancelled_at"), ("lapsed", "lapsed_at")):
                if order.get(member):
                    reason = order["cancel_reason"] if status == "cancelled" else None
                    wanted.append({"status": status, "at": order[member], "reason": reason})
            steps = self.get(f"/orders/{number}/history")["history"]
            if order["status"] in ("partially_shipped", "shipped"):
                expect(steps[-1]["status"] == order["status"], "history of", order, steps)
                steps = steps[: len(wanted)]
            has(steps, [{"seq": place, **step} for place, step in enumerate(wanted, 1)], f"history of order {number}")

    def check_shipments(self):
        listed = self.all_of("/shipments", "shipments")
        has(listed, [shipment for _, shipment in sorted(self.shipments.items())], "shipments")

    def check_cursors(self):
        for path, params, member, name, cursor, following in self.cursors:
            shown = [item[name] for item in self.get(path, {**params, "after": cursor, "limit": 200})[member]]
            expect(shown[: len(following)] == following, "after an old cursor of", path, params, "come", shown[:8], "instead of", following[:8])

    def check_keys(self):
        for path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 60)] + self.bound[-20:]:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, body, "gives", again.status_code, again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
            has(other.json()["error"], {"code": "idempotency_conflict"}, "error")

    def latest(self):
        times = [order[name] for order in self.orders.values() for name in order if name.endswith("_at") and name != "expires_at" and order[name]]
        return max(times + [entry["at"] for entries in self.entries.values() for entry in entries.values()])

    def check_going_on(self, before):
        latest, orders, sku = self.latest(), len(self.orders), f"both-{before}"
        entries = len(self.entries[sku])
        self.at_once(lambda number: self.adjust(sku, "west", number), range(1, 21))
        fresh = [self.entries[sku].get(number) for number in range(entries + 1, entries + 21)]
        expect(all(fresh), "numbers of new adjustments:", sorted(self.entries[sku])[-20:], "after", entries)
        expect(min(entry["at"] for entry in fresh) >= latest, "adjustments are from before", latest)
        if self.version >= 2:
            made = self.at_once(lambda number: self.order({sku: number}, warehouse="west"), range(1, 21))
            expect(sorted(order["id"] for order in made) == list(range(orders + 1, orders + 21)), "numbers of new orders after", orders)
            expect(min(order["created_at"] for order in made) >= latest, "orders are from before", latest)

    def check_last_units(self, before):
        """What orders from before have set aside is not there for others, and what is left goes to one of them."""
        if self.version < 2:
            return
        sku = f"last-{before}"
        left = available(self.stock[sku]["east"])
        expect(left == (5 if before < 2 else 1), "left are", left)
        answers = self.at_once(lambda _: self.order({sku: left}, 201, 409, warehouse="east"), range(8))
        winners = [answer for answer in answers if "id" in answer]
        expect(len(winners) == 1, len(winners), "orders got the last units")
        for answer in answers:
            if "code" in answer:
                has(answer, {"code": "insufficient_stock", "shortages": [{"sku": sku, "requested": left, "available": 0}]}, "refusal")
        body = {"sku": sku, "warehouse": "east", "reason": "lost", "delta": -1}
        has(self.post("/stock/adjustments", body, 409)["error"], {"code": "insufficient_stock", "available": 0}, "refusal")
        if self.version >= 3:
            self.cancel_at_once(winners[0]["id"])
            # All that are left can be had again, and not one more.
            self.order({sku: left + 1}, 409, warehouse="east")
            self.order({sku: left}, 201, warehouse="east")

    def cancel_at_once(self, number):
        """Many cancel the same order, and one of them does."""
        answers = self.at_once(lambda _: self.post(f"/orders/{number}/cancel", {}, 200, 409), range(6))
        done = [answer["order"] for answer in answers if "order" in answer]
        expect(len(done) == 1, "order", number, "was cancelled", len(done), "times")
        for answer in answers:
            if "error" in answer:
                has(answer["error"], {"code": "invalid_transition", "status": "cancelled"}, "refusal")
        self.free(self.orders[number])
        self.orders[number] = copy.deepcopy(done[0])

    def some_quiet(self, status, count):
        found = [number for number in self.quiet if self.orders[number]["status"] == status]
        expect(len(found) >= count, "only", len(found), "orders are", status)
        return found[:count]

    def check_moves(self):
        first, second, third = self.some_quiet("pending", 3)
        self.move(first, "confirm")
        has(self.move(first, "confirm", None, 409), {"code": "invalid_transition", "status": "confirmed"}, "refusal")
        self.cancel_at_once(second)
        self.move(third, "cancel", {"reason": "Too late"})
        self.cancel_at_once(first)
        shown = self.get(f"/orders/{first}/history")["history"]
        expect([step["status"] for step in shown] == ["pending", "confirmed", "cancelled"], "history of order", first, shown)
        for number in [number for number in self.quiet if self.orders[number]["status"] == "cancelled"][-2:]:
            has(self.move(number, "confirm", None, 409), {"code": "invalid_transition", "status": "cancelled"}, "refusal")

    def check_no_hold(self):
        [number] = self.some_quiet("pending", 1)
        has(self.move(number, "extend", {"hold_ms": 1000}, 409), {"code": "no_hold"}, "refusal")

    def check_preference(self, before):
        """The order in which warehouses from before are asked, first as it is and then as it is changed."""
        sku = self.SPLIT  # In no order.
        for change in (None, ("west", 3), ("east", 2)):
            if change:
                self.set_priority(*change)
            first, second = sorted(("east", "west"), key=lambda code: (self.warehouses[code]["priority"], code))
            wanted = [{"warehouse": code, "quantity": available(self.stock[sku][code])} for code in (first, second)]
            whole = sum(part["quantity"] for part in wanted)
            has(self.order({sku: whole}, 409, allow_split=False), {"code": "split_required"}, "refusal")
            order = self.order({sku: whole})
            has(order["lines"][0]["allocations"], wanted, "allocations")
            has(self.order({sku: 1}, 409), {"code": "insufficient_stock"}, "refusal")
            self.move(order["id"], "cancel")
            one = self.order({sku: 1})
            has(one["lines"][0]["allocations"], [{"warehouse": first, "quantity": 1}], "allocations")

    def ship_all(self, number):
        order = self.orders[number]
        for warehouse in sorted({place for _, place, _ in allocated(order)}):
            self.move_shipment(self.start_shipment(number, warehouse), "pick", "pack", "ship")
        has(self.get(f"/orders/{number}")["order"], self.orders[number], f"order {number}")
        expect(self.orders[number]["status"] == "shipped", "not all of order", number, "was shipped")
        has(self.move(number, "cancel", None, 409), {"code": "invalid_transition", "status": "shipped"}, "refusal")

    def check_shipping(self):
        for number in self.some_quiet("confirmed", 3):
            self.ship_all(number)
        if "two places" in self.named:
            self.ship_all(self.named["two places"])

    def check_parcels(self, before):
        """Each shipment goes on from the station where the version before left it."""
        named = self.named
        error = self.post(f"/orders/{named['order picking']}/cancel", {}, 409)["error"]
        has(error, {"code": "shipment_in_progress"}, "refusal")
        self.move_shipment(named["shipment picking"], "cancel")
        self.move(named["order picking"], "cancel")
        self.move_shipment(named["shipment picked"], "pack", "ship")
        self.move_shipment(named["shipment packed"], "ship")
        self.move_shipment(named["shipment second"], "cancel")
        for name in ("picked", "packed", "given up", "part"):
            # What is left goes in one more.
            number = named[f"order {name}"]
            error = self.post(f"/orders/{number}/shipments", {"warehouse": "east", "lines": [{"sku": f"parcel-{before}", "quantity": 11}]}, 409)["error"]
            has(error, {"code": "not_allocated", "open": 10 if name == "given up" else 6}, "refusal")
            self.ship_all(number)

    def check_holds(self, before):
        lapsed, late, longer = (self.named[name] for name in ("rush", "late", "longer"))
        has(self.move(lapsed, "confirm", None, 409), {"code": "invalid_transition", "status": "lapsed"}, "refusal")
        # What was set aside for those that have lapsed can all be had, at once.
        self.order({f"rush-{before}-{number}": self.RUSH_ORDERS for number in range(self.RUSH)}, warehouse="east")
        self.move(longer, "confirm")
        self.server.clock(set_ms=self.now)
        extended = self.move(late, "extend", {"hold_ms": 90 * HOUR_MS})
        self.server.clock(set_ms=extended["expires_at"] - 1)
        has(self.get(f"/orders/{late}")["order"], {"status": "pending"}, "just before its end")
        self.now = self.server.clock(set_ms=extended["expires_at"])
        self.pass_time()
        has(self.get(f"/orders/{late}")["order"], self.orders[late], "at its end")

    def check_end(self):
        self.check_stock()
        if self.version >= 2:
            self.check_orders()
        if self.version >= 3:
            self.check_statuses()
        if self.version >= 6:
            self.check_shipments()
