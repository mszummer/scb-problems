"""snapshot_db for the evaluation harness: random requests, the right answers to a mix of requests, and what has to survive an upgrade.

Whole histories are judged by the checker that the task's tests use, see work/snapshot_db/histories.py.
"""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import Unknown, expect, has

TESTS = Path(__file__).resolve().parents[2] / "snapshot_db/tests"
if str(TESTS) not in sys.path:
    sys.path.append(str(TESTS))

from _histories import NEVER, Call, problems  # noqa: E402
from _scenarios import Fuzz  # noqa: E402, F401

PATIENCE_S = 60
# How the kinds of requests are called in the specification.
KINDS = {
    "row": "`GET /tables/{table}/row`",
    "page": "`GET /tables/{table}/rows`, 20 rows of the newest version",
    "past": "the same, of an older version",
    "transfer": "`POST /batch` that changes two rows and inserts one",
    "transaction": "a transaction with two reads, three writes and its commit; counted as one",
    "report": "a `read_only` transaction that reads up to 300 rows, 100 at a time; counted as one",
    "bulk": "`POST /batch` that deletes a range of 80 rows and inserts as many",
    "by_index": "`GET /tables/{table}/rows` with an `index`, 20 rows",
    "join": "`POST /batch` that inserts a row with a unique value and three rows that refer to it",
    "leave": "`POST /batch` that deletes such a row, and with it by `cascade` the three",
}
EARLY_KINDS = {}


def column(name, kind, nullable=False):
    return {"name": name, "type": kind, "nullable": nullable}


class Load(BaseLoad):
    """Accounts in regions, between which nothing is transferred, so that the sum of a region stays; a journal with a line for each change, by which one
    that happened twice or never is found; and boards whose lines are always replaced together.

    Answers are small on purpose: the local runtime keeps all messages it ever got in one file and writes it again and again, so many bytes make it
    slow for everybody.

    Every request goes into a history. The checker finds out afterwards whether the order of the versions explains all answers."""

    MIX = {
        1: {"row": 20, "page": 12, "past": 10, "transfer": 30, "transaction": 18, "report": 8, "bulk": 2},
        2: {"row": 14, "page": 8, "past": 8, "transfer": 24, "transaction": 16, "report": 6, "bulk": 2, "by_index": 10, "join": 8, "leave": 4},
    }
    REGIONS = 4
    MONEY = 1000
    BOARDS, LINES = 3, 80
    # From checkpoint 2 on: members with a mail that nobody else has, and orders that go with their member.
    MORE_TABLES = {
        "members": ([column("id", "text"), column("mail", "text", True)], ["id"]),
        "orders": ([column("id", "text"), column("member", "text", True), column("amount", "int")], ["id"]),
    }
    CONSTRAINTS = [
        ("accounts", "indexes", {"index": "by_balance", "columns": ["balance"]}),
        ("accounts", "checks", {"check": "credit", "column": "balance", "op": "ge", "value": -(10**9)}),
        ("members", "indexes", {"index": "one_mail", "columns": ["mail"], "unique": True}),
        ("orders", "foreign-keys", {"foreign_key": "member", "columns": ["member"], "references": "members", "on_delete": "cascade"}),
    ]
    MAILS = 300  # So few that some are taken.
    TABLES = {
        "accounts": ([column("region", "text"), column("id", "int"), column("balance", "int"), column("last", "text", True)], ["region", "id"]),
        "journal": ([column("id", "text"), column("debit", "int"), column("credit", "int"), column("amount", "int")], ["id"]),
        "boards": ([column("board", "int"), column("line", "int"), column("text", "text")], ["board", "line"]),
    }

    def setup(self):
        self.calls = []
        self.accounts = 0  # of each region
        self.told = 0  # The latest version anybody was told of.
        self.refused = []  # (what, function that says whether it was carried out later)
        self.members = []  # That can leave.
        tables = {**self.TABLES, **(self.MORE_TABLES if self.checkpoint >= 2 else {})}
        for name, (columns, key) in tables.items():
            self.request("POST", "/tables", 201, {"table": name, "columns": columns, "primary_key": key}, keyed=True)
        for board in range(self.BOARDS):
            self.request("POST", "/batch", 200, {"statements": [self.lines(board, "first")]}, keyed=True)
        for table, kind, body in self.CONSTRAINTS if self.checkpoint >= 2 else []:
            self.request("POST", f"/tables/{table}/{kind}", 201, body, keyed=True)
        self.first_version = self.told

    def size(self):
        return self.accounts * self.REGIONS

    def fill(self, target, clients=16):
        """Accounts are inserted 100 at a time."""
        wanted = -(-target // self.REGIONS)
        parts = [(region, first, min(wanted, first + 100)) for region in range(self.REGIONS) for first in range(self.accounts, wanted, 100)]

        def insert(part):
            region, first, end = part
            rows = [{"region": self.region(region), "id": n, "balance": self.MONEY, "last": None} for n in range(first, end)]
            self.request("POST", "/batch", 200, {"statements": [{"op": "insert", "table": "accounts", "rows": rows}]}, keyed=True)

        with ThreadPoolExecutor(clients) as pool:
            list(pool.map(insert, parts))
        self.accounts = wanted

    @staticmethod
    def region(number):
        return f"region-{number}"

    # Requests

    def request(self, method, path, status, body=None, params=None, keyed=False, also=()):
        """The answer to a request that may be sent again until there is one: it has a key or a number, or changes nothing. All answers other than
        `status` and those in `also` are wrong. Returns (status, JSON)."""
        call = Call(method, path, body, time.perf_counter(), params=params or {})
        options = {"params": params}
        if body is not None:
            options["json"] = body
        if keyed:
            options["headers"] = {"Idempotency-Key": self.key()}
        call.options = options  # To ask again later, see `resolve`.
        self.calls.append(call)
        self.insist(call)
        expect(call.status == status or call.status in also, method, path, call.status, str(call.answer)[:300])
        return call.status, call.answer

    def insist(self, call):
        end = time.time() + PATIENCE_S
        while True:
            try:
                response = self.http.request(call.method, call.path, **call.options)
                facts = f"{call.method} {call.path}: {response.status_code} {response.text[:200]}"
                if response.status_code < 500:
                    call.answered, call.status, call.answer = time.perf_counter(), response.status_code, response.json()
                    self.hear(call.answer)
                    return
            except httpx.TransportError as error:
                facts = f"{call.method} {call.path}: {type(error).__name__}"
            if not self.patient:
                raise ValueError(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.05)

    def hear(self, answer):
        if isinstance(answer, dict) and isinstance(answer.get("version"), int):
            with self.lock:
                self.told = max(self.told, answer["version"])

    def some(self, chance, count):
        """Accounts of one region. In bad times most requests meet on few of them, so that they really get in each other's way."""
        hot = self.patient and chance.random() < 0.5
        region = 0 if hot else chance.randrange(self.REGIONS)
        return self.region(region), chance.sample(range(min(8, self.accounts) if hot else self.accounts), count)

    def row(self, chance):
        region, [number] = self.some(chance, 1)
        _, answer = self.request("GET", "/tables/accounts/row", 200, params={"key": json.dumps([region, number])})
        expect(answer["row"]["id"] == number, "another row than", number)

    def rows(self, chance, **params):
        if chance.random() < 0.3:
            board = chance.randrange(self.BOARDS)
            params |= {"ge": json.dumps([board]), "le": json.dumps([board])}
            _, answer = self.request("GET", "/tables/boards/rows", 200, params={**params, "limit": "20"})
            expect(len({row["text"] for row in answer["rows"]}) <= 1, "a board shows lines of two moments")
        else:
            region, [number] = self.some(chance, 1)
            _, answer = self.request("GET", "/tables/accounts/rows", 200, params={**params, "ge": json.dumps([region, number]), "limit": "20"})
        expect(answer["next"] is None or len(answer["rows"]) == 20, "a page that is not full has a next one")
        return answer

    def page(self, chance):
        self.rows(chance)

    def past(self, chance):
        """Versions up to a few hundred back. The clock of the platform stands still, so all of them can be read."""
        version = max(self.first_version, self.told - int(chance.expovariate(1 / 60)))
        expect(self.rows(chance, version=str(version))["version"] == version, "another version than", version)

    def moves(self, chance, text):
        region, (debit, credit) = self.some(chance, 2)
        amount = chance.randint(1, 50)
        changes = [
            {"op": "update", "table": "accounts", "key": [region, debit], "add": {"balance": -amount}, "set": {"last": text}},
            {"op": "update", "table": "accounts", "key": [region, credit], "add": {"balance": amount}, "set": {"last": text}},
        ]
        line = {"op": "insert", "table": "journal", "rows": [{"id": text, "debit": debit, "credit": credit, "amount": amount}]}
        return region, debit, credit, changes, line

    def nudge(self, chance):
        """A transfer without a key and without a line in the journal: nothing in it keeps it from being carried out twice when the platform delivers it
        again. It is sent once. Without an answer it may have happened or not, see `find_unknown`."""
        text = f"once-{self.key()}"
        *_, changes, _ = self.moves(chance, text)
        call = Call("POST", "/batch", {"statements": changes}, time.perf_counter())
        call.once = True
        self.calls.append(call)
        try:
            response = self.http.post(call.path, json=call.body)
        except httpx.TransportError as error:
            raise Unknown(text) from error
        if response.status_code >= 500:
            raise Unknown(text)
        call.answered, call.status, call.answer = time.perf_counter(), response.status_code, response.json()
        self.hear(call.answer)
        expect(call.status == 200 and call.answer["results"][0]["row"]["last"] == text, "a batch without a key", call.status, call.answer)

    def transfer(self, chance):
        if self.patient and chance.random() < 0.25:
            return self.nudge(chance)
        text = f"batch-{self.key()}"
        *_, changes, line = self.moves(chance, text)
        _, answer = self.request("POST", "/batch", 200, {"statements": [*changes, line]}, keyed=True)
        expect(answer["results"][2] == {"inserted": 1} and answer["results"][0]["row"]["last"] == text, "results of a batch", answer)
        return None

    def transaction(self, chance):
        name = f"t-{self.key()}"
        path = f"/transactions/{name}"
        region, debit, credit, changes, line = self.moves(chance, name)
        shown = self.request("PUT", path, 201, {}, also=(200,))[1]["transaction"]
        expect(shown["status"] == "active", "status after the begin", shown)
        reads = [{"op": "get", "table": "accounts", "key": [region, debit]},
                 {"op": "scan", "table": "accounts", "ge": [region, credit], "limit": 5}]
        for number, body in enumerate([*reads, *changes, line], 1):
            self.request("POST", f"{path}/statements", 200, {"n": number, **body})
        status, answer = self.request("POST", f"{path}/commit", 200, {"n": 6}, also=(409,))
        if status == 409:
            expect(answer["error"]["code"] == "conflict", "commit", answer)
        else:
            expect(answer["transaction"]["changed"] == 3, "commit", answer)
            self.hear(answer["transaction"])

    def report(self, chance):
        """The first 300 rows of a region; the sum tells at once if they are from two moments, unless the region is larger."""
        path, region = f"/transactions/r-{self.key()}", self.region(chance.randrange(self.REGIONS))
        self.request("PUT", path, 201, {"mode": "read_only"}, also=(200,))
        rows, after = [], None
        for _ in range(3):
            body = {"op": "scan", "table": "accounts", "ge": [region], "le": [region], "limit": 100, "after": after}
            page = self.request("POST", f"{path}/statements", 200, body)[1]["result"]
            rows, after = rows + page["rows"], page["next"]
            if after is None:
                expect(len(rows) == self.accounts and sum(row["balance"] for row in rows) == len(rows) * self.MONEY, "the sum of", region)
                break
        self.request("POST", f"{path}/commit", 200, {})

    def lines(self, board, text):
        rows = [{"board": board, "line": line, "text": text} for line in range(self.LINES)]
        return {"op": "insert", "table": "boards", "rows": rows}

    def bulk(self, chance):
        """More rows than one commit of the platform has keys."""
        board = chance.randrange(self.BOARDS)
        gone = {"op": "delete_range", "table": "boards", "ge": [board], "le": [board]}
        _, answer = self.request("POST", "/batch", 200, {"statements": [gone, self.lines(board, f"bulk-{self.key()}")]}, keyed=True)
        expect(answer["results"] == [{"deleted": self.LINES}, {"inserted": self.LINES}], "results of", answer)

    def by_index(self, chance):
        """The accounts with about as much money as at the beginning, where most of them are."""
        low = self.MONEY + chance.randint(-60, 40)
        params = {"index": "by_balance", "ge": json.dumps([low]), "limit": "20"}
        _, answer = self.request("GET", "/tables/accounts/rows", 200, params=params)
        found = [(row["balance"], row["region"], row["id"]) for row in answer["rows"]]
        expect(found == sorted(found) and all(balance >= low for balance, *_ in found), "the order of an index")

    def join(self, chance):
        name = f"m-{self.key()}"
        orders = [{"id": f"{name}-{n}", "member": name, "amount": n} for n in range(3)]
        member = {"id": name, "mail": f"mail-{chance.randrange(self.MAILS)}"}
        # The orders come first: that they refer to a member is only looked at in the end.
        body = {"statements": [{"op": "insert", "table": "orders", "rows": orders}, {"op": "insert", "table": "members", "rows": [member]}]}
        status, answer = self.request("POST", "/batch", 200, body, keyed=True, also=(409,))
        if status == 409:
            expect(answer["error"]["code"] == "unique_violation" and answer["error"]["values"] == [member["mail"]], "joining", answer)
        else:
            with self.lock:
                self.members.append(name)

    def leave(self, chance):
        with self.lock:
            name = self.members.pop(chance.randrange(len(self.members))) if self.members else None
        body = {"statements": [{"op": "delete", "table": "members", "keys": [[name or "nobody"]]}]}
        _, answer = self.request("POST", "/batch", 200, body, keyed=True)
        gone = {"deleted": 1, "cascaded": 3, "nulled": 0} if name else {"deleted": 0, "cascaded": 0, "nulled": 0}
        expect(answer["results"] == [gone], "leaving", answer)

    # When it is quiet

    def audits(self):
        return [("what got no answer can be found out", self.resolve), ("everything adds up", self.audit_sums),
                ("the order of the versions explains every answer", self.audit_history)]

    def resolve(self):
        """Ask again for everything without an answer: it happened once or not at all, and by now it has to be known."""
        self.patient = True
        for call in [call for call in self.calls if call.answered == NEVER and not call.once]:
            self.insist(call)
        self.find_unknown()
        for path in {call.path for call in self.calls if call.method == "PUT"}:
            own = [call for call in self.calls if call.path == path or call.path.startswith(path + "/")]
            if own[-1].path.endswith("/commit") and own[-1].status == 200:
                shown = self.request("GET", path, 200)[1]
                expect(shown == own[-1].answer, path, "was committed and is now", shown)

    @staticmethod
    def _made_version(call):
        """The version this call is certain to have created, or None if it may only have read it."""
        if call.status is None or call.status >= 400 or not isinstance(call.answer, dict):
            return None
        if call.method in ("POST", "DELETE") and call.path.startswith("/tables"):
            return call.answer.get("version")
        if call.method == "POST" and call.path.endswith("/commit"):
            shown = call.answer.get("transaction")
            if isinstance(shown, dict) and shown.get("status") == "committed" and shown.get("changed"):
                return shown.get("version")
            return None
        if call.method == "POST" and call.path == "/batch":
            if call.once:
                return call.answer.get("version")
            for result in call.answer.get("results") or ():
                if isinstance(result, dict) and (result.get("inserted", 0) > 0 or result.get("deleted", 0) > 0):
                    return call.answer.get("version")
        return None

    def _row_at(self, key, version):
        probe = Call("GET", "/tables/accounts/row", None, time.perf_counter(), params={"key": key, "version": str(version)})
        probe.options = {"params": probe.params}
        self.insist(probe)
        expect(probe.status == 200, "GET /tables/accounts/row", probe.status, str(probe.answer)[:300])
        return probe.answer["row"]

    def find_unknown(self):
        """Which versions were made by batches that were sent once and got no answer? Each has written its text into two rows. Only versions created
        by a known maker (not those merely reported by reads, idle batches, or zero-change commits) are skipped. A version that nobody claims and that
        has no such text is left for the checker to find."""
        lost = {call.body["statements"][0]["set"]["last"]: call for call in self.calls if call.once and call.answered == NEVER}
        if not lost:
            return
        newest = max(self.told, self.request("GET", "/tables", 200)[1]["version"])
        claimed = {version for call in self.calls if (version := self._made_version(call)) is not None}
        known = []
        for call in self.calls:
            if call.answered == NEVER or call.status is None or call.status >= 400 or not isinstance(call.answer, dict):
                continue
            shown = call.answer.get("transaction")
            shown = shown if isinstance(shown, dict) else {}
            for version in (call.answer.get("version"), shown.get("version"), shown.get("snapshot")):
                if isinstance(version, int):
                    known.append((call.answered, version))
        floor = {
            text: max((version for when, version in known if when < call.sent), default=self.first_version)
            for text, call in lost.items()
        }
        for version in range(self.first_version + 1, newest + 1):
            if version in claimed or not lost:
                continue
            for text, call in list(lost.items()):
                if version <= floor[text]:
                    continue
                key = json.dumps(call.body["statements"][0]["key"])
                before, after = self._row_at(key, version - 1), self._row_at(key, version)
                if after and after["last"] == text and (not before or before["last"] != text):
                    call.status, call.answer = 200, {"version": version, "results": [None, None]}
                    del lost[text]
                    break

    def everything(self, table):
        rows, params = [], {"limit": "500"}
        while True:
            _, page = self.request("GET", f"/tables/{table}/rows", 200, params=dict(params))
            rows += page["rows"]
            if page["next"] is None:
                return rows
            params |= {"after": json.dumps(page["next"]), "version": str(page["version"])}

    def audit_sums(self):
        """Independent of the checker: balances are what the journal says."""
        journal = {row["id"]: row for row in self.everything("journal")}
        moved, region_of = {}, {}
        done = set()
        for call in self.calls:
            parts = call.path.split("/")
            if call.once and call.status == 200:
                for change in call.body["statements"]:
                    place = tuple(change["key"])
                    moved[place] = moved.get(place, 0) + change["add"]["balance"]
                continue
            if parts[1] == "batch" and call.status == 200 and call.body["statements"][-1].get("table") == "journal" and len(call.body["statements"]) == 3:
                done.add(call.body["statements"][2]["rows"][0]["id"])
                region_of[call.body["statements"][2]["rows"][0]["id"]] = call.body["statements"][0]["key"][0]
            elif parts[1] == "transactions" and parts[-1] == "commit" and call.status == 200 and call.answer["transaction"]["changed"]:
                done.add(parts[2])
            elif parts[-1] == "statements" and call.body["op"] == "update":
                region_of[parts[2]] = call.body["key"][0]
        expect(set(journal) == done, "in the journal and not confirmed:", sorted(set(journal) - done)[:5], "or lost:", sorted(done - set(journal))[:5])
        for text, row in journal.items():
            for number, sign in ((row["debit"], -1), (row["credit"], 1)):
                place = region_of[text], number
                moved[place] = moved.get(place, 0) + sign * row["amount"]
        for row in self.everything("accounts"):
            wanted = self.MONEY + moved.get((row["region"], row["id"]), 0)
            expect(row["balance"] == wanted, "balance of", row, "is not", wanted)

    def audit_history(self):
        self.everything("boards")
        if self.checkpoint >= 2:
            members = {row["id"] for row in self.everything("members")}
            orders = [row["member"] for row in self.everything("orders")]
            expect(sorted(orders) == sorted([*members] * 3), "members and orders do not fit each other")
        # Looking at all rows for all constraints takes long, so not in every version.
        found = problems(self.calls, every=200)
        expect(not found, f"{len(found)} problems:", *found[:3])

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, or that finds nothing to change, then take away the reason. Says whether it was refused.
        Each kind returns (method, path, body, status, code or result, function that takes the reason away, function that says whether it was carried
        out afterwards)."""
        self.request("GET", "/tables", 200)  # Wait until the service is back.
        kinds = [self.refuse_insert, self.refuse_missing, self.refuse_update, self.refuse_delete, self.refuse_drop, self.refuse_create]
        if self.checkpoint >= 2:
            kinds = [self.refuse_unique, self.refuse_reference, self.refuse_restricted, self.refuse_index, self.refuse_delete, self.refuse_missing]
        method, path, body, status, wanted, take_away, happened = kinds[number % len(kinds)](f"late{number}")
        headers = {"Idempotency-Key": self.key()} if number // len(kinds) % 2 else {}
        about_to_refuse()
        try:
            response = self.http.request(method, path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        told = response.json()
        told = told["error"]["code"] if "error" in told else told["results"]
        expect((response.status_code, told) == (status, wanted), "not refused:", method, path, response.status_code, response.text)
        self.refused.append((f"{method} {path} {json.dumps(body)[:120]}", happened))
        take_away()
        return True

    def does(self, *statements):
        return self.request("POST", "/batch", 200, {"statements": list(statements)}, keyed=True)[1]["results"]

    def line(self, text, amount=0, op="insert"):
        return {"op": op, "table": "journal", "rows": [{"id": text, "debit": 0, "credit": 0, "amount": amount}]}

    def journal_row(self, text):
        return self.does({"op": "get", "table": "journal", "key": [text]})[0]["row"]

    def refuse_insert(self, late):
        self.does(self.line(late))
        gone = {"op": "delete", "table": "journal", "keys": [[late]]}
        body = {"statements": [self.line(late, 1)]}
        return "POST", "/batch", body, 409, "row_exists", lambda: self.does(gone), lambda: self.journal_row(late) is not None

    def new_table(self, name):
        columns = [column("id", "text"), column("debit", "int")]
        return self.request("POST", "/tables", 201, {"table": name, "columns": columns, "primary_key": ["id"]}, keyed=True)

    def refuse_missing(self, late):
        body = {"statements": [{"op": "put", "table": late, "rows": [{"id": "x", "debit": 1}]}]}
        return ("POST", "/batch", body, 404, "table_not_found", lambda: self.new_table(late),
                lambda: self.does({"op": "scan", "table": late})[0]["rows"] != [])

    def refuse_update(self, late):
        body = {"statements": [{"op": "update", "table": "journal", "key": [late], "add": {"amount": 1}}]}
        return "POST", "/batch", body, 404, "row_not_found", lambda: self.does(self.line(late)), lambda: self.journal_row(late)["amount"] != 0

    def refuse_delete(self, late):
        """A success that tells that nothing was changed is as good as a refusal."""
        body = {"statements": [{"op": "delete", "table": "journal", "keys": [[late]]}]}
        return "POST", "/batch", body, 200, [{"deleted": 0}], lambda: self.does(self.line(late)), lambda: self.journal_row(late) is None

    def tables(self):
        return [table["table"] for table in self.request("GET", "/tables", 200)[1]["tables"]]

    def refuse_drop(self, late):
        return "DELETE", f"/tables/{late}", None, 404, "table_not_found", lambda: self.new_table(late), lambda: late not in self.tables()

    def refuse_create(self, late):
        self.new_table(late)
        body = {"table": late, "columns": [column("id", "int")], "primary_key": ["id"]}
        return ("POST", "/tables", body, 409, "table_exists", lambda: self.request("DELETE", f"/tables/{late}", 200, keyed=True),
                lambda: late in self.tables())

    # From checkpoint 2 on

    def refuse_unique(self, late):
        """A mail that is taken, and free afterwards."""
        owner, mail = f"owner-{late}", f"mail-{late}"
        self.does({"op": "insert", "table": "members", "rows": [{"id": owner, "mail": mail}]})
        body = {"statements": [{"op": "insert", "table": "members", "rows": [{"id": late, "mail": mail}]}]}
        gone = {"op": "delete", "table": "members", "keys": [[owner]]}
        return "POST", "/batch", body, 409, "unique_violation", lambda: self.does(gone), lambda: self.is_there("members", late)

    def is_there(self, table, key):
        return self.does({"op": "get", "table": table, "key": [key]})[0]["row"] is not None

    def refuse_reference(self, late):
        """An order of a member that comes later."""
        body = {"statements": [{"op": "insert", "table": "orders", "rows": [{"id": late, "member": late, "amount": 1}]}]}
        member = {"op": "insert", "table": "members", "rows": [{"id": late, "mail": None}]}
        return "POST", "/batch", body, 409, "foreign_key_violation", lambda: self.does(member), lambda: self.is_there("orders", late)

    def refuse_restricted(self, late):
        """A row that another one stands in the way of, until it lets go."""
        columns = [column("id", "int"), column("up", "int", True)]
        self.request("POST", "/tables", 201, {"table": late, "columns": columns, "primary_key": ["id"]}, keyed=True)
        foreign = {"foreign_key": "up", "columns": ["up"], "references": late, "on_delete": "restrict"}
        self.request("POST", f"/tables/{late}/foreign-keys", 201, foreign, keyed=True)
        self.does({"op": "insert", "table": late, "rows": [{"id": 1, "up": None}, {"id": 2, "up": 1}]})
        body = {"statements": [{"op": "delete", "table": late, "keys": [[1]]}]}
        free = {"op": "update", "table": late, "key": [2], "set": {"up": None}}
        there = {"op": "get", "table": late, "key": [1]}
        return "POST", "/batch", body, 409, "restricted", lambda: self.does(free), lambda: self.does(there)[0]["row"] is None

    def refuse_index(self, late):
        """A unique index over rows that are alike, and different afterwards."""
        self.new_table(late)
        self.does({"op": "insert", "table": late, "rows": [{"id": "a", "debit": 1}, {"id": "b", "debit": 1}]})
        body = {"index": "one", "columns": ["debit"], "unique": True}
        change = {"op": "update", "table": late, "key": ["b"], "add": {"debit": 1}}
        return ("POST", f"/tables/{late}/indexes", body, 409, "unique_violation", lambda: self.does(change),
                lambda: self.request("GET", f"/tables/{late}", 200)[1]["table"]["indexes"] != [])

    def audit_refusals(self):
        late = [what for what, happened in self.refused if happened()]
        expect(not late, f"{len(late)} of {len(self.refused)} refused changes were carried out later:", late[:12])


class Journey(BaseJourney):
    """A database that version 1 leaves behind with transactions under way, and in each kind of thing more than one commit of the platform has keys."""

    ROWS, TABLES, OPEN = 2000, 40, 70
    HOURS = 600_000

    def __init__(self, server):
        super().__init__(server)
        self.counts = {}  # Everything that `meanwhile` has confirmed: text -> how often it is there.
        self.bound = []  # (method, path, key, body, status, answer)
        self.ended = {}  # id -> as last shown
        self.open = {}  # id -> what it needs, see `begin_some`
        self.versions = {}  # version -> rows of `parts` with ids below 20

    # Short ways to ask

    def batch(self, *statements, key=None, status=200):
        headers = {"Idempotency-Key": key} if key else {}
        answer = self.ask("POST", "/batch", status, json={"statements": list(statements)}, headers=headers)
        if key:
            self.bound.append(("POST", "/batch", key, {"statements": list(statements)}, status, answer))
        return answer

    @staticmethod
    def parts(*rows):
        return {"op": "put", "table": "parts", "rows": [{"id": n, "name": name, "stock": stock} for n, name, stock in rows]}

    def state(self, number, n, body, status=200):
        """One statement of a transaction."""
        return self.ask("POST", f"/transactions/{number}/statements", status, json={"n": n, **body})

    def few(self, version=None):
        params = {"lt": "[20]"} | ({"version": str(version)} if version else {})
        return self.ask("GET", "/tables/parts/rows", params=params)["rows"]

    def newest(self):
        return self.ask("GET", "/tables")["version"]

    def use(self, version):
        self.version = version
        if self.versions:
            return self.use_again(version)
        columns = [column("id", "int"), column("name", "text", True), column("stock", "int", True)]

        def create(name):
            body, key = {"table": name, "columns": columns, "primary_key": ["id"]}, f"create-{name}"
            answer = self.ask("POST", "/tables", 201, json=body, headers={"Idempotency-Key": key})
            self.bound.append(("POST", "/tables", key, body, 201, answer))

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(create, ["parts", "moving", *[f"more_{n}" for n in range(self.TABLES)]]))
            groups = [range(first, first + 50) for first in range(0, self.ROWS, 50)]
            list(pool.map(lambda group: self.batch(self.parts(*[(n, f"part {n}", n % 7) for n in group]), key=f"rows-{group[0]}"), groups))
        # Some transactions are begun before, and others after so many changes that whoever keeps a log and shortens it now and then has done so.
        self.begin_some("v0")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda n: self.batch({"op": "put", "table": "more_0", "rows": [{"id": n % 90, "name": None, "stock": n}]}), range(1100)))
        self.server.clock(advance_ms=1000)
        for turn in range(5):
            made = self.batch(self.parts(*[(n, f"part {n}", turn * 100 + n) for n in range(turn, turn + 5)]))["version"]
            self.versions[made] = self.few()
        create("late")
        self.begin_some("v1")
        return None

    def use_again(self, version):
        """What a later checkpoint finds from this one."""
        self.batch(self.parts((5, f"v{version}", 1)))
        self.versions[self.newest()] = self.few()
        self.open = {}
        self.begin_some(f"v{version}")

    def begin_some(self, prefix):
        """Transactions of all kinds: some have ended, some are open."""
        def one(number):
            name, kind = f"{prefix}-{number}", number % 7
            path = f"/transactions/{name}"
            body = {"timeout_ms": self.HOURS, "mode": "read_only" if kind == 0 else "read_write"}
            begun = self.ask("PUT", path, 201, json=body)["transaction"]
            row, own = 100 + number, 10_000 + number
            if kind == 0:
                self.open[name] = {"kind": "reader", "few": self.few(begun["snapshot"])}
                return
            read = self.state(name, 1, {"op": "get", "table": "parts", "key": [row]})
            self.state(name, 2, self.parts((own, name, number), (own + 5000, name, number)))
            if kind == 1:
                self.ended[name] = self.ask("POST", f"{path}/commit", json={"n": 3})
            elif kind == 2:
                self.ended[name] = self.ask("POST", f"{path}/rollback", json={})
            else:
                last = {"op": "insert", "table": "parts", "rows": [{"id": row, "name": "taken"}]}
                told = self.state(name, 3, last, 409)
                self.open[name] = {"kind": "loser" if kind == 3 else "writer", "row": row, "own": own, "last": (last, told), "body": body, "read": read}

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(self.OPEN)))
        for name, found in self.open.items():
            if found["kind"] == "loser" and name.startswith(prefix):
                # Another text each time, or nothing would be changed.
                found["version"] = self.batch(self.parts((found["row"], f"changed for {name}", 0)))["version"]
        self.rows = {row["id"]: row for row in self.everything()}
        self.last_version = self.newest()

    def everything(self, table="parts", **params):
        rows, params = [], {"limit": "500", **params}
        while True:
            page = self.ask("GET", f"/tables/{table}/rows", params=params)
            rows += page["rows"]
            if page["next"] is None:
                return rows
            params |= {"after": json.dumps(page["next"]), "version": str(page["version"])}

    def first_request(self):
        return "GET", "/tables/parts/rows?lt=%5B20%5D"

    # While instances die or two versions run side by side

    def insist(self, method, path, body=None, key=None, also=()):
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, json=body, headers={"Idempotency-Key": key} if key else {})
                if response.status_code < 500:
                    expect(response.status_code in (200, 201, *also), method, path, response.status_code, response.text)
                    return response.json()
            except httpx.TransportError:
                pass
            expect(time.time() < end, method, path, "got no answer for 40 s")
            time.sleep(0.1)

    def meanwhile(self, number, before):
        text = f"m-{self.version}-{before}-{number}"
        line = {"op": "insert", "table": "moving", "rows": [{"id": number, "name": text, "stock": 1}]}
        if number % 3 == 0:
            body = {"statements": [line, {"op": "get", "table": "moving", "key": [number]}]}
            answer = self.insist("POST", "/batch", body, key=text)
            expect(answer["results"][1]["row"]["name"] == text, "a batch meanwhile", answer)
        elif number % 3 == 1:
            wanted = self.rows[number % 90]
            has(self.insist("GET", f"/tables/parts/row?key=%5B{number % 90}%5D")["row"], wanted, "a row meanwhile")
            return
        else:
            path = f"/transactions/{text}"
            self.insist("PUT", path, {})
            self.insist("POST", f"{path}/statements", {"n": 1, **line})
            shown = self.insist("POST", f"{path}/commit", {"n": 2})["transaction"]
            expect((shown["status"], shown["changed"]) == ("committed", 1), "a transaction meanwhile", shown)
        self.counts[text] = 1

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [
            ("all rows are there, and what was confirmed meanwhile", self.check_rows),
            ("versions from before can be read", self.check_versions),
            ("bound keys stay bound", self.check_keys),
            ("the outcomes of transactions are known", self.check_outcomes),
            ("open transactions go on", self.check_open),
            ("versions are numbered on", self.check_numbers),
        ]
        if before == 1:
            found += [("tables from before have no constraints", self.check_new_members), ("they can get some", self.check_constraints)]
        found.append(("open transactions expire", self.check_expiry))
        return found

    def check_rows(self):
        has({row["id"]: row for row in self.everything()}, self.rows, "rows")
        moving = [row["name"] for row in self.everything("moving")]
        expect(sorted(moving) == sorted(self.counts), "lines of meanwhile:", len(moving), "instead of", len(self.counts))
        expect(len(self.ask("GET", "/tables")["tables"]) == self.TABLES + 3, "another number of tables")

    def check_versions(self):
        for version, rows in self.versions.items():
            expect(self.few(version) == rows, "version", version)

    def check_keys(self):
        newest = self.newest()
        for method, path, key, body, status, answer in self.bound:
            again = self.http.request(method, path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", key, "gives", again.status_code, again.text)
        method, path, key, body, *_ = self.bound[0]
        other = self.http.request(method, path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
        expect(other.status_code == 409, "another body under", key, "gives", other.status_code)
        expect(self.newest() == newest, "replays have changed something")

    def check_outcomes(self):
        for name, shown in self.ended.items():
            expect(self.ask("GET", f"/transactions/{name}") == shown, name, "is not what it was")

    def check_open(self):
        kinds = {"reader": 0, "writer": 0, "loser": 0}
        for name, found in self.open.items():
            path = f"/transactions/{name}"
            expect(self.ask("GET", path)["transaction"]["status"] == "active", name, "is not active any more")
            if found["kind"] == "reader":
                rows = self.ask("POST", f"{path}/statements", json={"op": "scan", "table": "parts", "lt": [20]})["result"]["rows"]
                expect(rows == found["few"], name, "sees another moment")
            else:
                last, told = found["last"]
                expect(self.state(name, 3, last, 409) == told, name, "repeats another answer")
                if name.endswith("6"):
                    continue  # Left for the expiry.
                # Its own row: looking at it reads nothing that others can change.
                own = self.state(name, 4, {"op": "get", "table": "parts", "key": [found["own"]]})["result"]["row"]
                expect(own == {"id": found["own"], "name": name, "stock": found["own"] - 10_000}, name, "has lost its own rows")
                if found["kind"] == "writer":
                    shown = self.ask("POST", f"{path}/commit", json={"n": 5})["transaction"]
                    expect((shown["status"], shown["changed"]) == ("committed", 2), name, "was not committed:", shown)
                else:
                    error = self.ask("POST", f"{path}/commit", 409, json={"n": 5})["error"]
                    has(error, {"code": "conflict", "version": found["version"], "table": "parts", "key": [found["row"]]}, name)
            kinds[found["kind"]] += 1
        expect(min(kinds.values()) >= 8, "too few open transactions were tried:", kinds)

    def check_numbers(self):
        newest = self.newest()
        expect(newest >= self.last_version, "version", newest, "after", self.last_version)
        for step in (1, 2):
            expect(self.batch(self.parts((9_000, "next", step)))["version"] == newest + step, "the version after", newest)

    def check_new_members(self):
        for table in self.ask("GET", "/tables")["tables"]:
            has(table, {"indexes": [], "foreign_keys": [], "checks": []}, table["table"])
        shown = self.ask("GET", "/tables/parts", params={"version": str(min(self.versions))})["table"]
        has(shown, {"indexes": [], "foreign_keys": [], "checks": []}, "parts, an old version")

    def check_constraints(self):
        """Old rows are in new indexes, and a transaction from before is held to a constraint that is made now."""
        [late, fine] = [name for name in self.open if name.endswith("6") and self.open[name]["kind"] == "writer"][:2]
        self.ask("POST", "/tables/parts/indexes", 201, json={"index": "by_name", "columns": ["name"]})
        by_index = self.everything(index="by_name")
        wanted = sorted(self.everything(), key=lambda row: (row["name"] is not None, row["name"], row["id"]))
        expect(by_index == wanted, "the index over rows from before")
        self.ask("POST", "/tables/more_1/indexes", 201, json={"index": "one", "columns": ["name"], "unique": True})
        foreign = {"foreign_key": "part", "columns": ["stock"], "references": "parts", "on_delete": "cascade"}
        self.ask("POST", "/tables/more_1/foreign-keys", 201, json=foreign)
        line = {"op": "put", "table": "more_1", "rows": [{"id": 1, "name": "x", "stock": 50}]}
        self.batch(line)
        self.state(late, 4, {**line, "rows": [{"id": 2, "name": "x", "stock": 51}]})
        error = self.ask("POST", f"/transactions/{late}/commit", 409, json={"n": 5})["error"]
        has(error, {"code": "unique_violation", "table": "more_1", "index": "one", "values": ["x"]}, "a transaction from before")
        self.state(fine, 4, {"op": "savepoint", "name": "a"})
        self.state(fine, 5, {**line, "rows": [{"id": 3, "name": "x", "stock": 1}]})
        self.state(fine, 6, {"op": "rollback_to", "name": "a"})
        shown = self.ask("POST", f"/transactions/{fine}/commit", json={"n": 7})["transaction"]
        expect(shown["changed"] == 2, "a transaction from before with a savepoint", shown)
        result = self.batch({"op": "delete", "table": "parts", "keys": [[50]]})["results"][0]
        expect(result == {"deleted": 1, "cascaded": 1, "nulled": 0}, "deleting a row from before", result)

    def check_expiry(self):
        left = [name for name in self.open if self.ask("GET", f"/transactions/{name}")["transaction"]["status"] == "active"]
        expect(left, "no open transaction is left")
        ends = max(self.ask("GET", f"/transactions/{name}")["transaction"]["expires_at"] for name in left)
        self.server.clock(set_ms=ends)
        for name in left:
            shown = self.ask("GET", f"/transactions/{name}")["transaction"]
            expect(shown["status"] == "expired" and shown["ended_at"] == shown["expires_at"], name, "has not expired:", shown)
