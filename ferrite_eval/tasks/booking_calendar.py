"""booking_calendar for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

What a client is told about a calendar can only be judged against what others did at the same time. So `Load` writes down every change with
the time between its sending and its answer, and every list, search and refusal likewise. When it is quiet, `Story` puts the changes in order
as far as that is known, and an answer is right if it shows the calendar after some of them, with no gap in that order.
"""

import json
import threading
import time
from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import quote

import httpx
from proxy import Faults
from task import PATIENCE_S, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CLOCK_MS = 1_800_000_000_000  # Where the harness starts the clock of the platform.
FIRST_DAY = (CLOCK_MS // DAY + 1) * DAY
FOREVER = float("inf")

# How the kinds of requests are called in the specification.
KINDS = {
    "book": "`POST /bookings` for a free time, with a key of its own",
    "rush": "two `POST /bookings` at once for the same time of a popular resource",
    "booking": "`GET /bookings/{id}`, any booking",
    "agenda": "`GET /resources/{id}/bookings` for three days, the first page",
    "mine": "`GET /customers/{customer}/bookings`, the first page, half of them with a `status`",
    "search": "`GET /resources/{id}/availability` for seven days, the first page",
    "several": "`GET /availability` for ten resources and 31 days, the first page",
    "cancel": "`POST /bookings/{id}/cancel`",
    "move": "`POST /bookings/{id}/reschedule` to a free time of another resource",
    "hold": "`POST /bookings` with `hold_minutes`, then `confirm`, `cancel` or nothing; counted as one",
    "join": "`POST /bookings` with `waitlist` or `hold_minutes` for a class, or `cancel` of such a booking",
}
# Keys and `status` come with checkpoint 3. The ones before must not speak of them.
EARLY_KINDS = {
    "book": (3, "`POST /bookings` for a free time"),
    "mine": (3, "`GET /customers/{customer}/bookings`, the first page"),
}

# The load divides time into cells of half an hour. Every day the resources are open from cell 12 up to cell 44, which is 06:00 to 22:00.
CELL = 30 * MINUTE
CELLS = DAY // CELL
OPENS, CLOSES = 12, 44
HOURS = [{"day": day, "from": OPENS * 30, "to": CLOSES * 30} for day in WEEKDAYS]


def moment(cell):
    return FIRST_DAY + cell * CELL


def cell_of(at):
    return (at - FIRST_DAY) // CELL


def takes_time(booking):
    return booking.get("status", "confirmed") in ("held", "confirmed")


def after_change(booking, at, **changes):
    """The booking after a change at this time. From checkpoint 14 on a booking shows when that was."""
    return {**booking, "revision": booking["revision"] + 1, **({"updated_at": at} if "updated_at" in booking else {}), **changes}


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


class Room:
    """A resource of the load."""

    def __init__(self, shown):
        self.id = shown["id"]
        self.capacity = shown.get("capacity", 1)
        self.after = shown.get("buffer_after", 0) // 30  # Cells.
        self.front = OPENS  # The load has given away what lies before this cell, or left it free for good.


class Event:
    """A change of one booking. It happened at one moment from `low` to `high`, by the clock of the load."""

    __slots__ = ("booking", "revision", "low", "high", "stamp", "number")

    def __init__(self, booking, revision, low, high, stamp):
        self.booking, self.revision, self.low, self.high, self.stamp = booking, revision, low, high, stamp
        # Bookings are numbered in the order in which they are made.
        self.number = booking if revision == 1 else None

    def precedes(self, other):
        """Whether it is known to have happened before the other one."""
        return (self.high < other.low
                or (self.stamp is not None and other.stamp is not None and self.stamp < other.stamp)
                or (self.number is not None and other.number is not None and self.number < other.number)
                or (self.booking == other.booking and self.revision < other.revision))


class Stay:
    """A booking at one place, from the event that put it there to the one that took it away."""

    __slots__ = ("booking", "room", "first", "last", "until", "seats", "begin", "end")

    def __init__(self, shown, room, begin):
        self.booking, self.room, self.begin, self.end = shown["id"], room, begin, None
        self.first, self.last = cell_of(shown["start"]), cell_of(shown["end"])  # `last` is the first cell after it.
        self.until = self.last + room.after  # And this the first one after its buffer.
        self.seats = shown.get("seats", 1)


class Story:
    """All changes, put in order as far as it is known.

    `log` has for each booking what the answers said: [(sent, answered, booking)]. `stored` is what is there in the end. Changes nobody
    was told of, such as an expiry, follow from it. `sent` has (when it was asked for, with what body) for each booking. `ticks` tells when the
    clock of the platform was set to what."""

    MOST_UNSETTLED = 14  # An answer that overlaps with more changes than this is not judged.

    def __init__(self, rooms, stored, log, sent, ticks):
        self.rooms, self.ticks = rooms, ticks
        self.events, self.versions = [], {}
        self.stays = defaultdict(list)  # room -> stays
        self.cells = defaultdict(list)  # (room, cell) -> stays that occupy it
        self.not_judged = 0
        for number, booking in stored.items():
            self.versions[number] = self.follow(booking, {shown.get("revision", 1): entry for entry in log.get(number, []) for shown in [entry[2]]},
                                                *sent[number])
        self.join_promotions()
        self.tighten()
        for versions in self.versions.values():
            self.place(versions)

    def tick_for(self, stamp):
        """When the clock was set to `stamp` or later: (sent, answered)."""
        place = bisect_left(self.ticks, (stamp,))
        return self.ticks[place][1:] if place < len(self.ticks) else (0.0, FOREVER)

    def follow(self, stored, known, first_sent, request):
        """[(event, booking after it)] for one booking."""
        versions = []
        for revision in range(1, stored.get("revision", 1) + 1):
            sent, answered, shown = known.get(revision, (0.0, FOREVER, None))
            if shown is None:
                later = known.get(revision + 1, (0, 0, None))[2]
                if revision == stored.get("revision", 1):
                    shown = stored
                elif revision == 1 and later is None:
                    # Nobody was told of it when it was made. Time or others have changed it since.
                    first = "held" if "hold_minutes" in request else "waitlisted"
                    shown = {**stored, "revision": 1, "status": first, "promoted_at": None}
                else:
                    expect(later and later.get("promoted_at"), "booking", stored["id"], "has a change that nobody asked for:", stored)
                    shown = {**later, "revision": revision, "status": "confirmed", "cancelled_at": None}
                sent = first_sent if revision == 1 else 0.0
            before = versions[-1][1]["status"] if versions else None
            status = shown.get("status", "confirmed")
            stamp = (shown["created_at"] if revision == 1 else shown["cancelled_at"] if status == "cancelled"
                     else shown["expires_at"] if status == "expired" else shown["promoted_at"] if before == "waitlisted" else None)
            if stamp is not None:
                sent = max(sent, self.tick_for(stamp)[0])
            if status == "expired":
                # Whoever asks once the clock was set finds it expired.
                answered = self.tick_for(stamp)[1]
            event = Event(stored["id"], revision, sent, answered, stamp)
            self.events.append(event)
            versions.append((event, shown))
        return versions

    def join_promotions(self):
        """Who moves up does so together with the change that made room, if it is clear which one that was."""
        causes = defaultdict(list)
        for versions in self.versions.values():
            for (_, before), (event, after) in zip(versions, versions[1:]):
                if takes_time(before) and not takes_time(after):
                    causes[after["resource_id"], event.stamp].append(event)
        for versions in self.versions.values():
            for place, (event, shown) in enumerate(versions):
                if place and versions[place - 1][1].get("status") == "waitlisted" and takes_time(shown):
                    found = causes[shown["resource_id"], event.stamp]
                    if len(found) == 1:
                        self.events.remove(event)
                        versions[place] = found[0], shown

    def tighten(self):
        """What happened in a known order lies between its neighbours. Twice, since each order helps the other."""
        for _ in range(2):
            for order in (lambda event: event.number, lambda event: event.stamp):
                groups = defaultdict(list)
                for event in self.events:
                    if order(event) is not None:
                        groups[order(event)].append(event)
                least = 0.0
                for key in sorted(groups):
                    for event in groups[key]:
                        event.low = max(event.low, least)
                    least = max(least, *(event.low for event in groups[key]))
                most = FOREVER
                for key in sorted(groups, reverse=True):
                    for event in groups[key]:
                        event.high = min(event.high, most)
                    most = min(most, *(event.high for event in groups[key]))

    def place(self, versions):
        stay = None
        for event, shown in versions:
            place = (shown["resource_id"], shown["start"], shown["end"]) if takes_time(shown) else None
            if stay and place == (stay.room.id, moment(stay.first), moment(stay.last)):
                continue
            if stay:
                stay.end = event
                stay = None
            if place:
                stay = Stay(shown, self.rooms[shown["resource_id"]], event)
                self.stays[stay.room.id].append(stay)
                for cell in range(stay.first, stay.until):
                    self.cells[stay.room.id, cell].append(stay)

    # Judging an answer

    @staticmethod
    def moments(events):
        """The sets of these events that can be all that had happened at one moment."""
        events = sorted(events, key=lambda event: (event.low, event.stamp or 0, event.number or 0))
        needs = [[place for place in range(k) if events[place].precedes(event)] for k, event in enumerate(events)]

        def extend(place, chosen):
            if place == len(events):
                yield {events[k] for k in chosen}
                return
            yield from extend(place + 1, chosen)
            if all(k in chosen for k in needs[place]):
                yield from extend(place + 1, chosen | {place})

        return extend(0, frozenset())

    def judge(self, sent, answered, questions):
        """Whether all questions have a right answer at one moment between `sent` and `answered`. A question is (stays it depends on,
        function of those that are there). Returns None, or what is wrong."""
        open_questions, events = [], set()
        for stays, right in questions:
            unsettled = {event for stay in stays for event in (stay.begin, stay.end)
                         if event and event.low <= answered and event.high >= sent}
            if unsettled:
                open_questions.append((stays, right))
                events |= unsettled
            elif not right(self.there(stays, sent, ())):
                return f"at no moment, {[(s.booking, s.first, s.last) for s in stays][:6]}"
        if len(events) > self.MOST_UNSETTLED:
            self.not_judged += 1
            return None
        for happened in self.moments(events):
            if all(right(self.there(stays, sent, happened)) for stays, right in open_questions):
                return None
        return f"no order of {len(events)} changes explains it, {[(s.booking, s.first, s.last) for q in open_questions for s in q[0]][:8]}"

    @staticmethod
    def there(stays, sent, happened):
        return [stay for stay in stays if (stay.begin.high < sent or stay.begin in happened)
                and not (stay.end and (stay.end.high < sent or stay.end in happened))]

    def occupying(self, room, first, until):
        """Stays that occupy any of these cells, by start and booking."""
        found = {stay for cell in range(first, until) for stay in self.cells.get((room, cell), ())}
        return sorted(found, key=lambda stay: (stay.first, stay.booking))

    def seats_free(self, room, stays, first, until):
        taken = [sum(stay.seats for stay in stays if stay.first <= cell < stay.until) for cell in range(first, until)]
        return self.rooms[room].capacity - max(taken)


class Load(BaseLoad):
    MIX = {
        1: {"book": 40, "rush": 10, "booking": 15, "agenda": 20, "mine": 15},
        2: {"book": 27, "rush": 8, "booking": 10, "agenda": 10, "mine": 10, "search": 25, "several": 10},
        3: {"book": 20, "rush": 8, "booking": 8, "agenda": 8, "mine": 10, "search": 20, "several": 10, "cancel": 8, "move": 8},
        4: {"book": 14, "rush": 8, "booking": 8, "agenda": 8, "mine": 8, "search": 18, "several": 10, "cancel": 8, "move": 6, "hold": 12},
        6: {"book": 12, "rush": 6, "booking": 8, "agenda": 6, "mine": 6, "search": 16, "several": 10, "cancel": 6, "move": 6, "hold": 10, "join": 14},
    }
    ROOMS, POPULAR, CLASSES, CUSTOMERS = 30, 4, 4, 40
    SEATS = 12  # Of a class.
    # The clock of the platform goes on while there is load, five times as fast as time. So a hold of a minute lasts for 12 seconds, and a
    # message that was not acknowledged comes again after 6.
    TICK_S, TICK_MS = 0.05, 250

    def setup(self):
        self.ticks = [(self.server.clock(advance_ms=0), 0.0, 0.0)]
        self.quiet = threading.Event()
        self.twins = ThreadPoolExecutor(64)
        self.log = defaultdict(list)  # booking -> [(sent, answered, booking)]
        self.sent = {}  # (customer, resource, start) -> (when it was sent first, body) of every booking that was asked for
        self.refused = set()  # those that were refused, and by no chance made all the same
        self.turned_away = []  # (reason, whether it was made all the same) of `refuse`
        self.answers = []  # (sent, answered, what, details) of the reads and refusals to be judged when it is quiet
        self.replays = []  # (path, body, key, status, answer)
        self.steady, self.loose = [], []  # bookings that stay as they are, and those that can be changed
        self.given_back = []  # (from which time of the platform on, room, first cell, cells)
        self.late = []  # holds to be confirmed when they are about to run out
        self.guests = []  # bookings of classes that can be cancelled
        self.rushed = 0
        self.customers = [f"client-{self.seed}-{number}" for number in range(self.CUSTOMERS)]
        plain = {"kind": "room", "hours": HOURS}
        airing = {"buffer_after": 30} if self.checkpoint >= 5 else {}
        self.rooms = {}
        self.usual = [self.add_room({"name": f"Room {n}", **plain, **(airing if n % 3 == 0 else {})}) for n in range(self.ROOMS)]
        self.popular = [self.add_room({"name": f"Popular {n}", **plain}) for n in range(self.POPULAR)]
        classes = range(self.CLASSES if self.checkpoint >= 6 else 0)
        self.classes = [self.add_room({"name": f"Class {n}", **plain, "capacity": self.SEATS}) for n in classes]
        self.hot = [*self.usual[:2], *self.popular[:1], *self.classes[:1]]
        self.lessons = {room.id: [OPENS, 0] for room in self.classes}  # The lesson everybody wants to join now, and how many have asked.
        self.ticker = threading.Thread(target=self.go_on, args=(self.server.process,), daemon=True)
        self.ticker.start()

    def add_room(self, body):
        room = Room(self.answer("POST", "/resources", 201, json=body)["resource"])
        self.rooms[room.id] = room
        return room

    def go_on(self, process):
        """Move the clock until it is quiet or this server ends. If a call fails, the clock may have moved all the same. So the next tick counts from
        the time at which the failed one was sent."""
        since = None
        while not self.quiet.wait(self.TICK_S) and process.poll() is None:
            since = since or time.perf_counter()
            try:
                now = self.server.clock(advance_ms=self.TICK_MS)
            except (httpx.HTTPError, ValueError, KeyError):
                continue
            self.ticks.append((now, since, time.perf_counter()))
            since = None

    @property
    def now(self):
        return self.ticks[-1][0]

    def hold_still(self):
        """Stop the clock. A tick may be under way, and holds would run out by it after an audit has read the time."""
        self.quiet.set()
        self.ticker.join()

    def size(self):
        return len(self.log)

    def fill_one(self, chance):
        self.book(chance)

    def send(self, request):
        faults = self.server.proxy and self.server.proxy.faults
        # Other parts put something else in its place, which has no `random` and no `done`.
        if isinstance(faults, Faults) and "decide" not in vars(faults):
            faults.decide = self.stubborn(faults)
        return super().send(request)

    @staticmethod
    def stubborn(faults):
        """The SDK sends a call that broke off once more by itself, so that the application would hardly ever see a call fail. Three times out
        of ten the repetition now fails as well. And one more commit in twelve takes effect without an answer, twice, since what a program does then
        shows only if somebody else commits in between."""
        decide, again = faults.decide, set()

        def stubborn(op, *body):
            if op in again:
                again.discard(op)
                faults.done[f"refuse {op} again"] += 1
                return "refuse"
            verdict = decide(op, *body)
            if verdict is None and op.startswith(("a.commit", "s.put")) and faults.random.random() < 0.08:
                faults.done[f"lose {op}"] += 1
                again.add(op)
                return "lose"
            if verdict in ("refuse", "lose") and faults.random.random() < 0.3:
                again.add(op)
            return verdict

        return stubborn

    # Requests that change something

    def change(self, path, body, key=None, **headers):
        """Send it until there is an answer: (response, sent first, sent last, answered). If it was sent once, the first two are the same.
        Without a key it is sent once."""
        headers |= {"Idempotency-Key": key} if key else {}
        first = sent = time.perf_counter()
        while True:
            try:
                response = self.http.post(path, json=body, headers=headers)
                facts = f"POST {path}: {response.status_code} {response.text[:200]}"
                if response.status_code < 500:
                    return response, first, sent, time.perf_counter()
            except httpx.TransportError as error:
                facts = f"POST {path}: {type(error).__name__}"
            if not self.patient:
                raise ValueError(facts)
            if not key:
                raise Unknown(facts)
            if time.perf_counter() > first + PATIENCE_S:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)
            sent = time.perf_counter()

    def key_for(self, chance, needed=True):
        """Before checkpoint 3 a key has no meaning. In bad times some clients book without one."""
        keyed = self.checkpoint >= 3 and (needed or not (self.patient and chance.random() < 0.2))
        return self.key() if keyed else None

    def make(self, chance, room, first, cells, customer, **fields):
        """Ask for a booking. Returns it, or None if it was refused because others have the time."""
        body = {"resource_id": room.id, "customer": customer, "start": moment(first), "end": moment(first + cells), **fields}
        name = customer, room.id, body["start"]
        self.sent[name] = time.perf_counter(), body
        key = self.key_for(chance, needed=False)
        response, begun, sent, answered = self.change("/bookings", body, key)
        if response.status_code == 409:
            error = response.json()["error"]
            expect(error["code"] == "slot_taken", "a booking was refused with", error)
            self.answers.append((sent, answered, "refusal", (body, error)))
            if begun == sent:
                self.refused.add(name)  # Otherwise one that got no answer may still be carried out.
            return None
        expect(response.status_code == 201, "POST /bookings:", response.status_code, response.text)
        booking = response.json()["booking"]
        self.check_new(booking, body)
        self.note(begun, answered, booking)
        if key and chance.random() < 0.1:
            self.replays.append(("/bookings", body, key, 201, response.json()))
        return booking

    def some(self, chance, rooms):
        """The resources to choose from. In bad times most requests meet on a few of them, so that they really get in each other's way."""
        return [room for room in rooms if room in self.hot] or rooms if self.patient and chance.random() < 0.6 else rooms

    def check_new(self, booking, body):
        has(booking, {name: body[name] for name in ("resource_id", "customer", "start", "end")}, "booking")
        if self.checkpoint >= 3:
            waits = body.get("waitlist") and booking["status"] == "waitlisted"
            status = "held" if "hold_minutes" in body else "waitlisted" if waits else "confirmed"
            has(booking, {"status": status, "revision": 1, "cancelled_at": None}, "booking")
        if self.checkpoint >= 4:
            ends = booking["created_at"] + body["hold_minutes"] * MINUTE if "hold_minutes" in body else body["start"] if waits else None
            has(booking, {"expires_at": ends}, "booking")
        if self.checkpoint >= 6:
            has(booking, {"seats": body.get("seats", 1), "promoted_at": None}, "booking")

    def note(self, sent, answered, booking):
        with self.lock:
            if booking.get("revision", 1) == 1:
                expect(booking["id"] not in self.log, "booking", booking["id"], "was given twice")
            self.log[booking["id"]].append((sent, answered, booking))

    def last(self, number):
        with self.lock:
            return self.log[number][-1][2]

    def alter(self, chance, booking, what, body, **expected):
        """Confirm, cancel or move a booking that nobody else changes, half of the time only as it is known."""
        path, key = f"/bookings/{booking['id']}/{what}", self.key_for(chance)
        known = {"If-Match": str(booking["revision"])} if chance.random() < 0.5 and booking["status"] != "waitlisted" else {}
        response, begun, _, answered = self.change(path, body, key, **known)
        expect(response.status_code == 200, "POST", path, response.status_code, response.text)
        changed = response.json()["booking"]
        has(changed, {"id": booking["id"], "customer": booking["customer"], **expected}, "booking")
        moved_up = 1 if booking["status"] == "waitlisted" and changed.get("promoted_at") else 0
        expect(changed["revision"] == booking["revision"] + 1 + moved_up, "revision", changed["revision"], "after", booking["revision"])
        self.note(begun, answered, changed)
        if chance.random() < 0.1:
            self.replays.append((path, body, key, 200, response.json()))
        return changed

    def claim(self, chance):
        """(room, first cell, cells) that nobody else has. The calendars fill up from the front, with few gaps."""
        with self.lock:
            if self.given_back and chance.random() < 0.5:
                due, room, first, cells = self.given_back[0]
                if due <= self.now:
                    self.given_back.pop(0)
                    return room, first, cells
            room, cells = chance.choice(self.some(chance, self.usual)), chance.randint(1, 4)
            first = room.front + (chance.randint(1, 2) if chance.random() < 0.15 else 0)
            if first % CELLS + cells > CLOSES:
                first = first - first % CELLS + CELLS + OPENS
            room.front = first + cells + room.after
            if room.front % CELLS >= CLOSES or room.front % CELLS < OPENS:
                room.front = first - first % CELLS + CELLS + OPENS
            return room, first, cells

    def give_back(self, room, first, cells, due=0):
        with self.lock:
            self.given_back.append((due, room, first, cells))

    def customer_for(self, chance, room, first):
        """Somebody who has never asked for this time, so that every booking can be told from all others."""
        while True:
            customer = chance.choice(self.customers)
            if (customer, room.id, moment(first)) not in self.sent:
                return customer

    def book(self, chance, keep=True, **fields):
        """Book a free time. `keep`: other requests can use the booking from then on."""
        room, first, cells = self.claim(chance)
        booking = self.make(chance, room, first, cells, self.customer_for(chance, room, first), **fields)
        expect(booking, "a free time was refused: room", room.id, "cell", first)
        if keep and not fields:
            with self.lock:
                (self.loose if chance.random() < 0.3 else self.steady).append(booking["id"])
        return booking

    def rush(self, chance):
        """Two want the same time at once. A day of the popular rooms has 64 times to give; go on to the next when many are gone."""
        room, day = chance.choice(self.some(chance, self.popular)), self.rushed // 40 + chance.randint(0, 1)
        first = day * CELLS + chance.randrange(OPENS, CLOSES, 2)
        fields = {"hold_minutes": 1} if self.checkpoint >= 4 and chance.random() < 0.3 else {}
        names = [f"rush-{self.key()}" for _ in range(2)]
        # Each of the two gets a generator of its own, since they run at the same time.
        chances = [type(chance)(chance.random()) for _ in names]
        other = self.twins.submit(self.make, chances[1], room, first, 2, names[1], **fields)
        made = [self.make(chances[0], room, first, 2, names[0], **fields), other.result()]
        with self.lock:
            self.rushed += sum(booking is not None for booking in made)
            self.loose += [booking["id"] for booking in made if booking and not fields]
        if None not in made:
            # Whoever has to ask for a long time can come after the end of the other one's hold. Else `audit_capacity` would find it too.
            first, second = sorted(made, key=lambda booking: booking["id"])
            over = first.get("expires_at")
            expect(over and second["created_at"] >= over, "two bookings for the same time:", made)

    def take_loose(self, chance):
        with self.lock:
            place = chance.randrange(len(self.loose)) if self.loose else None
            return self.log[self.loose.pop(place)][-1][2] if place is not None else None

    def cancel(self, chance):
        booking = self.take_loose(chance) or self.book(chance, keep=False)
        self.alter(chance, booking, "cancel", {}, status="cancelled", start=booking["start"])
        self.free_place(booking)

    def free_place(self, booking, due=0):
        room = self.rooms[booking["resource_id"]]
        if room in self.usual:
            first = cell_of(booking["start"])
            self.give_back(room, first, cell_of(booking["end"]) - first, due)

    def move(self, chance):
        booking = self.take_loose(chance) or self.book(chance, keep=False)
        room, first, cells = self.claim(chance)
        body = {"start": moment(first), "end": moment(first + cells), "resource_id": room.id}
        self.alter(chance, booking, "reschedule", body, status="confirmed", **body)
        self.free_place(booking)
        with self.lock:
            self.loose.append(booking["id"])

    def hold(self, chance):
        with self.lock:
            ending = [booking for booking in self.late if booking["expires_at"] <= self.now + 2_000]
            if ending:
                self.late.remove(ending[0])
        if ending:
            return self.confirm_late(chance, ending[0])
        fate = chance.choices(("confirm", "cancel", "leave", "late"), (35, 15, 35, 15))[0]
        booking = self.book(chance, hold_minutes=60 if fate in ("confirm", "cancel") else 1)
        if fate == "confirm":
            self.alter(chance, booking, "confirm", {}, status="confirmed", expires_at=None)
        elif fate == "cancel":
            self.alter(chance, booking, "cancel", {}, status="cancelled", expires_at=None)
            self.free_place(booking)
        elif fate == "leave":
            self.free_place(booking, due=booking["expires_at"])
        else:
            with self.lock:
                self.late.append(booking)

    def confirm_late(self, chance, booking):
        """It may be too late, and then it stays so."""
        path = f"/bookings/{booking['id']}/confirm"
        response, begun, _, answered = self.change(path, {}, self.key_for(chance))
        if response.status_code == 200:
            confirmed = response.json()["booking"]
            expect(booking.get("updated_at", 0) <= confirmed.get("updated_at", 0) < booking["expires_at"], "updated_at of", confirmed)
            has(confirmed, after_change(booking, confirmed.get("updated_at"), status="confirmed", expires_at=None), "booking")
            self.note(begun, answered, confirmed)
        else:
            expect(response.status_code == 409 and response.json()["error"]["code"] == "hold_expired", path, response.status_code, response.text)
            expect(self.server.clock(advance_ms=0) >= booking["expires_at"], "hold", booking["id"], "expired too early")
            self.free_place(booking)

    def join(self, chance):
        """Classes are full soon, so most wait. One in four requests gives up a place or stops waiting."""
        with self.lock:
            guest = self.guests.pop(chance.randrange(len(self.guests))) if self.guests and chance.random() < 0.25 else None
        if guest:
            self.alter(chance, self.last(guest), "cancel", {}, status="cancelled")
            return
        room = chance.choice(self.some(chance, self.classes))
        with self.lock:
            lesson = self.lessons[room.id]
            if lesson[1] == 16:
                following = lesson[0] + 2
                lesson[:] = [following if following % CELLS < CLOSES else following - following % CELLS + CELLS + OPENS, 0]
            lesson[1] += 1
            first = lesson[0]
        fields = {"hold_minutes": 1} if chance.random() < 0.25 else {"waitlist": True}
        booking = self.make(chance, room, first, 2, f"guest-{self.key()}", seats=chance.randint(1, 4), **fields)
        if booking and "waitlist" in fields:
            with self.lock:
                self.guests.append(booking["id"])

    # Requests that read

    def booking(self, chance):
        with self.lock:
            number = chance.choice(self.steady)
        has(self.answer("GET", f"/bookings/{number}", 200)["booking"], self.last(number), "booking")

    def agenda(self, chance):
        room = chance.choice(self.some(chance, self.usual + self.popular))
        days = chance.randint(0, max(0, room.front // CELLS - 1) if room in self.usual else self.rushed // 40)
        self.look_at_agenda(room, days * CELLS, (days + 3) * CELLS, 50)

    def look_at_agenda(self, room, first, until, limit):
        sent = time.perf_counter()
        page = self.answer("GET", f"/resources/{room.id}/bookings", 200, params={"from": moment(first), "to": moment(until), "limit": limit})
        shown = [(b["start"], b["id"], b["end"]) for b in page["bookings"]]
        expect(shown == sorted(shown), "order of the bookings of resource", room.id)
        expect(page["next"] is None or len(shown) == limit, "a page that is not full has a next one")
        expect(all(takes_time(b) and b["resource_id"] == room.id for b in page["bookings"]), "what the list of resource", room.id, "shows")
        self.answers.append((sent, time.perf_counter(), "agenda", (room.id, first, until, shown, page["next"] is None)))
        return page["bookings"]

    def mine(self, chance):
        customer = chance.choice(self.customers)
        status = {"status": "confirmed"} if self.checkpoint >= 3 and chance.random() < 0.5 else {}
        with self.lock:
            wanted = [number for number in self.steady if self.log[number][0][2]["customer"] == customer]
        page = self.answer("GET", f"/customers/{customer}/bookings", 200, params={"limit": 50, **status})
        shown = {b["id"]: b for b in page["bookings"]}
        expect(list(shown) == sorted(shown) and len(shown) == len(page["bookings"]), "order of the bookings of", customer)
        expect(page["next"] is None or len(shown) == 50, "a page that is not full has a next one")
        for booking in shown.values():
            has(booking, {"customer": customer, **status}, "booking")
        for number in wanted:
            if page["next"] is None or number <= max(shown):
                expect(number in shown, "booking", number, "is missing for", customer)
                has(shown[number], self.last(number), "booking")

    def search(self, chance):
        room = chance.choice(self.some(chance, self.usual + self.popular + self.classes))
        self.look_for_slots([room], chance.randint(0, 3), 7, chance.randint(2, 3), self.party(chance))

    def several(self, chance):
        rooms = chance.sample(self.usual + self.popular + self.classes, 10)
        if self.patient:
            rooms = [*self.hot, *(room for room in rooms if room not in self.hot)][:10]
        self.look_for_slots(rooms, 0, 31, chance.randint(2, 4), self.party(chance), together=True)

    def party(self, chance):
        return chance.randint(2, 4) if self.checkpoint >= 6 and chance.random() < 0.3 else 1

    def look_for_slots(self, rooms, day, days, cells, seats, together=False, limit=50):
        params = {"from": moment(day * CELLS), "to": moment((day + days) * CELLS), "duration": cells * 30, "step": 30, "limit": limit}
        params |= {"seats": seats} if seats > 1 else {}
        path = "/availability" if together else f"/resources/{rooms[0].id}/availability"
        if together:
            params = {"resources": ",".join(str(room.id) for room in rooms), **params}
        sent = time.perf_counter()
        page = self.answer("GET", path, 200, params=params)
        answered = time.perf_counter()
        slots = [(slot["start"], slot.get("resource_id", rooms[0].id), slot.get("seats_free", 1)) for slot in page["slots"]]
        expect(slots == sorted(slots) and len(set(slots)) == len(slots), "order of the slots")
        expect(all(slot["end"] - slot["start"] == cells * CELL for slot in page["slots"]), "length of the slots")
        expect(self.checkpoint < 6 or all("seats_free" in slot for slot in page["slots"]), "seats_free is missing")
        expect(page["next"] is None or len(slots) == limit, "a page that is not full has a next one")
        self.answers.append((sent, answered, "slots", (sorted(room.id for room in rooms), day, days, cells, seats, slots, page["next"] is None)))

    # For the part `refusals`

    # What can stand against a change for a while, and from which checkpoint on. Each is a method that sets the scene and returns the request, as
    # (method, path, body, further headers), the code it is refused with, a function that takes the reason away, and one that tells whether the
    # change was made all the same.
    REASONS = {"absent": 1, "taken": 3, "outdated": 3, "too_far": 5, "recurring": 7, "together": 8, "closed": 9, "too_early": 10, "limited": 10,
               "no_member": 12, "no_zone": 13}

    def refuse(self, number, about_to_refuse):
        """Ask for a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before the request, when everything before it is answered."""
        self.ask("/resources", {"limit": 1})  # Wait until the service is back.
        reasons = [reason for reason, since in self.REASONS.items() if since <= self.checkpoint]
        reason = reasons[number % len(reasons)]
        (method, path, body, headers), code, take_away, was_made = getattr(self, reason)(f"late-{self.seed}-{number}", FIRST_DAY + 2 * DAY + 10 * HOUR)
        if self.checkpoint >= 3 and (number + number // len(reasons)) % 2:
            headers = {**headers, "Idempotency-Key": self.key()}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code >= 400 and response.json()["error"]["code"] == code, reason, "was not refused:", response.status_code, response.text)
        self.turned_away.append((reason, was_made))
        take_away()
        return True

    def audit_refusals(self):
        self.hold_still()
        made = [reason for reason, was_made in self.turned_away if was_made()]
        expect(not made, f"{len(made)} of {len(self.turned_away)} refused changes were made later:", made)

    def surely(self, method, path, body, status=200):
        """A change for the scene. With a key it is sent again until it is answered."""
        return self.answer(method, path, status, json=body, headers={"Idempotency-Key": self.key()} if self.checkpoint >= 3 else {})

    def late_room(self, name, **more):
        always = [{"day": day, "from": 0, "to": 1440} for day in WEEKDAYS]
        return self.surely("POST", "/resources", {"name": name, "kind": "room", "hours": always, **more}, 201)["resource"]["id"]

    def late_body(self, room, customer, start, **more):
        return {"resource_id": room, "customer": customer, "start": start, "end": start + HOUR, **more}

    def late_booking(self, room, start, customer="first"):
        return self.surely("POST", "/bookings", self.late_body(room, customer, start), 201)["booking"]["id"]

    def gives_up(self, number):
        return lambda: self.surely("POST", f"/bookings/{number}/cancel", {})

    def has_booked(self, customer, start):
        return lambda: any(booking["start"] == start for booking in self.ask(f"/customers/{customer}/bookings")["bookings"])

    def absent(self, name, start):
        coming = len(self.ask("/resources", {"limit": 200})["resources"]) + 1
        return (("POST", "/bookings", self.late_body(coming, name, start), {}), "resource_not_found", lambda: self.late_room(name),
                self.has_booked(name, start))

    def taken(self, name, start):
        room = self.late_room(name)
        return (("POST", "/bookings", self.late_body(room, name, start), {}), "slot_taken", self.gives_up(self.late_booking(room, start)),
                self.has_booked(name, start))

    def outdated(self, name, start):
        """The revision that the client expects comes only later."""
        number = self.late_booking(self.late_room(name), start)
        return (("POST", f"/bookings/{number}/cancel", {}, {"If-Match": "2"}), "revision_mismatch",
                lambda: self.surely("POST", f"/bookings/{number}/reschedule", {"start": start + HOUR, "end": start + 2 * HOUR}),
                lambda: self.ask(f"/bookings/{number}")["booking"]["status"] == "cancelled")

    def too_far(self, name, start):
        room = self.late_room(name, max_horizon=60)
        return (("POST", "/bookings", self.late_body(room, name, start), {}), "too_far",
                lambda: self.surely("PATCH", f"/resources/{room}", {"max_horizon": None}), self.has_booked(name, start))

    def recurring(self, name, start):
        room = self.late_room(name)
        body = self.late_body(room, name, start, rule={"unit": "day", "count": 3})
        return (("POST", "/series", body, {}), "series_conflict", self.gives_up(self.late_booking(room, start + DAY)), self.has_booked(name, start))

    def together(self, name, start):
        rooms = [self.late_room(name), self.late_room(name)]
        body = {"resource_ids": rooms, "customer": name, "start": start, "end": start + HOUR}
        return (("POST", "/bookings", body, {}), "slot_taken", self.gives_up(self.late_booking(rooms[1], start)), self.has_booked(name, start))

    def closed(self, name, start):
        room = self.late_room(name)
        closure = self.surely("POST", "/closures", {"resource_ids": [room], "start": start, "end": start + DAY, "reason": name}, 201)["closure"]["id"]
        return (("POST", "/bookings", self.late_body(room, name, start), {}), "closed",
                lambda: self.surely("POST", f"/closures/{closure}/lift", {}), self.has_booked(name, start))

    def too_early(self, name, _):
        """A no-show before the start, which would cost a fee. Time takes the reason away. A request keeps its stamp when it is delivered again, so
        something has to change after the start. The jump of the clock is shorter than a lease, or the request would come again before that."""
        room, start = self.late_room(name, no_show_fee=100), (self.now // MINUTE + 2) * MINUTE
        number = self.late_booking(room, start)
        while self.now < start - 20_000:
            time.sleep(0.05)

        def let_it_start():
            self.server.clock(set_ms=start)
            self.late_room(name)

        return (("POST", f"/bookings/{number}/no-show", {}, {}), "booking_not_started", let_it_start,
                lambda: self.ask(f"/bookings/{number}")["booking"]["status"] == "no_show")

    def limited(self, name, start):
        room = self.late_room(name, booking_limit={"max": 1, "per": "day"})
        return (("POST", "/bookings", self.late_body(room, name, start), {}), "limit_reached",
                self.gives_up(self.late_booking(room, start + 2 * HOUR, name)), self.has_booked(name, start))

    def no_member(self, name, start):
        room = self.late_room(name)
        pool = self.surely("POST", "/pools", {"name": name, "resource_ids": [room], "strategy": "first"}, 201)["pool"]["id"]
        body = {"pool_id": pool, "customer": name, "start": start, "end": start + HOUR}
        return (("POST", "/bookings", body, {}), "pool_unavailable", self.gives_up(self.late_booking(room, start)), self.has_booked(name, start))

    def no_zone(self, name, _):
        return (("PUT", f"/customers/{name}/zone", {"zone": name}, {}), "zone_not_found",
                lambda: self.surely("PUT", f"/zones/{name}", {"offset": 60}, 201),
                lambda: self.ask(f"/customers/{name}/zone")["zone"] is not None)

    # When it is quiet

    def audits(self):
        self.hold_still()
        self.stored, self.story = {}, None
        found = [("every confirmed booking is there once, and nothing else", self.audit_bookings),
                 ("the lists agree with the bookings", self.audit_lists),
                 ("no resource was ever booked beyond its capacity", self.audit_capacity),
                 ("every answer was true at one moment", self.audit_answers)]
        if self.checkpoint >= 2:
            found.append(("a search of ten resources shows one moment", self.audit_one_moment))
        if self.checkpoint >= 3:
            found.append(("repeated requests get the same answer", self.audit_replays))
        if self.checkpoint >= 6:
            found.append(("whoever waits moves up as soon as there is room", self.audit_waiting))
        if self.checkpoint >= 4:
            found.append(("holds run out on time", self.audit_holds))
        if self.checkpoint >= 3 and self.patient and self.server.proxy:
            found.append(("what was refused stays refused when it is delivered again", self.audit_redelivery))
        if self.checkpoint >= 6 and self.patient and self.server.proxy:
            found.append(("a crowd moves up at once, whoever dies meanwhile", self.audit_crowd))
        return found

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def read_all(self):
        """Every booking by its number, until there is none."""
        numbers = range(1, max(self.log, default=0) + 1)
        with ThreadPoolExecutor(8) as pool:
            stored = dict(zip(numbers, pool.map(lambda number: self.ask(f"/bookings/{number}")["booking"], numbers)))
        number = len(stored) + 1
        while (response := self.http.get(f"/bookings/{number}")).status_code == 200:
            stored[number] = response.json()["booking"]
            number += 1
        expect(response.status_code == 404, "GET /bookings after the last one:", response.status_code, response.text)
        return stored

    def audit_bookings(self):
        now = self.server.clock(advance_ms=0)
        stored = self.read_all()
        sent = {}
        seen = set()
        for number, booking in stored.items():
            if number in self.log:
                self.check_last(self.log[number][-1][2], booking, now)
                first = self.log[number][0][2]
                name = first["customer"], first["resource_id"], first["start"]
            else:
                # Nobody was told of it. Then it is there as it was sent.
                name = booking["customer"], booking["resource_id"], booking["start"]
                expect(name in self.sent, "nobody asked for", booking)
                expect(name not in self.refused, "it was refused, and is there:", booking)
                has(booking, {"end": self.sent[name][1]["end"]}, "booking")
            expect(name not in seen, "made twice:", booking)
            seen.add(name)
            sent[number] = self.sent[name]
        self.stored = stored
        self.story = Story(self.rooms, stored, self.log, sent, self.ticks)

    def check_last(self, last, booking, now):
        """A booking is as its last answer showed it, but for what time and others do to it."""
        expected = last
        if booking.get("promoted_at") and last["status"] == "waitlisted":
            expected = after_change(last, booking["promoted_at"], status="confirmed", expires_at=None, promoted_at=booking["promoted_at"])
        elif last.get("status") in ("held", "waitlisted") and last["expires_at"] <= now:
            expected = after_change(last, last["expires_at"], status="expired")
        has(booking, expected, f"booking {last['id']}")

    def audit_lists(self):
        expect(self.stored, "the bookings could not be read")
        for customer in self.customers:
            own = [b for b in self.stored.values() if b["customer"] == customer]
            expect(pages(self.ask, f"/customers/{customer}/bookings", "bookings") == own, "list of", customer)
            for status in {b["status"] for b in own} if self.checkpoint >= 3 else ():
                listed = pages(self.ask, f"/customers/{customer}/bookings", "bookings", status=status)
                expect(listed == [b for b in own if b["status"] == status], "list of", customer, status)
        last = max(cell_of(b["end"]) for b in self.stored.values()) // CELLS + 1
        for room in self.rooms.values():
            found = {}
            for day in range(0, last, 31):
                params = {"from": moment(day * CELLS), "to": moment((day + 31) * CELLS)}
                found |= {b["id"]: b for b in pages(self.ask, f"/resources/{room.id}/bookings", "bookings", **params)}
            expected = {n: b for n, b in self.stored.items() if b["resource_id"] == room.id and takes_time(b)}
            expect(found == expected, "list of resource", room.id, "differs in", sorted(set(found) ^ set(expected))[:5])

    def audit_capacity(self):
        """When a booking got its place, those that were there for certain left enough seats."""
        expect(self.story, "the bookings could not be read")
        for (number, cell), stays in self.story.cells.items():
            for new in stays:
                others = [stay for stay in stays if stay is not new and (stay.begin is new.begin and stay.booking < new.booking or
                          stay.begin.precedes(new.begin)) and (stay.end is None or new.begin.precedes(stay.end))]
                taken = new.seats + sum(stay.seats for stay in others)
                expect(taken <= self.rooms[number].capacity, f"resource {number}, cell {cell}: {taken} seats are taken by",
                       [new.booking, *(stay.booking for stay in others)])

    def audit_answers(self):
        expect(self.story, "the bookings could not be read")
        last = max(cell_of(b["end"]) for b in self.stored.values()) // CELLS + 1
        if self.checkpoint >= 2:
            for room in self.rooms.values():
                for day in range(0, last, 31):
                    self.look_for_slots([room], day, 31, 2, 1, limit=200)
        for sent, answered, what, details in self.answers:
            wrong = self.story.judge(sent, answered, getattr(self, f"questions_of_{what}")(*details))
            expect(not wrong, what, *details[:-2], wrong, "answered", details[-2:])
        expect(self.story.not_judged < 0.02 * len(self.answers) + 5, self.story.not_judged, "answers overlap with too many changes")

    def questions_of_agenda(self, room, first, until, shown, whole):
        """Each booking that is there and in the window is shown, and no other one. A booking can come back to a place where it has been, so all its
        stays there are one question."""
        end = max(shown)[:2] if shown and not whole else (FOREVER, 0)
        places = defaultdict(list)
        for stay in self.story.stays[room]:
            places[moment(stay.first), stay.booking, moment(stay.last)].append(stay)
        for place, stays in places.items():
            if stays[0].first < until and stays[0].last > first and place[:2] <= end:
                yield stays, lambda there, visible=place in shown: bool(there) == visible
        yield [], lambda _: set(shown) <= places.keys()

    def questions_of_slots(self, rooms, day, days, cells, seats, slots, whole):
        """Each time at which a booking would fit is shown with the seats that are free, and no other one."""
        found, end = {slot[:2]: slot[2] for slot in slots}, slots[-1][:2] if slots and not whole else (FOREVER, 0)
        for first in (day * CELLS + cell for day in range(day, day + days) for cell in range(OPENS, CLOSES - cells + 1)):
            if moment(first) > end[0]:
                break
            for room in rooms:
                if (moment(first), room) <= end:
                    until, free = first + cells + self.rooms[room].after, found.pop((moment(first), room), None)
                    yield self.story.occupying(room, first, until), self.free_is(room, first, until, seats, free)
        yield [], lambda _: not found

    def free_is(self, room, first, until, seats, free):
        def right(there):
            now = self.story.seats_free(room, there, first, until)
            return (now if now >= seats else None) == free

        return right

    def questions_of_refusal(self, body, error):
        room, first = body["resource_id"], cell_of(body["start"])
        until = cell_of(body["end"]) + self.rooms[room].after

        def right(there):
            free = self.story.seats_free(room, there, first, until)
            return bool(there) and there[0].booking == error["conflict"] and free < body.get("seats", 1) and error.get("seats_free", free) == free

        yield self.story.occupying(room, first, until), right

    def audit_replays(self):
        for path, body, key, status, answer in self.replays:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, key, "gives", again.status_code, again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409 and other.json()["error"]["code"] == "idempotency_conflict", "another body under", key, other.text)

    def audit_waiting(self):
        """Nobody who waits would find a place now, nobody was passed by, and who moved up did so when somebody left."""
        expect(self.story, "the bookings could not be read")
        lessons = defaultdict(list)
        for booking in self.stored.values():
            if booking["resource_id"] in self.lessons:
                lessons[booking["resource_id"], booking["start"]].append(booking)
        expect(any(b["promoted_at"] for lesson in lessons.values() for b in lesson), "nobody has moved up, so this shows nothing")
        for (room, _), lesson in lessons.items():
            free = self.SEATS - sum(b["seats"] for b in lesson if takes_time(b))
            waiting = [b for b in lesson if b["status"] == "waitlisted"]
            listed = {b["id"] for b in pages(self.ask, f"/resources/{room}/waitlist", "bookings")}
            expect({b["id"] for b in waiting} <= listed, "waitlist of resource", room)
            expect(all(b["seats"] > free for b in waiting), f"{free} seats are free and", waiting[:3], "wait")
            left = {b["cancelled_at"] for b in lesson} | {b["expires_at"] for b in lesson if b["status"] == "expired"}
            for up in (b for b in lesson if b["promoted_at"]):
                expect(up["promoted_at"] in left, "moved up when nobody left:", up)
                for other in lesson:
                    passed_by = other["status"] == "waitlisted" or (other["promoted_at"] or 0) > up["promoted_at"]
                    expect(not (passed_by and other["id"] < up["id"] and other["seats"] <= up["seats"]), other, "was passed by for", up)

    def audit_holds(self):
        """Move the clock to the end of the last hold, one millisecond before it first."""
        ends = sorted({b["expires_at"] for b in self.stored.values() if b["status"] == "held"})
        booking = self.book(self.random, hold_minutes=120)
        path = f"/bookings/{booking['id']}"
        self.server.clock(set_ms=booking["expires_at"] - 1)
        has(self.ask(path)["booking"], booking, "a hold before its end")
        self.server.clock(set_ms=booking["expires_at"])
        has(self.ask(path)["booking"], after_change(booking, booking["expires_at"], status="expired"), "a hold at its end")
        expect(not ends or ends[-1] <= booking["expires_at"], "a hold lasts longer than any that was asked for")
        for number, before in self.stored.items():
            if before["status"] == "held":
                has(self.ask(f"/bookings/{number}")["booking"], after_change(before, before["expires_at"], status="expired"), "a hold after its end")

    def audit_one_moment(self):
        """Four clients book the times of two resources while others search these and eight full ones. Bookings are numbered in the order in which
        they are made. So a search finds the times of the first so many taken, and never one of a later booking without those before."""
        rooms = [self.add_room({"name": f"Moment {number}", "kind": "room", "hours": HOURS}) for number in range(10)]
        for room in rooms[1:-1]:
            for day in range(2):
                self.make(self.random, room, day * CELLS + OPENS, CLOSES - OPENS, f"full-{self.key()}")
        cells = [day * CELLS + cell for day in range(2) for cell in range(OPENS, CLOSES)]
        order = [(room, cell) for cell in cells for room in (rooms[0], rooms[-1])]
        params = {"resources": ",".join(str(room.id) for room in rooms), "from": moment(0), "to": moment(2 * CELLS), "duration": 30, "step": 30, "limit": 200}
        over, seen = threading.Event(), []

        def look():
            while not over.is_set():
                slots = {(slot["resource_id"], slot["start"]) for slot in self.ask("/availability", params)["slots"]}
                seen.append({(room.id, moment(cell)) for room, cell in order} - slots)

        def take(place):
            room, cell = place
            return self.make(type(self.random)(cell), room, cell, 1, f"turn-{self.key()}")

        with ThreadPoolExecutor(2) as pool:
            looking = [pool.submit(look) for _ in range(2)]
            try:
                made = every(take, order, clients=4)
            finally:
                over.set()
            for one in looking:
                one.result()
        expect(all(made), "a free time was refused")
        expect(len(seen) >= 5, "only", len(seen), "searches while 128 bookings were made")
        made.sort(key=lambda booking: booking["id"])
        for taken in seen:
            there = [(booking["resource_id"], booking["start"]) in taken for booking in made]
            gap = there.index(False) if False in there else len(there)
            expect(True not in there[gap:], "booking", made[min(gap, len(made) - 1)]["id"], "is missing, and", there[gap:].count(True), "later ones are there")

    def audit_redelivery(self):
        """A request is refused, its acknowledgements get lost, and while it is delivered again the time it wanted becomes free. Its client was
        told that it has no booking, so there must be none. A request that has not been answered yet can go either way."""
        booking = self.book(self.random, keep=False)
        room, first, last = self.rooms[booking["resource_id"]], cell_of(booking["start"]), cell_of(booking["end"])
        with ThreadPoolExecutor(1) as pool:
            for _ in range(3):
                name = f"again-{self.key()}"
                body = {"resource_id": room.id, "customer": name, "start": moment(first), "end": moment(last)}
                self.server.proxy.faults = LostAcknowledgements()
                try:
                    asked = pool.submit(self.http.post, "/bookings", json=body, headers={"Idempotency-Key": name})
                    wait([asked], timeout=0.5)
                    self.change(f"/bookings/{booking['id']}/cancel", {}, self.key())
                    time.sleep(0.5)
                finally:
                    self.server.proxy.faults = None
                answer, there = asked.result(), self.ask(f"/customers/{name}/bookings")["bookings"]
                expect(answer.status_code != 409 or not there, "refused with", answer.text, "and then made all the same:", there)
                # The next one wants the same time.
                booking = there[0] if there else self.make(self.random, room, first, last - first, f"next-{self.key()}")
                expect(booking, "the time is still taken")


    def audit_crowd(self):
        """One booking has all seats, and 70 wait. It is cancelled, and all instances die at a certain commit of that. More documents change than
        one commit takes. In the end everybody has moved up, and nobody has seen some of them do so."""
        path = {"kind": "room", "hours": HOURS, "capacity": 100}
        for commit in (1, 3, 5, 6, 8, 10):
            room = self.add_room({"name": f"Crowd {commit}", **path})
            holder = self.make(self.random, room, OPENS, 2, f"holder-{self.key()}", seats=100)
            waiting = every(lambda n, room=room: self.make(type(self.random)(n), room, OPENS, 2, f"crowd-{self.key()}", seats=1, waitlist=True), range(70))
            seen, over = set(), threading.Event()

            def watch(room=room, seen=seen, over=over):
                window = {"from": moment(OPENS), "to": moment(OPENS + 2), "duration": 60}
                while not over.is_set():
                    slots = self.http.get(f"/resources/{room.id}/availability", params=window)
                    queue = self.http.get(f"/resources/{room.id}/waitlist", params={"limit": 200})
                    if slots.status_code == queue.status_code == 200:
                        seen |= {("free", slot["seats_free"]) for slot in slots.json()["slots"]} | {("waiting", len(queue.json()["bookings"]))}

            with ThreadPoolExecutor(1) as pool:
                watching = pool.submit(watch)
                self.server.proxy.faults = DeathAtCommit(self.server, commit)
                try:
                    response, *_ = self.change(f"/bookings/{holder['id']}/cancel", {}, self.key())
                finally:
                    self.server.proxy.faults = None
                    over.set()
                watching.result()
            expect(response.status_code == 200, "cancel:", response.status_code, response.text)
            at = response.json()["booking"]["cancelled_at"]
            for booking in waiting:
                now = self.ask(f"/bookings/{booking['id']}")["booking"]
                has(now, after_change(booking, at, status="confirmed", expires_at=None, promoted_at=at), f"death at commit {commit}, booking")
            expect(seen <= {("free", 30), ("waiting", 70), ("waiting", 0)}, "somebody saw half of it:", seen)


class DeathAtCommit:
    """All instances are killed at a certain change of the store. Half of these changes still take effect."""

    stall_s = 0

    def __init__(self, server, number):
        self.server, self.number, self.left = server, number, number

    def decide(self, op, *_):
        if self.left and op.startswith(("a.commit", "s.put", "s.add", "s.delete")):
            self.left -= 1
            if not self.left:
                self.server.kill()
                return "refuse" if self.number % 2 else "lose"
        return None


class LostAcknowledgements:
    """No acknowledgement gets through, and reads take a while. A message is delivered five times at most, so without the pauses all of that
    would be over before anybody else could do something."""

    stall_s = 0.06

    @staticmethod
    def decide(op, *_):
        return {"q.ack": "refuse", "a.multi_get": "stall", "a.get": "stall", "s.multi_get": "stall", "s.get": "stall"}.get(op)


class Mute:
    """No reply gets out. `tried` is set when the first one should have."""

    stall_s = 0

    def __init__(self):
        self.tried = threading.Event()

    def decide(self, op, *_):
        if op in ("q.publish", "q.publish_at", "q.frame"):
            self.tried.set()
            return "refuse"
        return None


def every(function, items, clients=8):
    with ThreadPoolExecutor(clients) as pool:
        return list(pool.map(function, items))


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. It learns from the answers what there is and when something falls due,
    and aims at that: times beside those of bookings, and the clock at the very moments.

    Not asked for, since the specification does not settle it: integers above 64 bits, a cursor of another list, one parameter twice."""

    CUSTOMERS = ["ana", "bo", "\u00e9/ %", "x" * 64]
    ODD_CUSTOMERS = ["", "x" * 65, 5, None, ["ana"]]
    KEYS = 40
    LONGEST, WINDOW, LATEST = 7 * DAY, 31 * DAY, 4_102_444_800_000
    ODD_TIMES = [None, "0", -60_000, 1.5, True, 1_800_100_000_001, 4_102_444_860_000, 1_800_144_000_000.0]
    # What the specification says of each thing, from which checkpoint on. Whatever else a service shows is its own affair.
    MEMBERS = {
        "resource": {1: ("id", "name", "kind", "hours", "created_at"),
                     5: ("buffer_before", "buffer_after", "min_notice", "max_horizon", "revision"), 6: ("capacity",)},
        "booking": {1: ("id", "resource_id", "customer", "start", "end", "created_at"), 3: ("status", "revision", "cancelled_at"),
                    4: ("expires_at",), 6: ("seats", "promoted_at")},
        "slot": {2: ("resource_id", "start", "end"), 6: ("seats_free",)},
        "error": {1: ("code", "field", "conflict"), 3: ("revision",), 6: ("capacity", "seats_free")},
    }

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.now = CLOCK_MS
        self.sent = []  # (method, path, body) of changes, to send them again
        self.rooms, self.bookings = {}, {}
        self.moments = []  # when a hold ends
        self.edges = []  # when something else changes: a booking starts, or the notice of its resource runs out
        kinds = {"open": 2, "wrong_open": 3, "book": 30, "wrong_book": 6, "of_room": 5, "of_customer": 4, "show": 4, "clock": 7, "odd": 2}
        if checkpoint >= 2:
            kinds |= {"search": 8, "several": 4}
        if checkpoint >= 3:
            kinds |= {"cancel": 8, "move": 9, "again": 5}
        if checkpoint >= 4:
            kinds |= {"confirm": 7}
        if checkpoint >= 5:
            kinds |= {"limit": 4}
        if checkpoint >= 6:
            kinds |= {"waiting": 4, "scene": 2}
        self.kinds = kinds
        self.planned = []  # steps of a scene that are still to come, as functions

    def step(self, chance):
        if self.planned:
            return self.planned.pop(0)(chance)
        if len(self.rooms) < 2:
            return self.open(chance)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        def known(kind, shown):
            names = {name for since, names in self.MEMBERS[kind].items() if since <= self.checkpoint for name in names}
            return {name: value for name, value in shown.items() if name in names} if isinstance(shown, dict) else shown

        if not isinstance(body, dict):
            return body
        result = {}
        for name, value in body.items():
            if name in self.MEMBERS:
                value = known(name, value)
            elif name[:-1] in self.MEMBERS and isinstance(value, list):
                value = [known(name[:-1], item) for item in value]
            result[name] = value
        return result

    def learn(self, step, status, body):
        if status not in (200, 201) or not isinstance(body, dict):
            return
        for room in [body.get("resource"), *body.get("resources", [])]:
            if room:
                self.rooms[room["id"]] = room
        for booking in [body.get("booking"), *body.get("bookings", [])]:
            if booking:
                if booking["id"] not in self.bookings:
                    self.edges.append(booking["start"])
                if booking.get("expires_at") and booking["status"] != "waitlisted":
                    self.moments.append(booking["expires_at"])
                self.bookings[booking["id"]] = booking
                notice = self.rooms.get(booking["resource_id"], {}).get("min_notice", 0)
                if notice:
                    self.edges.append(booking["start"] - notice * MINUTE)

    # Building blocks

    def change(self, chance, path, body, method="POST", **headers):
        if chance.random() < 0.25:
            headers["Idempotency-Key"] = f"k{chance.randint(1, self.KEYS)}"
        self.sent.append((method, path, body))
        return {"method": method, "path": path, "options": {"json": body, "headers": headers}}

    def read(self, path, params=None):
        params = {name: str(value) for name, value in (params or {}).items() if value is not None}
        name = path + json.dumps({name: value for name, value in params.items() if name not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def page(self, chance):
        return {"limit": chance.choice([None, None, 1, 2, 5, 200, 0, 201, "x", "01"] if chance.random() < 0.3 else [None, 2, 3, 200]),
                "after": chance.choice([None, "NEXT", "NEXT"]) if chance.random() < 0.97 else "no cursor!"}

    def known(self, chance, things, odd=0.04):
        """The number of something there is, mostly of the latest ones, and now and then of nothing."""
        numbers = sorted(things)[-12:]
        if not numbers or chance.random() < odd:
            return chance.choice([0, max([0, *things]) + 1, "01", "x", "-1", "1.0"])
        return chance.choice(numbers)

    def room(self, chance):
        return chance.choice(sorted(self.rooms)[:3] if chance.random() < 0.8 else sorted(self.rooms))

    def minute(self, at):
        return -(-at // MINUTE) * MINUTE

    def start(self, chance, room=None):
        """A time at which something can happen: beside a booking, just now, at the limits of a resource, or on the grid of the next days."""
        near = [b for b in self.bookings.values() if (room is None or b["resource_id"] == room) and b["end"] > self.now]
        way = chance.random()
        if near and way < 0.65:
            booking = chance.choice(near[-10:])
            return booking[chance.choice(["start", "start", "start", "end"])] + chance.choice([0, 0, 0, 0, 0, -60, -30, -10, -1, 1, 5, 10, 15, 30]) * MINUTE
        if way < 0.7:
            return self.minute(self.now) + chance.choice([-1, 0, 0, 1, 2, 60]) * MINUTE
        limits = self.rooms.get(room, {})
        if way < 0.8 and (limits.get("min_notice") or limits.get("max_horizon")):
            ahead = chance.choice([m for m in (limits.get("min_notice"), limits.get("max_horizon")) if m])
            return self.minute(self.now) + (ahead + chance.choice([-1, 0, 0, 1])) * MINUTE
        day = self.now // DAY + chance.choice([0, 1, 1, 1, 2, 3])
        return day * DAY + chance.choice([540, 570, 600, 660, 720, 780, 1020, 1080, 1380, 1430]) * MINUTE

    def length(self, chance):
        return chance.choice([1, 15, 30, 30, 60, 60, 60, 60, 60, 90, 90, 120, 180, 480, 1440, 1440, 10_080]) * MINUTE

    # Resources

    def hours(self, chance):
        always = [{"day": day, "from": 0, "to": 1440} for day in WEEKDAYS]
        return chance.choice([
            always, always, always,
            [{"day": day, "from": 540, "to": 1020} for day in WEEKDAYS],
            # Two periods that meet, given in the wrong order, and a gap at night.
            [period for day in WEEKDAYS for period in ({"day": day, "from": 720, "to": 1440}, {"day": day, "from": 60, "to": 720})],
        ])

    def limits(self, chance):
        return {"buffer_before": chance.choice([0, 0, 1, 10, 30, 1440]), "buffer_after": chance.choice([0, 0, 5, 15, 60, 1440]),
                "min_notice": chance.choice([0, 0, 0, 1, 60, 1440]), "max_horizon": chance.choice([None, None, None, None, 1, 1440, 2880, 525_600])}

    def some_of(self, chance, body, share=0.4):
        return {name: value for name, value in body.items() if chance.random() < share}

    def open(self, chance):
        body = {"name": chance.choice(["Blue", "x" * 100, "\u00fc"]), "kind": chance.choice(["room", "person", "equipment"]), "hours": self.hours(chance)}
        body |= self.some_of(chance, self.limits(chance), 0.2)
        if chance.random() < 0.75:
            body["capacity"] = chance.choice([1, 2, 2, 3, 3, 4, 200])
        return self.change(chance, "/resources", body)

    def spoil(self, chance, body):
        """One member wrong or missing."""
        period = {"day": "mon", "from": 60, "to": 120}
        wrong = {
            "name": ["", "x" * 101, 5, None], "kind": ["Room", "", 1, None],
            "hours": [None, [], {}, [5], [period] * 2, [period, {**period, "from": 119, "to": 180}], [{**period, "to": 60}], [{**period, "to": 1441}],
                      [{**period, "day": "Mon"}], [{**period, "from": 1.0}], [{**period, "from": -1}],
                      [{"day": "mon", "from": n, "to": n + 1} for n in range(51)]],
            "buffer_before": [-1, 1441, None, "5", 1.0], "buffer_after": [-1, 1441, None, True], "min_notice": [-1, 525_601, None],
            "max_horizon": [0, 525_601, "5", 1.5], "capacity": [0, 201, None, "2"],
            "customer": self.ODD_CUSTOMERS, "resource_id": [0, -1, "1", 1.0, None, True], "start": self.ODD_TIMES, "end": self.ODD_TIMES,
            "hold_minutes": [0, 1441, None, "5", 1.0], "seats": [0, 201, None, 1.5], "waitlist": [1, None, "true"],
        }
        name = chance.choice([name for name in wrong if name in body])
        body = {**body, name: chance.choice(wrong[name])}
        if chance.random() < 0.15:
            del body[name]
        return body

    def wrong_open(self, chance):
        body = self.open(chance)["options"]["json"]
        self.sent.pop()
        return self.change(chance, "/resources", self.spoil(chance, self.spoil(chance, body) if chance.random() < 0.3 else body))

    def limit(self, chance):
        number = self.known(chance, self.rooms)
        body = self.some_of(chance, {"name": chance.choice(["Red", "Green"]), "hours": self.hours(chance), **self.limits(chance)})
        if body and chance.random() < 0.15:
            body = self.spoil(chance, body)
        return self.change(chance, f"/resources/{number}", body, "PATCH", **self.if_match(chance, self.rooms.get(number)))

    # Bookings

    def booking_body(self, chance):
        room = self.room(chance)
        start = self.start(chance, room)
        body = {"resource_id": room, "customer": chance.choice(self.CUSTOMERS), "start": start, "end": start + self.length(chance)}
        if chance.random() < 0.3:
            # A hold of a day mostly ends at the start of its booking.
            body["hold_minutes"] = chance.choice([1, 2, 15, 60, 1440, 1440, 1440])
        if chance.random() < 0.7:
            most = self.rooms[room].get("capacity", 1)
            body["seats"] = chance.choice([1, 2, most, most, most - 1 or 1, most + 1])
        if chance.random() < (0.05 if "hold_minutes" in body else 0.7):
            body["waitlist"] = chance.choice([True, True, True, True, False])
        return body

    def book(self, chance):
        body = self.booking_body(chance)
        if chance.random() < 0.05:
            body["more"] = [1, {"b": 2}]
        return self.change(chance, "/bookings", body)

    def wrong_book(self, chance):
        body = self.booking_body(chance)
        way = chance.random()
        if way < 0.12:
            body["end"] = body["start"] + chance.choice([0, -MINUTE, self.LONGEST, self.LONGEST + MINUTE])
        elif way < 0.2:
            body["start"], body["end"] = self.LATEST - chance.choice([1, 60]) * MINUTE, self.LATEST + chance.choice([0, 0, 1]) * MINUTE
        elif way < 0.28:
            body["resource_id"] = len(self.rooms) + 1
        else:
            body = self.spoil(chance, self.spoil(chance, body) if way < 0.5 else body)
        return self.change(chance, "/bookings", body)

    def if_match(self, chance, thing):
        if chance.random() < 0.65:
            return {}
        revision = (thing or {}).get("revision", 1)
        return {"If-Match": chance.choice([str(revision), str(revision), f'"{revision}"', str(revision + 1), "0", f"0{revision}", "x", '"', f'W/"{revision}"'])}

    def cancel(self, chance):
        alive = [number for number, b in self.bookings.items() if b.get("status") in ("held", "confirmed", "waitlisted") and b["start"] > self.now]
        number = self.known(chance, alive if alive and chance.random() < 0.8 else self.bookings)
        return self.change(chance, f"/bookings/{number}/cancel", {}, **self.if_match(chance, self.bookings.get(number)))

    def confirm(self, chance):
        held = [number for number, b in self.bookings.items() if b.get("status") == "held"]
        number = self.known(chance, held if held and chance.random() < 0.7 else self.bookings)
        return self.change(chance, f"/bookings/{number}/confirm", {}, **self.if_match(chance, self.bookings.get(number)))

    def move(self, chance):
        alive = [number for number, b in self.bookings.items() if b.get("status") in ("held", "confirmed") and b["start"] > self.now]
        number = self.known(chance, alive if alive and chance.random() < 0.8 else self.bookings)
        booking = self.bookings.get(number)
        room = self.room(chance) if chance.random() < 0.4 else None
        start = self.start(chance, room or booking and booking["resource_id"])
        body = {"start": start, "end": start + self.length(chance)}
        if room:
            body["resource_id"] = room
        if chance.random() < 0.15:
            body = self.spoil(chance, body)
        elif chance.random() < 0.04:
            body["resource_id"] = len(self.rooms) + 1
        return self.change(chance, f"/bookings/{number}/reschedule", body, **self.if_match(chance, booking))

    def again(self, chance):
        """An earlier body once more, perhaps with its members in another order or with a small difference, and with one of the few keys."""
        method, path, body = chance.choice(self.sent[-25:])
        body = dict(chance.sample(list(body.items()), len(body)))
        if chance.random() < 0.15:
            body["extra"] = chance.choice([1, 1.5, None])
        return {"method": method, "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, self.KEYS)}"}}}

    # Reading

    def show(self, chance):
        if chance.random() < 0.7:
            return self.read(f"/bookings/{self.known(chance, self.bookings)}")
        return self.read(f"/resources/{self.known(chance, self.rooms)}") if chance.random() < 0.5 else self.read("/resources", self.page(chance))

    def window(self, chance):
        day = self.now // DAY * DAY
        start = chance.choice([day, day, day + DAY, self.start(chance)])
        end = start + chance.choice([MINUTE, HOUR, DAY, 2 * DAY, 3 * DAY, 7 * DAY, self.WINDOW])
        if chance.random() < 0.1:
            start, end = chance.choice([(start, start), (start, start + self.WINDOW + MINUTE), (None, end), (start, None), (start + 1, end), ("x", end), (start, f"0{end}")])
        return {"from": start, "to": end}

    def of_room(self, chance):
        return self.read(f"/resources/{self.known(chance, self.rooms)}/bookings", self.window(chance) | self.page(chance))

    def of_customer(self, chance):
        there = {3: 2, 4: 4, 5: 4, 6: 5}.get(self.checkpoint, 0)  # So many of these are known to this checkpoint.
        names = ["confirmed", "cancelled", "held", "expired", "waitlisted", "Held", ""]
        status = chance.choice([None, *names[:there]] if chance.random() < 0.85 else names[there:])
        customer = quote(chance.choice([*self.CUSTOMERS, "nobody"]), safe="")
        # Before checkpoint 3 there is no such parameter.
        return self.read(f"/customers/{customer}/bookings", {"status": status if self.checkpoint >= 3 else None, **self.page(chance)})

    def slots(self, chance):
        params = self.window(chance)
        params |= {"duration": chance.choice([1, 15, 30, 60, 60, 90, 480, 1440, 10_080]), "step": chance.choice([None, None, 1, 5, 30, 60, 1440])}
        if self.checkpoint >= 6:
            params["seats"] = chance.choice([None, None, 1, 2, 3, 200])
        if chance.random() < 0.12:
            params |= chance.choice([{"duration": None}, {"duration": 0}, {"duration": 10_081}, {"step": 0}, {"step": 7}, {"step": 1441}, {"step": "x"}]
                                    + [{"seats": 0}, {"seats": 201}] * (self.checkpoint >= 6))
        return params | self.page(chance)

    def search(self, chance):
        return self.read(f"/resources/{self.known(chance, self.rooms)}/availability", self.slots(chance))

    def several(self, chance):
        rooms = sorted(self.rooms)
        chosen = ",".join(map(str, chance.sample(rooms, chance.randint(1, min(10, len(rooms))))))
        if chance.random() < 0.12:
            chosen = chance.choice([None, "", "1,1", "1,", "0", "01", "1,x", "1, 2", f"1,{len(rooms) + 1}", ",".join(map(str, range(1, 12)))])
        return self.read("/availability", {"resources": chosen, **self.slots(chance)})

    def waiting(self, chance):
        return self.read(f"/resources/{self.known(chance, self.rooms)}/waitlist", self.page(chance))

    # The rest

    def scene(self, chance):
        """Somebody holds all seats until the booking starts, and somebody else waits for them until that very moment. No random steps get there."""
        room = self.room(chance)
        start = self.minute(self.now) + chance.choice([5, 60, 180]) * MINUTE
        body = {"resource_id": room, "customer": "ana", "start": start, "end": start + HOUR}

        def wait_for_it(chance):
            return self.change(chance, "/bookings", {**body, "customer": "bo", "waitlist": True})

        def let_it_start(chance):
            self.now = start + chance.choice([-1, 0, 0, 1])
            return {"clock": {"set_ms": self.now}}

        def look(chance):
            return self.read("/customers/bo/bookings", {"limit": 200})

        self.planned = [wait_for_it, let_it_start, look]
        return self.change(chance, "/bookings", {**body, "seats": self.rooms[room]["capacity"], "hold_minutes": 1440})

    def clock(self, chance):
        """Mostly to the end of a hold or to another moment at which something changes, or a millisecond beside it. Now and then back."""
        way = chance.random()
        coming = sorted({at for at in (self.moments if way < 0.45 else self.edges) if at > self.now - 1})[:3]
        if coming and way < 0.6:
            self.now = chance.choice(coming) + chance.choice([-1, 0, 0, 0, 1])
        elif way < 0.7:
            # The time that counts does not go back, so `now` stays.
            return {"clock": {"set_ms": max(0, self.now - chance.choice([1, MINUTE, HOUR, 3 * DAY]))}}
        else:
            self.now += chance.choice([1, 1000, MINUTE, MINUTE, HOUR])
        return {"clock": {"set_ms": self.now}}

    def odd(self, chance):
        number = self.known(chance, self.bookings)
        content = chance.choice(["", "{", "[]", "5", "null", '"x"', '{"a": 1,}'])
        path = chance.choice(["/bookings", "/resources", f"/bookings/{number}/cancel", f"/bookings/{number}/reschedule", f"/bookings/{number}/confirm"])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "POST", "path": path, "options": {"content": content, "headers": {"Idempotency-Key": "k1"}}},
            {"method": chance.choice(["DELETE", "PUT"]), "path": path, "options": {}},
            {"method": "POST", "path": f"/bookings/{number}", "options": {"json": {}}},
            {"method": "PATCH", "path": "/resources/1", "options": {"content": content}},
            {"method": "GET", "path": chance.choice(["/nothing", "/resources/1/nothing", "/availability", "/resources/1/waitlist", "/customers"]), "options": {}},
        ])


class Journey(BaseJourney):
    """More than 64 of every kind of thing, and more than 256 bookings and customers, so that no migration fits one commit or one read."""

    FIRST_ROOMS, LATER_ROOMS = 72, 6
    FIRST_BOOKINGS, LATER_BOOKINGS = 1200, 200
    PEOPLE = 260
    CHANGED, HELD, PATCHED = 160, 150, 65
    ENDS_MIN, STAYS_MIN = 60, 600
    # What a member that a version adds has to be on things from before: {version: (of a resource, of a booking)}
    DEFAULTS = {
        3: ({}, {"status": "confirmed", "revision": 1, "cancelled_at": None}),
        4: ({}, {"expires_at": None}),
        5: ({"buffer_before": 0, "buffer_after": 0, "min_notice": 0, "max_horizon": None, "revision": 1}, {}),
        6: ({"capacity": 1}, {"seats": 1, "promoted_at": None}),
    }

    def __init__(self, server):
        super().__init__(server)
        self.lock = threading.Lock()
        self.rooms, self.bookings = {}, {}  # As last seen.
        self.front = {}  # room -> first cell nobody has used
        self.buffers = {}  # room -> cells before and after a booking made now
        self.kept = {}  # booking -> cells before and after it, which it keeps
        self.bound = []  # (method, path, key, body, status, answer)
        self.early = []  # (key, body) that were sent before keys had a meaning
        self.maybe = set()  # customers of bookings whose outcome is unknown
        self.unanswered = []  # names of resources that a version made and could not answer for
        self.stays = {}  # version -> {what becomes of it: hold}
        self.strict = {}  # version -> room whose bookings keep buffers that it has no longer
        self.fixed, self.loose = [], []
        self.time, self.ticked = 0, 0.0
        self.disturbed = False
        self.between = {}  # name of a resource that was made while two versions ran side by side -> its answer, to come
        self.handed_over = 0  # How many of them somebody tried to answer, and could not.

    def pages(self, path, member, **params):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member, **params)

    def turn_clock(self, **change):
        """The clock of the platform starts anew with each version. The latest time that anybody has seen counts."""
        self.time = max(self.time, self.server.clock(**change))
        return self.time

    # Requests

    def change(self, method, path, body, status, key=None, **headers):
        headers |= {"Idempotency-Key": key} if key else {}
        answer = self.ask(method, path, status, json=body, headers=headers)
        self.remember(method, path, key, body, status, answer)
        return answer

    def remember(self, method, path, key, body, status, answer):
        if status >= 400:
            return
        with self.lock:
            if key and self.version >= 3:
                self.bound.append((method, path, key, body, status, answer))
            if "booking" in answer:
                booking = answer["booking"]
                known = self.bookings.get(booking["id"])
                if known is None or known["start"] != booking["start"] or known["resource_id"] != booking["resource_id"]:
                    self.kept[booking["id"]] = self.buffers[booking["resource_id"]]
                self.bookings[booking["id"]] = booking
            if "resource" in answer:
                room = answer["resource"]
                self.rooms[room["id"]] = room
                self.buffers[room["id"]] = room.get("buffer_before", 0) // 30, room.get("buffer_after", 0) // 30
                self.front.setdefault(room["id"], OPENS)

    def open(self, name, key=None, **fields):
        body = {"name": name, "kind": "room", "hours": HOURS, **fields}
        return self.change("POST", "/resources", body, 201, key)["resource"]

    def free_time(self, room, cells):
        """The first cell of a time that nobody has had."""
        with self.lock:
            before, after = self.buffers[room]
            first = self.front[room] + before
            if first % CELLS + cells > CLOSES or first % CELLS < OPENS:
                first += (OPENS - first) % CELLS
            self.front[room] = first + cells + after
            return first

    def body(self, room, first, cells, customer, **fields):
        return {"resource_id": room, "customer": customer, "start": moment(first), "end": moment(first + cells), **fields}

    def book(self, room, customer, key=None, first=None, cells=2, status=201, **fields):
        first = self.free_time(room, cells) if first is None else first
        answer = self.change("POST", "/bookings", self.body(room, first, cells, customer, **fields), status, key)
        return answer["booking"] if status == 201 else answer["error"]

    def alter(self, booking, what, body=None, status=200, key=None, **headers):
        answer = self.change("POST", f"/bookings/{booking['id']}/{what}", body or {}, status, key, **headers)
        return answer["booking"] if status == 200 else answer["error"]

    def move(self, booking, room, key=None, **headers):
        first = self.free_time(room, 1)
        return self.alter(booking, "reschedule", {"start": moment(first), "end": moment(first + 1), "resource_id": room}, key=key, **headers)

    # Using a version

    def use(self, version):
        self.version = version
        self.let_leases_end()
        self.turn_clock(advance_ms=1000)
        first = not self.rooms
        for number in range(self.FIRST_ROOMS if first else self.LATER_ROOMS):
            self.open(f"Room {version}-{number}", key=f"room-{version}-{number}")
        # Rooms that later versions give limits to are left out from then on.
        rooms = [room for room in self.rooms if room not in self.strict.values()]
        self.turn_clock(advance_ms=1000)

        def one(number):
            key = f"book-{version}-{number}" if number % 5 == 0 else None
            room, cells = rooms[number % len(rooms)], 1 + number % 4
            customer = "many" if number % 4 == 0 else f"person {number % self.PEOPLE}/\u00e9"
            booking = self.book(room, customer, key, cells=cells)
            if key and version < 3:
                self.early.append((key, self.body(room, cell_of(booking["start"]), cells, customer)))

        every(one, range(self.FIRST_BOOKINGS if first else self.LATER_BOOKINGS))
        if version >= 3:
            self.change_some(rooms)
        if version >= 4:
            self.hold_some(rooms)
        if version >= 5:
            self.limit_some(rooms)
        self.look()
        self.leave_unanswered()

    def let_leases_end(self):
        """A new version finds the clock where the first one found it. A request that the old one left open is delivered again when its lease is
        over, by that clock."""
        self.turn_clock(set_ms=self.time + 31_000 if self.time else CLOCK_MS)
        time.sleep(0.5)

    def change_some(self, rooms):
        """Cancel and move bookings of all versions so far, but not the very first ones."""
        able = [b for number, b in self.bookings.items() if number > 100 and b.get("status", "confirmed") == "confirmed"]
        chosen = able[:: max(1, len(able) // self.CHANGED)][: self.CHANGED]
        self.turn_clock(advance_ms=1000)

        def one(numbered):
            number, booking = numbered
            key = f"change-{self.version}-{number}" if number % 2 else None
            if number % 4 < 2:
                self.alter(booking, "cancel", key=key)
            else:
                self.move(booking, rooms[-1 - number % len(rooms)], key)

        every(one, enumerate(chosen))

    def hold_some(self, rooms):
        version = self.version

        def one(number):
            hold = self.book(rooms[number % len(rooms)], f"ends-{version}", hold_minutes=self.ENDS_MIN)
            if number % 10 == 0:
                self.alter(hold, "confirm", key=f"confirm-{version}-{number}")
            elif number % 10 == 1:
                self.alter(hold, "cancel")

        every(one, range(self.HELD))
        self.stays[version] = {
            fate: self.book(rooms[place], f"stays-{version}-{fate}", key=f"stay-{version}-{fate}", hold_minutes=self.STAYS_MIN)["id"]
            for place, fate in enumerate(("confirm", "cancel", "move", "leave"))
        }

    def limit_some(self, rooms):
        """Give old rooms buffers, and take those of another one away again after it was booked."""
        version = self.version
        # The last rooms stay as they were made.
        for number, room in enumerate(rooms[: self.PATCHED]):
            self.change("PATCH", f"/resources/{room}", {"buffer_after": 30, "name": f"Aired {room}"}, 200, f"limit-{version}-{number}")
            self.book(room, f"aired-{version}")
        room = self.open(f"Strict {version}", buffer_before=30, buffer_after=60, min_notice=60, max_horizon=43_200)["id"]
        self.strict[version] = room
        for _ in range(3):
            self.book(room, f"strict-{version}")
        self.change("PATCH", f"/resources/{room}", {"buffer_before": 0, "buffer_after": 0}, 200)

    def look(self):
        self.know_rooms(self.pages("/resources", "resources"))
        self.adopt(self.read_bookings())
        special = {*self.strict.values()}
        able = [n for n, b in self.bookings.items() if b.get("status", "confirmed") == "confirmed" and b["resource_id"] not in special]
        self.fixed, self.loose = able[:200], able[200:]

    def know_rooms(self, shown):
        self.rooms = {room["id"]: room for room in shown}
        for number in self.rooms:
            self.buffers.setdefault(number, (0, 0))
            self.front.setdefault(number, OPENS)

    def adopt(self, found):
        """These are the bookings now. Some of them no answer has shown."""
        for number, booking in found.items():
            if number not in self.kept:
                self.kept[number] = self.buffers[booking["resource_id"]]
        self.bookings = found

    def leave_unanswered(self):
        """This version carries out a last request, and cannot answer it: no reply gets out until it is stopped. The queue delivers the request
        again, to the next version. It makes a resource, because that can be done twice; a second booking would run into the first."""
        name = f"Unanswered {self.version}"
        proxy = self.server.attach()
        proxy.faults = mute = Mute()

        def ask():
            try:
                self.http.post("/resources", json={"name": name, "kind": "room", "hours": HOURS}, timeout=10)
            except httpx.TransportError:
                pass  # That is what is meant to happen.

        threading.Thread(target=ask, daemon=True).start()
        expect(mute.tried.wait(10), "version", self.version, "has not tried to answer")
        time.sleep(0.2)
        self.unanswered.append(name)
        self.kill_early()
        self.hand_over()

    def hand_over(self):
        """While two versions run side by side, what one of them has carried out and not answered can come to the other. That rarely happens by itself,
        so let it happen 48 times before the clients begin: a resource is made, no reply gets out, and the lease ends. Which instance gets the request
        then is chance, and only about one in sixteen goes from the new version to the old one."""
        server, run = self.server, self.server.run_beside

        def run_beside(*arguments, **options):
            server.run_beside = run
            proxy = server.attach()
            run(*arguments, **options)
            time.sleep(1.5)  # The old instances are up by then.
            with ThreadPoolExecutor(48) as pool:
                for number in range(48):
                    name = f"Between {self.version + 1}-{number}"
                    proxy.faults = mute = Mute()
                    self.between[name] = pool.submit(self.http.post, "/resources", json={"name": name, "kind": "room", "hours": HOURS})
                    self.handed_over += mute.tried.wait(5)
                    time.sleep(0.05)
                    proxy.faults = None
                    self.turn_clock(advance_ms=31_000)
                    time.sleep(0.1)

        server.run_beside = run_beside

    def kill_early(self):
        """The harness calls `keep_binary` only if it is going to disturb the upgrade. It begins to kill once the new version is ready, and that is
        when it has answered a first request. By then a migration is over. So kill the new instances a few times as soon as they run."""
        server, old, keep = self.server, self.server.process, self.server.keep_binary

        def started():
            try:
                return set(server.pids().values()) if server.process is not old else set()
            except (ValueError, KeyError):
                return set()  # A line of the log that is not complete yet.

        def murder():
            killed, end = set(), time.time() + 400  # It is compiled first.
            for delay in (0.05, 0.1, 0.2, 0.15, 0.3, 0.25):
                while not started() - killed and time.time() < end:
                    time.sleep(0.01)
                time.sleep(delay)
                killed |= started()
                server.kill()

        def keep_binary():
            server.keep_binary, self.disturbed = keep, True
            threading.Thread(target=murder, daemon=True).start()
            return keep()

        server.keep_binary = keep_binary

    def read_bookings(self):
        """Every booking by its number, until there is none."""
        known = range(1, max(self.bookings, default=0) + 1)
        found = dict(zip(known, every(lambda number: self.ask("GET", f"/bookings/{number}")["booking"], known)))
        number = len(found) + 1
        while (response := self.http.get(f"/bookings/{number}")).status_code == 200:
            found[number] = response.json()["booking"]
            number += 1
        expect(response.status_code == 404, "GET /bookings after the last one:", response.status_code, response.text)
        return found

    # While versions change

    def first_request(self):
        """The first request comes when all holds that end are over, so it has to deal with them."""
        self.let_leases_end()
        ends = [b["expires_at"] for b in self.bookings.values() if b.get("status") == "held" and b["customer"].startswith("ends-")]
        self.turn_clock(set_ms=max([self.time, *ends]))
        return "GET", "/resources/1"

    def meanwhile(self, number, before):
        with self.lock:
            due = time.time() - self.ticked > 0.5
            if due:
                self.ticked = time.time()
        if due:
            # In 15 seconds the clock goes ahead by an hour and a half, so the holds end in the middle of it.
            self.turn_clock(advance_ms=3 * MINUTE)
        kind = number // 4 % 4
        if kind == 1:
            wanted = self.bookings[self.fixed[number % len(self.fixed)]]
            has(self.insist("GET", f"/bookings/{wanted['id']}", 200)["booking"], wanted, "booking")
        elif kind == 2:
            self.see_fixed(self.bookings[self.fixed[number % len(self.fixed)]], before)
        elif kind == 3 and before >= 3:
            self.alter_meanwhile(number)
        else:
            room = self.fixed and self.bookings[self.fixed[number % 50]]["resource_id"]
            customer, key = f"meanwhile-{number}", f"meanwhile-{number}" if before >= 3 else None
            body = self.body(room, self.free_time(room, 1), 1, customer)
            answer = self.insist("POST", "/bookings", 201, key, body)
            if answer:
                has(answer["booking"], body, "booking")
                self.remember("POST", "/bookings", key, body, 201, answer)
            else:
                self.maybe.add(customer)

    def alter_meanwhile(self, number):
        with self.lock:
            booking = self.bookings[self.loose.pop()]
        key, what, body = f"meanwhile-{number}", "cancel", {}
        if number % 2:
            room = self.bookings[self.fixed[number % 50]]["resource_id"]
            first = self.free_time(room, 1)
            what, body = "reschedule", {"start": moment(first), "end": moment(first + 1), "resource_id": room}
        path = f"/bookings/{booking['id']}/{what}"
        answer = self.insist("POST", path, 200, key, body)
        has(answer["booking"], {**body, "id": booking["id"], "revision": booking["revision"] + 1}, "booking")
        self.remember("POST", path, key, body, 200, answer)

    def see_fixed(self, booking, before):
        """A booking that nobody changes is in the list of its resource, and no search offers its time."""
        path, first, last = f"/resources/{booking['resource_id']}", cell_of(booking["start"]), cell_of(booking["end"])
        window = {"from": moment(first // CELLS * CELLS), "to": moment(first // CELLS * CELLS + CELLS), "limit": 200}
        if before >= 2 and booking["id"] % 2:
            slots = self.insist("GET", f"{path}/availability", 200, params={**window, "duration": 30, "step": 30})["slots"]
            expect(not {slot["start"] for slot in slots} & {moment(cell) for cell in range(first, last)}, "a search offers the time of", booking)
        else:
            shown = self.insist("GET", f"{path}/bookings", 200, params=window)["bookings"]
            expect(booking["id"] in {b["id"] for b in shown}, booking, "is not in the list of its resource")

    def insist(self, method, path, status, key=None, body=None, params=None):
        """Ask until there is an answer. A change without a key is sent once, and may have happened: then the result is None."""
        options = {"json": body, "params": params, "headers": {"Idempotency-Key": key} if key else {}}
        end = time.time() + 40
        while True:
            response = self.http.request(method, path, **options)
            if response.status_code < 500:
                expect(response.status_code == status, method, path, response.status_code, response.text)
                return response.json()
            if method == "POST" and not key:
                return None
            expect(time.time() < end, method, path, "got no answer for 40 s:", response.status_code)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("it starts and answers within 8 seconds", self.check_start),
                 ("resources are there", self.check_rooms), ("bookings are there, and holds have ended", self.check_bookings),
                 ("what was not answered is done once", self.check_unanswered),
                 ("new members have their values", self.check_new_members), ("lists show everything", self.check_lists)]
        if self.version >= 2:
            found.append(("searches see the bookings from before", self.check_search))
        found.append(("what is taken stays taken", self.check_taken))
        if before >= 3:
            found.append(("keys stay bound", self.check_keys))
        if self.version >= 3 and self.early:
            found.append(("keys from before keys are free", self.check_early_keys))
        if self.version >= 3:
            found.append(("old bookings can be changed", self.check_changes))
        if before >= 4:
            found.append(("holds go on", lambda: self.check_holds(before)))
        if before >= 5:
            found.append(("bookings keep their buffers", lambda: self.check_buffers(before)))
        if self.version >= 5:
            found.append(("an old resource takes limits", self.check_limits))
        if self.version >= 6:
            found.append(("an old resource has one seat, and one can wait for it", self.check_waiting))
        found.append(("numbers and time go on", self.check_going_on))
        found.append(("nothing is booked twice", self.check_overlaps))
        return found

    def check_start(self):
        """The CLI says that an application is ready once it has answered a first request. So what it does before that is not in the time that the
        harness takes for its own first request."""
        begun, ready = self.server.events("app_started")[0]["at_ms"], self.server.events("ready")[0]["at_ms"]
        expect(self.disturbed or ready - begun < 8000, "it took", ready - begun, "ms from the start of the new version to its first answer")

    def check_rooms(self):
        now = self.pages("/resources", "resources")
        expect([room["id"] for room in now] == list(range(1, len(now) + 1)), "resources are not numbered without gaps")
        has([room for room in now if room["id"] in self.rooms], list(self.rooms.values()), "resources")
        more = [room["name"] for room in now if room["id"] not in self.rooms]
        expect(set(more) <= {*self.unanswered, *self.between}, "nobody was told of the resources", more)
        self.know_rooms(now)

    def check_bookings(self):
        now = self.read_bookings()
        for number, old in self.bookings.items():
            if old.get("status") == "held" and old["expires_at"] <= self.time:
                old = {**old, "status": "expired", "revision": old["revision"] + 1}
            expect(number in now, "booking", number, "is lost")
            has(now[number], old, f"booking {number}")
        for number in now.keys() - self.bookings.keys():
            expect(now[number]["customer"] in self.maybe, "nobody was told of", now[number])
        self.adopt(now)

    def check_unanswered(self):
        """The version before made the resource of the last one, so there is exactly one of that name. What was asked for between two versions is
        there once at most, and certainly if its client was told."""
        name = self.unanswered[-1]
        found = [room["id"] for room in self.rooms.values() if room["name"] == name]
        expect(len(found) == 1, len(found), "resources for one request:", name, found)
        expect(self.handed_over >= 0.8 * len(self.between), "only", self.handed_over, "of", len(self.between), "requests were left without an answer")
        for name, asked in self.between.items():
            found = [room["id"] for room in self.rooms.values() if room["name"] == name]
            told = asked.exception() is None and asked.result().status_code == 201
            expect(len(found) == 1 or not found and not told, len(found), "resources for one request:", name, found)
        doubtful = [b["customer"] for b in self.bookings.values() if b["customer"] in self.maybe]
        expect(len(set(doubtful)) == len(doubtful), "made twice:", [c for c in doubtful if doubtful.count(c) > 1][:5])

    def check_new_members(self):
        room, booking = self.DEFAULTS.get(self.version, ({}, {}))
        for shown in self.rooms.values():
            has(shown, room, f"resource {shown['id']}")
        for shown in self.bookings.values():
            # What came while the versions changed can be the work of either.
            if not shown["customer"].startswith("meanwhile") and not (self.version == 3 and shown.get("revision", 1) > 1):
                has(shown, booking, f"booking {shown['id']}")

    def of_room(self, room):
        """The bookings that take time there, in the order of the list."""
        own = [b for b in self.bookings.values() if b["resource_id"] == room and takes_time(b)]
        return sorted(own, key=lambda b: (b["start"], b["id"]))

    def check_lists(self):
        last = max(cell_of(b["end"]) for b in self.bookings.values()) // CELLS + 1

        def of_room(room):
            shown = []
            for day in range(0, last, 31):
                shown += self.pages(f"/resources/{room}/bookings", "bookings", **{"from": moment(day * CELLS), "to": moment((day + 31) * CELLS)})
            expect(shown == self.of_room(room), "list of resource", room, "has", len(shown), "bookings, not", len(self.of_room(room)))

        every(of_room, self.rooms)
        owners = defaultdict(list)
        for booking in self.bookings.values():
            owners[booking["customer"]].append(booking)

        def of_customer(customer):
            path, own = f"/customers/{quote(customer, safe='')}/bookings", owners[customer]
            shown = self.pages(path, "bookings", limit=50)
            expect(shown == own, "list of", customer, "has", len(shown), "bookings, not", len(own))
            for status in ("confirmed", "cancelled", "held", "expired")[: 2 if self.version == 3 else 4] if self.version >= 3 else ():
                shown = self.pages(path, "bookings", status=status)
                expect(shown == [b for b in own if b["status"] == status], "list of", customer, status, "has", len(shown), "bookings")

        every(of_customer, owners)

    def free_slots(self, room, days, cells):
        """The starts of a search with steps of half an hour from the first day on, worked out from the bookings."""
        taken = set()
        for booking in self.of_room(room):
            before, after = self.kept[booking["id"]]
            taken |= set(range(cell_of(booking["start"]) - before, cell_of(booking["end"]) + after))
        before, after = self.buffers[room]
        notice, horizon = self.rooms[room].get("min_notice", 0), self.rooms[room].get("max_horizon")
        earliest, latest = self.time + notice * MINUTE, self.time + horizon * MINUTE if horizon else FOREVER
        firsts = [day * CELLS + cell for day in range(days) for cell in range(OPENS, CLOSES - cells + 1)]
        return [moment(first) for first in firsts if earliest <= moment(first) <= latest
                and taken.isdisjoint(range(first - before, first + cells + after))]

    def check_search(self):
        rooms = [*list(self.rooms)[::5], *self.strict.values()]
        window = {"from": moment(0), "to": moment(31 * CELLS), "duration": 90, "step": 30}

        def one(room):
            slots = self.pages(f"/resources/{room}/availability", "slots", **window)
            expect([slot["start"] for slot in slots] == self.free_slots(room, 31, 3), "slots of resource", room)

        every(one, rooms)
        ten = sorted(rooms[:10])
        page = self.ask("GET", "/availability", params={"resources": ",".join(map(str, ten)), **window, "limit": 200})
        expected = sorted((start, room) for room in ten for start in self.free_slots(room, 31, 3))[:200]
        expect([(slot["start"], slot["resource_id"]) for slot in page["slots"]] == expected, "slots of ten resources")

    def check_taken(self):
        plain = [b for b in self.bookings.values() if takes_time(b) and self.buffers[b["resource_id"]] == (0, 0) == self.kept[b["id"]]]
        for booking in plain[:: max(1, len(plain) // 40)]:
            first, cells = cell_of(booking["start"]), cell_of(booking["end"]) - cell_of(booking["start"])
            error = self.book(booking["resource_id"], "intruder", first=first, cells=cells, status=409)
            # With buffers of a neighbour in the way that one can come first.
            expect(error["code"] == "slot_taken" and error["conflict"] == booking["id"], "the time of", booking, "was refused with", error)

    def check_keys(self):
        for method, path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 60)] + self.bound[-10:]:
            again = self.http.request(method, path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, key, "gives", again.status_code, again.text)
            other = self.http.request(method, path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        expect(self.http.get(f"/bookings/{max(self.bookings) + 1}").status_code == 404, "replays have made bookings")

    def check_early_keys(self):
        key, body = self.early.pop(0)  # From now on it is bound.
        made = self.book(body["resource_id"], "early", key)
        expect(made["customer"] == "early", "an early key was bound to", made)

    def plain(self):
        """The oldest bookings that nobody has changed, without buffers and on resources that have none, so that another one fits their time."""
        return [self.bookings[number] for number in self.fixed
                if self.kept[number] == (0, 0) == self.buffers[self.bookings[number]["resource_id"]]]

    def check_changes(self):
        one, two = self.plain()[:2]
        gone = self.alter(one, "cancel", **{"If-Match": str(one["revision"])})
        has(gone, {**one, "status": "cancelled", "revision": one["revision"] + 1, "cancelled_at": gone["cancelled_at"]}, "cancel")
        expect(isinstance(gone["cancelled_at"], int) and gone["cancelled_at"] >= one["created_at"], "cancelled_at", gone)
        self.book(one["resource_id"], "heir", first=cell_of(one["start"]), cells=cell_of(one["end"]) - cell_of(one["start"]))
        error = self.alter(two, "cancel", status=412, **{"If-Match": "77"})
        has(error, {"code": "revision_mismatch", "revision": two["revision"]}, "If-Match")
        moved = self.move(two, two["resource_id"], **{"If-Match": f'"{two["revision"]}"'})
        has(moved, {"id": two["id"], "status": "confirmed", "revision": two["revision"] + 1, "created_at": two["created_at"]}, "move")
        self.fixed = [number for number in self.fixed if number not in (one["id"], two["id"])]

    def check_holds(self, before):
        holds = {fate: self.bookings[number] for fate, number in self.stays[before].items()}
        over = [b for b in self.bookings.values() if b["status"] == "expired"]
        expect(len(over) >= self.HELD // 2, "only", len(over), "holds have ended")
        self.alter(over[0], "confirm", status=409)
        now = holds["confirm"]
        has(self.alter(now, "confirm"), {**now, "status": "confirmed", "expires_at": None, "revision": now["revision"] + 1}, "confirm")
        now = holds["cancel"]
        has(self.alter(now, "cancel"), {"status": "cancelled", "expires_at": None, "revision": now["revision"] + 1}, "cancel")
        now = holds["move"]
        has(self.move(now, now["resource_id"]), {"status": "held", "expires_at": now["expires_at"], "revision": now["revision"] + 1}, "move")
        now, first = holds["leave"], cell_of(holds["leave"]["start"])
        waiting = self.version >= 6 and self.book(now["resource_id"], "waits for a hold", first=first, cells=1, waitlist=True)
        self.turn_clock(set_ms=now["expires_at"] - 1)
        has(self.ask("GET", f"/bookings/{now['id']}")["booking"], now, "a hold before its end")
        self.turn_clock(set_ms=now["expires_at"])
        self.bookings[now["id"]] = over = self.ask("GET", f"/bookings/{now['id']}")["booking"]
        has(over, {**now, "status": "expired", "revision": now["revision"] + 1}, "a hold at its end")
        if waiting:
            has(waiting, {"status": "waitlisted"}, "waiting for a hold")
            self.bookings[waiting["id"]] = up = self.ask("GET", f"/bookings/{waiting['id']}")["booking"]
            has(up, {"status": "confirmed", "promoted_at": now["expires_at"], "revision": 2}, "waiting for a hold")
        # What else ended at that time.
        self.bookings = self.read_bookings()

    def check_buffers(self, before):
        """The room has no buffers any more, its bookings from before have: half an hour before them, an hour after."""
        room = self.strict[before]
        booking = self.of_room(room)[-1]
        end = cell_of(booking["end"])
        for first in (end, end + 1):
            has(self.book(room, "too close", first=first, cells=1, status=409), {"code": "slot_taken", "conflict": booking["id"]}, "buffer")
        self.book(room, "close", first=end + 2, cells=1)

    def check_limits(self):
        """The last resource with bookings that nobody has given limits to. Its bookings from before get no buffers by that."""
        special = self.strict.values()
        room = [room for number, room in self.rooms.items() if self.buffers[number] == (0, 0) and number not in special and self.of_room(number)][-1]
        booking = self.of_room(room["id"])[-1]
        path = f"/resources/{room['id']}"
        changed = self.change("PATCH", path, {"buffer_before": 30}, 200, **{"If-Match": str(room["revision"])})["resource"]
        has(changed, {**room, "buffer_before": 30, "revision": room["revision"] + 1}, "resource")
        end = cell_of(booking["end"])
        if end % CELLS + 2 <= CLOSES:
            has(self.book(room["id"], "too close", first=end, cells=1, status=409), {"code": "slot_taken", "conflict": booking["id"]}, "buffer")
            self.book(room["id"], "close", first=end + 1, cells=1)
        has(self.ask("GET", f"/bookings/{booking['id']}")["booking"], booking, "a booking of a resource that was changed")
        with self.lock:
            self.front[room["id"]] = max(self.front[room["id"]], end + 2)

    def check_waiting(self):
        booking = self.plain()[0]
        room, first, cells = booking["resource_id"], cell_of(booking["start"]), cell_of(booking["end"]) - cell_of(booking["start"])
        has(self.book(room, "two", first=first, seats=2, status=409), {"code": "over_capacity", "capacity": 1}, "capacity")
        waiting = self.book(room, "waits", first=first, cells=cells, waitlist=True)
        has(waiting, {"status": "waitlisted", "expires_at": booking["start"], "seats": 1}, "waiting")
        listed = self.pages(f"/resources/{room}/waitlist", "bookings")
        expect(waiting in listed, "the waitlist of an old resource shows", listed)
        gone = self.alter(booking, "cancel")
        self.bookings[waiting["id"]] = up = self.ask("GET", f"/bookings/{waiting['id']}")["booking"]
        has(up, {"status": "confirmed", "promoted_at": gone["cancelled_at"], "revision": 2, "expires_at": None}, "moving up")

    def check_going_on(self):
        last = max(self.bookings)
        latest = max(max(b["created_at"], b.get("cancelled_at") or 0) for b in self.bookings.values())
        rooms = [room for room in self.rooms if room not in self.strict.values()]
        made = every(lambda number: self.book(rooms[number % len(rooms)], f"later {number}"), range(80))
        expect(sorted(b["id"] for b in made) == list(range(last + 1, last + 81)), "numbers", sorted(b["id"] for b in made)[:5], "after", last)
        expect(min(b["created_at"] for b in made) >= latest, "time ran backwards, from", latest, "to", min(b["created_at"] for b in made))
        number = len(self.rooms) + 1
        expect(self.open("New room")["id"] == number, "the next resource is not number", number)

    def check_overlaps(self):
        """Over everything that is stored now, with the buffers that each booking has."""
        self.bookings = self.read_bookings()
        for room in self.rooms:
            taken = {}
            for booking in self.of_room(room):
                before, after = self.kept[booking["id"]]
                for cell in range(cell_of(booking["start"]) - before, cell_of(booking["end"]) + after):
                    expect(cell not in taken, "resource", room, "is booked twice, by", taken.get(cell), "and", booking["id"])
                    taken[cell] = booking["id"]
