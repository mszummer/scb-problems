"""ledger_core for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade."""

import bisect
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import expect, has

SIGN = {"debit": 1, "credit": -1}
HOUR_MS = 3_600_000
# How the kinds of requests are called in the specification.
KINDS = {
    "post": "`POST /entries` with two lines and a key of its own",
    "account": "`GET /accounts/{account}`",
    "entry": "`GET /entries/{id}`, any entry",
    "list": "`GET /entries`, the first page",
    "statement": "`GET /accounts/{account}/statement`, the first page",
    "hold": "`POST /holds`, then its capture or its release; counted as one",
}
# Keys come with checkpoint 2. Checkpoint 1 must not speak of them.
EARLY_KINDS = {"post": (2, "`POST /entries` with two lines")}


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def two_lines(debit, credit, amount):
    return [{"account": debit, "side": "debit", "amount": amount}, {"account": credit, "side": "credit", "amount": amount}]


class Load(BaseLoad):
    MIX = {
        1: {"post": 55, "account": 20, "entry": 15, "list": 10},
        3: {"post": 50, "account": 15, "entry": 10, "list": 5, "statement": 20},
        5: {"post": 40, "account": 15, "entry": 10, "list": 5, "statement": 20, "hold": 10},
    }
    ACCOUNTS = 40

    def setup(self):
        self.names = [f"acct-{self.seed}-{number}" for number in range(self.ACCOUNTS)]
        self.sent = {}  # description -> (when it was sent first, the lines the entry has to have)
        self.entries = {}  # id -> confirmed entry
        self.confirmed_at = {}  # id -> when its answer came
        self.booked = {name: {} for name in self.names}  # account -> {entry id: [(side, amount), ...]}, confirmed ones
        self.replays = []  # (body, headers, answer)
        self.refused = []  # Descriptions of entries whose clients were told no, see `refuse`.
        self.stay_roots, self.has_period = [], False  # Accounts that must not get a parent, and whether there is a period, see `refuse`.
        self.seen = []  # (sent, answered, account, (debits, credits)) or, from a statement, (sent, answered, account, balance)
        for name in self.names:
            self.answer("POST", "/accounts", 201, json={"account": name, "name": name, "type": "asset"})

    def size(self):
        return len(self.entries)

    def fill_one(self, chance):
        expect(self.post(chance) is not False, "the ledger could not be filled")

    def confirm(self, entry):
        with self.lock:
            expect(entry["id"] not in self.entries, "entry", entry["id"], "was given twice")
            self.entries[entry["id"]] = entry
            self.confirmed_at[entry["id"]] = time.perf_counter()
            for line in entry["lines"]:
                self.booked[line["account"]].setdefault(entry["id"], []).append((line["side"], line["amount"]))

    def lines_of(self, name):
        with self.lock:
            return dict(self.booked[name])

    # The kinds of requests

    def some(self, chance, count):
        """Accounts of a request. In bad times most requests meet on four of them, so that they really get in each other's way."""
        hot = self.patient and chance.random() < 0.6
        return chance.sample(self.names[:4] if hot else self.names, count)

    def post(self, chance):
        first, second = self.some(chance, 2)
        key = self.key()
        body = {"description": f"Payment {key}", "lines": two_lines(first, second, chance.randint(1, 500))}
        # Before checkpoint 2 a key has no meaning. In bad times some clients do without one.
        keyed = self.checkpoint >= 2 and not (self.patient and chance.random() < 0.2)
        options = {"headers": {"Idempotency-Key": key}} if keyed else {}
        self.sent[body["description"]] = time.perf_counter(), body["lines"]
        answer = self.answer("POST", "/entries", 201, json=body, **options)
        has(answer["entry"], body, "entry")
        self.confirm(answer["entry"])
        if keyed and chance.random() < 0.1:
            self.replays.append((body, options["headers"], answer))

    def account(self, chance):
        [name] = self.some(chance, 1)
        sent = time.perf_counter()
        shown = self.answer("GET", f"/accounts/{name}", 200)["account"]
        expect(shown["balance"] == shown["debits"] - shown["credits"], "balance of", name)
        self.seen.append((sent, time.perf_counter(), name, (shown["debits"], shown["credits"])))

    def entry(self, chance):
        with self.lock:
            wanted = self.entries[chance.choice(list(self.entries))]
        has(self.answer("GET", f"/entries/{wanted['id']}", 200)["entry"], wanted, "entry")

    def list(self, chance):
        page = self.answer("GET", "/entries", 200, params={"limit": 50})["entries"]
        expect([e["id"] for e in page] == list(range(1, 51)), "ids of the first page")
        for entry in page:
            has(entry, self.entries.get(entry["id"], {}), "entry")

    def statement(self, chance):
        [name] = self.some(chance, 1)
        before, sent = self.lines_of(name), time.perf_counter()
        shown = self.answer("GET", f"/accounts/{name}/statement", 200, params={"limit": 50})
        self.seen.append((sent, time.perf_counter(), name, shown["closing_balance"]))
        expect(shown["next"] is None or len(shown["lines"]) == 50, "a page that is not full has a next one")
        self.fits(name, shown["lines"], before, shown["next"] is None, shown["closing_balance"])

    def hold(self, chance):
        """Hold money, then collect it or give it up: two requests that belong together."""
        first, second = self.some(chance, 2)
        key = self.key()
        body = {"account": first, "counter_account": second, "amount": chance.randint(1, 500), "description": f"Card {key}"}
        # A capture takes from the account, which is an asset, and gives to the other one.
        lines = [{"account": first, "side": "credit", "amount": body["amount"]}, {"account": second, "side": "debit", "amount": body["amount"]}]
        self.sent[body["description"]] = time.perf_counter(), lines
        hold = self.answer("POST", "/holds", 201, json=body, headers={"Idempotency-Key": key})["hold"]
        end, status = ("release", 200) if chance.random() < 0.3 else ("capture", 201)
        done = self.answer("POST", f"/holds/{hold['id']}/{end}", status, json={}, headers={"Idempotency-Key": key})
        expect(done["hold"]["status"] == f"{end}d", "status", done["hold"]["status"])
        if end == "capture":
            has(done["entry"], {"hold_id": hold["id"], "description": body["description"]}, "capture")
            self.confirm(done["entry"])

    def fits(self, name, lines, before, whole, closing):
        """These are the first lines of the account, or all if `whole`, and `before` is among them."""
        balance, found = 0, {}
        for place, line in enumerate(lines, 1):
            balance += SIGN[line["side"]] * line["amount"]
            expect((line["seq"], line["balance"]) == (place, balance), "line", place, "of", name)
            found.setdefault(line["entry_id"], []).append((line["side"], line["amount"]))
        expect(list(found) == sorted(found), "order of the statement of", name)
        expect(not whole or balance == closing, "closing balance of", name)
        known, last = self.lines_of(name), max(found, default=0)
        expect(all(number in found for number in before if whole or number < last), "a confirmed line is missing for", name)
        for number, parts in found.items():
            # Only the last entry of a page can go on on the next one.
            wanted = known.get(number, parts)
            expect(parts == (wanted[: len(parts)] if number == last and not whole else wanted), "entry", number, "in the statement of", name)

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before the change is sent, when everything before it is answered. Each kind prepares the reason and returns
        (path, body, status, error code, function that takes the reason away). Most would post an entry with this text if they were accepted later."""
        self.ask("/accounts", {"limit": 1})  # Wait until the service is back.
        since = {self.refuse_funds: 4, self.refuse_closed: 8, self.refuse_cycle: 9, self.refuse_transfer: 11, self.refuse_batch: 16}
        kinds = [kind for kind, first in since.items() if first <= self.checkpoint] or [self.refuse_account]
        text = f"Refused {self.seed}-{number}"
        path, body, status, code, take_away = kinds[number % len(kinds)](f"late-{self.seed}-{number}", text)
        # Half of them with a key: with an odd number of kinds and an even one alike.
        headers = self.keyed() if number // len(kinds) % 2 else {}
        about_to_refuse()
        try:
            response = self.http.post(path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code == status and response.json()["error"]["code"] == code, "not refused:", path, response.status_code, response.text)
        with self.lock:
            self.refused.append(text)
        take_away()
        return True

    def does(self, path, body, status=201, method="POST"):
        return self.answer(method, path, status, json=body, headers=self.keyed())

    def refuse_account(self, late, text):
        """An account that is not there yet."""
        account = {"account": late, "name": late, "type": "asset"}
        body = {"description": text, "lines": two_lines(self.names[0], late, 10)}
        return "/entries", body, 404, "account_not_found", lambda: self.does("/accounts", account)

    def refuse_funds(self, late, text):
        """An account that is short of money."""
        self.does("/accounts", {"account": late, "name": late, "type": "asset", "constraint": {"kind": "no_overdraft"}})
        body = {"description": text, "lines": two_lines(self.names[0], late, 10)}
        funds = {"description": f"Funds {late}", "lines": two_lines(late, self.names[1], 1000)}
        return "/entries", body, 409, "insufficient_funds", lambda: self.does("/entries", funds)

    def refuse_closed(self, late, text):
        """A day in a period that is closed, and opened again afterwards. The clock starts in January 2027."""
        if not self.has_period:
            self.does("/periods", {"period": "past", "starts_on": "2026-12-01", "ends_on": "2026-12-31"})
            self.has_period = True
        self.does("/periods/past/close", {}, 200)
        body = {"description": text, "lines": two_lines(self.names[0], self.names[1], 10), "effective_date": "2026-12-10"}
        return "/entries", body, 409, "period_closed", lambda: self.does("/periods/past/reopen", {}, 200)

    def refuse_cycle(self, late, text):
        """An account below its own child, which is moved away afterwards."""
        self.does("/accounts", {"account": late, "name": late, "type": "asset"})
        self.does("/accounts", {"account": f"{late}-child", "name": late, "type": "asset", "parent": late})
        self.stay_roots.append(late)
        return (f"/accounts/{late}/move", {"parent": f"{late}-child"}, 409, "hierarchy_cycle",
                lambda: self.does(f"/accounts/{late}-child/move", {"parent": None}, 200))

    def refuse_transfer(self, late, text):
        """Books without clearing accounts for each other."""
        self.does("/books", {"book": late, "name": late})
        for name in ("cash", "clearing"):
            self.does(f"/books/{late}/accounts", {"account": name, "name": name, "type": "asset"})
        body = {"description": text, "amount": 10, "from": {"book": "main", "account": self.names[0]}, "to": {"book": late, "account": "cash"}}

        def set_clearing():
            self.does(f"/clearing/{late}", {"account": self.names[1]}, 200, "PUT")
            self.does(f"/books/{late}/clearing/main", {"account": "clearing"}, 200, "PUT")

        return "/transfers", body, 409, "clearing_not_set", set_clearing

    def refuse_batch(self, late, text):
        """The second batch of an import before the first."""
        number = self.does("/imports", {"name": late})["import"]["id"]

        def batch(sequence, description):
            entry = {"description": description, "lines": two_lines(self.names[0], self.names[1], 10)}
            return {"sequence": sequence, "items": [{"key": f"{late}-{sequence}", "entry": entry}]}

        path = f"/imports/{number}/batches"
        return path, batch(2, text), 409, "batch_out_of_order", lambda: self.does(path, batch(1, f"First of {late}"))

    def keyed(self):
        return {"Idempotency-Key": self.key()} if self.checkpoint >= 2 else {}

    def audit_refusals(self):
        stored = [entry["description"] for entry in pages(self.ask, "/entries", "entries")]
        posted = [text for text in self.refused if text in stored]
        posted += [f"move of {name}" for name in self.stay_roots if self.ask(f"/accounts/{name}")["account"]["parent"] is not None]
        expect(not posted, f"{len(posted)} of {len(self.refused)} refused changes were carried out later:", posted[:12])

    # When it is quiet

    def audits(self):
        self.stored = {}
        found = [("every confirmed entry is there once, and nothing else", self.audit_entries),
                 ("balances agree with the entries", self.audit_balances),
                 ("every balance that was shown was true at one moment", self.audit_history)]
        if self.checkpoint >= 2:
            found.append(("repeated requests get the same answer", self.audit_replays))
        if self.checkpoint >= 3:
            found.append(("statements agree with the entries", self.audit_statements))
        if self.checkpoint >= 5:
            found.append(("no hold is left over", self.audit_holds))
        return found

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def audit_entries(self):
        stored = pages(self.ask, "/entries", "entries")
        expect([e["id"] for e in stored] == list(range(1, len(stored) + 1)), "entries are not numbered without gaps")
        self.stored = {e["id"]: e for e in stored}
        for number, entry in self.entries.items():
            expect(number in self.stored, "confirmed entry", number, "is lost")
            has(self.stored[number], entry, f"entry {number}")
        texts = [e["description"] for e in stored]
        expect(len(set(texts)) == len(texts), "posted twice:", [t for t in set(texts) if texts.count(t) > 1][:5])
        expect(set(texts) <= set(self.sent), "nobody sent", list(set(texts) - set(self.sent))[:5])
        # Also an entry whose answer was lost is there as it was sent, or not at all.
        for entry in stored:
            has(entry["lines"], self.sent[entry["description"]][1], f"entry {entry['id']}")

    def curve(self, name):
        """Ids of the entries on an account, and its debits and credits after each."""
        ids, sums = [0], [(0, 0)]
        for number, entry in self.stored.items():
            own = [line for line in entry["lines"] if line["account"] == name]
            if own:
                more = [sum(line["amount"] for line in own if line["side"] == side) for side in ("debit", "credit")]
                ids.append(number)
                sums.append((sums[-1][0] + more[0], sums[-1][1] + more[1]))
        return ids, sums

    def audit_balances(self):
        expect(self.stored, "the entries could not be read")
        for name in self.names:
            debits, credits = self.curve(name)[1][-1]
            has(self.ask(f"/accounts/{name}")["account"], {"debits": debits, "credits": credits, "balance": debits - credits}, name)

    def audit_history(self):
        """Entries are numbered in the order in which they were posted. So a balance is right if it is that after some entry which was not posted
        before the last one confirmed when the balance was asked for, and which had been sent when the answer came."""
        expect(self.stored, "the entries could not be read")
        curves = {name: self.curve(name) for name in self.names}
        # The highest id confirmed up to a time.
        times, highest = [0.0], [0]
        for number, when in sorted(self.confirmed_at.items(), key=lambda item: item[1]):
            times.append(when)
            highest.append(max(highest[-1], number))
        for sent, answered, name, shown in self.seen:
            ids, sums = curves[name]
            least = highest[bisect.bisect_left(times, sent) - 1] if sent > 0 else 0
            place = bisect.bisect_right(ids, least) - 1
            fitting = [k for k in range(place, len(ids)) if shown == (sums[k] if isinstance(shown, tuple) else sums[k][0] - sums[k][1])]
            expect(fitting, f"{name} was shown with {shown}, which it never had after entry {least}")
            text = self.stored[ids[fitting[0]]]["description"] if fitting[0] else None
            expect(text is None or self.sent[text][0] <= answered, name, "was shown with an entry that nobody had sent yet")

    def audit_replays(self):
        for body, headers, answer in self.replays:
            expect(self.answer("POST", "/entries", 201, json=body, headers=headers) == answer, "replay of", headers)

    def audit_statements(self):
        for name in self.names[::4]:
            lines = pages(self.ask, f"/accounts/{name}/statement", "lines")
            ids, sums = self.curve(name)
            self.fits(name, lines, self.lines_of(name), True, sums[-1][0] - sums[-1][1])
            expect(sorted({line["entry_id"] for line in lines}) == ids[1:], "statement of", name)

    def audit_holds(self):
        if self.gave_up:
            return
        for name in self.names:
            has(self.ask(f"/accounts/{name}")["account"], {"held": 0}, name)


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for."""

    NAMES = ["cash", "bank", "fees", "cust-7", "A.b_c-9", "fx"]
    ODD_NAMES = ["nobody", "-x", "", "a b", "x" * 65, 5, None]
    AMOUNTS = [1, 2, 7, 100, 999, 10**12]
    ODD_AMOUNTS = [0, -1, 10**12 + 1, 1.5, 1.0, "5", True, None]
    CURRENCIES = ["USD", "EUR", "JPY"]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.sent = []  # (path, body) of changes, to send them again
        self.entries = self.holds = 0
        self.moments = []  # When holds run out: the clock is set to just these moments.
        kinds = {"open": 6, "post": 30, "wrong_post": 12, "account": 8, "lists": 8, "entry": 5, "odd": 4, "clock": 5}
        if checkpoint >= 2:
            kinds["again"] = 10
        if checkpoint >= 3:
            kinds["statement"] = 12
        if checkpoint >= 4:
            kinds["constrain"] = 6
        if checkpoint >= 5:
            kinds |= {"hold": 9, "end_hold": 9, "read_hold": 4}
        self.kinds = kinds

    def step(self, chance):
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            left_open = {"message"}
            if body["error"].get("code") == "account_not_found" and step["path"].startswith("/accounts/"):
                left_open.add("account")  # Promised for entries and holds. Of the paths of an account itself nothing is said.
            return {**body, "error": {key: value for key, value in body["error"].items() if key not in left_open}}
        return body

    def learn(self, step, status, body):
        if status == 201:
            self.entries = max(self.entries, body.get("entry", {}).get("id", 0))
            self.holds = max(self.holds, body.get("hold", {}).get("id", 0))
            if body.get("hold", {}).get("expires_at"):
                self.moments.append(body["hold"]["expires_at"])

    # One function for each kind of step

    def change(self, chance, path, body, method="POST"):
        options = {"json": body}
        if method == "POST":
            self.sent.append((path, body))
            if self.checkpoint >= 2 and chance.random() < 0.4:
                options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 12)}"}
        return {"method": method, "path": path, "options": options}

    def read(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def name(self, chance, odd=0.03):
        return chance.choice(self.ODD_NAMES[:1] if chance.random() < odd else self.NAMES)

    def constraint(self, chance):
        return chance.choice([None, {"kind": "no_overdraft"}, {"kind": "credit_limit", "limit": chance.choice(self.AMOUNTS)},
                              {"kind": "no_overdraft", "limit": -3}])

    def open(self, chance):
        body = {"account": self.name(chance), "name": chance.choice(["Cash", "x" * 200, "\u00fc \"q\""]),
                "type": chance.choice(["asset", "liability", "equity", "income", "expense"])}
        if self.checkpoint >= 4 and chance.random() < 0.5:
            body["constraint"] = self.constraint(chance)
        if self.checkpoint >= 6 and chance.random() < 0.5:
            body["currency"] = chance.choice([*self.CURRENCIES, None])
        if chance.random() < 0.25:
            field = chance.choice(list(body))
            wrong = {"account": self.ODD_NAMES[1:], "name": ["", "x" * 201, 5, None], "type": ["Asset", "", 1, None],
                     "constraint": [5, "no_overdraft", {}, {"kind": "x"}, {"kind": "credit_limit"}, {"kind": "credit_limit", "limit": 0}],
                     "currency": ["usd", "EURO", "", 5]}
            body[field] = chance.choice(wrong[field])
        return self.change(chance, "/accounts", body)

    def lines(self, chance):
        """Lines that balance in each currency, most of the time."""
        lines = []
        for _ in range(chance.choice([1, 1, 1, 2, 3])):
            amount, more = chance.choice(self.AMOUNTS), {}
            if self.checkpoint >= 6:
                # Without a currency the home currencies of the accounts decide, and they can differ.
                more = {"currency": chance.choice(self.CURRENCIES)} if chance.random() < 0.8 else {}
            parts = [amount] if amount < 7 or chance.random() < 0.7 else [amount - 3, 3]
            lines.append({"account": self.name(chance), "side": "debit", "amount": amount, **more})
            lines += [{"account": self.name(chance), "side": "credit", "amount": part, **more} for part in parts]
        chance.shuffle(lines)
        return lines

    def exchange(self, chance):
        """A conversion as in the example of checkpoint 6, sometimes some units off."""
        amount, rate = chance.choice([1, 7, 1000, 12345]), chance.choice([1, 923400, 1_000_000, 1_500_001, 33_333_333])
        converted = (amount * rate + 500_000) // 1_000_000
        first, second = chance.sample(self.CURRENCIES, 2)
        far = max(1, converted + chance.choice([0, 0, 0, 1, -1, 2, 5]))
        return [{"account": self.name(chance), "side": "credit", "amount": amount, "currency": first},
                {"account": "fx", "side": "debit", "amount": amount, "currency": first, "convert": {"currency": second, "rate": rate}},
                {"account": self.name(chance), "side": "debit", "amount": far, "currency": second}]

    def post(self, chance):
        convert = self.checkpoint >= 6 and chance.random() < 0.3
        body = {"description": chance.choice(["Rent", "x" * 500, "\u20ac"]), "lines": self.exchange(chance) if convert else self.lines(chance)}
        if self.checkpoint >= 6 and chance.random() < 0.4:
            body["rounding_account"] = chance.choice(["fees", "nobody", None, "-x"])
        if chance.random() < 0.1:
            body["more"] = [1, {"b": 2}]
        return self.change(chance, "/entries", body)

    def wrong_post(self, chance):
        body = self.post(chance)["options"]["json"]
        body = json.loads(json.dumps(body))
        self.sent.pop()
        line = chance.choice(body["lines"])
        where = chance.randint(0, 6)
        if where == 0:
            body["description"] = chance.choice(["", "x" * 501, 7, None])
        elif where == 1:
            body["lines"] = chance.choice([None, [], {}, "x", body["lines"][:1], body["lines"] * 13])
        elif where == 2:
            line["amount"] = chance.choice(self.ODD_AMOUNTS)
        elif where == 3:
            line["account"] = chance.choice(self.ODD_NAMES)
        elif where == 4:
            line["side"] = chance.choice(["Debit", "", 1, None])
        elif where == 5:
            body["lines"][chance.randrange(len(body["lines"]))] = chance.choice([5, None, [], "x"])
        elif self.checkpoint >= 6:
            line["convert"] = chance.choice([5, {}, {"currency": "EUR"}, {"currency": "EUR", "rate": 0}, {"currency": "usd", "rate": 1},
                                             {"currency": "JPY", "rate": 1}, None])
        return self.change(chance, "/entries", body)

    def again(self, chance):
        """An earlier body once more, perhaps with its members in another order or with a small difference."""
        if not self.sent:
            return self.open(chance)
        path, body = chance.choice(self.sent[-25:])
        if isinstance(body, dict):
            body = dict(chance.sample(list(body.items()), len(body)))
            if chance.random() < 0.15:
                body["extra"] = chance.choice([1, 1.0, None])
        return {"method": "POST", "path": path, "options": {"json": body, "headers": {"Idempotency-Key": f"k{chance.randint(1, 12)}"}}}

    def account(self, chance):
        return self.read(f"/accounts/{self.name(chance, 0.1)}")

    def page(self, chance):
        return {"limit": chance.choice([None, "1", "2", "3", "200", "0", "201", "x"]), "after": chance.choice([None, "NEXT", "NEXT"])}

    def lists(self, chance):
        return self.read(chance.choice(["/accounts", "/entries"]), self.page(chance))

    def number(self, chance, last):
        return chance.choice([chance.randint(1, max(1, last)), last, last + 1, 0, "01", "x", "1.0"])

    def entry(self, chance):
        return self.read(f"/entries/{self.number(chance, self.entries)}")

    def odd(self, chance):
        path = chance.choice(["/entries", "/accounts"])
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "DELETE", "path": path, "options": {}},
            {"method": "POST", "path": "/accounts/cash", "options": {"json": {}}},
            {"method": "GET", "path": "/nothing", "options": {}},
        ])

    def clock(self, chance):
        # A mistake of one millisecond shows only at the boundary itself, and no random jump lands there.
        if self.moments and chance.random() < 0.5:
            return {"clock": {"set_ms": chance.choice(self.moments[-4:]) + chance.choice([-1, 0, 0, 1])}}
        # Checkpoint 1: the time of the ledger does not run backwards when the clock is set back.
        if chance.random() < 0.2:
            return {"clock": {"set_ms": 1_800_000_000_000 + chance.choice([0, 1, 1000, 60_000, 3_600_000, 36_000_000])}}
        return {"clock": {"advance_ms": chance.choice([1, 1, 1000, 60_000, 3_600_000])}}

    def statement(self, chance):
        base, params = 1_800_000_000_000, self.page(chance)
        times = [None, None, str(base), str(base + 1), str(base + 61_000), str(base + 7_200_000), "0", "-1", "x"]
        params |= {"from": chance.choice(times), "to": chance.choice(times)}
        if self.checkpoint >= 6 and chance.random() < 0.6:
            params["currency"] = chance.choice([*self.CURRENCIES, "GBP", "eur"])
        return self.read(f"/accounts/{self.name(chance, 0.05)}/statement", params)

    def constrain(self, chance):
        body = chance.choice([{"constraint": self.constraint(chance)}, {"constraint": self.constraint(chance)}, {}, {"constraint": 5}])
        return self.change(chance, f"/accounts/{self.name(chance)}/constraint", body, "PUT")

    def hold(self, chance):
        body = {"account": self.name(chance), "counter_account": self.name(chance), "amount": chance.choice(self.AMOUNTS[:5]), "description": "Hotel"}
        if chance.random() < 0.6:
            body["expires_at"] = 1_800_000_000_000 + chance.choice([1, 1000, 60_000, 3_600_000, 36_000_000])
        if self.checkpoint >= 6 and chance.random() < 0.5:
            body["currency"] = chance.choice([*self.CURRENCIES, None, "eur"])
        if chance.random() < 0.15:
            field = chance.choice(["account", "counter_account", "amount", "description", "expires_at"])
            body[field] = chance.choice(["", 0, 1.5, None, True, "nobody"])
        return self.change(chance, "/holds", body)

    def end_hold(self, chance):
        path = f"/holds/{self.number(chance, self.holds)}/"
        if chance.random() < 0.3:
            return self.change(chance, path + "release", {})
        body = {}
        if chance.random() < 0.6:
            body["amount"] = chance.choice([*self.AMOUNTS[:5], None, 0, 1.0])
        if chance.random() < 0.4:
            body["final"] = chance.choice([True, False, None, 1])
        if chance.random() < 0.3:
            body["description"] = chance.choice(["Bar", None, ""])
        return self.change(chance, path + "capture", body)

    def read_hold(self, chance):
        if chance.random() < 0.5:
            return self.read(f"/holds/{self.number(chance, self.holds)}")
        return self.read(f"/accounts/{self.name(chance)}/holds", self.page(chance))


class Journey(BaseJourney):
    FIRST_ENTRIES, LATER_ENTRIES = 1500, 200
    MANY = 220  # More accounts than fit one commit of 64 keys, and nearly as many as one read of 256.
    # What a member that a version adds has to be on things from before: {version: (of an account, of an entry, of a line)}
    DEFAULTS = {
        4: ({"constraint": None}, {}, {}),
        5: ({"held": 0}, {"hold_id": None}, {}),
        6: ({"currency": "USD"}, {}, {"currency": "USD", "origin": "given", "convert": None}),
    }
    MOVING = ("base", "pool")  # The accounts that `meanwhile` posts to.

    def __init__(self, server):
        super().__init__(server)
        self.types = {}  # account -> type
        self.entries = {}  # id -> entry as last seen
        self.accounts = {}  # account -> as last seen
        self.holds = {}  # id -> as last seen
        self.bound = []  # (path, key, body, status, answer)
        self.early = []  # keys that were sent before keys had a meaning
        self.maybe = set()  # descriptions of entries whose outcome is unknown

    def pages(self, path, member, **params):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member, **params)

    def post(self, path, body, key=None, status=201):
        options = {"headers": {"Idempotency-Key": key}} if key else {}
        answer = self.ask("POST", path, status, json=body, **options)
        self.remember(path, body, key, status, answer)
        return answer

    def remember(self, path, body, key, status, answer):
        if key and self.version >= 2:
            self.bound.append((path, key, body, status, answer))
        if "entry" in answer:
            self.entries[answer["entry"]["id"]] = answer["entry"]

    def open(self, account, kind, **more):
        self.post("/accounts", {"account": account, "name": f"Account {account}", "type": kind, **more},
                  f"open-{account}" if self.version >= 2 else None)
        self.types[account] = kind

    def move(self, debit, credit, amount, key=None, status=201):
        body = {"description": f"From {credit} to {debit}", "lines": two_lines(debit, credit, amount)}
        return self.post("/entries", body, key, status)

    def balance(self, account):
        """From the entries alone."""
        lines = [line for entry in self.entries.values() for line in entry["lines"] if line["account"] == account]
        total = sum(SIGN[line["side"]] * line["amount"] for line in lines)
        return total if self.types[account] in ("asset", "expense") else -total

    def use(self, version):
        self.version = version
        first = not self.types
        if first:
            self.open("base", "asset")
            self.open("pool", "liability")
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(lambda number: self.open(f"many-{number}", "asset"), range(self.MANY)))
        mine = [f"v{version}-{n}" for n in range(4)]
        for name in mine:
            self.open(name, "asset")
        self.server.clock(advance_ms=1000)

        def one(number):
            key = f"v{version}-e{number}" if number % 5 == 0 else None
            if key and version == 1:
                self.early.append(key)
            other = f"many-{number % self.MANY}" if first and number % 6 else mine[number % 4]
            self.move("base" if number % 3 == 1 else other, "pool", 1 + number % 97, key)

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(self.FIRST_ENTRIES if first else self.LATER_ENTRIES)))
        if version >= 4:
            self.open(f"strict{version}", "asset", constraint={"kind": "no_overdraft"})
            self.open(f"credit{version}", "liability", constraint={"kind": "credit_limit", "limit": 500})
            self.move(f"strict{version}", "pool", 100)
        if version >= 5:
            self.make_holds(f"card{version}")
        self.accounts = {a["account"]: a for a in self.pages("/accounts", "accounts")}
        self.entries = {e["id"]: e for e in self.pages("/entries", "entries")}
        self.holds = {number: self.ask("GET", f"/holds/{number}")["hold"] for number in self.holds}

    def make_holds(self, account):
        self.open(account, "asset", constraint={"kind": "no_overdraft"})
        self.move(account, "pool", 1000)
        for name, amount, lasts in (("stays", 300, None), ("ends", 200, HOUR_MS), ("partly", 100, None), ("gone", 50, None)):
            body = {"account": account, "counter_account": "v1-0" if "v1-0" in self.types else "base", "amount": amount, "description": name}
            if lasts:
                body["expires_at"] = self.server.clock(advance_ms=0) + lasts
            number = self.post("/holds", body, f"{account}-{name}")["hold"]["id"]
            self.holds[number] = None
            if name == "partly":
                self.post(f"/holds/{number}/capture", {"amount": 40}, f"{account}-capture")
            if name == "gone":
                self.post(f"/holds/{number}/release", {}, status=200)

    def first_request(self):
        return "GET", "/accounts/base"

    def meanwhile(self, number, before):
        kind = number % 3
        if kind == 0:
            key = f"meanwhile-{self.version}-{number}" if before >= 2 else None
            body = {"description": f"Meanwhile {self.version}-{number}", "lines": two_lines("base", "pool", 1 + number % 50)}
            answer = self.insist("POST", "/entries", 201, key, body)
            if answer:
                has(answer["entry"], body, "entry")
                self.remember("/entries", body, key, 201, answer)
        elif kind == 1:
            wanted = self.entries[1 + number % self.FIRST_ENTRIES // 2]
            has(self.insist("GET", f"/entries/{wanted['id']}", 200)["entry"], wanted, "entry")
        else:
            shown = self.insist("GET", "/accounts/base", 200)["account"]
            expect(shown["balance"] == shown["debits"] - shown["credits"] > 0, "balance", shown)

    def insist(self, method, path, status, key=None, body=None):
        """Ask until there is an answer. A change without a key is sent once, and may have happened."""
        options = {"json": body} if body else {}
        if key:
            options["headers"] = {"Idempotency-Key": key}
        end = time.time() + 40
        while True:
            response = self.http.request(method, path, **options)
            if response.status_code < 500:
                expect(response.status_code == status, method, path, response.status_code, response.text)
                return response.json()
            if method == "POST" and not key:
                self.maybe.add(body["description"])
                return None
            expect(time.time() < end, method, path, "got no answer for 40 s:", response.status_code)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("entries are there", self.check_entries), ("accounts are there", self.check_accounts),
                 ("new members have their values", lambda: self.check_new_members(before))]
        if self.version >= 3:
            found.append(("statements cover all lines", self.check_statements))
        if before >= 2:
            found.append(("keys stay bound", self.check_keys))
        if before == 1:
            found.append(("keys from before keys are free", self.check_early_keys))
        found.append(("numbers, time and balances go on", self.check_going_on))
        if self.version >= 4:
            found.append(("an old account takes a constraint", lambda: self.check_new_constraint(f"v{before}-1")))
        if before >= 4:
            found.append(("constraints stay in force", lambda: self.check_constraints(before)))
        if before >= 5:
            found.append(("holds go on", lambda: self.check_holds(before)))
        return found

    def check_entries(self):
        now = {e["id"]: e for e in self.pages("/entries", "entries")}
        expect(list(now) == list(range(1, len(now) + 1)), "entries are not numbered without gaps")
        has({number: now.get(number) for number in self.entries}, self.entries, "entries")
        more = [e["description"] for number, e in now.items() if number not in self.entries]
        expect(set(more) <= self.maybe and len(set(more)) == len(more), "entries that nobody was told of:", more[:5])
        some = len(self.entries) // 2
        has(self.ask("GET", f"/entries/{some}")["entry"], self.entries[some], f"entry {some}")
        self.entries = now

    def check_accounts(self):
        now = {a["account"]: a for a in self.pages("/accounts", "accounts")}
        expect(list(now) == list(self.accounts), "other accounts or another order:", list(now)[:12])
        for name, old in self.accounts.items():
            if name in self.MOVING:
                old = {"name": old["name"], "type": old["type"], "created_at": old["created_at"], "balance": self.balance(name)}
            has(now[name], old, name)

    def check_new_members(self, before):
        account, entry, line = self.DEFAULTS.get(self.version, ({}, {}, {}))
        for shown in self.pages("/accounts", "accounts"):
            has(shown, account, shown["account"])
            if self.version >= 6:
                has(shown["balances"], {"USD": {"balance": shown["balance"], "held": shown["held"]}}, shown["account"])
        for shown in self.pages("/entries", "entries"):
            has(shown, entry if before < 5 else {}, f"entry {shown['id']}")
            for part in shown["lines"]:
                has(part, line, f"entry {shown['id']}")

    def check_statements(self):
        for account in ("base", "pool", "v1-0" if "v1-0" in self.types else "base"):
            sign = 1 if self.types[account] in ("asset", "expense") else -1
            wanted, balance = [], 0
            for number in sorted(self.entries):
                for part in self.entries[number]["lines"]:
                    if part["account"] == account:
                        balance += sign * SIGN[part["side"]] * part["amount"]
                        wanted.append({"seq": len(wanted) + 1, "entry_id": number, "side": part["side"], "amount": part["amount"],
                                       "balance": balance, "posted_at": self.entries[number]["posted_at"]})
            has(self.pages(f"/accounts/{account}/statement", "lines"), wanted, f"statement of {account}")
            shown = self.ask("GET", f"/accounts/{account}/statement")
            has(shown, {"opening_balance": 0, "closing_balance": balance}, f"statement of {account}")

    def check_keys(self):
        for path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 40)] + self.bound[-10:]:
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", key, "gives", again.status_code, again.text)
            other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
            expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        expect(len(self.pages("/entries", "entries")) == len(self.entries), "replays have posted entries")

    def check_early_keys(self):
        self.move("base", "pool", 3, self.early[0])

    def check_going_on(self):
        last, latest = max(self.entries), max(e["posted_at"] for e in self.entries.values())
        with ThreadPoolExecutor(8) as pool:
            made = [r["entry"] for r in pool.map(lambda n: self.move("base", "pool", 1 + n), range(40))]
        expect(sorted(e["id"] for e in made) == list(range(last + 1, last + 41)), "numbers", sorted(e["id"] for e in made)[:5], "after", last)
        expect(min(e["posted_at"] for e in made) >= latest, "the time of the ledger ran backwards")
        for account in self.MOVING:
            has(self.ask("GET", f"/accounts/{account}")["account"], {"balance": self.balance(account)}, account)

    def check_new_constraint(self, account):
        path = f"/accounts/{account}/constraint"
        self.ask("PUT", path, json={"constraint": {"kind": "no_overdraft"}})
        self.move("base", account, self.balance(account) + 1, status=409)
        self.ask("PUT", path, json={"constraint": None})

    def check_constraints(self, before):
        refused = self.move("base", f"strict{before}", 101, status=409)
        has(refused["error"], {"code": "insufficient_funds", "available": 100}, "strict")
        self.move(f"credit{before}", "base", 501, status=409)
        self.move(f"credit{before}", "base", 500)

    def check_holds(self, before):
        account = f"card{before}"
        names = {h["description"]: h for h in self.holds.values() if h["account"] == account}
        for hold in names.values():
            has(self.ask("GET", f"/holds/{hold['id']}")["hold"], hold, f"hold {hold['id']}")
        listed = [hold["id"] for hold in self.pages(f"/accounts/{account}/holds", "holds")]
        expect(listed == sorted(hold["id"] for hold in names.values()), "holds of", account, "are", listed)
        answer = self.post(f"/holds/{names['stays']['id']}/capture", {"amount": 100})
        has(answer["hold"], {"captured": 100, "remaining": 200, "status": "active"}, "capture")
        has(self.post(f"/holds/{names['partly']['id']}/release", {}, status=200)["hold"], {"captured": 40, "status": "released"}, "release")
        self.server.clock(set_ms=names["ends"]["expires_at"])
        has(self.ask("GET", f"/holds/{names['ends']['id']}")["hold"], {"status": "expired", "remaining": 0}, "expiry")
        # 1000 less the captures of 40 and 100; of the first hold 200 remain.
        has(self.ask("GET", f"/accounts/{account}")["account"], {"balance": 860, "held": 200, "available": 660}, account)
