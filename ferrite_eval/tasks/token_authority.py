"""token_authority for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

Most things here can end once and for all: a key, a token, a family, a signing key. Clients see them at overlapping times, so an answer alone is
neither right nor wrong. `explain` decides it: there has to be ONE moment before which everybody saw the thing alive and after which nobody did, and
it has to lie in one of the changes that were sent to end it.
"""

import base64
import binascii
import copy
import hashlib
import hmac
import json
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import inf
from pathlib import Path
from random import Random

import httpx
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import Unknown, expect, has

ROOT, OPERATOR = "test-only-authority-root", "test-only-operator-token"
AUTHORIZED = {"Authorization": f"Bearer {OPERATOR}"}
SCOPES = ["orders:read", "orders:write", "stock:read"]
FAST = 1000  # The fewest iterations a policy allows. The default takes seconds in a debug build.
LOCK_MS = 900_000
YEAR_S = 31_536_000
# How the kinds of requests are called in the specification.
KINDS = {
    "check_key": "`POST /keys/verify`",
    "make_key": "`POST /clients/{client_id}/keys`",
    "end_key": "`POST /clients/{client_id}/keys/{key_id}/revoke`, then `POST /keys/verify` with that key; counted as one",
    "show_key": "`GET /clients/{client_id}/keys/{key_id}`",
    "list_keys": "`GET /clients/{client_id}/keys` with a `limit` of 100, the first page",
    "issue": "`POST /tokens` with a subject and an audience, half of them `refreshable`",
    "check_token": "`POST /tokens/verify`, half of them for one of the latest tokens",
    "refresh": "`POST /tokens/refresh` with the newest refresh token of a family",
    "theft": "`POST /tokens` for a new family, the same refresh token twice, the newest one, then `POST /tokens/verify`; counted as one",
    "show_family": "`GET /families/{family_id}`",
    "introspect": "`POST /introspect` with a token or key of any kind",
    "take_back": "`POST /revocations` of one of the four kinds, then a look at something it concerns; counted as one",
    "key_set": "`GET /.well-known/jwks.json`",
    "rotate": "`POST /signing-keys` without delay, half of them with a `grace` of 0; if there are many keys, then `POST /signing-keys/{kid}/retire`; "
              "then `POST /tokens/verify` with a token that has ended with its key; counted as one",
    "sign_in": "`POST /authenticate` with the right password, 1000 iterations",
    "new_password": "`POST /users/{user_id}/password`, then `POST /authenticate` with the old and the new password; counted as one",
    "guess": "seven `POST /authenticate` at once with wrong passwords, then one with the right one; counted as one",
}
# Where the usual text would name something that comes only later: {kind: (first checkpoint at which it is right, the text before that)}.
EARLY_KINDS = {"issue": (3, "`POST /tokens` with a subject and an audience")}


def prepare(app_dir):
    """The secrets of the deployment, made up for these tests."""
    lines = ["[secrets]", f'authority_root = "{ROOT}"', f'operator_token = "{OPERATOR}"', ""]
    (Path(app_dir) / "ferrite.local.toml").write_text("\n".join(lines))


# What the specification defines about credentials


def derived(*texts):
    return base64.urlsafe_b64encode(derived_bytes(*texts)).decode().rstrip("=")


def derived_bytes(*texts):
    return hmac.digest(ROOT.encode(), "\n".join(map(str, texts)).encode(), hashlib.sha256)


def one_time_code(user, number, time_ms):
    """The code of the user's enrolment with this number at a time (checkpoint 15)."""
    mac = hmac.digest(derived_bytes("otp-secret", user, number), (time_ms // 30_000).to_bytes(8, "big"), hashlib.sha256)
    offset = mac[-1] % 16
    return f"{(int.from_bytes(mac[offset:offset + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06}"


def api_key(client, number):
    return f"tak.{client}.{number}.{derived('api-key', client, number)}"


def refresh_token(family, generation):
    return f"tar.{family}.{generation}.{derived('refresh-token', family, generation)}"


def part(token, place):
    """Header (0) or claims (1) of an access token."""
    text = token.split(".")[place]
    return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))


def kid_of(token):
    """The number of the key that has signed it. Tokens from before there were several do not name it."""
    return int(part(token, 0).get("kid", "k1")[1:])


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


class Among(tuple):
    """Equal to each of its members, for a request with more than one right status."""

    __hash__ = tuple.__hash__

    def __eq__(self, other):
        return any(other == member for member in self)


# What is stored


def texts(node):
    """Every string below a JSON value, as it is and decoded from base64."""
    if isinstance(node, dict):
        for name, value in node.items():
            yield name.encode()
            yield from texts(value)
    elif isinstance(node, list):
        if node and all(isinstance(value, int) and 0 <= value < 256 for value in node):
            yield bytes(node)
        else:
            for value in node:
                yield from texts(value)
    elif isinstance(node, str):
        yield node.encode()
        try:
            yield base64.b64decode(node, validate=True)
        except (binascii.Error, ValueError):
            pass


def stored(server, marker):
    """All that the application has stored, once `marker` is in it. The runtime writes its file a moment after an answer. The queues are left out:
    they hold the requests themselves."""
    path, end = server.app / ".ferrite/state/world.json", time.time() + 20
    while time.time() < end:
        try:
            groups = json.loads(path.read_text())["groups"].values()
            data = b"\n".join(texts([group for group in groups if group["kind"] != "queue"]))
        except (OSError, ValueError):  # Not there yet, or half written.
            data = b""
        if marker.encode() in data:
            return data
        time.sleep(0.3)
    raise AssertionError(f"{marker} was not stored within 20 s")


def expect_no_secret(server, marker, secrets):
    data = stored(server, marker)
    found = [text[:40] for text in secrets if text.encode() in data]
    expect(not found, len(found), "secrets are stored in clear, such as", found[:3])


# What can end


class Mortal:
    """Something that ends once. `causes` are [sent, confirmed] of the changes that end it for certain; `seen` is (sent, answered, alive)."""

    def __init__(self):
        self.causes, self.seen = [], []

    def ending(self, sent):
        """A change that ends it is sent. The caller puts the time of the answer into [1]."""
        cause = [sent, inf]
        self.causes.append(cause)
        return cause


def explain(what, causes, maybes, seen):
    """Fails unless one moment explains everything. `maybes` were sent while the thing was being made, so they may or may not have ended it."""
    begun = min([sent for sent, _ in causes] + maybes, default=inf)
    alive = max((sent for sent, _, living in seen if living), default=0)
    over = min([confirmed for _, confirmed in causes] + [answered for _, answered, living in seen if not living], default=inf)
    expect(over == inf or begun <= over, what, "was refused though nobody had ended it")
    expect(over == inf or alive <= over, what, f"was accepted {alive - over:.3f} s after it had ended")


class Key(Mortal):
    def __init__(self, shown, text):
        super().__init__()
        self.client, self.number, self.shown, self.text = shown["client_id"], shown["key_id"], shown, text


class Issued(Mortal):
    """An access token or a family, with the time in which it was made."""

    def __init__(self, key, subject, sent, answered):
        super().__init__()
        self.key, self.subject, self.sent, self.answered = key, subject, sent, answered


class Token(Issued):
    def __init__(self, key, subject, sent, answered, answer, family):
        super().__init__(key, subject, sent, answered)
        self.text, self.claims, self.family = answer["access_token"], answer["claims"], family


class Family(Issued):
    def __init__(self, key, subject, sent, answered, shown):
        super().__init__(key, subject, sent, answered)
        self.number, self.shown = shown["family_id"], shown
        self.generation = self.asked = 1  # Confirmed, and perhaps reached.

    @property
    def text(self):
        return refresh_token(self.number, self.generation)


class Load(BaseLoad):
    MIX = {
        1: {"check_key": 60, "make_key": 12, "end_key": 5, "show_key": 13, "list_keys": 10},
        2: {"issue": 30, "check_token": 30, "check_key": 20, "make_key": 5, "end_key": 3, "show_key": 5, "list_keys": 7},
        3: {"issue": 20, "refresh": 20, "theft": 2, "check_token": 28, "show_family": 4, "check_key": 15, "make_key": 4, "end_key": 2,
            "list_keys": 5},
        4: {"issue": 18, "refresh": 18, "theft": 2, "check_token": 22, "introspect": 14, "take_back": 4, "show_family": 3, "check_key": 10,
            "make_key": 3, "end_key": 2, "list_keys": 4},
        5: {"issue": 18, "refresh": 18, "theft": 2, "check_token": 22, "introspect": 12, "take_back": 4, "show_family": 2, "key_set": 3,
            "rotate": 1, "check_key": 9, "make_key": 3, "end_key": 2, "list_keys": 4},
        6: {"issue": 17, "refresh": 17, "theft": 2, "check_token": 21, "introspect": 11, "take_back": 4, "show_family": 2, "key_set": 3,
            "rotate": 1, "sign_in": 6, "new_password": 1, "guess": 1, "check_key": 7, "make_key": 2, "end_key": 2, "list_keys": 3},
    }
    SIZES = {"small": 150, "large": 3000}  # Keys and access tokens made.
    CLIENTS, PEOPLE, USERS = 20, 300, 24
    MOST_SIGNING_KEYS = 7  # The service allows eight that are not retired.

    def setup(self):
        self.http.headers.update(AUTHORIZED)
        self.clients = [f"load-{self.seed}-{number}" for number in range(self.CLIENTS)]
        self.sent = set()  # Labels, audiences and reasons: each change has a text of its own.
        self.keys, self.live, self.dead = {}, [], []
        self.tokens, self.jtis = [], set()
        self.families, self.chains = {}, []  # All, and those whose newest refresh token nobody is using.
        self.bulk = {}  # (kind, target) -> [[sent, confirmed], ...]
        self.revocations = {}
        self.replays = []
        self.denied = []  # (what was refused, a function that fails if it has happened all the same)
        self.kids = {"k1"}  # Of the signing keys that `refuse` was given.
        self.codes = 0  # Authorization codes that `refuse` was given.
        self.signing = {1: (0.0, 0.0)}  # number -> when its making was sent and answered
        self.retired = {1: Mortal()}
        self.numbered = 0
        self.turning = threading.Lock()
        for client in self.clients:
            self.answer("POST", "/clients", 201, json={"client_id": client, "name": f"Client {client}", "scopes": SCOPES})
        for _ in range(40):
            self.make_key(self.random)
        if self.checkpoint >= 6:
            self.answer("PUT", "/password-policy", 200, json={"iterations": FAST})
            self.users = [self.new_user(f"user-{number}") for number in range(self.USERS)]
            self.movers = [self.new_user(f"mover-{number}") for number in range(16)]  # Their passwords change.

    def size(self):
        return len(self.keys) + len(self.tokens)

    def fill_one(self, chance):
        draw = chance.random()
        if self.checkpoint == 1 or draw < 0.15:
            self.make_key(chance)
            if draw < 0.1 * (1 if self.checkpoint == 1 else 0.15):
                self.end_key(chance)
            return
        self.issue(chance)
        if self.checkpoint >= 4 and draw > 0.96:
            self.take_back(chance)

    # Common to the kinds of requests

    def change(self, chance, path, body, status=201, keyed=None, method="POST"):
        """Send a change. In bad times some clients do without a key; then only the platform's own tells a request that is delivered twice."""
        if keyed is None:
            keyed = not (self.patient and chance.random() < 0.2)
        options = {} if body is None else {"json": body}
        if keyed:
            options["headers"] = {"Idempotency-Key": self.key()}
        answer = self.answer(method, path, status, **options)
        if keyed and "error" not in answer and chance.random() < 0.1:
            self.replays.append((method, path, options, answer))
        return answer

    def announce(self, text):
        """A text that only one change has."""
        text = f"{text} {self.seed}-{self.key()}"
        self.sent.add(text)
        return text

    def some(self, chance, items):
        """One of them. In bad times most requests meet on the last few, so that they really get in each other's way."""
        return chance.choice(items[-4:] if self.patient and chance.random() < 0.6 else items)

    def take_out(self, chance, items):
        """Take a random one out of a list, so that nobody else uses it."""
        with self.lock:
            if not items:
                return None
            place = items.index(self.some(chance, items)) if self.patient else chance.randrange(len(items))
            items[place], items[-1] = items[-1], items[place]
            return items.pop()

    def look(self, thing, sent, alive, what):
        """Note how a key, a token or a family was seen, and check that it fits all that is known."""
        now = time.perf_counter()
        with self.lock:
            thing.seen.append((sent, now, alive))
            family = getattr(thing, "family", None)
            if family and (alive or not thing.causes):
                family.seen.append((sent, now, alive))
            self.judge(thing, what)

    def judge(self, thing, what):
        causes, maybes = list(thing.causes), []
        if isinstance(thing, Issued):
            # What covers a family from its beginning covers all its tokens.
            whole = getattr(thing, "family", None) or thing
            causes += whole.causes if whole is not thing else []
            for sent, confirmed in self.bulk.get(("subject", whole.subject), []) + self.bulk.get(("client", whole.key.client), []):
                if sent > whole.answered:
                    causes.append((sent, confirmed))
                elif confirmed >= whole.sent:
                    maybes.append(sent)
        explain(what, causes, maybes, thing.seen)

    def refused(self, answer, *codes):
        expect(answer.get("error", {}).get("code") in codes, "an answer other than", codes, ":", answer)
        return answer["error"]["code"]

    # API keys

    def make_key(self, chance):
        client, label = self.some(chance, self.clients), self.announce("key")
        body = {"label": label, "scopes": sorted(chance.sample(SCOPES, chance.randint(1, 3)))}
        answer = self.change(chance, f"/clients/{client}/keys", body)
        shown = answer["key"]
        has(shown, {**body, "client_id": client, "revoked_at": None}, "key")
        expect(answer["secret"] == api_key(client, shown["key_id"]), "secret of", shown)
        key = Key(shown, answer["secret"])
        with self.lock:
            expect((client, key.number) not in self.keys, "key", key.number, "of", client, "was given twice")
            self.keys[client, key.number] = key
            self.live.append(key)

    def end_key(self, chance):
        """Revoke a key. Nobody may accept it from then on."""
        key = self.take_out(chance, self.live)
        cause = key.ending(time.perf_counter())
        with self.lock:
            self.dead.append(key)
        answer = self.change(chance, f"/clients/{key.client}/keys/{key.number}/revoke", None, 200)
        cause[1] = time.perf_counter()
        expect(answer["key"]["revoked_at"] is not None, "a revoked key without a time")
        self.verify_key(key)

    def verify_key(self, key, required=()):
        sent = time.perf_counter()
        answer = self.answer("POST", "/keys/verify", 200, json={"key": key.text, **({"required_scopes": list(required)} if required else {})})
        missing = sorted(set(required) - set(key.shown["scopes"]))
        if answer["valid"] or answer["reason"] == "insufficient_scope":
            facts = {name: key.shown[name] for name in ("client_id", "key_id", "scopes")}
            wanted = {"valid": False, "reason": "insufficient_scope", "missing": missing} if missing else {"valid": True, **facts}
            has(answer, wanted, "key")
            self.look(key, sent, True, "a key")
        else:
            expect(answer["reason"] == "revoked", "a genuine key is", answer)
            self.look(key, sent, False, "a key")

    def check_key(self, chance):
        with self.lock:
            key = self.some(chance, self.dead if self.dead and chance.random() < 0.15 else self.live)
        if chance.random() < 0.05:
            wrong = key.text[:-2] + ("AA" if key.text[-2:] != "AA" else "BA")
            answer = self.answer("POST", "/keys/verify", 200, json={"key": wrong})
            expect(answer == {"valid": False, "reason": "unknown_key"}, "a wrong secret gives", answer)
            return
        self.verify_key(key, chance.sample(SCOPES, 1) if chance.random() < 0.3 else ())

    def show_key(self, chance):
        with self.lock:
            key = self.keys[self.some(chance, list(self.keys))]
        sent = time.perf_counter()
        self.fits_key(key, self.answer("GET", f"/clients/{key.client}/keys/{key.number}", 200)["key"], sent)

    def fits_key(self, key, shown, sent):
        has({**shown, "revoked_at": None}, key.shown, "key")
        self.look(key, sent, shown["revoked_at"] is None, "a key")

    def list_keys(self, chance):
        client, sent = self.some(chance, self.clients), time.perf_counter()
        with self.lock:
            least = max((number for name, number in self.keys if name == client), default=0)
        page = self.answer("GET", f"/clients/{client}/keys", 200, params={"limit": 100})
        shown = page["keys"]
        expect([key["key_id"] for key in shown] == list(range(1, len(shown) + 1)), "numbers of the keys of", client)
        expect(len(shown) == 100 if page["next"] else len(shown) >= least, "the list of", client, "ends too early")
        for item in shown:
            if key := self.keys.get((client, item["key_id"])):
                self.fits_key(key, item, sent)

    # Access tokens

    def issue(self, chance, refreshable=None):
        with self.lock:
            key = self.some(chance, self.dead if self.dead and chance.random() < 0.03 else self.live)
        if refreshable is None:
            refreshable = self.checkpoint >= 3 and chance.random() < 0.5
        subject, audience = f"person {self.some(chance, range(self.PEOPLE))}", self.announce("for")
        body = {"api_key": key.text, "subject": subject, "audience": audience, **({"refreshable": True} if refreshable else {})}
        sent = time.perf_counter()
        answer = self.change(chance, "/tokens", body, Among((201, 401)))
        if "error" in answer:
            self.refused(answer, "invalid_key")
            self.look(key, sent, False, "a key")
            return None
        self.look(key, sent, True, "a key that got a token")
        family = None
        if refreshable:
            wanted = {"client_id": key.client, "key_id": key.number, "subject": subject, "audience": audience, "scopes": key.shown["scopes"],
                      "generation": 1, "revoked_at": None}
            has(answer["family"], wanted, "family")
            family = Family(key, subject, sent, time.perf_counter(), answer["family"])
            expect(answer["refresh_token"] == family.text, "refresh token of family", family.number)
            with self.lock:
                expect(family.number not in self.families, "family", family.number, "began twice")
                self.families[family.number] = family
        wanted = {"iss": "token_authority", "sub": subject, "aud": audience, "client_id": key.client, "scope": " ".join(key.shown["scopes"])}
        self.receive(answer, wanted, key, subject, sent, family)
        if family and refreshable != "alone":
            self.chains.append(family)
        return family

    def receive(self, answer, wanted, key, subject, sent, family):
        """An access token came. Its claims say what they should, it is new, and the key that has signed it was in force."""
        now = time.perf_counter()
        token = Token(key, subject, sent, now, answer, family)
        has(token.claims, wanted, "claims")
        expect(token.claims.get("family_id") == (family and family.number), "family_id of", token.claims)
        expect(part(token.text, 1) == token.claims, "the token says something else than", token.claims)
        number = kid_of(token.text)
        if self.checkpoint >= 5:
            expect("kid" in part(token.text, 0), "a token that does not name its key")
            self.in_force(number, sent, now)
        with self.lock:
            expect(token.claims["jti"] not in self.jtis, "jti", token.claims["jti"], "was given twice")
            self.jtis.add(token.claims["jti"])
            self.tokens.append(token)
        return token

    def verify_token(self, token, chance=None):
        sent = time.perf_counter()
        more = {"audience": token.claims["aud"]} if chance and chance.random() < 0.3 else {}
        answer = self.answer("POST", "/tokens/verify", 200, json={"token": token.text, **more})
        if not answer["valid"] and answer["reason"] == "key_retired":
            self.look(self.retired[kid_of(token.text)], sent, False, "a signing key")
            return
        self.look(self.retired[kid_of(token.text)], sent, True, "a signing key")
        if answer["valid"]:
            expect(answer["claims"] == token.claims, "claims are", answer["claims"], "instead of", token.claims)
        else:
            expect(answer["reason"] == "revoked", "a genuine token is", answer)
        self.look(token, sent, answer["valid"], "a token")

    def any_token(self, chance):
        with self.lock:
            if self.patient and self.tokens:
                return self.some(chance, self.tokens)
            # Most tokens are looked at while they are new.
            return self.tokens[-chance.randint(1, min(len(self.tokens), 100 if chance.random() < 0.5 else 10**6))] if self.tokens else None

    def check_token(self, chance):
        token = self.any_token(chance)
        if token is None:
            self.issue(chance)
        elif chance.random() < 0.05:
            head, claims, signature = token.text.split(".")
            wrong = ".".join([head, claims, ("A" if signature[0] != "A" else "B") + signature[1:]])
            answer = self.answer("POST", "/tokens/verify", 200, json={"token": wrong})
            expect(answer == {"valid": False, "reason": "bad_signature"}, "a wrong signature gives", answer)
        else:
            self.verify_token(token, chance)

    # Refresh tokens

    def present(self, chance, family, text, keyed=None):
        """Present a refresh token. Returns None if it was refused for good reason, and "reused" if it was taken for a copy."""
        sent = time.perf_counter()
        answer = self.change(chance, "/tokens/refresh", {"refresh_token": text}, Among((201, 401)), keyed)
        if "error" in answer:
            code = self.refused(answer, "refresh_token_reused", "refresh_token_revoked", "invalid_key")
            if code == "refresh_token_reused":
                return "reused"
            if code == "refresh_token_revoked":
                self.look(family, sent, False, "a family")
            else:
                self.look(family.key, sent, False, "a key")
            return None
        self.look(family.key, sent, True, "the key of a refreshed family")
        self.look(family, sent, True, "a refreshed family")
        has(answer["family"], {**family.shown, "generation": family.generation + 1}, "family")
        with self.lock:
            family.generation += 1
        expect(answer["refresh_token"] == family.text, "refresh token of family", family.number)
        wanted = {"sub": family.subject, "aud": family.shown["audience"], "client_id": family.key.client}
        return self.receive(answer, wanted, family.key, family.subject, sent, family)

    def refresh(self, chance):
        family = self.take_out(chance, self.chains)
        if family is None:
            self.issue(chance, True)
            return
        with self.lock:
            family.asked += 1  # If no answer comes, it stays above `generation`.
        outcome = self.present(chance, family, family.text)
        expect(outcome != "reused", "one refresh was taken for a theft")
        if outcome:
            self.chains.append(family)

    def theft(self, chance):
        """Two have the same refresh token, and both use it. The family has to end, and all its tokens. In bad times this happens more often."""
        for _ in range(4 if self.patient else 1):
            self.steal(chance)

    def steal(self, chance):
        family = self.issue(chance, "alone")
        if family is None:
            return
        text = family.text
        with self.lock:
            family.asked += 1
        cause = family.ending(time.perf_counter())
        if chance.random() < 0.5:
            with ThreadPoolExecutor(2) as pool:
                outcomes = list(pool.map(lambda _: self.present(chance, family, text, True), range(2)))
        else:
            outcomes = [self.present(chance, family, text, True), self.reuse(chance, family, text)]
        got = [outcome for outcome in outcomes if isinstance(outcome, Token)]
        if not got:
            # Somebody else has ended the family or its key first.
            family.causes.remove(cause)
            expect(outcomes == [None, None], "both were taken for a theft")
            return
        expect("reused" in outcomes, "a refresh token was used twice")
        cause[1] = time.perf_counter()
        expect(self.present(chance, family, family.text, True) is None, "a stolen family was refreshed")
        self.verify_token(got[0])

    def reuse(self, chance, family, text):
        """The second use. In bad times other changes come at the same moment, so that the end of the family is often not stored at the first try."""
        if not self.patient:
            return self.present(chance, family, text, True)
        with ThreadPoolExecutor(4) as pool:
            others = [pool.submit(self.make_key, Random(chance.random())) for _ in range(3)]
            outcome = self.present(chance, family, text, True)
        for other in others:
            if not isinstance(other.exception(), Unknown):
                other.result()
        return outcome

    def show_family(self, chance):
        with self.lock:
            family = self.families[self.some(chance, list(self.families))] if self.families else None
        if family is None:
            self.issue(chance, True)
        else:
            self.fits_family(family, *self.read_family(family.number))

    def read_family(self, number):
        family = self.families.get(number)
        least, sent = family.generation if family else 1, time.perf_counter()
        return self.answer("GET", f"/families/{number}", 200)["family"], sent, least

    def fits_family(self, family, shown, sent, least):
        has({**shown, "generation": 1, "revoked_at": None}, family.shown, "family")
        expect(least <= shown["generation"] <= family.asked, "family", family.number, "has generation", shown["generation"], "not", least)
        self.look(family, sent, shown["revoked_at"] is None, "a family")

    # Introspection and revocation

    def introspect(self, chance):
        draw = chance.random()
        with self.lock:
            key = self.some(chance, self.dead if self.dead and draw < 0.03 else self.live)
            family = self.families[self.some(chance, list(self.families))] if self.families else None
        token = self.any_token(chance)
        if draw < 0.2 or token is None:
            answer, sent = self.ask_about(key.text)
            if answer["active"]:
                facts = {name: key.shown[name] for name in ("client_id", "key_id", "scopes")}
                has(answer, {"token_type": "api_key", **facts}, "introspection")
            self.look(key, sent, answer["active"], "a key")
        elif draw < 0.6 or family is None:
            answer, sent = self.ask_about(token.text)
            self.fits_introspection(token, answer, sent)
        else:
            generation = family.generation
            answer, sent = self.ask_about(refresh_token(family.number, generation))
            if answer["active"]:
                has(answer, {"token_type": "refresh_token", "family_id": family.number, "generation": generation}, "introspection")
                self.look(family.key, sent, True, "the key of a family")
                self.look(family, sent, True, "a family")
            elif family.asked == generation and not family.key.causes:
                self.look(family, sent, False, "a family")

    def ask_about(self, text):
        sent = time.perf_counter()
        answer = self.answer("POST", "/introspect", 200, json={"token": text})
        expect(answer["active"] or answer == {"active": False}, "more than needed is said:", answer)
        return answer, sent

    def fits_introspection(self, token, answer, sent):
        signing = self.retired[kid_of(token.text)]
        if answer["active"]:
            claims = token.claims
            has(answer, {"token_type": "access_token", "client_id": claims["client_id"], "subject": claims["sub"], "audience": claims["aud"],
                         "scopes": claims["scope"].split(" "), "jti": claims["jti"], "issued_at": claims["iat"] * 1000,
                         "starts_at": claims["nbf"] * 1000, "expires_at": claims["exp"] * 1000, "family_id": claims.get("family_id")}, "introspection")
            self.look(signing, sent, True, "a signing key")
            self.look(token, sent, True, "a token")
        elif not signing.causes:
            self.look(token, sent, False, "a token")

    def take_back(self, chance):
        """The operator revokes something, and at once somebody tries it."""
        draw, reason, sent = chance.random(), self.announce("because"), time.perf_counter()
        with self.lock:
            family = self.families[self.some(chance, list(self.families))] if self.families else None
        token = self.any_token(chance)
        if token is None or family is None:
            self.issue(chance, True)
            return
        if draw < 0.4:
            wanted, body, cause, victim = ("access_token", token.claims["jti"]), {"token": token.text}, token.ending(sent), token
        elif draw < 0.65:
            text = refresh_token(family.number, chance.randint(1, family.generation))
            wanted, body, cause, victim = ("family", str(family.number)), {"token": text}, family.ending(sent), family
        else:
            # Of one client everything is taken back now and then.
            kind, target = ("subject", token.subject) if draw < 0.95 else ("client", self.clients[-1])
            wanted, body, cause, victim = (kind, target), {"client_id" if kind == "client" else kind: target}, [sent, inf], token
            with self.lock:
                self.bulk.setdefault(wanted, []).append(cause)
        answer = self.change(chance, "/revocations", {**body, "reason": reason})["revocation"]
        cause[1] = time.perf_counter()
        has(answer, {"kind": wanted[0], "target": wanted[1], "reason": reason}, "revocation")
        with self.lock:
            expect(answer["revocation_id"] not in self.revocations, "revocation", answer["revocation_id"], "was given twice")
            self.revocations[answer["revocation_id"]] = answer
        if isinstance(victim, Token):
            self.verify_token(victim)
        else:
            self.fits_family(victim, *self.read_family(victim.number))

    # Signing keys

    def in_force(self, number, sent, answered):
        """The key with this number was the active one at some moment between the two times."""
        made = self.signing.get(number) or (self.numbered if number == max(self.signing) + 1 else inf, inf)
        expect(made[0] <= answered, "a token of key", number, "which nobody had made")
        following = self.signing.get(number + 1)
        expect(following is None or following[1] >= sent, "a token of key", number, "after it was replaced")

    def rotate(self, chance):
        """Put a new signing key in force. Often the one before ends at once; if there are many keys, it is retired. Tokens end with their key."""
        with self.turning:
            self.turn_key(chance, newest_ends=max(self.signing) > 1 and chance.random() < 0.5)  # Most tokens are of the first key.

    def turn_key(self, chance, newest_ends, watchers=0):
        """Make the next key. `watchers` read the key set all the while: it has to have an active key at every moment."""
        newest = max(self.signing)
        self.retired[newest + 1] = Mortal()
        self.numbered = sent = time.perf_counter()
        cause = self.retired[newest].ending(sent) if newest_ends else None
        with ThreadPoolExecutor(max(1, watchers)) as pool:
            answered = threading.Event()
            readers = [pool.submit(self.watch_key_set, answered) for _ in range(watchers)]
            body = {"activate_in": 0, "grace": 0 if newest_ends else YEAR_S}
            try:
                answer = self.change(chance, "/signing-keys", body, keyed=True)["signing_key"]
            finally:
                answered.set()
            # Noted before the readers are waited for: whoever asks from now on has to see the new key.
            now = time.perf_counter()
            with self.lock:
                self.signing[newest + 1] = (sent, now)
                if cause:
                    cause[1] = now
        has(answer, {"kid": f"k{newest + 1}", "alg": "EdDSA", "status": "active", "retires_at": None}, "signing key")
        if not newest_ends and sum(not key.causes for key in self.retired.values()) >= self.MOST_SIGNING_KEYS:
            cause = self.retired[newest].ending(time.perf_counter())
            answer = self.change(chance, f"/signing-keys/k{newest}/retire", None, 200, keyed=True)["signing_key"]
            cause[1] = time.perf_counter()
            expect(answer["status"] == "retired", "a key that was retired is", answer["status"])
        if cause:
            with self.lock:
                victims = [token for token in self.tokens[-300:] if kid_of(token.text) == newest]
            if victims:
                self.verify_token(victims[-1])
        for reader in readers:
            reader.result()

    def watch_key_set(self, answered):
        while not answered.is_set():
            self.key_set(None)

    def key_set(self, chance):
        with self.lock:
            before, sent = set(self.signing), time.perf_counter()
        shown = [int(key["kid"][1:]) for key in self.answer("GET", "/.well-known/jwks.json", 200)["keys"]]
        now = time.perf_counter()
        expect(shown == sorted(set(shown)), "order of the key set:", shown)
        for number in before | set(shown):
            ends = self.retired[number].causes
            if number not in shown:
                expect(ends and ends[0][0] <= now, "key", number, "is missing in the key set")
            else:
                expect(not ends or ends[0][1] >= sent, "key", number, "is retired and in the key set")
        # No key is made for later here, so the last one shown is the active one.
        self.in_force(shown[-1], sent, now)

    # People

    def new_user(self, name, password="a good password"):
        shown = self.answer("POST", "/users", 201, json={"user_id": name, "password": password}, headers={"Idempotency-Key": f"new-{name}"})["user"]
        has(shown, {"user_id": name, "iterations": FAST, "failed_attempts": 0, "locked_until": None}, "user")
        return [name, password, shown]

    def authenticate(self, name, password, status=None):
        status = status or Among((200, 401, 423))
        return self.answer("POST", "/authenticate", status, json={"user_id": name, "password": password}, headers={"Idempotency-Key": self.key()})

    def sign_in(self, chance):
        name, password, shown = chance.choice(self.users)
        has(self.authenticate(name, password, 200)["user"], shown, "user")

    def new_password(self, chance):
        """Change a password. The old one is over with the answer."""
        user = self.take_out(chance, self.movers)
        if user is None:
            self.sign_in(chance)
            return
        name, old, _ = user
        user[1] = f"changed {self.key()} for good"
        body = {"current_password": old, "new_password": user[1]}
        user[2] = self.change(chance, f"/users/{name}/password", body, 200, keyed=True)["user"]
        self.refused(self.authenticate(name, old), "invalid_credentials")
        has(self.authenticate(name, user[1], 200)["user"], user[2], "user")
        self.movers.append(user)

    def guess(self, chance):
        """Many guesses at once: no more than five are told that they are wrong. A guess that is delivered twice may count twice."""
        name = f"victim-{self.key()}"
        if chance.random() < 0.5:
            self.new_user(name)
        with ThreadPoolExecutor(7) as pool:
            answers = list(pool.map(lambda number: self.authenticate(name, f"guess {number}"), range(7)))
        codes = [self.refused(answer, "invalid_credentials", "locked") for answer in answers]
        wrong = codes.count("invalid_credentials")
        expect(wrong <= 5 if self.patient else wrong == 5, wrong, "of 7 guesses were answered")
        self.refused(self.authenticate(name, "a good password"), "locked")

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before that change is sent, when everything before it is answered."""
        self.ask("/clients", {"limit": 1})  # Wait until the service is back.
        kinds = self.refusals()
        # Some carry a key of the client. If there are fewer kinds than refusals, each kind comes with one and without.
        headers = self.keyed() if (number % len(kinds) + number // len(kinds)) % 2 else {}
        return kinds[number % len(kinds)](f"late-{self.seed}-{number}", about_to_refuse, headers)

    def refusals(self):
        """The latest first, because the part sends only twelve. The others have their turn at the checkpoints before."""
        since = {1: [self.refuse_early_end, self.refuse_early_key], 4: [self.refuse_early_revocation],
                 5: [self.refuse_retirement, self.refuse_rotation], 6: [self.refuse_password, self.fail_once],
                 7: [self.refuse_session_end, self.refuse_login], 8: [self.refuse_address], 9: [self.refuse_withdrawal, self.refuse_without_consent],
                 10: [self.limit_once, self.refuse_too_many], 11: [self.refuse_role, self.refuse_departure],
                 12: [self.refuse_disabling, self.refuse_use], 14: [self.refuse_exchange], 15: [self.refuse_confirmation, self.refuse_without_code]}
        return [kind for checkpoint in sorted(since, reverse=True) if checkpoint <= self.checkpoint for kind in since[checkpoint]]

    def keyed(self):
        return {"Idempotency-Key": self.key()}

    def make(self, path, body=None, status=201, method="POST"):
        """A change that has to succeed."""
        return self.answer(method, path, status, **({} if body is None else {"json": body}), headers=self.keyed())

    def is_refused(self, about_to_refuse, status, code, path, body, headers, method="POST"):
        """Also a 200 can be a refusal: the check of a service key says `valid` false and gives a `reason`."""
        about_to_refuse()
        try:
            response = self.http.request(method, path, **({} if body is None else {"json": body}), headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        shown = response.json()
        got = shown.get("error", {}).get("code") or shown.get("reason")
        expect((response.status_code, got) == (status, code), path, "was not refused:", response.status_code, response.text)
        return True

    def refuse_early_end(self, name, about_to_refuse, headers):
        """A key that is not there yet cannot be revoked. When it is made, it has to be good."""
        self.make("/clients", {"client_id": name, "name": name, "scopes": SCOPES})
        if not self.is_refused(about_to_refuse, 404, "key_not_found", f"/clients/{name}/keys/1/revoke", None, headers):
            return False
        self.make(f"/clients/{name}/keys", {"label": "new"})
        self.denied.append((f"the end of the later key of {name}", lambda: expect(
            self.answer("POST", "/keys/verify", 200, json={"key": api_key(name, 1)})["valid"], name)))
        return True

    def refuse_early_key(self, name, about_to_refuse, headers):
        """A client that is not there yet cannot get a key."""
        if not self.is_refused(about_to_refuse, 404, "client_not_found", f"/clients/{name}/keys", {"label": "refused"}, headers):
            return False
        self.make("/clients", {"client_id": name, "name": name, "scopes": SCOPES})
        self.denied.append((f"a key for {name}", lambda: expect(self.ask(f"/clients/{name}")["client"]["key_count"] == 0, name)))
        return True

    def refuse_early_revocation(self, name, about_to_refuse, headers):
        """Nothing can be taken back from a client that is not there yet. What it gets later has to be good."""
        if not self.is_refused(about_to_refuse, 404, "client_not_found", "/revocations", {"client_id": name, "reason": name}, headers):
            return False
        self.make("/clients", {"client_id": name, "name": name, "scopes": SCOPES})
        self.make(f"/clients/{name}/keys", {"label": "new"})
        token = self.make("/tokens", {"api_key": api_key(name, 1)})["access_token"]
        self.denied.append((f"the revocation of {name}", lambda: expect(
            self.answer("POST", "/tokens/verify", 200, json={"token": token}).get("reason") != "revoked"
            and all(item["target"] != name for item in pages(self.ask, "/revocations", "revocations")), name)))
        return True

    def refuse_retirement(self, name, about_to_refuse, headers):
        """The active key cannot be retired. When the next one has taken its place, its tokens have to stay good."""
        kid = [key["kid"] for key in pages(self.ask, "/signing-keys", "signing_keys") if key["status"] == "active"][0]
        if not self.is_refused(about_to_refuse, 409, "key_in_use", f"/signing-keys/{kid}/retire", None, headers):
            return False
        self.make_signing_key(0)
        self.denied.append((f"the end of signing key {kid}", lambda: expect(
            self.ask(f"/signing-keys/{kid}")["signing_key"]["status"] == "retiring", kid)))
        return True

    def make_signing_key(self, activate_in):
        kid = self.make("/signing-keys", {"activate_in": activate_in, "grace": YEAR_S})["signing_key"]["kid"]
        self.kids.add(kid)
        return kid

    def refuse_rotation(self, name, about_to_refuse, headers):
        """No key can be made while one is pending. When that one is active, it has to stay so: the refused one would end it at once."""
        kid = self.make_signing_key(10)
        body = {"activate_in": 0, "grace": 0}
        if not self.is_refused(about_to_refuse, 409, "rotation_pending", "/signing-keys", body, headers):
            return False
        # A request that is delivered again has its old stamp. So the time of the service has to go on, and that takes a change. Ten seconds, because a
        # lease lasts thirty: when it runs out the request comes again at once, while the reason is still there.
        self.server.clock(advance_ms=10_000)
        self.make("/clients", {"client_id": name, "name": name, "scopes": SCOPES})
        after = f"k{int(kid[1:]) + 1}"
        self.denied.append((f"the making of {after}", lambda: expect(
            after in self.kids or all(key["kid"] != after for key in pages(self.ask, "/signing-keys", "signing_keys")), after)))
        return True

    def refuse_password(self, name, about_to_refuse, headers):
        """While a name is locked its password cannot be changed, though the request has the right one. After the lock it has to be the old one."""
        old = "a good password"
        self.new_user(name)
        for _ in range(5):
            self.authenticate(name, "a wrong guess")
        body = {"current_password": old, "new_password": "a password that was refused"}
        if not self.is_refused(about_to_refuse, 423, "locked", f"/users/{name}/password", body, headers):
            return False
        self.make(f"/users/{name}/unlock", status=200)
        self.denied.append((f"the new password of {name}", lambda: self.authenticate(name, old, 200)))
        return True

    def fail_once(self, name, about_to_refuse, headers):
        """A wrong password counts, but only once, however often it is delivered."""
        self.new_user(name)
        if not self.is_refused(about_to_refuse, 401, "invalid_credentials", "/authenticate", {"user_id": name, "password": "a wrong guess"}, headers):
            return False
        self.denied.append((f"a second failure of {name}", lambda: expect(self.ask(f"/users/{name}")["user"]["failed_attempts"] == 1, name)))
        return True

    # Later checkpoints

    ADDRESS = "https://client.example/back"

    def signed_in(self, name, **more):
        """Start a session: its token and its number."""
        answer = self.make("/sessions", {"user_id": name, "password": "a good password", "device": "laptop", **more})
        return answer["session_token"], answer["session"]["session_id"]

    def sessions_of(self, name):
        return [session["session_id"] for session in self.ask(f"/users/{name}/sessions")["sessions"]]

    def new_client(self, name, key=False, address=False):
        self.make("/clients", {"client_id": name, "name": name, "scopes": SCOPES})
        if key:
            self.make(f"/clients/{name}/keys", {"label": "only"})
        if address:
            self.make(f"/clients/{name}/redirect-uris", {"redirect_uris": [self.ADDRESS]}, 200, "PUT")

    def refuse_session_end(self, name, about_to_refuse, headers):
        """A session that has not begun cannot be ended. Sessions are numbered without gaps, so the next number is known."""
        self.new_user(name)
        following = self.signed_in(name)[1] + 1
        if not self.is_refused(about_to_refuse, 404, "session_not_found", f"/users/{name}/sessions/{following}/revoke", None, headers):
            return False
        number = self.signed_in(name)[1]
        expect(number == following, "the session after", following - 1, "is", number)
        self.denied.append((f"the end of session {number}", lambda: expect(number in self.sessions_of(name), number)))
        return True

    def refuse_login(self, name, about_to_refuse, headers):
        """A login with a wrong password. Then the user gets just this password; the login stays refused."""
        self.new_user(name)
        body = {"user_id": name, "password": "the next password", "device": "laptop"}
        if not self.is_refused(about_to_refuse, 401, "invalid_credentials", "/sessions", body, headers):
            return False
        self.make(f"/users/{name}/reset-password", {"password": "the next password"}, 200)
        self.denied.append((f"the refused login of {name}", lambda: expect(not self.sessions_of(name), name)))
        return True

    def authorization(self, client, session_token):
        return {"session_token": session_token, "client_id": client, "redirect_uri": self.ADDRESS, "code_challenge": "c" * 43}

    def deny_code(self, what):
        """Codes are numbered without gaps, so one that nobody was given is noticed in the number of the next."""
        def check():
            name = f"counts-{self.key()}"
            self.new_client(name, address=True)
            self.new_user(name)
            code = self.make("/oauth/authorizations", self.authorization(name, self.signed_in(name)[0]))["code"]
            self.codes += 1
            expect(int(code.split(".")[1]) == self.codes, "code", code.split(".")[1], "instead of", self.codes)

        self.denied.append((what, check))

    def refuse_address(self, name, about_to_refuse, headers):
        """A code cannot be sent to an address that is not registered. The 422 rests on the state of the client."""
        self.new_client(name)
        self.new_user(name)
        body = self.authorization(name, self.signed_in(name)[0])
        if not self.is_refused(about_to_refuse, 422, "invalid_request", "/oauth/authorizations", body, headers):
            return False
        self.make(f"/clients/{name}/redirect-uris", {"redirect_uris": [self.ADDRESS]}, 200, "PUT")
        self.deny_code(f"a code for {name} to an address it did not have")
        return True

    def refuse_withdrawal(self, name, about_to_refuse, headers):
        """A consent that is not there cannot be withdrawn. One that is given later has to stay."""
        self.new_client(name)
        self.new_user(name)
        token = self.signed_in(name)[0]
        if not self.is_refused(about_to_refuse, 404, "consent_not_found", f"/users/{name}/consents/{name}/withdraw", None, headers):
            return False
        self.make("/consents", {"session_token": token, "client_id": name, "scopes": SCOPES}, 200)
        self.denied.append((f"the withdrawal of the later consent of {name}", lambda: expect(
            [consent["client_id"] for consent in self.ask(f"/users/{name}/consents")["consents"]] == [name], name)))
        return True

    def refuse_without_consent(self, name, about_to_refuse, headers):
        self.new_client(name, address=True)
        self.make(f"/clients/{name}/consent-policy", {"required": True}, 200, "PUT")
        self.new_user(name)
        token = self.signed_in(name)[0]
        body = self.authorization(name, token)
        if not self.is_refused(about_to_refuse, 403, "consent_required", "/oauth/authorizations", body, headers):
            return False
        self.make("/consents", {"session_token": token, "client_id": name, "scopes": SCOPES}, 200)
        self.deny_code(f"a code for {name} from before the consent")
        return True

    def limited(self, name, **lockout):
        """A client that has used up its limit of one request, and the body of one more."""
        self.new_client(name, key=True)
        self.make(f"/clients/{name}/rate-limit", {"limit": 1, "window_ms": 86_400_000, **lockout}, 200, "PUT")
        self.make("/tokens", {"api_key": api_key(name, 1)})
        return {"api_key": api_key(name, 1), "refreshable": True, "subject": f"refused {name}"}

    def refuse_too_many(self, name, about_to_refuse, headers):
        body = self.limited(name)
        if not self.is_refused(about_to_refuse, 429, "rate_limited", "/tokens", body, headers):
            return False
        self.make(f"/clients/{name}/rate-limit", {"limit": 100, "window_ms": 1000}, 200, "PUT")

        def check():
            number = 1
            while (response := self.http.get(f"/families/{number}")).status_code == 200:
                expect(response.json()["family"]["subject"] != body["subject"], name)
                number += 1

        self.denied.append((f"tokens for {name} beyond its limit", check))
        return True

    def limit_once(self, name, about_to_refuse, headers):
        """With a lockout a refusal counts, but only once. The third begins a lock, so after two more there is none that anybody has met."""
        body = self.limited(name, lockout={"after": 3, "base_ms": 86_400_000})
        if not self.is_refused(about_to_refuse, 429, "rate_limited", "/tokens", body, headers):
            return False

        def check():
            codes = [self.answer("POST", "/tokens", 429, json=body)["error"]["code"] for _ in range(2)]
            expect(codes == ["rate_limited"] * 2, codes)

        self.denied.append((f"a second refusal of {name}", check))
        return True

    def new_org(self, name, role=None):
        self.make("/orgs", {"org_id": name, "name": name})
        if role:
            self.make(f"/orgs/{name}/roles/{role}", {"scopes": SCOPES[:1]}, 200, "PUT")

    def refuse_role(self, name, about_to_refuse, headers):
        """A role that is not there cannot be given. When it is made, the user does not have it."""
        self.new_org(name)
        self.new_user(name)
        path = f"/orgs/{name}/members/{name}"
        if not self.is_refused(about_to_refuse, 404, "role_not_found", path, {"roles": ["boss"]}, headers, "PUT"):
            return False
        self.make(f"/orgs/{name}/roles/boss", {"scopes": SCOPES}, 200, "PUT")
        self.denied.append((f"the role of {name}", lambda: expect(not self.ask(f"/orgs/{name}/members")["members"], name)))
        return True

    def refuse_departure(self, name, about_to_refuse, headers):
        """Who is not a member cannot be removed, and has to stay when he joins later."""
        self.new_org(name, "clerk")
        self.new_user(name)
        path = f"/orgs/{name}/members/{name}"
        if not self.is_refused(about_to_refuse, 404, "member_not_found", path, None, headers, "DELETE"):
            return False
        self.make(path, {"roles": ["clerk"]}, 200, "PUT")
        self.denied.append((f"the departure of {name}", lambda: expect(len(self.ask(f"/orgs/{name}/members")["members"]) == 1, name)))
        return True

    def refuse_disabling(self, name, about_to_refuse, headers):
        self.new_org(name, "clerk")
        if not self.is_refused(about_to_refuse, 404, "account_not_found", f"/service-accounts/{name}/disable", None, headers):
            return False
        self.make(f"/orgs/{name}/service-accounts", {"account_id": name, "name": name, "roles": ["clerk"]})
        self.denied.append((f"the disabling of the later account {name}", lambda: expect(
            self.ask(f"/service-accounts/{name}")["account"]["disabled_at"] is None, name)))
        return True

    def refuse_use(self, name, about_to_refuse, headers):
        """A check that finds a service key not good enough is no use of it, also when its role gets more scopes afterwards."""
        self.new_org(name, "clerk")
        self.make(f"/orgs/{name}/service-accounts", {"account_id": name, "name": name, "roles": ["clerk"]})
        secret = self.make(f"/service-accounts/{name}/keys", {"label": "only"})["secret"]
        body = {"key": secret, "required_scopes": SCOPES}
        if not self.is_refused(about_to_refuse, 200, "insufficient_scope", "/service-keys/verify", body, headers):
            return False
        self.make(f"/orgs/{name}/roles/clerk", {"scopes": SCOPES}, 200, "PUT")
        self.denied.append((f"a use of the service key of {name}", lambda: expect(
            self.ask(f"/service-accounts/{name}/keys/1")["key"]["last_used_at"] is None, name)))
        return True

    def refuse_exchange(self, name, about_to_refuse, headers):
        """From 14 on the log tells of every token, also of one that nobody was given."""
        self.new_client(name, key=True)
        self.new_client(f"{name}-shop", key=True)
        token = self.make("/tokens", {"api_key": api_key(f"{name}-shop", 1)})["access_token"]
        body = {"grant_type": "urn:ietf:params:oauth:grant-type:token-exchange", "client_id": name, "client_secret": api_key(name, 1),
                "subject_token": token}
        if not self.is_refused(about_to_refuse, 403, "exchange_not_allowed", "/oauth/token", body, headers):
            return False
        self.make(f"/clients/{name}/exchange-policy", {"allowed": True}, 200, "PUT")
        self.denied.append((f"the exchange by {name}", lambda: expect(
            all(event["type"] != "token_issued" for event in pages(self.ask, "/events", "events", client_id=name)), name)))
        return True

    def refuse_confirmation(self, name, about_to_refuse, headers):
        """An enrolment that has not begun cannot be confirmed, also not with the right code."""
        self.new_user(name)
        token = self.signed_in(name)[0]
        body = {"session_token": token, "code": one_time_code(name, 1, self.server.clock(advance_ms=0))}
        if not self.is_refused(about_to_refuse, 409, "otp_not_pending", "/otp/confirm", body, headers):
            return False
        self.make("/otp/enrol", {"session_token": token, "password": "a good password"})
        self.denied.append((f"the confirmation by {name}", lambda: expect(not self.ask(f"/users/{name}")["user"]["otp_enabled"], name)))
        return True

    def refuse_without_code(self, name, about_to_refuse, headers):
        """A login without the second factor. Then the operator removes the enrolment; the login stays refused."""
        self.new_user(name)
        token, number = self.signed_in(name)
        self.make("/otp/enrol", {"session_token": token, "password": "a good password"})
        self.make("/otp/confirm", {"session_token": token, "code": one_time_code(name, 1, self.server.clock(advance_ms=0))}, 200)
        body = {"user_id": name, "password": "a good password", "device": "laptop"}
        if not self.is_refused(about_to_refuse, 401, "otp_required", "/sessions", body, headers):
            return False
        self.make(f"/users/{name}/otp/remove", status=200)
        self.denied.append((f"the login of {name} without a code", lambda: expect(
            self.sessions_of(name) == [number], "sessions", self.sessions_of(name), "instead of", number)))
        return True

    def audit_refusals(self):
        """All of them, so that the report says how many and which."""
        happened = []
        for what, check in self.denied:
            try:
                check()
            except AssertionError as error:
                happened.append(f"{what} ({error})"[:300])
        self.happened = happened
        expect(not happened, f"{len(happened)} of {len(self.denied)} refused changes took effect later:", ", ".join(happened))

    # When it is quiet

    def audits(self):
        found = [("every confirmed key is there once, and nothing else", self.audit_keys),
                 ("what was revoked stays revoked, and nothing else is: keys", lambda: self.each(self.verify_key, list(self.keys.values()))),
                 ("repeated requests get the same answer", self.audit_replays)]
        if self.checkpoint >= 2:
            found.append(("what was revoked stays revoked, and nothing else is: tokens", lambda: self.each(self.verify_token, list(self.tokens))))
        if self.checkpoint >= 3:
            found.append(("every family has had the refreshes that were answered", self.audit_families))
            found.append(("the newest refresh token of a family works, no older one", self.audit_chains))
        if self.checkpoint >= 4:
            found.append(("every confirmed revocation is there once, and nothing else", self.audit_revocations))
        if self.checkpoint >= 5:
            found.append(("every signing key is there once", self.audit_signing))
            found.append(("the key set has the active key while keys are rotated", self.audit_key_set))
        if self.checkpoint >= 6:
            found.append(("every user is there with the last password", self.audit_users))
        found.append(("no secret is stored", self.audit_secrets))
        return found

    @staticmethod
    def each(check, items):
        with ThreadPoolExecutor(16) as pool:
            list(pool.map(check, items))

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def once(self, what, found, known):
        """The texts that are stored: each once, each sent by somebody, and all that were confirmed."""
        expect(len(set(found)) == len(found), what, "is there twice:", [text for text in set(found) if found.count(text) > 1][:3])
        expect(set(found) <= self.sent, what, "was sent by nobody:", list(set(found) - self.sent)[:3])
        expect(set(known) <= set(found), what, "is lost:", list(set(known) - set(found))[:3])

    def audit_keys(self):
        labels = []
        expect([client["client_id"] for client in pages(self.ask, "/clients", "clients")] == self.clients, "other clients")
        for client in self.clients:
            sent = time.perf_counter()
            shown = pages(self.ask, f"/clients/{client}/keys", "keys")
            expect([key["key_id"] for key in shown] == list(range(1, len(shown) + 1)), "keys of", client, "are not numbered without gaps")
            has(self.ask(f"/clients/{client}")["client"], {"key_count": len(shown)}, client)
            labels += [key["label"] for key in shown]
            for item in shown:
                if key := self.keys.get((client, item["key_id"])):
                    self.fits_key(key, item, sent)
        self.once("key", labels, [key.shown["label"] for key in self.keys.values()])

    def audit_replays(self):
        def again(replay):
            method, path, options, answer = replay
            repeated = self.http.request(method, path, **options)
            expect(repeated.json() == answer, "replay of", path, options.get("headers"), "gives", repeated.text, "instead of", answer)

        self.each(again, self.replays)

    def audit_families(self):
        audiences, number = [], 0
        known = max(self.families, default=0)
        with ThreadPoolExecutor(16) as pool:
            found = list(pool.map(self.read_family, range(1, known + 1)))
        while self.http.get(f"/families/{known + 1}").status_code == 200:
            known += 1
            found.append(self.read_family(known))
        for number, (shown, sent, least) in enumerate(found, 1):
            audiences.append(shown["audience"])
            if family := self.families.get(number):
                self.fits_family(family, shown, sent, least)
        self.once("family", audiences, [family.shown["audience"] for family in self.families.values()])

    def audit_chains(self):
        chance = self.random
        for family in self.chains[:: max(1, len(self.chains) // 40)]:
            text = family.text
            family.asked += 1
            outcome = self.present(chance, family, text, True)
            expect(outcome != "reused", "the newest refresh token of family", family.number, "was taken for a copy")
            if outcome:
                cause = family.ending(time.perf_counter())
                expect(self.present(chance, family, text, True) == "reused", "a refresh token could be used twice")
                cause[1] = time.perf_counter()
                self.verify_token(outcome)
        self.chains = []

    def audit_revocations(self):
        shown = pages(self.ask, "/revocations", "revocations")
        expect([item["revocation_id"] for item in shown] == list(range(1, len(shown) + 1)), "revocations are not numbered without gaps")
        has({item["revocation_id"]: item for item in shown}, self.revocations, "revocations")
        self.once("revocation", [item["reason"] for item in shown], [item["reason"] for item in self.revocations.values()])

    def audit_signing(self):
        shown = pages(self.ask, "/signing-keys", "signing_keys")
        expect([key["kid"] for key in shown] == [f"k{number}" for number in sorted(self.signing)], "signing keys are", [key["kid"] for key in shown])
        newest = max(self.signing)
        for number, key in enumerate(shown, 1):
            wanted = "active" if number == newest else "retired" if self.retired[number].causes else "retiring"
            expect(key["status"] == wanted, key["kid"], "is", key["status"], "instead of", wanted)

    def audit_key_set(self):
        """Here and not in the mix, because each of these rotations ends the tokens of the key before, and then it cannot be seen any more whether they
        were revoked. The first key has signed most of them, so it stays."""
        if max(self.signing) == 1:
            self.turn_key(self.random, newest_ends=False)
        for _ in range(80):
            self.turn_key(self.random, newest_ends=True, watchers=4)

    def audit_users(self):
        shown = {user["user_id"]: user for user in pages(self.ask, "/users", "users")}
        for name, password, last in self.users + self.movers:
            has(shown.get(name), last, name)
            has(self.authenticate(name, password, 200)["user"], last, name)

    def audit_secrets(self):
        secrets = [ROOT, OPERATOR, *(key.text.rsplit(".", 1)[1] for key in self.keys.values())]
        secrets += [token.text.rsplit(".", 1)[1] for token in self.tokens]
        secrets += [refresh_token(number, 1).rsplit(".", 1)[1] for number in self.families]
        if self.checkpoint >= 6:
            secrets += ["a good password", *(user[1] for user in self.movers)]
        expect_no_secret(self.server, self.clients[-1], secrets)


class Own(str):
    """Puts into a request the access tokens that this side has issued. The form of `jti` is open, so the tokens of two right programs differ. The
    harness sends both the same request; httpx calls what it is given as `auth` before sending. A text, so that a difference can be printed."""

    def __new__(cls, tokens):
        own = super().__new__(cls, "each side its own access tokens")
        own.tokens = tokens
        return own

    def __call__(self, request):
        side = request.url.port - int(os.environ.get("HARNESS_PORT", "18970"))
        body = json.loads(request.content)
        body["token"] = self.token(side, *body["token"].split()[1:])
        content = json.dumps(body).encode()
        headers = {**request.headers, "content-length": str(len(content))}
        return httpx.Request(request.method, request.url, headers=headers, content=content, extensions=request.extensions)

    def token(self, side, number, defect):
        head, claims, signature = text = self.tokens[side][int(number)].split(".")
        encoded = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")  # noqa: E731
        return {
            "sound": lambda: ".".join(text),
            "space": lambda: ".".join(text) + " ",
            "padded": lambda: ".".join(text) + "==",
            "cut": lambda: f"{head}.{claims}",
            "longer": lambda: ".".join(text) + ".",
            "unsigned": lambda: f"{head}.{claims}.",
            "signature": lambda: f"{head}.{claims}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}",
            "claims": lambda: f"{head}.{encoded({**part('.'.join(text), 1), 'scope': 'everything'})}.{signature}",
            "alg": lambda: f"{encoded({**part('.'.join(text), 0), 'alg': 'HS256'})}.{claims}.{signature}",
            "nameless": lambda: f"{encoded({'typ': 'JWT'})}.{claims}.{signature}",
            "kid": lambda: f"{encoded({**part('.'.join(text), 0), 'kid': 'k99'})}.{claims}.{signature}",
        }[defect]()


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. Open in the specification, and so not asked for or taken out of the answers:
    the form of `jti`, more claims and header members than the named ones, the texts of messages, a `null` for one of several fields of which
    exactly one must be there, and numbers in a query written with signs or zeros in front."""

    CLIENTS = ["acme", "beta-2", "0_c"]
    SCOPES = ["a:read", "a:write", "b.read", "0", "z-_:." + "9" * 59]
    SUBJECTS = ["acme", "user 7", "\u00fc" * 128]
    AUDIENCES = ["billing", "\u20ac" * 200]
    USERS = ["ada", "bob.b", "0_c-"]
    PASSWORDS = ["password", "another password", "\u00fc" * 128]
    CLAIMS = ("iss", "sub", "aud", "iat", "nbf", "exp", "jti", "client_id", "scope", "family_id")
    SCOPE_LISTS = [[], None, "a:read", ["A"], [""], ["-a"], [5], ["x" * 65], ["a:read"] * 51, {}]
    WRONG = {
        "client_id": ["", "-x", "Acme", "a b", "a.b", "x" * 65, 5, None], "name": ["", "x" * 201, 5, None], "label": ["", "x" * 101, 5, None],
        "scopes": SCOPE_LISTS, "required_scopes": SCOPE_LISTS, "key": [5, None], "api_key": [5, None], "refresh_token": [5, None],
        "subject": ["", "x" * 129, 7], "audience": ["", "x" * 201, 7, None], "reason": ["", "x" * 201, 7, None],
        "ttl": [0, -1, 86_401, 60.0, 1.5, "60", True, None], "starts_in": [-1, 86_401, 1.0, False, None], "leeway": [-1, 301, 1.0, None],
        "refreshable": [1, "true", None], "refresh_ttl": [0, YEAR_S + 1, 60.0, None],
        "activate_in": [-1, 2_592_001, 1.0, "0", None], "grace": [-1, YEAR_S + 1, 1.0, None],
        "user_id": ["", "x" * 65, 5, None], "password": ["", "x" * 129, 5, None], "current_password": ["", "x" * 129, 5, None],
        "new_password": ["x" * 7, "x" * 129, 5, None], "iterations": [999, 1_000_001, 1000.0, "1000", None],
    }

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.sent = []  # (method, path, options) of changes, to send them again
        self.made = {}  # client -> how many keys it has had
        self.api_keys, self.refresh_tokens, self.newest = [], [], {}
        self.owners = {}  # family -> its client and its subject
        self.families = self.revocations = 0
        self.signing_keys = 1
        self.passwords = {}  # user -> the last one
        self.tokens, self.jtis, self.asked = ([], []), ({}, {}), 0  # Of both sides.
        self.begun = False
        self.now, self.due = 1_800_000_000_000, {}  # The platform's clock, and what changes by itself: {moment: how to look at it}.
        self.next = []  # Looks that come first.
        kinds = {"client": 5, "key": 9, "end_key": 4, "check_key": 12, "lists": 7, "show": 5, "odd": 4, "again": 9, "clock": 12}
        if checkpoint >= 2:
            kinds |= {"issue": 16, "check_token": 18}
        if checkpoint >= 3:
            kinds |= {"refresh": 16, "family": 9}
        if checkpoint >= 4:
            kinds |= {"introspect": 14, "take_back": 10}
        if checkpoint >= 5:
            kinds |= {"rotate": 5, "retire": 4, "signing": 6}
        if checkpoint >= 6:
            kinds |= {"user": 7, "authenticate": 26, "password": 6, "operate": 6, "policy": 3}
        self.kinds = kinds

    def step(self, chance):
        if not self.begun:
            self.begun = True
            if self.checkpoint >= 6:
                # The default would take seconds for each password.
                return self.request(chance, "PUT", "/password-policy", {"iterations": FAST}, operator=True)
        if self.next:
            return self.next.pop()(chance)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    # What is compared

    def normal(self, step, status, body):
        side, self.asked = self.asked % 2, self.asked + 1  # The harness asks for the solution first, then for the reference.
        body = copy.deepcopy(body)
        if not isinstance(body, dict):
            return body
        if isinstance(body.get("error"), dict):
            body["error"].pop("message", None)
        text = body.get("access_token")
        if isinstance(text, str) and text.count(".") == 2:
            if text not in self.tokens[side]:
                self.tokens[side].append(text)
            head = part(text, 0)
            names = ("alg", "typ", "kid") if self.checkpoint >= 5 else ("alg", "typ")
            body["access_token"] = [self.tokens[side].index(text), {name: head.get(name) for name in names}, self.claims(side, part(text, 1))]
        if isinstance(body.get("claims"), dict):
            body["claims"] = self.claims(side, body["claims"])
        if "jti" in body:
            body["jti"] = self.known(side, body["jti"])
        for item in [body.get("revocation"), *(body.get("revocations") or [])]:
            if isinstance(item, dict) and item.get("kind") == "access_token":
                item["target"] = self.known(side, item.get("target"))
        return body

    def claims(self, side, claims):
        shown = {name: claims[name] for name in self.CLAIMS if name in claims}
        return {**shown, "jti": self.known(side, claims.get("jti"))}

    def known(self, side, jti):
        """Which one it is, in the order in which they were first seen."""
        return self.jtis[side].setdefault(jti, len(self.jtis[side])) if isinstance(jti, str) else jti

    def learn(self, step, status, body):
        self.learn_moments(step, body)
        if status >= 400:
            return
        if key := body.get("key"):
            self.made[key["client_id"]] = max(self.made.get(key["client_id"], 0), key["key_id"])
            if body.get("secret") and body["secret"] not in self.api_keys:
                self.api_keys.append(body["secret"])
        if (text := body.get("refresh_token")) and text not in self.refresh_tokens:
            number = body["family"]["family_id"]
            self.refresh_tokens.append(text)
            self.newest[number] = text
            self.owners[number] = body["family"]["client_id"], body["family"]["subject"]
            self.families = max(self.families, number)
        if key := body.get("signing_key"):
            self.signing_keys = max(self.signing_keys, int(key["kid"][1:]))
        sent = step["options"].get("json") or {}
        if (user := body.get("user")) and (password := sent.get("new_password") or sent.get("password")):
            self.passwords[user["user_id"]] = password

    def learn_moments(self, step, body):
        """When something begins or ends by itself, and the request that shows it."""
        error, claims, family = body.get("error") or {}, body.get("claims") or {}, body.get("family") or {}
        if text := body.get("access_token"):
            place = f"@token {self.tokens[1].index(text)} sound"
            for name, leeway in (("nbf", 0), ("nbf", -60), ("exp", 0), ("exp", 60)):
                fields = {"token": place, **({"leeway": abs(leeway)} if leeway else {})}
                self.due[(claims[name] + leeway) * 1000] = lambda chance, fields=fields: self.request(
                    chance, "POST", "/tokens/verify", dict(fields), change=False)
        if text := body.get("refresh_token"):
            self.due[family["expires_at"]] = lambda chance: self.request(chance, "POST", "/tokens/refresh", {"refresh_token": text})
        for key in [body.get("signing_key") or {}, *(body.get("signing_keys") or [])]:
            for moment in (key.get("activates_at"), key.get("retires_at")):
                if moment:
                    self.due[moment] = lambda chance: chance.choice([self.signing, self.issue, self.lists, self.check_token])(chance)
        sent = step["options"].get("json") or {}
        name = sent.get("user_id") or step["path"].split("/")[2:3][0] if error.get("code") in ("invalid_credentials", "locked") else None
        if name:
            for moment in [error.get("locked_until") or self.now + 900_000, self.now + 300_000]:  # A lock ends, or a failure is forgotten.
                self.due[moment] = lambda chance: self.try_user(chance, name)

    def try_user(self, chance, name):
        if chance.random() < 0.5 and name in self.USERS:
            return self.request(chance, "GET", f"/users/{name}", operator=True, change=False)
        return self.request(chance, "POST", "/authenticate", {"user_id": name, "password": self.guess(chance, name)})

    # Parts of requests

    def request(self, chance, method, path, body=None, operator=False, change=True):
        """With the operator's token where it is needed, most of the time, and, for a change, perhaps with an idempotency key."""
        headers, options = {}, {}
        if operator:
            wrong = [{}, {"Authorization": "Bearer wrong"}, {"Authorization": OPERATOR}, {"Authorization": f"bearer {OPERATOR}"}]
            headers |= chance.choice(wrong) if chance.random() < 0.02 else AUTHORIZED
        if change and method != "GET" and chance.random() < 0.4:
            headers["Idempotency-Key"] = f"k{chance.randint(1, 12)}"
        if body is not None:
            options["json"] = body
            if str(body.get("token")).startswith("@token "):
                options["auth"] = Own(self.tokens)
        options["headers"] = headers
        if change:
            self.sent.append((method, path, options))
        return {"method": method, "path": path, "options": options}

    def spoil(self, chance, body, share=0.18):
        """Now and then one or two fields are wrong or missing, or there is one that nobody knows."""
        while body and chance.random() < share:
            field = chance.choice(list(body))
            if chance.random() < 0.2:
                del body[field]
            elif field in self.WRONG:
                body[field] = chance.choice(self.WRONG[field])
        if chance.random() < 0.05:
            body["more"] = [1, {"b": None}]
        return body

    @staticmethod
    def perhaps(chance, share=0.4, **fields):
        return {name: chance.choice(values) for name, values in fields.items() if chance.random() < share}

    def scopes(self, chance, most=3):
        return [chance.choice(self.SCOPES) for _ in range(chance.randint(1, most))]

    def client_id(self, chance):
        return "nobody" if chance.random() < 0.04 else chance.choice(self.CLIENTS)

    def recent(self, chance, items):
        return chance.choice(items[-6:] if chance.random() < 0.7 else items)

    def broken(self, chance, text):
        """A derived credential that is a little wrong."""
        kind, first, second, secret = text.split(".")
        return chance.choice(["", kind, text + " ", text + ".", text[:-1], text + "=", f"{kind}.{first}.{second}.", f"{kind}.{first}.0{second}.{secret}",
                              f"{kind}.{first}.{int(second) + 1}.{secret}", f"xyz.{first}.{second}.{secret}", f"{kind}.nobody.1.{secret}"])

    def api_key(self, chance):
        if not self.api_keys:
            return "tak.acme.1.x"
        text = self.recent(chance, self.api_keys)
        return self.broken(chance, text) if chance.random() < 0.08 else text

    def refresh_token(self, chance):
        if not self.refresh_tokens:
            return "tar.1.1.x"
        draw = chance.random()
        if draw < 0.75:
            return self.recent(chance, list(self.newest.values()))
        if draw < 0.8:
            # Derived as it should be, but nobody has issued it.
            return refresh_token(chance.randint(1, self.families + 1), chance.choice([0, 9, 50]))
        text = self.recent(chance, self.refresh_tokens)
        return self.broken(chance, text) if draw < 0.86 else text

    def access_token(self, chance):
        """The place of a token among those of each side, see `Own`."""
        if not self.tokens[0] or chance.random() < 0.04:
            return chance.choice(["", ".", "..", "a.b", "a.b.c", "e30.e30.", "\u00fc.a.b", "bnVsbA.e30.AAAA", "eyJhbGciOjV9.e30.AAAA"])
        number = self.recent(chance, range(len(self.tokens[0])))
        defects = ["space", "padded", "cut", "longer", "unsigned", "signature", "claims", "alg", "nameless", *(["kid"] if self.checkpoint >= 5 else [])]
        return f"@token {number} {chance.choice(defects) if chance.random() < 0.12 else 'sound'}"

    def number(self, chance, last):
        if last and chance.random() < 0.75:
            return chance.choice([chance.randint(1, last), last])
        return chance.choice([last + 1, last + 1, 0, "01", "x", "1.0", "-1"])

    # One function for each kind of step

    def clock(self, chance):
        """Mostly to one of the next moments at which something is due, or a millisecond off: no random jump lands there."""
        near = sorted(moment for moment in self.due if moment > self.now + 1)[:5]
        just = sorted(moment for moment in self.due if abs(moment - self.now) <= 1)
        if just and chance.random() < 0.3:
            self.now = just[0] + chance.choice([-1, 0, 1])
        elif near and chance.random() < 0.6:
            moment = chance.choice(near)
            self.now = moment + chance.choice([-1, 0, 0, 1])
            self.next += [self.due[moment]] * 2
        elif chance.random() < 0.1:
            self.now = 1_800_000_000_000 + chance.choice([0, 1000, 3_600_000])
        else:
            self.now += chance.choice([1, 1, 999, 1000, 1000, 60_000, 300_000, 900_000, 3_600_000, 86_400_000])
        return {"clock": {"set_ms": self.now}}

    def client(self, chance):
        name = chance.choice(["Acme", "x" * 200, "\u00fc \"q\""])
        body = {"client_id": self.client_id(chance), "name": name, "scopes": chance.choice([self.SCOPES, self.SCOPES[:4], self.scopes(chance)])}
        return self.request(chance, "POST", "/clients", self.spoil(chance, body), True)

    def key(self, chance):
        body = {"label": chance.choice(["nightly", "x" * 100, " "]), **self.perhaps(chance, 0.3, scopes=[self.scopes(chance)])}
        return self.request(chance, "POST", f"/clients/{self.client_id(chance)}/keys", self.spoil(chance, body), True)

    def key_path(self, chance):
        client = self.client_id(chance)
        return f"/clients/{client}/keys/{self.number(chance, self.made.get(client, 0))}"

    def end_key(self, chance):
        return self.request(chance, "POST", self.key_path(chance) + "/revoke", chance.choice([None, {}, {"a": 1}]), True)

    def check_key(self, chance):
        body = {"key": self.api_key(chance), **self.perhaps(chance, required_scopes=[self.scopes(chance)])}
        return self.request(chance, "POST", "/keys/verify", self.spoil(chance, body), change=False)

    def lists(self, chance):
        path = chance.choice(["/clients", f"/clients/{self.client_id(chance)}/keys", *(["/revocations"] if self.checkpoint >= 4 else []),
                              *(["/signing-keys"] if self.checkpoint >= 5 else []), *(["/users"] if self.checkpoint >= 6 else [])])
        limit, after = chance.choice([None, "1", "2", "3", "200", "0", "201", "x", ""]), chance.choice([None, "NEXT", "NEXT", "NEXT", "!"])
        params = {name: value for name, value in (("limit", limit), ("after", after)) if value is not None}
        step = self.request(chance, "GET", path, operator=True, change=False)
        return {**step, "options": {**step["options"], "params": params}, "list": path}

    def show(self, chance):
        path = self.key_path(chance) if chance.random() < 0.5 else f"/clients/{self.client_id(chance)}"
        return self.request(chance, "GET", path, operator=True, change=False)

    def odd(self, chance):
        public = ["/keys/verify", *(["/tokens", "/tokens/verify"] if self.checkpoint >= 2 else [])]
        path = chance.choice(["/clients", "/clients/acme/keys", "/clients/nobody/keys", *public])
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        method, path, options = chance.choice([("POST", path, {"content": content}), ("POST", path, {"content": content}), ("DELETE", path, {}),
                                               ("PUT", "/clients/acme", {}), ("GET", "/keys/verify", {}), ("GET", "/nothing", {}), ("POST", "/clients/a/b", {})])
        return {"method": method, "path": path, "options": {**options, "headers": AUTHORIZED if chance.random() < 0.8 else {}}}

    def again(self, chance):
        """An earlier change once more: with its key or another one, the members perhaps in another order or with one more."""
        if not self.sent:
            return self.client(chance)
        method, path, options = chance.choice(self.sent[-25:])
        options = {**options, "headers": dict(options["headers"])}
        if "Idempotency-Key" not in options["headers"] or chance.random() < 0.2:
            options["headers"]["Idempotency-Key"] = f"k{chance.randint(1, 12)}"
        if options.get("json") and chance.random() < 0.25:
            body = options["json"]
            options["json"] = {**dict(chance.sample(list(body.items()), len(body))), **self.perhaps(chance, 0.4, extra=[1, 1.0, None])}
        return {"method": method, "path": path, "options": options}

    def issue(self, chance):
        body = {"api_key": self.api_key(chance), **self.perhaps(chance, 0.3, scopes=[self.scopes(chance, 2)]),
                **self.perhaps(chance, subject=self.SUBJECTS, audience=self.AUDIENCES, ttl=[1, 60, 60, 3600, 86_400]),
                **self.perhaps(chance, 0.15, starts_in=[0, 1, 60, 86_400])}
        if self.checkpoint >= 3 and chance.random() < 0.6:
            body["refreshable"] = chance.random() < 0.93
            body |= self.perhaps(chance, 0.4, refresh_ttl=[1, 60, 3600, YEAR_S])
        return self.request(chance, "POST", "/tokens", self.spoil(chance, body))

    def check_token(self, chance):
        body = {"token": self.access_token(chance), **self.perhaps(chance, 0.25, audience=self.AUDIENCES, required_scopes=[self.scopes(chance, 2)],
                                                                   leeway=[0, 1, 60, 300])}
        return self.request(chance, "POST", "/tokens/verify", self.spoil(chance, body), change=False)

    def refresh(self, chance):
        body = {"refresh_token": self.refresh_token(chance), **self.perhaps(chance, 0.3, ttl=[1, 60, 86_400])}
        return self.request(chance, "POST", "/tokens/refresh", self.spoil(chance, body, 0.08))

    def family(self, chance):
        return self.request(chance, "GET", f"/families/{self.number(chance, self.families)}", operator=True, change=False)

    def any_credential(self, chance):
        return getattr(self, chance.choice(["access_token", "access_token", "refresh_token", "api_key"]))(chance)

    def introspect(self, chance):
        body = {"token": self.any_credential(chance)}
        return self.request(chance, "POST", "/introspect", {"token": 5} if chance.random() < 0.03 else body, True, change=False)

    def take_back_twice(self, chance):
        """By client and by subject, at two times. The family shows the first."""
        number = self.recent(chance, list(self.owners))
        client, subject = self.owners[number]
        bodies = [{"client_id": client}, {"subject": subject}]
        chance.shuffle(bodies)
        self.next = [lambda chance: self.request(chance, "GET", f"/families/{number}", operator=True, change=False),
                     lambda chance: self.request(chance, "POST", "/revocations", bodies[1], True), self.clock]
        return self.request(chance, "POST", "/revocations", bodies[0], True)

    def take_back(self, chance):
        if self.owners and chance.random() < 0.25:
            return self.take_back_twice(chance)
        targets = [("token", self.any_credential(chance)), ("token", self.any_credential(chance)), ("client_id", self.client_id(chance)),
                   ("subject", chance.choice(self.SUBJECTS)), ("subject", chance.choice([*self.SUBJECTS, "somebody else"]))]
        body = dict(chance.sample(targets, chance.choice([1] * 12 + [0, 2])))
        return self.request(chance, "POST", "/revocations", self.spoil(chance, {**body, **self.perhaps(chance, reason=["left", "x" * 200])}, 0.08), True)

    def rotate(self, chance):
        body = self.perhaps(chance, 0.7, activate_in=[0, 0, 1, 60, 3600], grace=[0, 1, 60, 3600, 86_400, YEAR_S])
        return self.request(chance, "POST", "/signing-keys", self.spoil(chance, body), True)

    def kid(self, chance):
        return chance.choice([f"k{chance.randint(1, self.signing_keys)}", f"k{chance.randint(1, self.signing_keys)}", f"k{self.signing_keys}",
                              f"k{self.signing_keys + 1}", "k0", "k01", "K1", "1", "k"])

    def retire(self, chance):
        return self.request(chance, "POST", f"/signing-keys/{self.kid(chance)}/retire", chance.choice([None, {}]), True)

    def signing(self, chance):
        if chance.random() < 0.6:
            return self.request(chance, "GET", "/.well-known/jwks.json", change=False)
        return self.request(chance, "GET", f"/signing-keys/{self.kid(chance)}", operator=True, change=False)

    def user_id(self, chance):
        return "nobody" if chance.random() < 0.08 else chance.choice([self.USERS[0], *self.USERS])

    def guess(self, chance, name, right=0.6):
        return self.passwords[name] if name in self.passwords and chance.random() < right else chance.choice([*self.PASSWORDS, "wrong"])

    @staticmethod
    def record(chance, password):
        """A password record made elsewhere, sometimes with a defect."""
        salt, iterations = chance.choice([b"saltsalt", b"s" * 64]), chance.choice([1000, 1500])
        encoded = lambda data: base64.urlsafe_b64encode(data).decode().rstrip("=")  # noqa: E731
        record = {"iterations": iterations, "salt": encoded(salt), "hash": encoded(hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations))}
        if chance.random() < 0.25:
            wrong = {"iterations": [999, 1_000_001, None], "salt": [encoded(b"s" * 7), encoded(b"s" * 65), "", 5], "hash": [encoded(b"h" * 31), "!", None]}
            field = chance.choice(list(record))
            record[field] = chance.choice(wrong[field])
        return record

    def user(self, chance):
        password = chance.choice(self.PASSWORDS)
        body = {"user_id": self.user_id(chance), "password": password}
        if chance.random() < 0.4:
            body["password_hash"] = self.record(chance, password)
            if chance.random() < 0.9:
                del body["password"]
        if chance.random() < 0.08:
            body["user_id"] = chance.choice(["-x", "Ada", "a b", "x" * 65, 5])
        if body.get("password") and chance.random() < 0.05:
            body["password"] = "x" * 7
        return self.request(chance, "POST", "/users", body, True)

    def authenticate(self, chance):
        name = chance.choice(["Not A User", "x" * 64]) if chance.random() < 0.06 else self.user_id(chance)
        # The first name gets most of the wrong ones, so that it is locked at times.
        password = self.guess(chance, name, 0.15 if name == self.USERS[0] else 0.7)
        return self.request(chance, "POST", "/authenticate", self.spoil(chance, {"user_id": name, "password": password}, 0.06))

    def password(self, chance):
        name = self.user_id(chance)
        body = {"current_password": self.guess(chance, name), "new_password": chance.choice(self.PASSWORDS)}
        return self.request(chance, "POST", f"/users/{name}/password", self.spoil(chance, body, 0.1))

    def operate(self, chance):
        path = f"/users/{self.user_id(chance)}"
        draw = chance.random()
        if draw < 0.6:
            return self.request(chance, "GET", path, operator=True, change=False)
        if draw < 0.8:
            return self.request(chance, "POST", f"{path}/unlock", chance.choice([None, {}]), True)
        return self.request(chance, "POST", f"{path}/reset-password", self.spoil(chance, {"password": chance.choice(self.PASSWORDS)}, 0.1), True)

    def policy(self, chance):
        if chance.random() < 0.4:
            return self.request(chance, "GET", "/password-policy", operator=True, change=False)
        body = self.spoil(chance, {"iterations": chance.choice([1000, 1500, 2000])}, 0.2)
        return self.request(chance, "PUT", "/password-policy", body, True)


class Unacknowledged:
    """For the proxy: the platform does not hear that a request is done, so it delivers it again."""

    stall_s = 0

    def decide(self, op, body=b""):
        return "refuse" if op == "q.ack" else None


class Journey(BaseJourney):
    """Uses the versions one after the other and knows what each credential is worth at any time: `verdict` and `usable` say it, and `moments` are
    the times at which it changes by itself."""

    FIRST_THINGS, LATER_THINGS, WORKERS = 1300, 100, 4  # How many the first version makes, and the later ones; how many clients work meanwhile.
    PATIENCE_S = 40

    def __init__(self, server):
        super().__init__(server)
        self.http.headers.update(AUTHORIZED)
        self.time = 0  # The current time of the service: that of the last change.
        self.clients = {}  # id -> as last seen, in the order of creation
        self.keys = {}  # (client, number) -> as last seen
        self.tokens = {}  # jti -> {"text", "claims", "revoked"}
        self.families = {}  # number -> as last seen
        self.revocations = {}  # id -> as seen
        self.signing = [{"kid": "k1", "created_at": 0, "activates_at": 0, "retires_at": None}]
        self.bound = []  # (path, key, body, status, answer)
        self.roles = {}  # version -> {what is special about it: the thing}
        self.lanes = []  # What each client uses meanwhile.
        self.turned = False
        self.users = []  # Made meanwhile, in no particular order.

    # Requests, and what is learned from the answers

    def change(self, path, body=None, key=None, status=201):
        answer = self.ask("POST", path, status, **self.options(body, key))
        self.learn(path, body, key, status, answer)
        return answer

    @staticmethod
    def options(body, key):
        return {**({} if body is None else {"json": body}), **({"headers": {"Idempotency-Key": key}} if key else {})}

    def learn(self, path, body, key, status, answer):
        if key and status < 400:
            self.bound.append((path, key, body, status, copy.deepcopy(answer)))  # What is known of the things themselves changes.
        if shown := answer.get("client"):
            self.clients[shown["client_id"]] = shown
        if shown := answer.get("key"):
            self.keys[shown["client_id"], shown["key_id"]] = shown
            owner = self.clients[shown["client_id"]]
            owner["key_count"] = max(owner["key_count"], shown["key_id"])
        if shown := answer.get("family"):
            self.families[shown["family_id"]] = shown
        if shown := answer.get("revocation"):
            self.revocations[shown["revocation_id"]] = shown
        if "access_token" in answer:
            number = answer["claims"]["jti"]
            expect(number not in self.tokens, "jti", number, "was given twice")
            self.tokens[number] = {"text": answer["access_token"], "claims": answer["claims"], "revoked": False}

    def at(self, time_ms):
        """Set the clock. What is changed next makes it the current time of the service."""
        self.server.clock(set_ms=time_ms)
        self.time = max(self.time, time_ms)

    def new_client(self, name):
        body = {"client_id": name, "name": f"Client {name}", "scopes": SCOPES}
        return self.change("/clients", body, f"new-{name}")["client"]

    def new_key(self, client, label, key=None, **more):
        answer = self.change(f"/clients/{client}/keys", {"label": label, **more}, key)
        number = answer["key"]["key_id"]
        expect(answer["secret"] == api_key(client, number), "secret of key", number)
        return client, number

    def end_key(self, name, key=None):
        shown = self.change("/clients/{}/keys/{}/revoke".format(*name), None, key, 200)["key"]
        expect(shown["revoked_at"] is not None, "a revoked key without a time")

    def new_token(self, name, key=None, **more):
        """The number of a new access token. With `refreshable` the family is that of its claims."""
        return self.change("/tokens", {"api_key": api_key(*name), **more}, key)["claims"]["jti"]

    def new_family(self, name, key=None, **more):
        number = self.new_token(name, key, refreshable=True, **more)
        return self.tokens[number]["claims"]["family_id"]

    def newest(self, family):
        return refresh_token(family, self.families[family]["generation"])

    def refresh(self, family, key=None):
        generation = self.families[family]["generation"]
        answer = self.change("/tokens/refresh", {"refresh_token": self.newest(family)}, key)
        expect(answer["family"]["generation"] == generation + 1, "generation of", answer["family"])
        expect(answer["refresh_token"] == self.newest(family), "refresh token of family", family)
        return answer["claims"]["jti"]

    def cannot_refresh(self, text, code):
        answer = self.ask("POST", "/tokens/refresh", 401, json={"refresh_token": text})
        expect(answer["error"]["code"] == code, "a refresh token gets", answer, "instead of", code)

    def steal(self, family):
        """Present a refresh token that has been used."""
        self.cannot_refresh(refresh_token(family, self.families[family]["generation"] - 1), "refresh_token_reused")
        self.end_family(family)

    def end_family(self, family):
        shown = self.families[family]
        shown["revoked_at"] = self.time if shown["revoked_at"] is None else shown["revoked_at"]

    def take_back(self, kind, target, key=None):
        """Revoke, and note what that concerns: everything that has been issued by now."""
        text = self.tokens[target]["text"] if kind == "token" else self.newest(target) if kind == "family" else target
        self.change("/revocations", {"token" if kind == "family" else kind: text, "reason": f"{kind} {target}"}, key)
        for number, token in list(self.tokens.items()):
            claims = token["claims"]
            if target == {"token": number, "subject": claims["sub"], "client_id": claims["client_id"]}.get(kind):
                token["revoked"] = True
        for number, family in list(self.families.items()):
            if target == {"family": number, "subject": family["subject"], "client_id": family["client_id"]}.get(kind):
                self.end_family(number)

    # What a credential is worth

    def verdict(self, token):
        """Why an access token is refused at the current time, or None."""
        claims, now, retires = token["claims"], self.time // 1000, self.signing[kid_of(token["text"]) - 1]["retires_at"]
        family = self.families.get(claims.get("family_id"))
        if retires is not None and self.time >= retires:
            return "key_retired"
        if now >= claims["exp"]:
            return "expired"
        if now < claims["nbf"]:
            return "not_yet_valid"
        return "revoked" if token["revoked"] or family and family["revoked_at"] is not None else None

    def usable(self, family):
        shown = self.families[family]
        alive = self.keys[shown["client_id"], shown["key_id"]]["revoked_at"] is None
        return shown["revoked_at"] is None and self.time < shown["expires_at"] and alive

    def active(self):
        """The number of the key that signs at the current time."""
        return max(number for number, key in enumerate(self.signing, 1) if key["activates_at"] <= self.time)

    def moments(self):
        """{time: (tokens, families)} that begin or end by themselves. With a signing key all tokens may."""
        tokens = [number for role in self.roles.values() for number in role.get("tokens", [])]
        families = [number for role in self.roles.values() for number in role.get("families", [])]
        found = {}

        def add(time_ms, some_tokens, some_families):
            if time_ms and self.time < time_ms < self.time + 2 * 86_400_000:
                known = found.setdefault(time_ms, (set(), set()))
                known[0].update(some_tokens)
                known[1].update(some_families)

        for number in tokens:
            add(self.tokens[number]["claims"]["nbf"] * 1000, [number], [])
            add(self.tokens[number]["claims"]["exp"] * 1000, [number], [])
        for number in families:
            add(self.families[number]["expires_at"], [], [number])
        for key in self.signing:
            add(key["activates_at"], tokens, [])
            add(key["retires_at"], tokens, families)
        return sorted(found.items())

    # What clients do with a version

    def use(self, version):
        self.version = version
        first = not self.clients
        self.at((self.time or self.server.clock(advance_ms=0)) + 1000)
        a, b = f"v{version}-a", f"v{version}-b"
        self.new_client(a)
        self.new_client(b)
        role = self.roles[version] = {"client": b}
        role["good"] = self.new_key(a, "good", f"{a}-good")
        role["narrow"] = self.new_key(a, "narrow", scopes=SCOPES[:1])
        role["ended"] = self.new_key(a, "ended")
        role["ends"] = self.new_key(a, "ends", f"{a}-ends")
        role["b"] = self.new_key(b, "b")
        if version >= 2:
            self.use_tokens(version, role)
        if version >= 3:
            self.use_families(version, role)
        self.end_key(role["ended"], f"{a}-end")
        if version >= 4:
            self.use_revocations(version, role)
        if version >= 5:
            self.use_signing_keys()
        self.many(version, self.FIRST_THINGS if first else self.LATER_THINGS)
        self.lanes = [self.new_lane(version, number) for number in range(self.WORKERS)]
        self.at(self.time + 2000)
        self.new_key(a, "last")
        # As the service shows it now.
        self.clients = {client["client_id"]: client for client in pages(self.get, "/clients", "clients")}
        for number in role.get("families", []):
            self.families[number] = self.get(f"/families/{number}")["family"]
        self.leave_unacknowledged(role)

    def get(self, path, params=None):
        return self.ask("GET", path, params=params)

    def leave_unacknowledged(self, role):
        """The last requests of a version are answered, but it dies before the platform hears that they are done. So they are delivered again, to
        whoever serves then. They carry no key of their own."""
        self.server.attach().faults = Unacknowledged()
        for number in range(4):
            self.new_key(role["client"], f"delivered again {number}")
        if self.version >= 3:
            self.refresh(role["goes on"])
        if self.version >= 4:
            self.take_back("subject", "nobody")
        self.server.kill()

    def settle(self):
        """Wait until the platform has delivered again what the old instances left. A lease lasts 30 s of the platform's clock."""
        self.at(self.time + 60_000)
        states, end = "unknown", time.time() + 30
        while time.time() < end:
            try:
                states = self.request_states()
            except (OSError, ValueError):  # Half written.
                continue
            if states != "unknown" and set(states) <= {"Acked", "Dlq"}:
                return  # The refused acknowledgements can have used up the attempts of a request. Then it does not come again either.
            time.sleep(0.3)
        raise AssertionError(f"after 30 s there are still requests that nobody has settled: {states}")

    def request_states(self):
        """How many requests are in each state. A program can have queues of its own, whose messages have no `reply_to`."""
        groups = json.loads((self.server.app / ".ferrite/state/world.json").read_text())["groups"]
        queues = [engine["Queue"] for name, group in groups.items() if group["kind"] == "queue" and not name.startswith("__")
                  for engine in group["engines"].values()]
        found = [message["state"] for queue in queues for message in queue["msgs"] if b'"reply_to"' in base64.b64decode(message["payload"])]
        return dict(Counter(state if isinstance(state, str) else json.dumps(state) for state in found))

    def use_tokens(self, version, role):
        good, leaver = role["good"], f"leaver {version}"
        fields = {"plain": {}, "for one": {"audience": "billing", "scopes": SCOPES[:2], "ttl": 86_400}, "over": {"ttl": 1}, "short": {"ttl": 600},
                  "begins": {"starts_in": 3600}, "leaver": {"subject": leaver, "ttl": 86_400}, "single": {"ttl": 86_400}}
        for name, more in fields.items():
            role[name] = self.new_token(good, f"v{version}-{name}" if len(name) % 2 else None, **more)
        role["of an ended key"] = self.new_token(role["ended"], ttl=86_400)
        role["of b"] = self.new_token(role["b"], subject="somebody", ttl=86_400)
        role["tokens"] = [role[name] for name in (*fields, "of an ended key", "of b")]

    def use_families(self, version, role):
        good, names = role["good"], ("goes on", "stolen", "copied", "single family")
        for name in names:
            role[name] = self.new_family(good, f"v{version}-{name}", ttl=86_400)
            role[f"{name}, first"] = next(reversed(self.tokens))
            self.refresh(role[name], f"v{version}-{name}-1")
        self.refresh(role["goes on"])
        self.steal(role["stolen"])
        role["keyless"] = self.new_family(role["ended"])
        role["ends soon"] = self.new_family(good, refresh_ttl=600)
        role["family of leaver"] = self.new_family(good, subject=f"leaver {version}")
        role["family of b"] = self.new_family(role["b"])
        role["families"] = [role[name] for name in (*names, "keyless", "ends soon", "family of leaver", "family of b")]
        role["tokens"] += [role[f"{name}, first"] for name in names]

    def use_revocations(self, version, role):
        good, gone = role["good"], f"gone {version}"
        client = f"v{version}-c"
        self.new_client(client)
        key = self.new_key(client, "c")
        before = [self.new_token(good, ttl=86_400), self.new_token(good, subject=gone), self.new_token(key)]
        families = [self.new_family(good), self.new_family(good, subject=gone), self.new_family(key)]
        self.take_back("token", before[0], f"v{version}-back")
        self.take_back("family", families[0])
        self.take_back("subject", gone)
        self.take_back("client_id", client)
        # What is issued after a revocation is not concerned.
        role["tokens"] += [*before, self.new_token(good, subject=gone, ttl=86_400), self.new_token(key, ttl=86_400)]
        role["families"] += [*families, self.new_family(good, subject=gone), self.new_family(key)]
        # Many of each kind, and for one subject again and again.
        often = f"often {version}"
        for number in range(70):
            token = self.new_token(good, subject=often, ttl=86_400)
            role["tokens"] += [token] if number % 23 == 0 else []
            self.take_back("subject", often)
        singles = [self.new_token(good) for _ in range(70)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda number: self.take_back("token", number), singles))
            list(pool.map(lambda number: self.take_back("subject", f"absent {number}"), range(120)))

    def rotate(self, activate_in, grace):
        """Make the next signing key, and foretell its times and those of the one before."""
        activates = self.time + activate_in * 1000
        shown = self.change("/signing-keys", {"activate_in": activate_in, "grace": grace}, f"key {len(self.signing) + 1}")["signing_key"]
        self.signing[-1]["retires_at"] = activates + grace * 1000
        self.signing.append({"kid": f"k{len(self.signing) + 1}", "created_at": self.time, "activates_at": activates, "retires_at": None})
        has(shown, self.signing[-1], "signing key")

    def use_signing_keys(self):
        """Leave many keys that are retired, the first one retiring, with all tokens from before, and one that is pending. (A later version finds the
        pending one, or that it has become active.)"""
        if self.signing[-1]["activates_at"] <= self.time:
            self.rotate(0, 40_000)
            for _ in range(68):
                self.rotate(0, 0)
            self.new_token(self.roles[self.version]["good"])
            self.rotate(2000, 30_000)

    def many(self, version, count):
        clients = [self.new_client(f"v{version}-many-{number}")["client_id"] for number in range(max(4, count // 10))]
        keys = [self.new_key(client, "one of many") for client in clients]

        def one(number):
            # A quarter belongs to one client.
            name, key = keys[0 if number < count // 4 else number % len(keys)], f"v{version}-many-{number}" if number % 4 == 0 else None
            if version == 1 or number % 4 == 1:
                self.new_key(name[0], f"key {number}", key)
            elif version == 2 or number % 4 == 2:
                self.new_token(name, key, subject=f"person {number % 100}", ttl=86_400)
            else:
                self.new_family(name, key, subject=f"person {number % 100}")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, range(count)))

    def new_lane(self, version, number):
        client = f"v{version}-lane-{number}"
        self.new_client(client)
        name = self.new_key(client, "lane")
        lane = {"name": name, "client": client, "tokens": [], "ended": [], "last": None, "family": None, "turn": 0}
        gone = self.new_key(client, "gone")
        self.end_key(gone)
        lane["ended"].append(("/keys/verify", {"key": api_key(*gone)}))
        if version >= 2:
            lane["tokens"].append(self.new_token(name, ttl=86_400))
        if version >= 3:
            lane["family"] = self.new_family(name)
        return lane

    # While instances end, or two versions serve side by side

    def first_request(self):
        return "GET", "/clients/" + next(iter(self.clients))

    def meanwhile(self, number, before):
        lane = self.lanes[number % self.WORKERS]
        steps = [self.lane_key, self.lane_check, self.lane_end_key, self.lane_check_ended]
        if before >= 2:
            steps += [self.lane_token, self.lane_check]
        if before >= 3:
            steps += [self.lane_refresh, self.lane_refresh_without_key, self.lane_check_ended, self.lane_theft]
        if before >= 4:
            steps += [self.lane_take_back, self.lane_check_ended]
        if before >= 5 and number % self.WORKERS == 0:
            steps += [self.lane_turn_key]
        if number % self.WORKERS == self.WORKERS - 1:
            # One client already uses what is new.
            new = {2: self.lane_new_tokens, 3: self.lane_new_families, 4: self.lane_new_revocations, 5: self.lane_new_signing_key, 6: self.lane_new_users}
            steps = [step for step in steps for step in (step, new[self.version])]
        lane["turn"] += 1
        steps[lane["turn"] % len(steps)](lane, f"{lane['client']}-{lane['turn']}")

    def insist(self, method, path, status, body=None, key=None, repeat=True):
        """Ask until there is an answer. A change without a key is sent once: None if it got no answer."""
        end = time.time() + self.PATIENCE_S
        while True:
            try:
                response = self.http.request(method, path, **self.options(body, key))
                code, facts = response.status_code, response.text
            except httpx.TransportError as error:
                code, facts = 599, repr(error)
            if code < 500:
                expect(code == status, method, path, body, "gives", code, facts)
                answer = response.json()
                if key:
                    self.learn(path, body, key, status, answer)
                return answer
            if not repeat:
                return None
            expect(time.time() < end, method, path, f"got no answer for {self.PATIENCE_S} s:", code, facts)
            time.sleep(0.1)

    def lane_key(self, lane, text):
        answer = self.insist("POST", f"/clients/{lane['client']}/keys", 201, {"label": text}, text)
        lane["last"] = lane["client"], answer["key"]["key_id"]
        self.expect_good("/keys/verify", {"key": answer["secret"]})

    def lane_end_key(self, lane, text):
        """Revoke the key made last. Whoever is asked from then on refuses it."""
        if lane["last"]:
            self.insist("POST", "/clients/{}/keys/{}/revoke".format(*lane["last"]), 200, None, text)
            self.expect_ended(lane, "/keys/verify", {"key": api_key(*lane["last"])})
            lane["last"] = None

    def expect_good(self, path, body):
        answer = self.insist("POST", path, 200, body)
        expect(answer["valid"], path, "refuses what is good:", answer)

    def expect_ended(self, lane, path, body, times=3):
        lane["ended"].append((path, body))
        for _ in range(times):
            answer = self.insist("POST", path, 200, body)
            expect(not answer["valid"] and answer["reason"] == "revoked", path, "accepts what was revoked:", answer)

    def lane_check(self, lane, text):
        if lane["tokens"]:
            body = {"token": self.tokens[lane["tokens"][-1]]["text"]}
            # Version 1 has no tokens, so an instance of it answers with a 404, and rightly.
            answer = self.seek("POST", "/tokens/verify", 200, body) if self.version == 2 else self.insist("POST", "/tokens/verify", 200, body)
            expect(answer["valid"], "a good token is refused:", answer)
        self.expect_good("/keys/verify", {"key": api_key(*lane["name"])})

    def lane_check_ended(self, lane, text):
        for path, body in lane["ended"][:1] + lane["ended"][1:][-2:]:
            answer = self.insist("POST", path, 200, body)
            expect(answer.get("reason") in ("revoked", "key_retired"), path, "accepts what was revoked:", answer)

    def lane_token(self, lane, text):
        active = self.active()
        answer = self.insist("POST", "/tokens", 201, {"api_key": api_key(*lane["name"]), "subject": text, "ttl": 86_400}, text)
        expect(kid_of(answer["access_token"]) >= active, "a token of key", kid_of(answer["access_token"]), "when", active, "was in force")
        lane["tokens"].append(answer["claims"]["jti"])
        self.expect_good("/tokens/verify", {"token": answer["access_token"]})

    def lane_refresh(self, lane, text):
        """If the answer gets lost, the same request is sent again, and that is no theft."""
        family = lane["family"]
        answer = self.insist("POST", "/tokens/refresh", 201, {"refresh_token": self.newest(family)}, text)
        expect(answer["refresh_token"] == self.newest(family), "refresh token of family", family)
        lane["tokens"].append(answer["claims"]["jti"])

    def lane_refresh_without_key(self, lane, text):
        """Sent once. The platform may deliver it twice all the same, and that is no theft either."""
        family = lane["family"]
        path, body = "/tokens/refresh", {"refresh_token": self.newest(family)}
        answer = self.insist("POST", path, 201, body, repeat=False)
        if answer:
            self.learn(path, body, None, 201, answer)
            lane["tokens"].append(answer["claims"]["jti"])
            return
        # Nobody can know whether it has happened. The family is left alone.
        del self.families[family]
        for token in [token for token in list(self.tokens.values()) if token["claims"].get("family_id") == family]:
            del self.tokens[token["claims"]["jti"]]
        lane["tokens"] = [number for number in lane["tokens"] if number in self.tokens]
        lane["family"] = self.lane_family(lane, text)[0]

    def lane_family(self, lane, text):
        answer = self.insist("POST", "/tokens", 201, {"api_key": api_key(*lane["name"]), "refreshable": True, "ttl": 86_400}, f"{text}-family")
        return answer["family"]["family_id"], answer["access_token"]

    def lane_theft(self, lane, text):
        family, token = self.lane_family(lane, text)
        old = self.newest(family)
        self.insist("POST", "/tokens/refresh", 201, {"refresh_token": old}, text)
        self.cannot("refresh_token_reused", old)
        self.cannot("refresh_token_revoked", self.newest(family))
        shown = self.families[family] = self.insist("GET", f"/families/{family}", 200)["family"]
        expect(shown["revoked_at"] is not None, "a stolen family is shown as good")
        self.expect_ended(lane, "/tokens/verify", {"token": token})

    def cannot(self, code, text):
        answer = self.insist("POST", "/tokens/refresh", 401, {"refresh_token": text})
        expect(answer["error"]["code"] == code, "a refresh token gets", answer, "instead of", code)

    def lane_take_back(self, lane, text):
        """By token and by subject. The subject of a lane's tokens is their own text."""
        api = {"api_key": api_key(*lane["name"]), "ttl": 86_400}
        for kind in ("token", "subject"):
            subject = f"{text} {kind}"
            victim = self.insist("POST", "/tokens", 201, {**api, "subject": subject}, subject)
            body = {kind: victim["access_token"] if kind == "token" else subject}
            self.insist("POST", "/revocations", 201, body, subject)
            self.tokens[victim["claims"]["jti"]]["revoked"] = True
            self.expect_ended(lane, "/tokens/verify", {"token": victim["access_token"]})
            later = self.insist("POST", "/tokens", 201, {**api, "subject": subject}, f"{subject} again")
            self.expect_good("/tokens/verify", {"token": later["access_token"]})

    def lane_turn_key(self, lane, text):
        """Once: the pending key becomes due, and the one after it is made. Both programs have to sign with the right one."""
        if self.turned:
            return
        self.turned = True
        self.server.clock(set_ms=self.signing[-1]["activates_at"])
        answer = self.insist("POST", "/signing-keys", 201, {"activate_in": 0, "grace": 50_000}, text)["signing_key"]
        self.time = answer["created_at"]
        self.signing[-1]["retires_at"] = answer["activates_at"] + 50_000_000
        self.signing.append({name: answer[name] for name in self.signing[0]})
        self.lane_token(lane, f"{text}-token")

    # What is new, while the old version may still answer. It does not know the paths, or ignores a new member. What the new one has confirmed holds.

    def seek(self, method, path, status, body=None, member=None):
        """Ask until the new version answers."""
        end = time.time() + self.PATIENCE_S
        while time.time() < end:
            try:
                response = self.http.request(method, path, **self.options(body, None))
            except httpx.TransportError:
                continue
            answer = response.json() if response.status_code < 500 else {}
            if response.status_code == status and (member is None or member in answer):
                return answer
            unknown = response.status_code >= 500 or answer.get("error", {}).get("code") in ("not_found", "method_not_allowed")
            expect(unknown or response.status_code == status, method, path, body, "gives", response.status_code, response.text)
            time.sleep(0.05)
        raise AssertionError(f"{method} {path} got no answer of the new version for {self.PATIENCE_S} s")

    def lane_new_tokens(self, lane, text):
        body = {"api_key": api_key(*lane["name"]), "ttl": 86_400}
        answer = self.seek("POST", "/tokens", 201, body)
        self.learn("/tokens", body, None, 201, answer)
        lane["tokens"].append(answer["claims"]["jti"])
        shown = self.seek("POST", "/tokens/verify", 200, {"token": answer["access_token"]})
        expect(shown["valid"], "a new token gives", shown)

    def lane_new_families(self, lane, text):
        body = {"api_key": api_key(*lane["name"]), "refreshable": True, "ttl": 86_400, "subject": text}
        answer = self.seek("POST", "/tokens", 201, body, "family")
        self.learn("/tokens", body, None, 201, answer)
        family = answer["family"]["family_id"]
        has(self.seek("GET", f"/families/{family}", 200)["family"], {"subject": text, "generation": 1}, "a new family")

    def lane_new_revocations(self, lane, text):
        """The old version knows tokens. If it went on answering, it would accept what the new one has revoked."""
        body = {"api_key": api_key(*lane["name"]), "ttl": 86_400, "subject": f"{text} new"}
        token = self.insist("POST", "/tokens", 201, body, f"{text} new")
        answer = self.seek("POST", "/revocations", 201, {"subject": body["subject"]})
        self.learn("/revocations", None, None, 201, answer)
        self.tokens[token["claims"]["jti"]]["revoked"] = True
        self.expect_ended(lane, "/tokens/verify", {"token": token["access_token"]}, times=6)

    def lane_new_signing_key(self, lane, text):
        """Once, and then its tokens. The old version would sign with the key before and refuse the new one."""
        if not self.turned:
            self.turned = True
            answer = self.seek("POST", "/signing-keys", 201, {"activate_in": 0, "grace": 50_000})["signing_key"]
            self.signing[-1]["retires_at"] = answer["activates_at"] + 50_000_000
            self.signing.append({name: answer[name] for name in self.signing[0]})
        self.lane_token(lane, f"{text}-token")

    def lane_new_users(self, lane, text):
        if not self.users:
            self.seek("PUT", "/password-policy", 200, {"iterations": FAST})
        self.users.append(text)
        self.seek("POST", "/users", 201, {"user_id": text, "password": "a good password"})
        self.seek("POST", "/authenticate", 200, {"user_id": text, "password": "a good password"})

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("clients and keys are there", self.check_lists), ("credentials are worth what they were", self.check_credentials)]
        if before >= 3:
            found.append(("families are there", self.check_families))
        if before >= 4:
            found.append(("revocations are there", self.check_revocations))
        if self.version >= 5:
            found.append(("signing keys are there", self.check_signing_keys))
        if self.version == 6:
            found.append(("only new users are there", self.check_users))
        found.append(("keys stay bound", self.check_bound))
        found.append(("numbers and time go on", self.check_going_on))
        if self.version >= 2:
            found.append(("old API keys obtain tokens", self.check_old_keys))
        if before >= 3:
            found.append(("old families are refreshed, and theft is noticed", self.check_refresh))
        found.append(("old credentials can be revoked", self.check_revoking))
        if self.version >= 5 and before < 5:
            found.append(("old tokens end with the first signing key", self.check_first_rotation))
        if self.version >= 2:
            found.append(("what is due happens on time", self.check_due))
        if before >= 5:
            found.append(("signing keys can be replaced and retired", self.check_rotation))
        found.append(("what was delivered again has happened once", self.check_delivered_again))
        found.append(("no secret is stored", self.check_secrets))
        return found

    def check_delivered_again(self):
        """The first checks see it if the second delivery comes at once. By now it has come in any case."""
        self.settle()
        self.check_lists()
        if self.version >= 3:
            self.check_families(more=False)
        if self.version >= 4:
            self.check_revocations()

    def check_lists(self):
        shown = {client["client_id"]: client for client in pages(self.get, "/clients", "clients")}
        expect(list(shown) == list(self.clients), "other clients or another order:", list(shown)[:8])
        has(shown, self.clients, "clients")
        has(self.get(f"/clients/v{min(self.roles)}-a")["client"], shown[f"v{min(self.roles)}-a"], "client")

        def keys(client):
            found = {(client, key["key_id"]): key for key in pages(self.get, f"/clients/{client}/keys", "keys")}
            wanted = {name: key for name, key in self.keys.items() if name[0] == client}
            expect(list(found) == sorted(wanted), "keys of", client, "are", list(found), "instead of", sorted(wanted))
            has(list(found.values()), [wanted[name] for name in sorted(wanted)], f"keys of {client}")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(keys, self.clients))

    def some(self, items):
        """About 150 of many, among them the last."""
        items = list(items)
        return items[:: max(1, len(items) // 120)] + items[-30:]

    def check_credentials(self):
        self.check_api_keys()
        self.check_tokens()

    def check_api_keys(self):
        special = [role[name] for role in self.roles.values() for name in ("good", "narrow", "ended", "ends", "b")]
        for name in special + self.some(self.keys):
            shown = self.keys[name]
            answer = self.ask("POST", "/keys/verify", json={"key": api_key(*name)})
            facts = {member: shown[member] for member in ("client_id", "key_id", "scopes")}
            wanted = {"valid": True, **facts} if shown["revoked_at"] is None else {"valid": False, "reason": "revoked"}
            expect(answer == wanted, "key", name, "gives", answer, "instead of", wanted)
            if self.version >= 4:
                self.check_introspection(api_key(*name), {"token_type": "api_key", **facts} if answer["valid"] else None)
        narrow = self.ask("POST", "/keys/verify", json={"key": api_key(*special[1]), "required_scopes": SCOPES})
        expect(narrow == {"valid": False, "reason": "insufficient_scope", "missing": SCOPES[1:]}, "the narrow key gives", narrow)

    def check_introspection(self, text, facts):
        answer = self.ask("POST", "/introspect", json={"token": text})
        wanted = {"active": False} if facts is None else {"active": True, **facts}
        expect(answer == wanted, "introspection gives", answer, "instead of", wanted)

    def check_tokens(self, more=True):
        special = [number for role in self.roles.values() for number in role.get("tokens", [])]
        for number in special + (self.some(self.tokens) if more else []):
            self.check_token(self.tokens[number])

    def check_token(self, token):
        reason, claims = self.verdict(token), token["claims"]
        answer = self.ask("POST", "/tokens/verify", json={"token": token["text"]})
        wanted = {"valid": False, "reason": reason} if reason else {"valid": True, "claims": claims}
        expect(answer == wanted, "token", claims, "gives", answer, "instead of", wanted)
        if self.version >= 4:
            facts = {"token_type": "access_token", "client_id": claims["client_id"], "subject": claims["sub"], "audience": claims.get("aud"),
                     "scopes": claims["scope"].split(" "), "jti": claims["jti"], "issued_at": claims["iat"] * 1000, "starts_at": claims["nbf"] * 1000,
                     "expires_at": claims["exp"] * 1000, "family_id": claims.get("family_id")}
            self.check_introspection(token["text"], None if reason else facts)

    def check_families(self, more=True):
        special = [number for role in self.roles.values() for number in role.get("families", [])]
        for number in special + (self.some(self.families) if more else []):
            self.check_family(number)

    def check_family(self, number):
        shown = self.families[number]
        has(self.get(f"/families/{number}")["family"], shown, f"family {number}")
        if self.version >= 4:
            names = ("client_id", "subject", "audience", "scopes", "family_id", "generation", "expires_at")
            facts = {"token_type": "refresh_token", **{name: shown[name] for name in names}}
            self.check_introspection(self.newest(number), facts if self.usable(number) else None)
            if shown["generation"] > 1:
                self.check_introspection(refresh_token(number, 1), None)

    def check_revocations(self):
        shown = pages(self.get, "/revocations", "revocations")
        expect([item["revocation_id"] for item in shown] == sorted(self.revocations), "revocations are", [item["revocation_id"] for item in shown])
        has(shown, [self.revocations[number] for number in sorted(self.revocations)], "revocations")

    def check_signing_keys(self):
        def status(number, key):
            if key["retires_at"] is not None and self.time >= key["retires_at"]:
                return "retired"
            return "active" if number == self.active() else "retiring" if number < self.active() else "pending"

        wanted = [{**key, "status": status(number, key)} for number, key in enumerate(self.signing, 1)]
        shown = pages(self.get, "/signing-keys", "signing_keys")
        has(shown, wanted, "signing keys")
        public = [(key["kid"], key["public_key"]) for key in shown if key["status"] != "retired"]
        found = [(key["kid"], key["x"]) for key in self.get("/.well-known/jwks.json")["keys"]]
        expect(found == public, "the key set has", found, "instead of", public)

    def check_users(self):
        """None but those that were made while the old version still ran."""
        found = [user["user_id"] for user in pages(self.get, "/users", "users")]
        expect(found == self.users, "users are", found, "instead of", self.users)
        policy = self.get("/password-policy")["password_policy"]
        expect(policy == {"iterations": FAST if self.users else 600_000}, "the password policy is", policy)

    def check_bound(self):
        for path, key, body, status, answer in self.some(self.bound):
            again = self.http.post(path, **self.options(body, key))
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, key, "gives", again.status_code, again.text)
            if not path.startswith("/tokens"):
                other = self.http.post(path, **self.options({**(body or {}), "more": 1}, key))
                expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        self.check_lists()

    def check_going_on(self):
        """The platform's clock starts anew with each start, so it shows an earlier time than the service has reached."""
        client = f"v{max(self.roles)}-a"
        last = self.clients[client]["key_count"]
        with ThreadPoolExecutor(8) as pool:
            made = list(pool.map(lambda number: self.new_key(client, f"new {number}"), range(20)))
        expect(sorted(number for _, number in made) == list(range(last + 1, last + 21)), "keys after", last, "are", made)
        times = {self.keys[name]["created_at"] for name in made}
        expect(times == {self.time}, "the current time is", times, "instead of", self.time)
        if self.version >= 3:
            newest = max(self.families, default=0)
            family = self.new_family(self.roles[max(self.roles)]["good"])
            # Families of which the clients heard nothing have numbers, too.
            expect(family == newest + 1 or self.version > 3 and family > newest and self.lanes_lost(newest, family), "family", family, "after", newest)
        if self.version >= 4:
            newest = max(self.revocations, default=0)
            self.take_back("subject", "nobody")
            expect(max(self.revocations) == newest + 1, "revocation", max(self.revocations), "after", newest)

    def lanes_lost(self, newest, family):
        """The numbers in between are of families that were left alone because an answer got lost."""
        return all(self.http.get(f"/families/{number}").status_code == 200 for number in range(newest + 1, family))

    def check_old_keys(self):
        for role in self.roles.values():
            for name in ("good", "narrow", "b"):
                token = self.tokens[self.new_token(role[name])]
                has(token["claims"], {"client_id": role[name][0], "scope": " ".join(self.keys[role[name]]["scopes"])}, "claims")
                self.check_token(token)
            answer = self.ask("POST", "/tokens", 401, json={"api_key": api_key(*role["ended"])})
            expect(answer["error"]["code"] == "invalid_key", "a revoked key gets", answer)
        if self.version >= 3:
            family = self.new_family(self.roles[min(self.roles)]["good"])
            self.refresh(family)

    def check_refresh(self):
        for role in [role for role in self.roles.values() if "families" in role]:
            self.check_token(self.tokens[self.refresh(role["goes on"])])
            self.cannot_refresh(self.newest(role["stolen"]), "refresh_token_revoked")
            self.cannot_refresh(refresh_token(role["stolen"], 1), "refresh_token_reused")
            self.cannot_refresh(self.newest(role["keyless"]), "invalid_key")
            self.steal(role["copied"])
            self.cannot_refresh(self.newest(role["copied"]), "refresh_token_revoked")
        self.check_families(more=False)
        self.check_tokens(more=False)

    def check_revoking(self):
        for role in self.roles.values():
            self.end_key(role["ends"])
            if self.version >= 4:
                for kind, name in (("token", "single"), ("family", "single family"), ("subject", "leaver"), ("client_id", "client")):
                    if name in role:
                        self.take_back(kind, self.tokens[role[name]]["claims"]["sub"] if kind == "subject" else role[name])
                if "leaver" in role:
                    subject = self.tokens[role["leaver"]]["claims"]["sub"]
                    self.check_token(self.tokens[self.new_token(role["good"], subject=subject)])
                    self.check_token(self.tokens[self.new_token(role["b"])])
        self.check_credentials()
        if self.version >= 3:
            self.check_families()

    def check_first_rotation(self):
        """Tokens from before are checked against the first key, and its end is due in `check_due`."""
        self.rotate(100, 1000)
        self.check_signing_keys()
        self.check_tokens(more=False)

    def check_due(self):
        """Everything that begins or ends by itself, one millisecond before and at the moment."""
        some = self.roles[max(self.roles)]["good"]
        for moment, (tokens, families) in self.moments():
            for now in (moment - 1, moment):
                self.at(now)
                for number in tokens:
                    self.check_token(self.tokens[number])
                for number in families:
                    self.check_family(number)
                if self.version >= 5:
                    self.check_signing_keys()
                    self.check_signature(self.new_token(some))
        self.new_key(some[0], "now")  # The time of a read does not last, that of a change does.
        for role in [role for role in self.roles.values() if "families" in role]:
            self.cannot_refresh(self.newest(role["ends soon"]), "refresh_token_expired")

    def check_signature(self, number):
        token = self.tokens[number]
        expect(kid_of(token["text"]) == self.active(), "signed by key", kid_of(token["text"]), "instead of", self.active())
        self.check_token(token)

    def check_rotation(self):
        some = self.roles[max(self.roles)]["good"]
        old, number = self.new_token(some), self.active()
        self.rotate(0, 1000)
        self.check_signature(self.new_token(some))
        self.check_token(self.tokens[old])
        self.change(f"/signing-keys/k{number}/retire", None, None, 200)
        self.signing[number - 1]["retires_at"] = self.time
        self.check_token(self.tokens[old])
        self.check_signing_keys()
        self.check_signature(self.refresh(self.roles[max(self.roles)]["goes on"]))

    def check_secrets(self):
        """Those that every version has issued."""
        secrets = [ROOT, OPERATOR, *(api_key(*name) for name in self.keys), *(token["text"] for token in self.tokens.values())]
        secrets += [refresh_token(number, generation) for number, shown in self.families.items() for generation in range(1, shown["generation"] + 1)]
        expect_no_secret(self.server, next(iter(self.clients)), [text.rsplit(".", 1)[-1] for text in secrets])
