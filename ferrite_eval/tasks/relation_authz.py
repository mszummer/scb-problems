"""relation_authz for the evaluation harness: which answers a mix of requests may get, and what has to survive an upgrade.

An answer of this service depends on many tuples, and others change them meanwhile. So `Load` keeps for each tuple when each of its changes was sent and
when it was answered: at some moment in between the change took effect. An answer is right if there is ONE moment between its own sending and its
answer, and one choice for the changes under way at that moment, that explains all of it.
"""

import itertools
import json
import random
import re
import threading
import time
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor

import httpx
from task import PATIENCE_S, WRONG, Unknown, expect, has
from task import Journey as BaseJourney
from task import Load as BaseLoad

CLOCK = "/__forge/clock"  # As Server.clock, but over a connection that is open already.
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,200}")
# How the kinds of requests are called in the specification.
KINDS = {
    "check": "`POST /check`",
    "grant": "`POST /tuples`",
    "revoke": "`DELETE /tuples`",
    "lend": "`POST /tuples` for a user or a group, a check, `DELETE /tuples` of the same tuple and a check; counted as one",
    "list": "`GET /tuples` with `object`, the first page",
    "move": "`POST /tuples` for one group and `DELETE /tuples` for another, for the same user; counted as one",
    "ban": "four changes that take a user out by `subtract`, and a check; counted as one",
    "past": "`POST /check` or `GET /tuples` with `at`",
    "objects": "`GET /objects`, the first page",
    "subjects": "`GET /subjects`, the first page",
    "of_subject": "`GET /tuples` with `subject`",
    "expand": "`POST /expand`",
}
# Subject sets come with checkpoint 2. Checkpoint 1 must not speak of groups.
EARLY_KINDS = {"lend": (2, "`POST /tuples`, a check, `DELETE /tuples` of the same tuple and a check; counted as one")}


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


def named(triple):
    return dict(zip(("object", "relation", "subject"), triple))


def triple_of(shown):
    return shown["object"], shown["relation"], shown["subject"]


class Track:
    """One tuple over time. Its changes come one after the other, so change k leads from states[k - 1] to states[k]. A state is None for no tuple, or
    (`created_at` or None if it is not known, the earliest it can be)."""

    def __init__(self, triple):
        self.triple = triple
        self.lock = threading.RLock()
        self.states = [None]
        self.sent, self.answered = [], []  # Of change k at place k - 1. A change without an answer can still happen at any time.
        self.retired = False  # The outcome of the last change is unknown, so nothing is changed any more.

    def begin(self, state):
        self.states.append(state)
        self.answered.append(float("inf"))
        self.sent.append(time.perf_counter())

    def possible(self, moment, least=0):
        """The numbers of the states it can be in at a moment."""
        last = bisect_right(self.sent, moment)
        first = last - 1 if last and self.answered[last - 1] >= moment else last
        return [number for number in range(first, last + 1) if number >= least]

    def shows(self, number, shown):
        """Whether state `number` looks like this: None, or the `created_at` of the tuple."""
        state = self.states[number]
        if state is None or shown is None:
            return state is None and shown is None
        created_at, earliest = state
        return shown == created_at if created_at is not None else shown >= earliest


class Load(BaseLoad):
    MIX = {
        1: {"check": 55, "grant": 18, "revoke": 9, "lend": 6, "list": 12},
        2: {"check": 54, "grant": 15, "revoke": 8, "lend": 6, "list": 8, "move": 9},
        4: {"check": 52, "grant": 14, "revoke": 8, "lend": 5, "list": 7, "move": 8, "ban": 6},
        5: {"check": 44, "past": 10, "grant": 13, "revoke": 7, "lend": 5, "list": 7, "move": 8, "ban": 6},
        6: {"check": 38, "past": 7, "grant": 12, "revoke": 6, "lend": 5, "list": 5, "move": 7, "ban": 5, "objects": 6, "subjects": 3,
            "of_subject": 3, "expand": 3},
    }
    # In bad times two more kinds, which are no use of the service but find answers that are put together from two moments: somebody who moves on
    # all the time and has a right (or has none) at every moment, and the question whether that is so.
    BAD_TIMES = {"walk": 12, "watch": 30}
    # Tuples. Every write is a commit of its own, so more would take minutes.
    SIZES = {"small": 150, "large": 3000}
    # A check looks at the twelve teams of a department: the more reads, the more can happen between the first and the last one.
    DOCS, USERS, DEPARTMENTS, TEAMS, FOLDERS = 120, 900, 4, 48, 8
    HOT = 3  # In bad times most requests are about so many documents and users, so that they really get in each other's way.
    GUESTS, GUEST_TEAM = ("user:g0", "user:g1"), "team:guests#member"  # They are in no department.
    WALKERS = 2

    def setup(self):
        self.tracks = {}  # (object, relation, subject) -> Track, for all tuples that change
        self.by_object, self.by_subject = {}, {}  # The same by object and by subject
        self.live = {}  # The tracks that are there, as far as is known
        self.fixed = {}  # The tuples that never change -> created_at
        self.readings = []  # (judge, sent, answered, what was asked, what was shown)
        self.replays = []  # (method, options, status, answer) of changes with a key
        self.past = []  # (method, path, options, answer) of answers with a token
        self.late = []  # What has to be so after `refuse`: (triple, whether it is there)
        self.namespaces = {}
        self.walks = [threading.Lock() for _ in range(self.WALKERS + 1)]  # The last one is for `audit_race` alone.
        for body in self.definitions():
            shown = self.tell("POST", "/namespaces", 201, json=body, headers=self.keyed())["namespace"]
            has(shown, body, "namespace")
            self.namespaces[body["name"]] = shown
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(self.fix, self.skeleton()))

    # What is stored. A user sees a document if the department of the document has a team that the user is in, or by a tuple of their own.

    def definitions(self):
        stage, users = self.checkpoint, ["user"]
        if stage == 1:
            return [{"name": "doc", "relations": [{"name": "owner", "subjects": users}, {"name": "viewer", "subjects": users}]}]
        both = ["user", "team#member"]
        team = {"name": "team", "relations": [{"name": "member", "subjects": both}]}
        if stage == 2:
            return [team, {"name": "doc", "relations": [{"name": "owner", "subjects": users}, {"name": "viewer", "subjects": both}]}]
        above = {"relation": "viewer", "from": "parent"}
        folder = {"name": "folder", "relations": [
            {"name": "parent", "subjects": ["folder"]}, {"name": "viewer", "subjects": both, "rewrite": {"union": [{"tuples": True}, above]}}]}
        rewrite = {"union": [{"tuples": True}, {"relation": "owner"}, above]}
        relations = [{"name": "parent", "subjects": ["folder"]}, {"name": "owner", "subjects": users}]
        if stage >= 4:
            relations.append({"name": "banned", "subjects": both})
            rewrite = {"exclusion": {"base": rewrite, "subtract": {"relation": "banned"}}}
        return [team, folder, {"name": "doc", "relations": [*relations, {"name": "viewer", "subjects": both, "rewrite": rewrite}]}]

    def skeleton(self):
        if self.checkpoint == 1:
            return []
        fixed = [(f"team:d{team % self.DEPARTMENTS}", "member", f"team:t{team}#member") for team in range(self.TEAMS)]
        fixed += [("team:guests", "member", user) for user in self.GUESTS]
        if self.checkpoint == 2:
            return fixed + [(f"doc:{doc}", "viewer", f"team:d{doc % self.DEPARTMENTS}#member") for doc in range(self.DOCS)]
        fixed += [(f"folder:r{number}", "viewer", f"team:d{number}#member") for number in range(self.DEPARTMENTS)]
        fixed += [(f"folder:f{number}", "parent", f"folder:r{number % self.DEPARTMENTS}") for number in range(self.FOLDERS)]
        return fixed + [(f"doc:{doc}", "parent", f"folder:f{doc % self.FOLDERS}") for doc in range(self.DOCS)]

    def fix(self, triple):
        shown = self.tell("POST", "/tuples", 201, json=named(triple), headers=self.keyed())["tuple"]
        has(shown, named(triple), "tuple")
        self.fixed[triple] = shown["created_at"]

    def size(self):
        return len(self.live)

    def fill_one(self, chance):
        while True:
            track = self.any_track(chance)
            with track.lock:
                if track.states[-1] is None:
                    self.change(track, True, chance)
                    return

    # Requests

    def keyed(self):
        return {"Idempotency-Key": self.key()}

    def answer(self, method, path, status, **options):
        """As in the harness, but `POST /check` and `POST /expand` only read, so with patience they are sent again like every `GET`."""
        end = time.time() + PATIENCE_S
        while True:
            try:
                return super().answer(method, path, status, **options)
            except Unknown as error:
                if path not in ("/check", "/expand"):
                    raise
                if time.time() > end:
                    with self.lock:
                        self.gave_up += 1
                    raise ValueError(f"no answer for {PATIENCE_S} s, at last {error}") from error
            time.sleep(0.1)

    def tell(self, method, path, status, **options):
        """As `answer`. From checkpoint 5 on, an answer without a token is wrong."""
        body = self.answer(method, path, status, **options)
        if self.checkpoint >= 5:
            expect(TOKEN.fullmatch(body["token"]), "token", body["token"])
        return body

    def track(self, *triple):
        with self.lock:
            if triple not in self.tracks:
                self.tracks[triple] = track = Track(triple)
                self.by_object.setdefault(triple[0], []).append(track)
                self.by_subject.setdefault(triple[2], []).append(track)
            return self.tracks[triple]

    def some(self, chance, count):
        hot = self.patient and chance.random() < 0.7
        return chance.randrange(self.HOT if hot else count)

    def any_track(self, chance):
        """A tuple that can be changed: the user is viewer or owner of a document, banned from it, or in a team."""
        while True:
            user = f"user:u{self.some(chance, self.USERS)}"
            relations = {"viewer": 60, "owner": 20} | ({"member": 20} if self.checkpoint >= 2 else {})
            relations |= {"banned": 5} if self.checkpoint >= 4 else {}
            [relation] = chance.choices(list(relations), list(relations.values()))
            place = f"team:t{self.some(chance, self.TEAMS)}" if relation == "member" else f"doc:{self.some(chance, self.DOCS)}"
            track = self.track(place, relation, user)
            if not track.retired:
                return track

    def change(self, track, is_grant, chance, keyed=None):
        """Write or delete the tuple; its lock is held, or that of the walker it belongs to. What the answer has to be is known, because nobody
        else changes this tuple."""
        before = track.states[-1]
        # In bad times some clients do without a key.
        keyed = not (self.patient and chance.random() < 0.2) if keyed is None else keyed
        options = {"json": named(track.triple)} if is_grant else {"params": named(track.triple)}
        if keyed:
            options["headers"] = self.keyed()
        earliest = 0
        if is_grant and self.patient:
            # So each time it is written the tuple has another `created_at`, by which it is known again.
            earliest = self.http.post(CLOCK, json={"advance_ms": 1}).json()["now_ms"]
        method, status = ("POST", 201 if before is None else 200) if is_grant else ("DELETE", 404 if before is None else 200)
        changes = is_grant == (before is None)
        if changes:
            track.begin((None, earliest) if is_grant else None)
        try:
            answer = self.tell_404(method, options) if status == 404 else self.tell(method, "/tuples", status, **options)
            shown = answer.get("tuple" if is_grant else "deleted")
            if status != 404:
                has(shown, named(track.triple), "tuple")
                if before is not None:
                    expect(shown["created_at"] == before[0], "created_at of", track.triple, "is", shown["created_at"], "instead of", before[0])
                else:
                    expect(shown["created_at"] >= earliest, track.triple, "is from before it was written")
        except (Unknown, *WRONG):
            track.retired = True
            raise
        if changes:
            track.answered[-1] = time.perf_counter()
            if is_grant:
                track.states[-1] = shown["created_at"], earliest
            with self.lock:
                if not is_grant:
                    self.live.pop(track, None)
                elif track.triple[2].startswith(("user:u", "team:")):
                    # Those of the walkers are changed by nobody else.
                    self.live[track] = True
        if status != 404:
            if keyed and chance.random() < 0.15:
                self.replays.append((method, options, status, answer))
            if self.checkpoint >= 5 and changes and chance.random() < 0.3:
                self.past.append((track, len(track.states) - 1, answer["token"]))
        return answer

    def tell_404(self, method, options):
        answer = self.answer(method, "/tuples", 404, **options)
        expect(answer["error"]["code"] == "tuple_not_found", answer)
        return answer

    def read(self, judge, asked, method, path, least=None, since=None, **options):
        """Ask, and judge the answer by what is known now. It is judged again in the end, when more is known. `least` has the number of the
        state that a tuple has to have reached, and `since` the start of the time in which the moment may be."""
        sent = time.perf_counter()
        shown = self.tell(method, path, 200, **options)
        reading = (judge, since or sent, time.perf_counter(), least or {}, asked, shown)
        self.readings.append(reading)
        expect(judge(*reading[1:]), "no moment explains", path, asked, shown)
        return shown

    # The kinds of requests

    def grant(self, chance):
        track = self.any_track(chance)
        with track.lock:
            self.refrain(track)
            self.change(track, True, chance)

    def revoke(self, chance):
        with self.lock:
            track = chance.choice(list(self.live))
        if self.patient and chance.random() < 0.7:
            track = self.any_track(chance)
        with track.lock:
            self.refrain(track)
            self.change(track, False, chance)

    @staticmethod
    def refrain(track):
        """Somebody's change of this tuple was not answered while we waited: whatever we get could be right."""
        if track.retired:
            raise Unknown(track.triple)

    def lend(self, chance):
        """A right that is given, taken back at once and never comes back: for a user, or for a group."""
        track = self.any_track(chance)
        if self.checkpoint >= 2 and chance.random() < 0.4:
            track = self.track(f"doc:{self.some(chance, self.DOCS)}", "viewer", self.GUEST_TEAM)
        with track.lock:
            self.refrain(track)
            place, relation, user = track.triple
            for is_there in (True, False):
                self.change(track, is_there, chance)
                self.ask_check(place, relation, chance.choice(self.GUESTS) if user == self.GUEST_TEAM else user)

    def move(self, chance):
        """A user goes from one team to another, often of the same department. They get the new one before they lose the old one, so whoever sees
        them in neither has put the answer together from two moments."""
        user = f"user:u{self.some(chance, self.USERS)}"
        old = self.some(chance, self.TEAMS)
        new = (old + self.DEPARTMENTS * chance.choice([1, 1, 2]) + (chance.random() < 0.2)) % self.TEAMS
        # In a fixed order, or two of these could wait for each other.
        first, second = (self.track(f"team:t{number}", "member", user) for number in sorted((old, new)))
        with first.lock, second.lock:
            self.refrain(first)
            self.refrain(second)
            old, new = (first, second) if first.states[-1] is not None else (second, first)
            self.change(new, True, chance)
            self.change(old, False, chance)

    def ban(self, chance):
        """A user is banned from a document before they become its owner, and is no owner any more before the ban ends."""
        doc, user = f"doc:{self.some(chance, self.DOCS)}", f"user:u{self.some(chance, self.USERS)}"
        banned, owner = self.track(doc, "banned", user), self.track(doc, "owner", user)
        with banned.lock, owner.lock:
            self.refrain(banned)
            self.refrain(owner)
            self.change(banned, True, chance)
            self.change(owner, True, chance)
            self.ask_check(doc, "viewer", user)
            self.change(owner, False, chance)
            self.change(banned, False, chance)

    def check(self, chance):
        doc, user = self.some(chance, self.DOCS), f"user:u{self.some(chance, self.USERS)}"
        if chance.random() < 0.5 and not self.patient:
            # A user who has something to do with the document.
            with self.lock:
                place, _, user = chance.choice(list(self.live)).triple
            kind, number = place.split(":")
            doc = int(number) if kind == "doc" else int(number[1:]) % self.DEPARTMENTS + self.DEPARTMENTS * chance.randrange(9)
        self.ask_check(f"doc:{doc}", "owner" if chance.random() < 0.15 else "viewer", user, chance)

    def ask_check(self, place, relation, user, chance=None):
        body, least, since = named((place, relation, user)), None, None
        if self.checkpoint >= 5 and chance and self.past and chance.random() < 0.3:
            # The answer may be from a state of long ago, but not from before the one with this token.
            track, number, body["at_least"] = chance.choice(self.past[-20:])
            least, since = {track: number}, track.sent[number - 1]
        self.read(self.judge_check, (place, relation, user), "POST", "/check", least, since, json=body)

    def list(self, chance):
        doc = f"doc:{self.some(chance, self.DOCS)}"
        self.read(self.judge_list, (doc, None, 100), "GET", "/tuples", params={"object": doc, "limit": 100})

    def of_subject(self, chance):
        user = f"user:u{self.some(chance, self.USERS)}"
        self.read(self.judge_list, (None, user, 50), "GET", "/tuples", params={"subject": user})

    def past_state(self, track, number, token):
        """In the state right after a change, the tuple is as that change has left it, whatever has happened since."""
        shown = self.tell("GET", "/tuples", 200, params={**{k: v for k, v in named(track.triple).items() if k != "subject"}, "at": token, "limit": 200})
        found = [entry["created_at"] for entry in shown["tuples"] if entry["subject"] == track.triple[2]]
        if shown["next"] is None or found:
            expect(track.shows(number, found[0] if found else None), "the state of", token, "has", track.triple, found)
        if track.triple[1] != "viewer":  # Only the tuple itself gives these.
            body, is_there = {**named(track.triple), "at": token}, track.states[number] is not None
            expect(self.tell("POST", "/check", 200, json=body)["allowed"] == is_there, "check of", body, "was not", is_there)

    def past_answer(self, reading):
        """A question about the state of an earlier answer gets the same answer, however much has changed."""
        _, _, _, _, asked, shown = reading
        answer = self.tell("POST", "/check", 200, json={**named(asked), "at": shown["token"]})
        expect(answer["allowed"] == shown["allowed"], "at", shown["token"], asked, "was", shown["allowed"])

    def old_checks(self):
        return [reading for reading in self.readings[-2000:] if reading[0] == self.judge_check]

    def past_one(self, chance):
        checks = self.old_checks()
        if checks and (chance.random() < 0.5 or not self.past):
            self.past_answer(chance.choice(checks))
        elif self.past:
            self.past_state(*chance.choice(self.past))

    def objects(self, chance):
        user = f"user:u{self.some(chance, self.USERS)}"
        params = {"namespace": "doc", "relation": "viewer", "subject": user, "limit": 20}
        self.read(self.judge_objects, (user, 20), "GET", "/objects", params=params)

    def subjects(self, chance):
        doc = f"doc:{self.some(chance, self.DOCS)}"
        params = {"object": doc, "relation": "viewer", "type": "user", "limit": 50}
        self.read(self.judge_subjects, (doc, 50), "GET", "/subjects", params=params)

    def expand(self, chance):
        doc = f"doc:{self.some(chance, self.DOCS)}"
        self.read(self.judge_tree, (doc,), "POST", "/expand", json={"object": doc, "relation": "viewer"})

    def draw(self, count):
        if self.patient:
            self.MIX = {stage: {**mix, **self.BAD_TIMES} for stage, mix in type(self).MIX.items()}
        return super().draw(count)

    def seats(self, number):
        """The tuples of a walker, of whom one is there at every moment: the teams of a department, or both relations to a document."""
        user = f"user:w{number}"
        if self.checkpoint == 1:
            return [self.track(f"doc:{number}", relation, user) for relation in ("owner", "viewer")]
        return [self.track(f"team:t{team}", "member", user) for team in range(number, self.TEAMS, self.DEPARTMENTS)]

    def walk(self, chance, number=None, is_ban=None):
        """Somebody goes from seat to seat and has the next one before they leave the last one. Or somebody is banned while they are the owner."""
        number = chance.randrange(self.WALKERS) if number is None else number
        is_ban = self.checkpoint >= 4 and chance.random() < 0.4 if is_ban is None else is_ban
        with self.walks[number]:
            if is_ban:
                banned, owner = (self.track(f"doc:{number}", relation, f"user:b{number}") for relation in ("banned", "owner"))
                for track, is_there in ((banned, True), (owner, True), (owner, False), (banned, False)) * 2:
                    self.refrain(track)
                    self.change(track, is_there, chance, keyed=True)
                return
            seats = [track for track in self.seats(number) if not track.retired]
            taken = [track for track in seats if track.states[-1] is not None] or [chance.choice(seats)]
            for seat in chance.sample([track for track in seats if track not in taken], min(4, len(seats) - 1)):
                self.change(seat, True, chance, keyed=True)
                self.change(taken.pop(), False, chance, keyed=True)
                taken.append(seat)

    def watch(self, chance, number=None, is_ban=None):
        number = chance.randrange(self.WALKERS) if number is None else number
        is_ban = self.checkpoint >= 4 and chance.random() < 0.4 if is_ban is None else is_ban
        if self.checkpoint == 1:
            self.read(self.judge_list, (f"doc:{number}", None, 200), "GET", "/tuples", params={"object": f"doc:{number}", "limit": 200})
        elif is_ban:
            self.ask_check(f"doc:{number}", "viewer", f"user:b{number}")
        else:
            self.ask_check(f"doc:{number + self.DEPARTMENTS * chance.randrange(9)}", "viewer", f"user:w{number}")

    def send(self, request):
        # `past` is also the name of what it asks about.
        kind, chance = request
        return super().send(("past_one" if kind == "past" else kind, chance))

    # Judging. Each of these says whether one moment explains an answer.

    @staticmethod
    def moments(tracks, sent, answered):
        """Enough to look at: whatever is possible at another moment is possible at one of these too."""
        return [sent, *(start for track in tracks for start in track.sent if sent < start <= answered)]

    def own_tracks(self, doc, user):
        found = {relation: self.tracks.get((doc, relation, user)) for relation in ("viewer", "owner", "banned")}
        if user in self.GUESTS:
            found["viewer"] = self.tracks.get((doc, "viewer", self.GUEST_TEAM))
        return {relation: track for relation, track in found.items() if track}

    def team_tracks(self, department, user):
        teams = range(department, self.TEAMS, self.DEPARTMENTS)
        found = [self.tracks.get((f"team:t{team}", "member", user)) for team in teams]
        return [track for track in found if track]

    def outcomes(self, own, moment, least):
        """What a check of `viewer` can say at a moment, for somebody in a team of the department and for somebody in none: two sets."""
        choices = [[(relation, track.states[number] is not None) for number in track.possible(moment, least.get(track, 0))]
                   for relation, track in own.items()]
        with_team, without = set(), set()
        for choice in itertools.product(*choices):
            has_it = dict(choice)
            by_tuple = has_it.get("viewer", False) or self.checkpoint >= 3 and has_it.get("owner", False)
            is_free = not has_it.get("banned", False)
            with_team.add(is_free)
            without.add(by_tuple and is_free)
        return with_team, without

    @staticmethod
    def memberships(teams, moment, least):
        """Whether somebody can be in one of these teams at a moment: a set of booleans."""
        choices = [[track.states[number] is not None for number in track.possible(moment, least.get(track, 0))] for track in teams]
        return {any(choice) for choice in itertools.product(*choices)}

    def judge_check(self, sent, answered, least, asked, shown):
        place, relation, user = asked
        kind, number = place.split(":")
        if kind == "team" or relation != "viewer":
            track = self.tracks.get(asked)
            tracks = [track] if track else []
            return any(shown["allowed"] in self.memberships(tracks, moment, least) for moment in self.moments(tracks, sent, answered))
        own = self.own_tracks(place, user)
        teams = self.team_tracks(int(number) % self.DEPARTMENTS, user) if self.checkpoint >= 2 else []
        # A state of at_least may also be known by a tuple that has nothing to do with this.
        for moment in self.moments([*own.values(), *teams], sent, answered):
            with_team, without = self.outcomes(own, moment, least)
            if any(shown["allowed"] in (with_team if member else without) for member in self.memberships(teams, moment, least)):
                return True
        return False

    def judge_list(self, sent, answered, least, asked, shown):
        place, user, limit = asked
        tuples = {triple_of(entry): entry["created_at"] for entry in shown["tuples"]}
        order = [triple_of(entry) for entry in shown["tuples"]]
        expect(order == sorted(tuples), "order or doubles in the list of", asked)
        expect(len(order) == limit or len(order) < limit and shown["next"] is None, len(order), "tuples and a next page")
        tracks = list((self.by_object if place else self.by_subject).get(place or user, []))
        fixed = {triple: at for triple, at in self.fixed.items() if triple[0] == place}
        strange = set(tuples) - set(fixed) - {track.triple for track in tracks}
        expect(not strange, "nobody has written", list(strange)[:3])
        end = order[-1] if shown["next"] else None
        expect(all(tuples.get(triple) == at for triple, at in fixed.items() if end is None or triple <= end), "a tuple that never changes is missing")
        tracks = [track for track in tracks if end is None or track.triple <= end]
        return any(all(any(track.shows(number, tuples.get(track.triple)) for number in track.possible(moment)) for track in tracks)
                   for moment in self.moments(tracks, sent, answered))

    def judge_objects(self, sent, answered, least, asked, shown):
        user, limit = asked
        own = {f"doc:{doc}": self.own_tracks(f"doc:{doc}", user) for doc in range(self.DOCS)}
        teams = {department: self.team_tracks(department, user) for department in range(self.DEPARTMENTS)}
        tracks = [*itertools.chain(*teams.values()), *(track for tracks in own.values() for track in tracks.values())]
        objects, end = shown["objects"], shown["objects"][-1] if shown["next"] else None
        expect(objects == sorted(set(objects)) and set(objects) <= set(own), "objects", objects)
        expect(len(objects) == limit or shown["next"] is None, len(objects), "objects and a next page")
        for moment in self.moments(tracks, sent, answered):
            for members in itertools.product(*(self.memberships(teams[number], moment, least) for number in teams)):
                if all((doc in objects) in self.outcomes(own[doc], moment, least)[0 if members[int(doc[4:]) % self.DEPARTMENTS] else 1]
                       for doc in own if end is None or doc <= end):
                    return True
        return False

    def judge_subjects(self, sent, answered, least, asked, shown):
        doc, limit = asked
        teams = range(int(doc[4:]) % self.DEPARTMENTS, self.TEAMS, self.DEPARTMENTS)
        tracks = [track for place in (doc, *(f"team:t{team}" for team in teams)) for track in self.by_object.get(place, [])]
        users, listed = {track.triple[2] for track in tracks} - {self.GUEST_TEAM} | set(self.GUESTS), shown["subjects"]
        expect(listed == sorted(set(listed)) and set(listed) <= users, "subjects", listed[:5])
        expect(len(listed) == limit or shown["next"] is None, len(listed), "subjects and a next page")
        if shown["next"]:
            users = {user for user in users if user <= listed[-1]}
        about = {user: (self.own_tracks(doc, user), self.team_tracks(teams[0], user)) for user in users}

        def fits(user, moment):
            own, in_teams = about[user]
            outcomes = self.outcomes(own, moment, least)
            return any((user in listed) in outcomes[0 if member else 1] for member in self.memberships(in_teams, moment, least))

        return any(all(fits(user, moment) for user in users) for moment in self.moments(tracks, sent, answered))

    def judge_tree(self, sent, answered, least, asked, shown):
        [doc] = asked
        number, tree = int(doc[4:]), shown["tree"]
        base = tree["expression"]["exclusion"]["base"]["union"]
        lists = {"viewer": base[0]["tuples"], "owner": base[1]["expression"]["tuples"],
                 "banned": tree["expression"]["exclusion"]["subtract"]["expression"]["tuples"]}
        above = {"relation": "viewer", "from": "parent"}
        department = {"tuples": [f"team:d{number % self.DEPARTMENTS}#member"]}
        top = {"set": f"folder:r{number % self.DEPARTMENTS}#viewer", "expression": {"union": [department, {**above, "sets": []}]}}
        folder = {"set": f"folder:f{number % self.FOLDERS}#viewer", "expression": {"union": [{"tuples": []}, {**above, "sets": [top]}]}}
        wanted = {"set": f"{doc}#viewer", "expression": {"exclusion": {
            "base": {"union": [{"tuples": lists["viewer"]},
                               {"relation": "owner", "set": f"{doc}#owner", "expression": {"tuples": lists["owner"]}},
                               {**above, "sets": [folder]}]},
            "subtract": {"relation": "banned", "set": f"{doc}#banned", "expression": {"tuples": lists["banned"]}}}}}
        expect(tree == wanted, "tree", tree, "instead of", wanted)
        expect(all(names == sorted(set(names)) for names in lists.values()), "order of the names", lists)
        tracks = list(self.by_object.get(doc, []))
        known = {track.triple for track in tracks}
        expect(all((doc, relation, name) in known for relation, names in lists.items() for name in names), "nobody has written these", lists)
        return any(all(any((track.states[state] is not None) == (track.triple[2] in lists[track.triple[1]]) for state in track.possible(moment))
                       for track in tracks)
                   for moment in self.moments(tracks, sent, answered))

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """A request whose answer has to stand when it is delivered again after somebody has changed what it depended on: a refusal, or a success
        that no key recognises and that was undone since. Says whether the answer was as it had to be; without an answer nothing is known."""
        self.ask("/namespaces", {"limit": 1})  # Wait until the service is back.
        scenes = self.scenes(number)
        # With more kinds than one run has rounds, the next seed goes on where it is needed.
        kind = list(scenes)[(number + (self.seed - 1) * (len(scenes) // 2)) % len(scenes)]
        before, (method, path, options), status, after, question, wanted = scenes[kind]
        for step in before:
            self.step(step)
        about_to_refuse()
        try:
            # With a key only sometimes: a key is bound only by a success.
            response = self.http.request(method, path, **options, headers=self.keyed() if number % 3 == 0 else {})
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code == status, kind, "got", response.status_code, response.text)
        for step in after:
            self.step(step)
        with self.lock:
            self.late.append((kind, question, wanted))
        return True

    def step(self, step):
        """What comes before or after such a request, with a key of its own: (method, path, options, status)."""
        if callable(step):
            return step()
        method, path, options, status = step
        return self.answer(method, path, status, **options, headers=self.keyed())

    def scenes(self, number):
        """{kind: (what comes before, the request, its status, what comes after, a question, its answer)}"""
        stage, name = self.checkpoint, f"late_{number}"
        doc, late, other = (f"doc:late-{number}", "owner", "user:late"), (f"{name}:x", "owner", "user:late"), (f"{name}:x", "viewer", "user:late")
        owner, viewer = {"name": "owner", "subjects": ["user"]}, {"name": "viewer", "subjects": ["user"]}

        def write(triple, status=201, base="", **more):
            return "POST", f"{base}/tuples", {"json": {**named(triple), **more}}, status

        def remove(triple, status=200):
            return "DELETE", "/tuples", {"params": named(triple)}, status

        def create(*relations, called=name, base=""):
            return "POST", f"{base}/namespaces", {"json": {"name": called, "relations": list(relations)}}, 201

        def redefine(*relations, called=name, status=200):
            return "PUT", f"/namespaces/{called}", {"json": {"relations": list(relations)}}, status

        def is_there(triple, base=""):
            def look():
                allowed = self.answer("POST", f"{base}/check", 200, json=named(triple))["allowed"]
                listed = triple in [triple_of(entry) for entry in self.ask(f"{base}/tuples", {"object": triple[0]})["tuples"]]
                expect(allowed == listed, "the check and the list of", triple, "differ")
                return listed
            return look

        def relations_of():
            return [relation["name"] for relation in self.ask(f"/namespaces/{name}")["namespace"]["relations"]]

        found = {
            "early grant": ([], write(late)[:3], 404, [create(owner)], is_there(late), False),
            "early removal": ([], remove(doc)[:3], 404, [write(doc)], is_there(doc), True),
            "withdrawn grant": ([], write(doc)[:3], 201, [remove(doc)], is_there(doc), False),
            "removal undone": ([write(doc)], remove(doc)[:3], 200, [write(doc)], is_there(doc), True),
        }
        if stage >= 7:
            lock = (f"doc:lock-{number}", "owner", "user:late")
            batch = {"preconditions": [{"exists": {"object": lock[0]}}], "writes": [{"op": "write", **named(doc)}]}
            found["batch too early"] = [], ("POST", "/tuples/batch", {"json": batch}), 409, [write(lock)], is_there(doc), False
        if stage >= 9:
            def condition():
                return ["condition" in entry for entry in self.ask("/tuples", {"object": doc[0]})["tuples"]]

            limited = write(doc, condition={"expression": "hour < 9"})[:3]
            found["condition undone"] = [], limited, 201, [write(doc, 200)], condition, [False]
        if stage >= 11:
            robot = (f"{name}:x", "viewer", "robot:late")
            circle = f"circle_{number}"
            banned = {"name": "banned", "subjects": [f"{circle}#member"]}
            without = {**viewer, "rewrite": {"exclusion": {"base": {"tuples": True}, "subtract": {"relation": "banned"}}}}

            def exists():
                return name in [namespace["name"] for namespace in pages(self.ask, "/namespaces", "namespaces")]

            found |= {
                "relation too early": ([create(owner)], write(other)[:3], 404, [redefine(owner, viewer)], is_there(other), False),
                "subject too early": ([create(viewer)], write(robot)[:3], 409, [redefine({**viewer, "subjects": ["user", "robot"]})], is_there(robot), False),
                "definition in conflict": ([create(owner, viewer), write(other)], redefine(owner)[:3], 409, [remove(other)], relations_of, ["owner", "viewer"]),
                "circle": ([create({"name": "member", "subjects": ["user", f"{name}#viewer"]}, called=circle)], create(banned, without)[:3], 409,
                           [redefine({"name": "member", "subjects": ["user"]}, called=circle)], exists, False),
                "definition undone": ([create(owner)], redefine(owner, viewer)[:3], 200, [redefine(viewer)], relations_of, ["viewer"]),
            }
        if stage >= 13:
            lock = (f"doc:lock-{number}", "owner", "user:late")
            batch = {"preconditions": [{"absent": {"object": lock[0]}}], "writes": [{"op": "write", **named(doc)}]}

            def lock_for_a_second():
                now = self.http.post(CLOCK, json={"advance_ms": 1}).json()["now_ms"]
                self.step(write(lock, expires_at=now + 1000))

            def wait():
                self.http.post(CLOCK, json={"advance_ms": 1000})
                expect(self.ask("/tuples", {"object": lock[0]})["tuples"] == [], "a tuple is there after its end")

            found["batch before a lapse"] = [lock_for_a_second], ("POST", "/tuples/batch", {"json": batch}), 409, [wait], is_there(doc), False
        if stage >= 14:
            base = f"/tenants/{name}"

            def limits(**wanted):
                return "PUT", f"{base}/limits", {"json": wanted}, 200

            full = [create(owner, called="doc", base=base), limits(max_tuples=0)]
            found["grant over the limit"] = full, write(doc, base=base)[:3], 409, [limits()], is_there(doc, base), False
            found["limits undone"] = ([], limits(max_tuples=5)[:3], 200, [limits(max_tuples=9)],
                                      lambda: self.ask(f"{base}/limits")["limits"], {"max_tuples": 9})
        if stage >= 15:
            def decisions(place):
                return lambda: len(self.ask("/decisions", {"object": place})["decisions"])

            found["decision never given"] = ([], ("POST", "/check", {"json": {**named(late), "log": True}}), 404, [create(owner)], decisions(late[0]), 0)
            found["decision twice"] = [], ("POST", "/check", {"json": {**named(doc), "log": True}}), 200, [write(doc)], decisions(doc[0]), 1
        return found

    def audit_refusals(self):
        wrong = {}
        for kind, question, wanted in self.late:
            if question() != wanted:
                wrong[kind] = wrong.get(kind, 0) + 1
        expect(not wrong, "answered requests took effect later, of", len(self.late), "in all:", wrong)

    # When it is quiet

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def audits(self):
        self.stored = None
        found = [("every confirmed tuple is there, and nothing else", self.audit_tuples),
                 ("every answer was true at one moment", self.audit_moments),
                 ("checks agree with the tuples", self.audit_checks),
                 ("repeated requests get the same answer and change nothing", self.audit_replays)]
        if self.checkpoint >= 5:
            found.append(("earlier states are as they were", self.audit_past))
        if self.checkpoint >= 6:
            found.append(("all lists agree with the tuples", self.audit_lists))
        # The last one, because it changes something.
        found.append(("nobody who moves on is seen nowhere", self.audit_race))
        return found

    def audit_race(self):
        """An answer from two moments shows only if two changes fit in between its reads. While everything is disturbed that is rare. So here one
        client does nothing but move, as fast as it can, and one does nothing but ask: with more of them, changes would wait for an instance."""
        asked, wrong = 0, []
        for is_ban in (False, True) if self.checkpoint >= 4 else (False,):
            end = time.time() + 5

            def repeat(kind, seed, is_ban=is_ban, end=end):
                chance, found = random.Random(seed), []
                while time.time() < end:
                    try:
                        # Somebody of whom nothing is unknown from the bad times.
                        kind(chance, self.WALKERS, is_ban)
                        found.append(None)
                    except Unknown:
                        break  # An answer before was wrong, which has been noted, so nobody knows what is there.
                    except WRONG as error:
                        found.append(f"{type(error).__name__}: {error}"[:300])
                return found

            with ThreadPoolExecutor(2) as pool:
                walker, watcher = pool.submit(repeat, self.walk, 0), pool.submit(repeat, self.watch, 1)
            answers = watcher.result()
            asked += len(answers)
            wrong += [outcome for outcome in answers + walker.result() if outcome]
        expect(not wrong, f"{len(wrong)} of {asked} answers are wrong, such as", *wrong[:2])

    def all_tuples(self):
        shown = pages(self.ask, "/tuples", "tuples")
        tuples = {triple_of(entry): entry["created_at"] for entry in shown}
        expect([triple_of(entry) for entry in shown] == sorted(tuples), "the list of all tuples has doubles or another order")
        return tuples

    def audit_tuples(self):
        self.stored = stored = self.all_tuples()
        lost = [triple for triple, at in self.fixed.items() if stored.get(triple) != at]
        wrong = []
        for triple, track in list(self.tracks.items()):
            last = len(track.states) - 1
            # A change without an answer has happened or not.
            numbers = [last - 1, last] if track.retired and last else [last]
            if not any(track.shows(number, stored.get(triple)) for number in numbers):
                wrong.append((triple, stored.get(triple), track.states[-1]))
        strange = [triple for triple in stored if triple not in self.fixed and triple not in self.tracks]
        expect(not lost and not wrong and not strange, f"{len(lost)} fixed tuples are lost, {len(wrong)} tuples are not as confirmed (tuple, stored, "
               f"confirmed): {wrong[:3]}, {len(strange)} were never written: {strange[:3]}")
        has(pages(self.ask, "/namespaces", "namespaces"), [self.namespaces[name] for name in sorted(self.namespaces)], "namespaces")

    def audit_moments(self):
        """What was seen of a single tuple says more precisely when it changed. Then everything is judged once more."""
        for _ in range(2):
            for judge, sent, answered, least, asked, shown in self.readings:
                if judge == self.judge_list:
                    tuples = {triple_of(entry): entry["created_at"] for entry in shown["tuples"]}
                    tracks = (self.by_object if asked[0] else self.by_subject).get(asked[0] or asked[1], [])
                    end = max(tuples) if shown["next"] else None
                    for track in tracks:
                        if end is None or track.triple <= end:
                            self.narrow(track, sent, answered, lambda state, t=track: t.shows(state, tuples.get(t.triple)))
                elif judge == self.judge_check and not least and asked[1] != "viewer" and asked in self.tracks:
                    track = self.tracks[asked]
                    self.narrow(track, sent, answered, lambda state, t=track: (t.states[state] is not None) == shown["allowed"])
        wrong = [reading for reading in self.readings if not reading[0](*reading[1:])]
        expect(not wrong, f"{len(wrong)} of {len(self.readings)} answers fit no moment, such as", *[(r[4], r[5]) for r in wrong[:2]])

    def narrow(self, track, sent, answered, fits):
        numbers = {number for moment in self.moments([track], sent, answered) for number in track.possible(moment) if fits(number)}
        expect(numbers, track.triple, "was seen as it was at no moment, or in an earlier state after a later one")
        first, last = min(numbers), max(numbers)
        if first:
            track.answered[first - 1] = min(track.answered[first - 1], answered)
        if last < len(track.sent):
            track.sent[last] = max(track.sent[last], sent)
        expect(all(a <= b for a, b in zip(track.sent, track.answered)), track.triple, "was seen in an earlier state after a later one")

    def viewers(self):
        """{document: users who see it}, from the stored tuples alone."""
        expect(self.stored is not None, "the tuples could not be read")
        members, viewers, banned = {}, {}, set()
        for place, relation, user in self.stored:
            if user == self.GUEST_TEAM:
                viewers.setdefault(place, set()).update(self.GUESTS)
            if not user.startswith("user:") or place == "team:guests":
                continue
            if relation == "member":
                members.setdefault(int(place[6:]) % self.DEPARTMENTS, set()).add(user)
            elif relation == "banned":
                banned.add((place, user))
            elif relation == "viewer" or self.checkpoint >= 3:
                viewers.setdefault(place, set()).add(user)
        result = {}
        for number in range(self.DOCS):
            doc = f"doc:{number}"
            found = viewers.get(doc, set()) | members.get(number % self.DEPARTMENTS, set())
            result[doc] = {user for user in found if (doc, user) not in banned}
        return result

    def audit_checks(self):
        viewers = self.viewers()
        # All that were changed often, and some others.
        users = [f"user:u{number}" for number in range(self.HOT)]
        pairs = [(f"doc:{doc}", user) for doc in range(self.HOT) for user in users]
        changed = [track.triple for track in self.tracks.values() if len(track.states) > 2 and track.triple[0].startswith("doc:")]
        pairs += [(doc, user) for doc, _, user in changed[:100] if user != self.GUEST_TEAM]
        pairs += [(f"doc:{n % self.DOCS}", f"user:u{n}") for n in range(0, self.USERS, 15)]
        if self.checkpoint >= 2:
            pairs += [(doc, self.GUESTS[0]) for doc, _, user in changed if user == self.GUEST_TEAM]

        def wrong(pair):
            body = named((pair[0], "viewer", pair[1]))
            return self.answer("POST", "/check", 200, json=body)["allowed"] != (pair[1] in viewers[pair[0]])

        with ThreadPoolExecutor(8) as pool:
            found = [pair for pair, is_wrong in zip(pairs, pool.map(wrong, pairs)) if is_wrong]
        expect(not found, f"{len(found)} of {len(pairs)} checks do not agree with the tuples:", found[:4])

    def audit_replays(self):
        """Many of these write a tuple that was deleted since."""
        before = self.all_tuples()
        for method, options, status, answer in self.replays[-120:]:
            again = self.answer(method, "/tuples", status, **options)
            expect(again == answer, "replay of", method, options, "gives", again, "instead of", answer)
        after = self.all_tuples()
        expect(after == before, "repeated requests have changed", [t for t in {*after, *before} if after.get(t) != before.get(t)][:3])

    def audit_past(self):
        step = max(1, len(self.past) // 60)
        for entry in self.past[::step]:
            self.past_state(*entry)
        checks = self.old_checks()
        for reading in checks[:: max(1, len(checks) // 60)]:
            self.past_answer(reading)

    def audit_lists(self):
        viewers = self.viewers()
        for user in [*self.GUESTS, *(f"user:u{number}" for number in [*range(self.HOT), *range(self.HOT, self.USERS, 60)])]:
            objects = pages(self.ask, "/objects", "objects", namespace="doc", relation="viewer", subject=user)
            expect(objects == sorted(doc for doc, users in viewers.items() if user in users), "objects of", user, "are", objects)
            tuples = {triple_of(entry): entry["created_at"] for entry in pages(self.ask, "/tuples", "tuples", subject=user)}
            expect(tuples == {triple: at for triple, at in self.stored.items() if triple[2] == user}, "tuples of", user, "are", tuples)
        for number in [*range(self.HOT), *range(self.HOT, self.DOCS, 12)]:
            doc = f"doc:{number}"
            subjects = pages(self.ask, "/subjects", "subjects", object=doc, relation="viewer", type="user")
            expect(subjects == sorted(viewers[doc]), "subjects of", doc, "are", subjects[:5])


class Tokens(dict):
    """Puts each side's own token where a request says TOKEN-n-. Tokens are opaque, so the two sides give different ones, and `differ` only knows this of
    cursors. httpx calls the `auth` of a request with it before it is sent; a dict, so that a difference can still be printed as JSON."""

    def __init__(self, sides, ports):
        super().__init__(note="TOKEN-n- stands for the n-th token of each side")
        self.sides, self.ports = sides, ports

    def __call__(self, request):
        self.ports.add(request.url.port)
        url, content = str(request.url), request.read().decode("utf-8", "surrogateescape")
        if "TOKEN-" not in url + content:
            return request
        tokens = self.sides[sorted(self.ports).index(request.url.port)]
        url, content = (re.sub(r"TOKEN-(\d+)-", lambda found: tokens[int(found[1])], text) for text in (url, content))
        headers = [(name, value) for name, value in request.headers.items() if name != "content-length"]
        return httpx.Request(request.method, url, headers=headers, content=content.encode("utf-8", "surrogateescape"))


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for:

    - a cursor that was never given out, which may be refused or not;
    - the state of the answer to a write that found nothing to do, and of one with `at_least`, unless that names the latest state;
    - members of a definition that the specification does not name.
    There are no deadlines in these checkpoints, so the clock only decides about `created_at`."""

    USERS = ["user:ana", "user:ben", "user:cy", "robot:r2", "user:A.b_c-9", "user:" + "x" * 64]
    LONG = "n" * 32
    RELATIONS = ["owner", "viewer", "member", "parent"]
    FREE = ["doc", "org", LONG, "unit", "site"]  # Namespaces with a definition drawn anew in each session
    LINKS = 27  # Groups in a chain: the last one has depth 27 seen from the first.
    ODD_NAMES = ["", "Doc", "1a", "a-b", "n" * 33, 5, None, "d\u00f6c"]
    ODD_OBJECTS = ["", "doc", "doc:", ":a", "Doc:a", "doc:a b", "doc:" + "x" * 65, "doc:a:b", 5, None, ["doc:1"]]
    ODD_SUBJECTS = ["user:ana#", "#member", "team:1#member#x", "user:*", "team:1#Member", "team#member"]
    ODD_TOKENS = ["", "a!b", "x" * 201, "never-given"]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.sides, self.ports, self.turn = ([], []), set(), 0
        self.latest = None  # The token of the last change, if that is known
        self.definitions = {}  # The namespaces that are there
        self.tuples = []  # Tuples that were written, there or not
        self.sent = []  # (method, path, options) of changes, to send them again
        self.wanted, self.links = None, None  # What each session writes first: see `begin`
        self.kinds = {"create": 6, "write": 22, "delete": 10, "check": 28, "list": 10, "show": 4, "again": 9, "odd": 4, "clock": 5}
        if checkpoint >= 6:
            self.kinds |= {"objects": 9, "subjects": 9, "expand": 9}

    def begin(self, chance):
        """Half of the sessions of checkpoint 6 are about the size of a tree instead of its depth: there are not enough steps for both."""
        is_wide = self.checkpoint >= 6 and chance.random() < 0.5
        self.is_wide = is_wide
        self.wanted, self.links = self.fixed(), self.crowd() if is_wide else self.chain()
        self.kept = set(self.links)

    def step(self, chance):
        if self.wanted is None:
            self.begin(chance)
        if self.wanted and chance.random() < 0.3:
            name, relations = self.wanted.pop(0)
            step = self.change(chance, "POST", "/namespaces", {"json": {"name": name, "relations": relations}}, keyed=False)
        elif self.links and not self.wanted and chance.random() < 0.35:
            step = self.write_one(chance, self.links.pop(0), keyed=False)
        else:
            kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
            step = getattr(self, kind)(chance)
        if "options" in step:
            step["options"]["auth"] = Tokens(self.sides, self.ports)
        return step

    def normal(self, step, status, body):
        # `differ` calls this for the solution first and then for the reference.
        side, self.turn = self.turn, 1 - self.turn
        if not isinstance(body, dict):
            return body
        if isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        if "token" in body:
            token = body["token"]
            is_right = isinstance(token, str) and TOKEN.fullmatch(token) is not None
            if is_right and self.names_a_state(step, status):
                self.sides[side].append(token)
            return {**body, "token": is_right}
        return body

    @staticmethod
    def names_a_state(step, status):
        """Whether the specification says which state the token of this answer names."""
        options = step["options"]
        found_nothing_to_do = step["method"] == "POST" and step["path"] == "/tuples" and status == 200
        return status < 300 and not found_nothing_to_do and "at_least" not in str(options.get("params")) + str(options.get("json"))

    def learn(self, step, status, body):
        if step["method"] in ("GET", "PATCH") or step["path"] not in ("/namespaces", "/tuples") or status >= 300:
            return
        if status == 201 or step["method"] == "DELETE":
            # A repeated request counts too, which only means that at_least is tried less often.
            self.latest = None if step["options"].get("headers") else len(self.sides[0]) - 1
        if status == 201 and "namespace" in body:
            self.definitions[body["namespace"]["name"]] = body["namespace"]["relations"]
        if status == 201 and "tuple" in body:
            self.tuples.append(triple_of(body["tuple"]))

    # Definitions

    def fixed(self):
        """Namespaces in which sets can be nested as deep as a check looks."""
        both = ["user", "team#member"]
        above = {"relation": "viewer", "from": "parent"}
        if self.checkpoint == 1:
            return [("team", [{"name": "member", "subjects": ["user"]}])]
        found = [("team", [{"name": "member", "subjects": both}])]
        if self.checkpoint >= 3:
            found.append(("folder", [{"name": "parent", "subjects": ["folder"]},
                                     {"name": "viewer", "subjects": both, "rewrite": {"union": [above, {"tuples": True}]}}]))
            # Twenty steps that need no tuple.
            steps = [{"name": f"r{number}", "subjects": ["user"], "rewrite": {"union": [{"relation": f"r{number + 1}"}, {"tuples": True}]}}
                     for number in range(19)]
            found.append(("ladder", [*steps, {"name": "r19", "subjects": ["user", "ladder#r0"]}]))
        if self.checkpoint >= 4:
            without = {"exclusion": {"base": {"tuples": True}, "subtract": {"relation": "banned"}}}
            found.append(("guard", [{"name": "banned", "subjects": [*both, "ladder#r0", "folder#viewer"]},
                                    {"name": "cleared", "subjects": both},
                                    {"name": "viewer", "subjects": both, "rewrite": without},
                                    {"name": "editor", "subjects": both, "rewrite": {"intersection": [{"tuples": True}, {"relation": "cleared"}]}}]))
        if self.checkpoint >= 6:
            # 38 times its own tuples and one other set: with 26 tuples there and 10 here, the tree has just the 1,000 names that are allowed.
            crowd = self.wide(49)
            crowd["union"][9]["union"].append({"relation": "few"})
            found.append(("crowd", [{"name": "many", "subjects": ["user"], "rewrite": crowd}, {"name": "few", "subjects": ["user"]}]))
        return found

    @staticmethod
    def crowd():
        many = [("crowd:1", "many", f"user:m{n}") for n in range(26)]
        return many + [("crowd:1", "few", f"user:f{n}") for n in range(10)]

    def cross_the_limit(self, chance):
        """With this tuple the tree has one name too many."""
        triple = ("crowd:1", "few", "user:f10")
        if chance.random() < 0.5:
            return self.write_one(chance, triple, keyed=False)
        return self.change(chance, "DELETE", "/tuples", {"params": named(triple)}, keyed=False)

    def chain(self):
        """Tuples that lead from the first set to the limit of the depth and beyond, with users just before it and just after it."""
        if self.checkpoint == 1:
            return []
        links = [(f"team:c{n}", "member", f"team:c{n + 1}#member") for n in range(self.LINKS)]
        links += [("team:c25", "member", "user:ana"), ("team:c26", "member", "user:ben"), ("team:c4", "member", "user:cy")]
        if self.checkpoint >= 3:
            links += [("ladder:a", "r19", "ladder:b#r0"), ("ladder:b", "r5", "user:ana"), ("ladder:b", "r6", "user:ben"),
                      ("folder:1", "parent", "folder:2"), ("folder:2", "parent", "folder:3"), ("folder:3", "parent", "folder:1"),
                      ("folder:3", "viewer", "team:c3#member"), ("folder:3", "viewer", "team:c2#member")]
        if self.checkpoint >= 4:
            links += [("guard:1", "banned", "team:c2#member"), ("guard:2", "banned", "ladder:a#r0"), ("guard:3", "cleared", "team:c1#member")]
            links += [(f"guard:{n}", relation, user) for n, relation in ((1, "viewer"), (2, "viewer"), (3, "editor")) for user in self.USERS[:3]]
        return links

    def kind(self, chance):
        if self.checkpoint >= 2 and chance.random() < 0.5:
            return chance.choice(["team#member", "folder#viewer", "ladder#r0", "guard#viewer", "doc#viewer", "org#member", "doc#owner", "org#viewer"])
        return chance.choice(["user", "user", "robot", "team", "doc", "org", "folder"])

    def expression(self, chance, names, levels):
        kind = chance.choice(["tuples", "relation", "relation", "from", "from", "union"] + (["union", "intersection", "exclusion"] * 2 if levels > 1 else []))
        if levels == 1 and kind == "union" or kind == "tuples":
            return {"tuples": True}
        if kind == "relation":
            return {"relation": chance.choice(names)}
        if kind == "from":
            return {"relation": chance.choice([*self.RELATIONS, "r0", "nobody"]), "from": chance.choice(names)}
        if kind == "exclusion":
            return {"exclusion": {"base": self.expression(chance, names, levels - 1), "subtract": self.expression(chance, names, levels - 1)}}
        return {kind: [self.expression(chance, names, levels - 1) for _ in range(chance.choice([1, 2, 2, 3]))]}

    def rewrite(self, chance, names):
        if self.checkpoint == 3:
            count = chance.choice([1, 2, 3, 10])
            return {"union": [self.expression(chance, names, 1) for _ in range(count)]}
        if chance.random() < 0.1:
            return self.nested(5) if chance.random() < 0.5 else self.wide(50)
        return self.expression(chance, names, chance.choice([1, 2, 3, 3, 5]))

    @staticmethod
    def nested(levels):
        found = {"tuples": True}
        for level in range(levels - 1):
            found = {("union", "intersection")[level % 2]: [found]}
        return found

    @staticmethod
    def wide(count):
        """An expression of 41 to 51 expressions, counting itself."""
        leaves = count - 11
        return {"union": [{"union": [{"tuples": True}] * (leaves // 10 + (n < leaves % 10))} for n in range(10)]}

    def create(self, chance):
        name = chance.choice(self.FREE + ["team"])
        names = chance.sample(self.RELATIONS, chance.choice([2, 3, 4]))
        relations = []
        for relation in names:
            relations.append({"name": relation, "subjects": list(dict.fromkeys(self.kind(chance) for _ in range(chance.choice([0, 2, 4, 6]))))})
            if self.checkpoint >= 3 and chance.random() < 0.6:
                relations[-1]["rewrite"] = self.rewrite(chance, names)
        many = [{"name": f"z{n}", "subjects": []} for n in range(20)]
        if chance.random() < 0.1:
            relations += many[len(relations) :]
        body = {"name": name, "relations": relations}
        if chance.random() < 0.3:
            self.spoil(chance, body, many)
        if chance.random() < 0.1:
            body["more"] = {"b": 1}
        return self.change(chance, "POST", "/namespaces", body={"json": body})

    def spoil(self, chance, body, many):
        """One mistake, or one value just at a limit, in a definition that is right."""
        where = chance.randrange(7 if self.checkpoint >= 3 else 4)
        relation = chance.choice(body["relations"])
        if where == 0:
            body["name"] = chance.choice(self.ODD_NAMES)
        elif where == 1:
            body["relations"] = chance.choice([None, {}, "x", [5], [{}], body["relations"] * 2, many + [relation], many, []])
        elif where == 2:
            relation["name"] = chance.choice(self.ODD_NAMES)
        elif where == 3:
            kinds = [f"t{n}" for n in range(21)]
            relation["subjects"] = chance.choice([None, "user", [5], ["User"], ["user", "user"], ["a#"], ["#a"], ["a#b#c"], ["user:ana"], kinds, kinds[:20]])
        else:
            tuples = {"tuples": True}
            wrong = [5, [], {}, {"tuples": False}, {"union": []}, {"union": [tuples] * 11}, {"union": [tuples] * 10}, {"union": tuples},
                     {"union": [{"relation": "zz"}]}, {"union": [{"relation": "viewer", "from": "zz"}]}, {"union": [{**tuples, "from": "viewer"}]},
                     {"union": [{**tuples, "relation": relation["name"]}]}, {"union": [{"from": relation["name"]}]}, {"union": [5]},
                     {"union": [{"relation": "A", "from": relation["name"]}]}, {"union": [{"relation": relation["name"], "from": 5}]}]
            if self.checkpoint >= 4:
                wrong += [{"exclusion": {"base": tuples}}, {"exclusion": [tuples, tuples]},
                          {"intersection": []}, {"intersection": [tuples] * 11}, {"exclusion": {"base": tuples, "subtract": {"relation": "zz"}}},
                          {"union": [tuples], "intersection": [tuples]}, {"union": [tuples], "from": relation["name"]}]
                wrong += [self.nested(6), self.nested(5), self.wide(51), self.wide(50)] * 5
            relation["rewrite"] = chance.choice(wrong)

    # Tuples

    def object_of(self, chance, type_name):
        if type_name in ("user", "robot"):
            return chance.choice([user for user in self.USERS if user.startswith(type_name)])
        ids = {"ladder": ["a", "b"], "crowd": ["2", "3"]}.get(type_name, ["1", "2", "3"])  # Nobody else is in crowd:1.
        if type_name == "team" and self.checkpoint >= 2:
            ids += ["c0", "c1", "c2", "c24", "c25", f"c{chance.randrange(self.LINKS)}"]
        return f"{type_name}:{chance.choice(ids)}"

    def subject_of(self, chance, kind):
        type_name, _, relation = kind.partition("#")
        return self.object_of(chance, type_name) + (f"#{relation}" if relation else "")

    def set_of(self, chance):
        """An object and a relation that mostly exist."""
        if not self.definitions or chance.random() < 0.05:
            return self.object_of(chance, chance.choice(["doc", "nothing"])), chance.choice(self.RELATIONS)
        name = chance.choice(list(self.definitions))
        relations = [relation["name"] for relation in self.definitions[name]] or ["viewer"]
        if name == "ladder":
            relations = ["r0", "r0", "r1", "r5", "r6", "r18", "r19"]
        return self.object_of(chance, name), chance.choice(relations) if chance.random() < 0.97 else "zz"

    def fields(self, chance, names, odd=0.08):
        """The members that `names` lists, about something that can exist, sometimes with one that is wrong."""
        place, relation = self.set_of(chance)
        takes = [kind for found in self.definitions.get(place.split(":")[0], []) if found["name"] == relation for kind in found["subjects"]]
        kind = chance.choice(takes) if takes and chance.random() < 0.85 else self.kind(chance)
        found = {"object": place, "relation": relation, "subject": self.subject_of(chance, kind)}
        if self.tuples and chance.random() < 0.4:
            found = named(chance.choice(self.tuples))
        found = {name: found[name] for name in names}
        if chance.random() < odd:
            name = chance.choice(names)
            sets = ["team:1#member"] if self.checkpoint >= 2 else ["team:1#member", "team:1#member"]
            wrong = {"object": self.ODD_OBJECTS + ["team:1#member"], "relation": self.ODD_NAMES, "subject": self.ODD_OBJECTS + self.ODD_SUBJECTS}
            wrong["subject"] += [] if self.checkpoint >= 2 else sets
            found[name] = chance.choice(wrong[name])
            if chance.random() < 0.3:
                del found[name]
        return found

    def change(self, chance, method, path, body, keyed=True):
        options = dict(body)
        self.sent.append((method, path, body))
        if keyed and chance.random() < 0.35:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 30)}"}
        return {"method": method, "path": path, "options": options}

    def write_one(self, chance, triple, keyed=True):
        return self.change(chance, "POST", "/tuples", {"json": named(triple)}, keyed)

    def write(self, chance):
        body = self.fields(chance, ("object", "relation", "subject"))
        if self.checkpoint >= 5 and chance.random() < 0.1:
            body["at"] = "ignored!"  # Requests that change something ignore it.
        return self.change(chance, "POST", "/tuples", {"json": body})

    def params(self, values):
        """A query has only texts."""
        return {name: value for name, value in values.items() if isinstance(value, str)}

    def delete(self, chance):
        if self.tuples and chance.random() < 0.7:
            # What it takes many steps to build is seldom taken apart.
            found = [t for t in self.tuples[-40:] if t not in self.kept or chance.random() < 0.02 and not t[0].startswith("crowd")]
            if found:
                return self.change(chance, "DELETE", "/tuples", {"params": named(chance.choice(found))})
        return self.change(chance, "DELETE", "/tuples", {"params": self.params(self.fields(chance, ("object", "relation", "subject")))})

    def again(self, chance):
        """An earlier change once more, as it was or with a small difference, under a key that may be bound."""
        if not self.sent:
            return self.create(chance)
        method, path, body = chance.choice(self.sent[-25:])
        [(where, content)] = body.items()
        if chance.random() < 0.2:
            content = {**content, "more": "1"}
        elif chance.random() < 0.2:
            content = dict(reversed(content.items()))
        return {"method": method, "path": path, "options": {where: content, "headers": {"Idempotency-Key": f"k{chance.randint(1, 30)}"}}}

    # Reads

    def state(self, chance):
        """`at_least` and `at`, right ones and wrong ones."""
        if self.checkpoint < 5 or chance.random() < 0.6:
            return {}
        given, found = len(self.sides[0]), {}
        if given and chance.random() < 0.8:
            found["at"] = f"TOKEN-{chance.randrange(given)}-"
        elif chance.random() < 0.3:
            found["at"] = chance.choice(self.ODD_TOKENS)
        if self.latest is not None and chance.random() < 0.3:
            found["at_least"] = f"TOKEN-{self.latest}-"
        elif chance.random() < 0.1:
            found["at_least"] = chance.choice(self.ODD_TOKENS)
        return found

    def check(self, chance):
        body = self.fields(chance, ("object", "relation", "subject"), 0.04)
        if chance.random() < 0.4:
            # From the start of what is nested deeply.
            starts = [("team:c0", "member"), ("team:c1", "member")]
            starts += [("ladder:a", "r0"), ("ladder:a", "r1"), ("folder:1", "viewer")] if self.checkpoint >= 3 else []
            starts += [("guard:1", "viewer"), ("guard:2", "viewer"), ("guard:3", "editor")] * 2 if self.checkpoint >= 4 else []
            subject = self.subject_of(chance, chance.choice(["user", "user", "user", "team#member"])) if self.checkpoint >= 2 else chance.choice(self.USERS)
            body = named((*chance.choice(starts), subject))
        return {"method": "POST", "path": "/check", "options": {"json": {**body, **self.state(chance)}}}

    def read(self, path, params):
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit", "at", "at_least")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def page(self, chance):
        limit = chance.choice([None, None, "1", "2", "3", "7", "200"] if chance.random() < 0.9 else ["0", "201", "01", "+1", "x"])
        after = chance.choice(["", "a!b"] if chance.random() < 0.04 else [None, "NEXT"])
        return {name: value for name, value in (("limit", limit), ("after", after)) if value is not None}

    def list(self, chance):
        if chance.random() < 0.25:
            return self.read("/namespaces", {**self.state(chance), **self.page(chance)})
        names = [(), ("object",), ("object",), ("object", "relation"), ("object", "relation")] + [("relation",)] * (chance.random() < 0.2)
        names += [("subject",), ("object", "subject"), ("object", "relation", "subject"), ("subject",)] if self.checkpoint >= 6 else []
        names = chance.choice(names)
        found = self.params(self.fields(chance, names, 0.06)) if names else {}
        return self.read("/tuples", {**found, **self.state(chance), **self.page(chance)})

    def show(self, chance):
        name = chance.choice([*self.FREE, "team", "folder", "guard", "nothing", "Doc"])
        return {"method": "GET", "path": f"/namespaces/{name}", "options": {"params": self.state(chance)}}

    def objects(self, chance):
        place, relation = self.set_of(chance)
        found = self.fields(chance, ("subject",), 0.06)
        if chance.random() < 0.5:
            found = {"subject": chance.choice(self.USERS[:3])}
        params = {"namespace": place.split(":")[0], "relation": relation, **found}
        if chance.random() < 0.3:
            # Where some are undecided.
            params = {"namespace": "guard", "relation": "viewer", "subject": chance.choice(self.USERS[:3])}
        if chance.random() < 0.08:
            params[chance.choice(["namespace", "relation"])] = chance.choice(["", "Doc", "n" * 33])
        return self.read("/objects", {**self.params(params), **self.state(chance), **self.page(chance)})

    def subjects(self, chance):
        found = self.fields(chance, ("object", "relation"), 0.06)
        if chance.random() < 0.3:
            found = chance.choice([{"object": "guard:1", "relation": "viewer"}, {"object": "team:c1", "relation": "member"}])
        params = {**found, "type": chance.choice(["user", "user", "user", "robot", "team", "doc", "nothing", "", "User"])}
        return self.read("/subjects", {**self.params(params), **self.state(chance), **self.page(chance)})

    def expand(self, chance):
        body = self.fields(chance, ("object", "relation"), 0.06)
        if self.is_wide and not self.links and chance.random() < 0.6:
            if chance.random() < 0.3:
                return self.cross_the_limit(chance)
            body = {"object": "crowd:1", "relation": "many"}
        return {"method": "POST", "path": "/expand", "options": {"json": {**body, **self.state(chance)}}}

    # The rest

    def odd(self, chance):
        path = chance.choice(["/tuples", "/namespaces", "/check"])
        content = chance.choice(["", "{", "[]", "5", "null", '"x"', '{"object": "doc:1",}'])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "PATCH", "path": path, "options": {"json": {}}},
            {"method": "GET", "path": "/check", "options": {}},
            {"method": "GET", "path": chance.choice(["/nothing", "/", "/tuples/1", "/check/1"]), "options": {}},
        ])

    def clock(self, chance):
        # The time of the service does not run backwards when the clock is set back.
        if chance.random() < 0.3:
            return {"clock": {"set_ms": 1_800_000_000_000 + chance.choice([0, 1, 1000, 60_000, 3_600_000])}}
        return {"clock": {"advance_ms": chance.choice([1, 1, 1000, 60_000, 3_600_000])}}


class Freeze:
    """In the place of the proxy's faults: when an instance has changed the state and wants to answer, everything stands still. If the old version is
    stopped then, it has carried out a request and not answered it."""

    STATE = ("a.commit", "s.put", "s.add", "s.delete", "l.append")

    def __init__(self):
        self.has_changed = False
        self.reached = threading.Event()

    def decide(self, op, body=b""):
        if op.startswith(self.STATE):
            self.has_changed = True
        elif op == "q.publish" and self.has_changed and not self.reached.is_set():
            self.reached.set()
            time.sleep(25)  # In the only thread of the proxy, and longer than it takes to stop the old version.
        return None


class Journey(BaseJourney):
    """Every version leaves more than 64 of everything it knows (one commit) and the first one more than 256 of some (one read), with names of its
    own: `doc2` is a namespace that version 2 has created."""

    def __init__(self, server):
        super().__init__(server)
        self.first = None  # The first version that was used
        self.used = []  # All that were
        self.namespaces = {}  # name -> as shown
        self.tuples = {}  # (object, relation, subject) -> created_at
        self.gone = []  # Tuples that were deleted and not written again
        self.maybe = set()  # Tuples whose writing got no answer
        self.questions = {}  # (object, relation, subject) -> the answer of a check: True, False or the code of an error
        self.bound = []  # (method, path, options, status, answer)
        self.states = []  # (token, tuple, whether it is there in that state)
        self.pictures = []  # (token, all tuples of that state)
        self.unanswered = []  # (tuple, created_at, key) of deletions that were carried out and not answered
        self.moving = {}  # For `meanwhile`: number -> (tuple, whether it is there)
        self.trying = threading.Lock()  # For `use_new`

    # Requests

    def pages(self, path, member, **params):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member, **params)

    def change(self, method, path, status, key=None, **options):
        if key:
            options["headers"] = {"Idempotency-Key": key}
        answer = self.ask(method, path, status, **options)
        if key:
            self.bound.append((method, path, options, status, answer))
        return answer

    def define(self, name, *relations):
        """Relations are (name, subjects) or (name, subjects, rewrite)."""
        body = {"name": name, "relations": [dict(zip(("name", "subjects", "rewrite"), relation)) for relation in relations]}
        shown = self.change("POST", "/namespaces", 201, f"define-{name}", json=body)["namespace"]
        has(shown, body, "namespace")
        self.namespaces[name] = shown

    def write(self, triple, key=None):
        answer = self.change("POST", "/tuples", 201, key, json=named(triple))
        self.tuples[triple] = answer["tuple"]["created_at"]
        if triple in self.gone:
            self.gone.remove(triple)
        if self.version >= 5:
            self.states.append((answer["token"], triple, True))
        return answer

    def remove(self, triple, key=None):
        answer = self.change("DELETE", "/tuples", 200, key, params=named(triple))
        has(answer["deleted"], {**named(triple), "created_at": self.tuples.pop(triple)}, "deleted")
        self.gone.append(triple)
        if self.version >= 5:
            self.states.append((answer["token"], triple, False))
        return answer

    def allowed(self, *triple, **more):
        """The answer of a check, or the code of its error."""
        response = self.http.post("/check", json={**named(triple), **more})
        body = response.json()
        expect(response.status_code in (200, 409), "check of", triple, "got", response.status_code, body)
        return body["allowed"] if response.status_code == 200 else body["error"]["code"]

    def question(self, place, relation, subject, wanted):
        found = self.allowed(place, relation, subject)
        expect(found == wanted, "check of", (place, relation, subject), "is", found, "instead of", wanted)
        self.questions[place, relation, subject] = wanted

    @staticmethod
    def each(function, items):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda item: function(*item), items))

    def write_all(self, triples, tag):
        """Every third one with a key."""
        self.each(self.write, [(triple, f"{tag}-write-{n}" if n % 3 == 0 else None) for n, triple in enumerate(triples)])

    def remove_all(self, triples, tag):
        self.each(self.remove, [(triple, f"{tag}-remove-{n}" if n % 3 == 0 else None) for n, triple in enumerate(triples)])

    def all_tuples(self, **params):
        shown = self.pages("/tuples", "tuples", **params)
        tuples = {triple_of(entry): entry["created_at"] for entry in shown}
        expect([triple_of(entry) for entry in shown] == sorted(tuples), "the list of all tuples has doubles or another order")
        return tuples

    # What each version is used for

    def use(self, version):
        self.version = version
        is_first = self.first is None
        self.first = self.first or version
        self.used.append(version)
        if is_first:
            self.define("base", ("viewer", ["user"]))  # For `meanwhile`
        self.server.clock(advance_ms=1000)
        self.use_tuples(version, is_first)
        if version >= 2:
            self.use_sets(version)
        if version >= 3:
            self.use_rewrites(version)
        if version >= 4:
            self.use_exclusion(version)
        self.server.clock(advance_ms=1000)
        self.leave_open(version)

    def picture(self):
        """From checkpoint 5 on, remember all tuples of the latest state with its token."""
        if self.version >= 5:
            token = self.ask("GET", "/tuples")["token"]
            self.pictures.append((token, self.all_tuples(at=token)))

    def use_tuples(self, version, is_first):
        doc = f"doc{version}"
        self.define(doc, ("owner", ["user"]), ("viewer", ["user", "robot"]))
        self.each(self.define, [(f"n{version}_{n}", ("r", ["user"])) for n in range(75 if is_first else 10)])
        crowd, busy = (300, 100) if is_first else (90, 70)
        triples = [(f"{doc}:big", "viewer", f"user:c{n}") for n in range(crowd)]
        triples += [(f"{doc}:d{n}", "viewer", "user:busy") for n in range(busy)]
        triples += [(f"{doc}:d{n}", "owner", f"user:c{n}") for n in range(busy)]
        triples += [(f"n{version}_{n % 10}:x{n}", "r", f"user:c{n}") for n in range(70)]
        self.write_all(triples, f"v{version}")
        self.picture()
        self.server.clock(advance_ms=1000)
        self.remove_all([(f"{doc}:big", "viewer", f"user:c{n}") for n in range(0, 70)], f"v{version}")
        self.remove_all([(f"{doc}:d{n}", "viewer", "user:busy") for n in range(5)], f"v{version}-busy")
        self.picture()
        self.question(f"{doc}:big", "viewer", "user:c3", False)
        self.question(f"{doc}:big", "viewer", "user:c80", True)
        self.question(f"{doc}:big", "owner", "user:c80", False)
        self.question(f"{doc}:d1", "viewer", "user:busy", False)
        self.question(f"{doc}:d60", "viewer", "user:busy", True)

    def use_sets(self, version):
        team, file, loop = f"team{version}", f"file{version}", f"loop{version}"
        self.define(team, ("member", ["user", f"{team}#member"]))
        self.define(file, ("viewer", ["user", f"{team}#member"]))
        # It names a relation that does not exist yet.
        self.define(loop, ("member", ["user", f"late{version}#viewer"]))
        self.each(self.define, [(f"s{version}_{n}", ("r", [f"{team}#member"])) for n in range(66)])
        triples = [(f"{team}:all", "member", f"{team}:t{n}#member") for n in range(140)]
        triples += [(f"{team}:t{n}", "member", f"user:c{n}") for n in range(140)]
        triples += [(f"{team}:g{n}", "member", f"{team}:g{n + 1}#member") for n in range(26)]
        triples += [(f"{team}:g25", "member", "user:edge"), (f"{team}:g26", "member", "user:far"), (f"{file}:f", "viewer", f"{team}:all#member")]
        self.write_all(triples, f"sets{version}")
        self.remove_all([(f"{team}:all", "member", f"{team}:t{n}#member") for n in range(70)], f"sets{version}")
        self.question(f"{file}:f", "viewer", "user:c10", False)
        self.question(f"{file}:f", "viewer", "user:c100", True)
        self.question(f"{file}:f", "viewer", f"{team}:t100#member", True)
        self.question(f"{file}:f", "viewer", f"{team}:t10#member", False)
        self.question(f"{file}:f", "viewer", f"{file}:f#viewer", True)
        self.question(f"{team}:g0", "member", "user:edge", True)
        self.question(f"{team}:g0", "member", "user:far", "depth_exceeded")
        self.question(f"{team}:g1", "member", "user:far", True)

    def use_rewrites(self, version):
        folder = f"folder{version}"
        above = {"relation": "viewer", "from": "parent"}
        self.define(folder, ("parent", [folder]), ("editor", ["user"]),
                    ("viewer", ["user"], {"union": [{"tuples": True}, {"relation": "editor"}, above]}))
        self.each(self.define, [(f"w{version}_{n}", ("a", ["user"]), ("b", ["user"], {"union": [{"relation": "a"}]})) for n in range(66)])
        triples = [(f"{folder}:top", "viewer", "user:boss")] + [(f"{folder}:k{n}", "parent", f"{folder}:top") for n in range(80)]
        triples += [(f"{folder}:k{n}", "editor", f"user:c{n}") for n in range(80)] + [(f"w{version}_{n}:x", "a", "user:w") for n in range(66)]
        triples += [(f"w{version}_0:x", "b", "user:lost")]
        self.write_all(triples, f"rewrites{version}")
        self.remove_all([(f"{folder}:k{n}", "parent", f"{folder}:top") for n in range(66)], f"rewrites{version}")
        self.question(f"{folder}:k70", "viewer", "user:boss", True)
        self.question(f"{folder}:k7", "viewer", "user:boss", False)
        self.question(f"{folder}:k7", "viewer", "user:c7", True)
        self.question(f"{folder}:top", "viewer", "user:c7", False)
        self.question(f"w{version}_65:x", "b", "user:w", True)
        # Its rewrite does not count tuples.
        self.question(f"w{version}_0:x", "b", "user:lost", False)

    def use_exclusion(self, version):
        vault, team = f"vault{version}", f"team{version}"
        rule = {"exclusion": {"base": {"intersection": [{"tuples": True}, {"relation": "cleared"}]}, "subtract": {"relation": "banned"}}}
        self.define(vault, ("cleared", ["user"]), ("banned", ["user", f"{team}#member"]), ("viewer", ["user"], rule))
        self.each(self.define, [(f"x{version}_{n}", ("no", ["user"]), ("yes", ["user"], {"exclusion": {"base": {"tuples": True}, "subtract": {"relation": "no"}}}))
                                for n in range(66)])
        triples = [(f"{vault}:v", "viewer", f"user:c{n}") for n in range(140)] + [(f"{vault}:v", "cleared", f"user:c{n}") for n in range(0, 140, 2)]
        triples += [(f"{vault}:v", "banned", f"user:c{n}") for n in range(0, 140)]
        self.write_all(triples, f"exclusion{version}")
        self.remove_all([(f"{vault}:v", "banned", f"user:c{n}") for n in range(70)], f"exclusion{version}")
        # Deep groups that are banned: g26 has depth 26, so whoever has no other reason to be refused is undecided.
        self.write((f"{vault}:deep", "banned", f"{team}:g2#member"))
        self.write((f"{vault}:deep", "cleared", "user:c1"))
        self.write((f"{vault}:deep", "viewer", "user:c1"))
        self.question(f"{vault}:v", "viewer", "user:c40", True)
        self.question(f"{vault}:v", "viewer", "user:c41", False)
        self.question(f"{vault}:v", "viewer", "user:c80", False)
        self.question(f"{vault}:deep", "viewer", "user:c1", "depth_exceeded")
        self.question(f"{vault}:deep", "viewer", "user:c2", False)

    def leave_open(self, version):
        """The old version ends with two requests that the platform delivers again. One was answered and not acknowledged, and what it did was undone
        since. The other one was carried out and not answered."""
        doc = f"doc{version}"
        withdrawn, leaving = (f"{doc}:late", "viewer", "user:withdrawn"), (f"{doc}:late", "viewer", "user:leaving")
        self.write(leaving)
        proxy = self.server.attach()
        self.insist("GET", "/namespaces", 200)
        time.sleep(0.3)
        proxy.hold_next_ack_s = 60
        self.write(withdrawn)
        # The other instance does this and what follows: the first one waits for its acknowledgement.
        self.remove(withdrawn, f"withdraw-{version}")
        time.sleep(0.3)
        proxy.faults = freeze = Freeze()
        key = f"leave-{version}"
        self.unanswered.append((leaving, self.tuples.pop(leaving), key))
        threading.Thread(target=self.ask_in_vain, args=(leaving, key), daemon=True).start()
        expect(freeze.reached.wait(15), "the last request of version", version, "was not carried out")

    def ask_in_vain(self, triple, key):
        try:
            httpx.delete(f"{self.server.url}/tuples", params=named(triple), headers={"Idempotency-Key": key}, timeout=20)
        except httpx.HTTPError:
            pass

    # While instances are killed, or beside the old version

    def insist(self, method, path, status, **options):
        """Ask until there is an answer. A change without a key is sent once and may have happened: None."""
        end = time.time() + 40
        while True:
            try:
                response = self.http.request(method, path, **options)
                facts = response.status_code, response.text
                if response.status_code < 500:
                    expect(response.status_code == status, method, path, options, *facts)
                    return response.json()
            except httpx.TransportError as error:
                facts = type(error).__name__,
            if method != "GET" and path != "/check" and "headers" not in options:
                return None
            expect(time.time() < end, method, path, "got no answer for 40 s:", *facts)
            time.sleep(0.1)

    def keep(self, method, path, status, key, **options):
        """A change with a key, asked for until it is answered, and all it tells."""
        options["headers"] = {"Idempotency-Key": key}
        answer = self.insist(method, path, status, **options)
        self.bound.append((method, path, options, status, answer))
        if "namespace" in answer:
            self.namespaces[answer["namespace"]["name"]] = answer["namespace"]
        if "tuple" in answer:
            self.tuples[triple_of(answer["tuple"])] = answer["tuple"]["created_at"]
        return answer

    def use_new(self, number):
        """What this version adds, while the old one may still run: an old instance that answers this by what it knows is wrong."""
        now, name = self.version, f"fresh{self.version}"
        with self.trying:
            if name not in self.namespaces:
                tuples = {"tuples": True}
                relations = {
                    2: [{"name": "viewer", "subjects": ["user", f"{name}#viewer"]}],
                    3: [{"name": "editor", "subjects": ["user"]}, {"name": "viewer", "subjects": ["user"], "rewrite": {"union": [{"relation": "editor"}]}}],
                    4: [{"name": "banned", "subjects": ["user"]},
                        {"name": "viewer", "subjects": ["user"], "rewrite": {"exclusion": {"base": tuples, "subtract": {"relation": "banned"}}}}],
                }.get(now, [{"name": "viewer", "subjects": ["user"]}])
                body = {"name": name, "relations": relations}
                has(self.keep("POST", "/namespaces", 201, f"define-{name}", json=body)["namespace"], body, "namespace")
        place, user = f"{name}:x{number}", f"user:new{number}"
        written = {2: [(f"{name}:in{number}", "viewer", user), (place, "viewer", f"{name}:in{number}#viewer")], 3: [(place, "editor", user)],
                   4: [(place, "viewer", user), (place, "banned", user)]}.get(now, [(place, "viewer", user)])
        for step, triple in enumerate(written):
            answer = self.keep("POST", "/tuples", 201, f"new-{number}-{step}", json=named(triple))
        shown = self.insist("POST", "/check", 200, json=named((place, "viewer", user)))
        expect(shown["allowed"] == (now != 4), "check of", (place, "viewer", user), "is", shown["allowed"], "with", written)
        page = self.insist("GET", "/tuples", 200, params={"object": place})
        expect([triple_of(entry) for entry in page["tuples"]] == sorted(t for t in written if t[0] == place), "the list of", place, "is", page)
        if now >= 5:
            expect(TOKEN.fullmatch(answer.get("token", "")) and TOKEN.fullmatch(shown.get("token", "")), "an answer without a token")
            again = self.insist("POST", "/check", 200, json={**named((place, "viewer", user)), "at": answer["token"]})
            expect(again["allowed"] is True, "check of", place, "at the token of its tuple")
        if now >= 6:
            page = self.insist("GET", "/tuples", 200, params={"object": place, "relation": "viewer", "subject": "user:nobody"})
            expect(page["tuples"] == [], "the tuples of a subject that has none are", page)
            page = self.insist("GET", "/objects", 200, params={"namespace": name, "relation": "viewer", "subject": user, "limit": 200})
            expect(page["objects"] == [place], "the objects of", user, "are", page["objects"])

    def meanwhile(self, number, before):
        """In turns: a right is given, it is there, it is taken back, it does not come back, and something from before or something new."""
        place, turn = number // 4, number // 4 % 5
        target = number - 4 * turn
        triple = ("base:m", "viewer", f"user:m{target}")
        key = {} if place % 15 == 5 else {"headers": {"Idempotency-Key": f"meanwhile-{number}"}}
        if turn == 0:
            answer = self.insist("POST", "/tuples", 201, json=named(triple), **key)
            if answer is None:
                self.maybe.add(triple)
            else:
                has(answer["tuple"], named(triple), "tuple")
                self.tuples[triple] = answer["tuple"]["created_at"]
        elif turn == 2 and place % 2 and triple in self.tuples:
            options = {"params": named(triple), "headers": {"Idempotency-Key": f"meanwhile-{number}"}}
            answer = self.insist("DELETE", "/tuples", 200, **options)
            has(answer["deleted"], {**named(triple), "created_at": self.tuples.pop(triple)}, "deleted")
            self.gone.append(triple)
            self.bound.append(("DELETE", "/tuples", options, 200, answer))
        elif turn == 4 and place % 2 and self.version > before:
            self.use_new(number)
        elif turn == 4:
            doc = f"doc{self.first}:big"
            page = self.insist("GET", "/tuples", 200, params={"object": doc, "limit": 200})["tuples"]
            wanted = sorted(triple for triple in self.tuples.copy() if triple[0] == doc)[:200]
            expect([triple_of(entry) for entry in page] == wanted, "the list of", doc, "is not what it was")
        elif triple not in self.maybe:
            shown = self.insist("POST", "/check", 200, json=named(triple))
            expect(shown["allowed"] == (triple in self.tuples), "check of", triple, "is", shown["allowed"])

    # The promises of the section "Upgrade"

    def first_request(self):
        return "GET", f"/tuples?object=doc{self.first}:big&limit=200"

    def checks(self, before):
        found = [("a request that was not answered is answered now", self.check_unanswered), ("namespaces are there", self.check_namespaces),
                 ("tuples are there, and those deleted are not", self.check_tuples), ("checks have the answers they had", self.check_questions),
                 ("keys stay bound", self.check_keys)]
        if self.version >= 5:
            found.append(("the state that was found has a token", self.check_found_state))
        if before >= 5:
            found.append(("earlier states are as they were", self.check_states))
        if self.version >= 6:
            found.append(("the new lists cover what was there", self.check_new_lists))
        if self.version >= 6 and before >= 5:
            found.append(("the new lists cover earlier states", self.check_new_lists_of_old_states))
        found.append(("old and new things work together", self.check_mixture))
        found.append(("time and changes go on", self.check_going_on))
        return found

    def check_unanswered(self):
        while self.unanswered:
            triple, created_at, key = self.unanswered.pop()
            answer = self.change("DELETE", "/tuples", 200, key, params=named(triple))
            self.gone.append(triple)
            has(answer["deleted"], {**named(triple), "created_at": created_at}, "deleted")

    def check_namespaces(self):
        shown = self.pages("/namespaces", "namespaces")
        has(shown, [self.namespaces[name] for name in sorted(self.namespaces)], "namespaces")
        for name in list(self.namespaces)[::20]:
            has(self.ask("GET", f"/namespaces/{name}")["namespace"], self.namespaces[name], name)
        expect(all(("rewrite" in relation) == ("rewrite" in old) for namespace in shown
                   for relation, old in zip(namespace["relations"], self.namespaces[namespace["name"]]["relations"])), "a rewrite that nobody gave")

    def check_tuples(self):
        stored = self.all_tuples()
        self.tuples |= {triple: stored[triple] for triple in self.maybe if triple in stored}
        self.maybe.clear()
        back = [triple for triple in self.gone if triple in stored]
        expect(not back, len(back), "deleted tuples are back:", back[:3])
        wrong = [triple for triple in {*stored, *self.tuples} if stored.get(triple) != self.tuples.get(triple)]
        expect(not wrong, len(wrong), "tuples are lost, new or changed:", [(t, stored.get(t), self.tuples.get(t)) for t in wrong[:3]])
        for triple in [*self.gone[::20], *self.gone[-3:]]:
            if triple[1] == "viewer" and triple[0].startswith(("doc", "base")):
                expect(self.allowed(*triple) is False, triple, "was deleted and is allowed")
        doc = f"doc{self.first}:big"
        expect(self.all_tuples(object=doc) == {triple: at for triple, at in self.tuples.items() if triple[0] == doc}, "the list of", doc)

    def check_questions(self):
        now = {question: self.allowed(*question) for question in self.questions}
        wrong = [(question, now[question], old) for question, old in self.questions.items() if now[question] != old]
        expect(not wrong, len(wrong), "of", len(now), "checks have another answer (now, before):", wrong[:3])

    def check_keys(self):
        for method, path, options, status, answer in self.bound[:: max(1, len(self.bound) // 50)] + self.bound[-10:]:
            again = self.http.request(method, path, **options)
            expect((again.status_code, again.json()) == (status, answer), "replay of", method, options, "gives", again.status_code, again.text)
            where = "params" if "params" in options else "json"
            other = self.http.request(method, path, headers=options["headers"], **{where: {**options[where], "more": "1"}})
            expect(other.status_code == 409, "another request under the key of", options, "gives", other.status_code, other.text)
        # Many of these wrote a tuple that was deleted since.
        expect(self.all_tuples() == self.tuples, "repeated requests have changed the tuples")

    def check_found_state(self):
        doc = f"doc{self.first}:big"
        found, new = self.ask("GET", "/tuples", params={"object": doc}), (doc, "viewer", "user:after")
        self.write(new)
        expect(self.allowed(*new) is True and self.allowed(*new, at_least=found["token"]) is True, new, "was written and is not allowed")
        expect(self.allowed(*new, at=found["token"]) is False, new, "is allowed in a state before it was written")
        has(self.ask("GET", "/tuples", params={"object": doc, "at": found["token"]})["tuples"], found["tuples"], "the first page")
        self.remove(new)
        self.states.pop(), self.states.pop()

    def some_states(self):
        return self.states[:: max(1, len(self.states) // 40)] + self.states[-5:]

    def check_states(self):
        for token, triple, is_there in self.some_states():
            found = self.all_tuples(object=triple[0], relation=triple[1], at=token)
            expect((triple in found) == is_there, triple, "in the state", token, "is", triple in found)
            if triple[1] == "owner" or triple[0].startswith("doc"):
                expect(self.allowed(*triple, at=token) == is_there, "check of", triple, "at", token, "is not", is_there)
        for token, picture in self.pictures:
            expect(self.all_tuples(at=token) == picture, "the tuples of the state", token, "are others now")

    def compare_new_lists(self, tuples, **at):
        """The lists of checkpoint 6 about things that only tuples decide, against all tuples of the same state."""
        kinds = {place.split(":")[0] for place, _, user in tuples if user == "user:busy"}
        for doc in sorted(kinds):
            objects = self.pages("/objects", "objects", namespace=doc, relation="viewer", subject="user:busy", **at)
            wanted = sorted(t[0] for t in tuples if t[0].startswith(f"{doc}:") and t[1:] == ("viewer", "user:busy"))
            expect(objects == wanted, "objects of user:busy in", doc, "are", len(objects), "instead of", len(wanted))
            subjects = self.pages("/subjects", "subjects", object=f"{doc}:big", relation="viewer", type="user", **at)
            wanted = sorted(t[2] for t in tuples if t[:2] == (f"{doc}:big", "viewer"))
            expect(subjects == wanted, "subjects of", f"{doc}:big", "are", len(subjects), "instead of", len(wanted))
        for subject in ("user:busy", "user:c80", "user:c3", "user:boss", f"team{self.version - 1}:t100#member"):
            found = self.all_tuples(subject=subject, **at)
            wanted = {triple: created_at for triple, created_at in tuples.items() if triple[2] == subject}
            expect(found == wanted, "tuples of", subject, "are", len(found), "instead of", len(wanted))

    def check_new_lists(self):
        self.compare_new_lists(self.tuples)
        doc = f"doc{self.first}:big"
        tree = self.ask("POST", "/expand", json={"object": doc, "relation": "viewer"})["tree"]
        names = sorted(triple[2] for triple in self.tuples if triple[:2] == (doc, "viewer"))
        has(tree, {"set": f"{doc}#viewer", "expression": {"tuples": names}}, "tree")
        for version in self.used:
            # The ways through groups, rewrites and exclusions, back from the subject.
            if version >= 2:
                objects = self.pages("/objects", "objects", namespace=f"file{version}", relation="viewer", subject="user:c100")
                expect(objects == [f"file{version}:f"], "files of user:c100 are", objects)
            if version >= 3:
                objects = self.pages("/objects", "objects", namespace=f"folder{version}", relation="viewer", subject="user:boss")
                expect(objects == sorted([f"folder{version}:top", *(f"folder{version}:k{n}" for n in range(66, 80))]), "folders of user:boss are", objects)
            if version >= 4:
                subjects = self.pages("/subjects", "subjects", object=f"vault{version}:v", relation="viewer", type="user")
                expect(subjects == sorted(f"user:c{n}" for n in range(0, 70, 2)), "viewers of the vault are", subjects)

    def check_new_lists_of_old_states(self):
        for token, picture in self.pictures:
            self.compare_new_lists(picture, at=token)
        for token, triple, is_there in self.some_states()[::3]:
            expect((triple in self.all_tuples(subject=triple[2], at=token)) == is_there, triple, "in the state", token, "is not", is_there)

    def check_mixture(self):
        """What this version adds, with things from before."""
        doc, now = f"doc{self.first}", self.version
        if now >= 2:
            self.define(f"kin{now}", ("member", ["user", f"{doc}#viewer"]))
            self.write((f"kin{now}:x", "member", f"{doc}:big#viewer"))
            self.question(f"kin{now}:x", "member", "user:c80", True)
            self.question(f"kin{now}:x", "member", "user:c3", False)
            body = named((f"{doc}:big", "viewer", f"kin{now}:x#member"))
            refused = self.ask("POST", "/tuples", 409, json=body)
            has(refused["error"], {"code": "subject_not_allowed"}, "an old relation")
        if now >= 3:
            self.define(f"heir{now}", ("parent", [doc]), ("viewer", [], {"union": [{"relation": "viewer", "from": "parent"}]}))
            self.write((f"heir{now}:x", "parent", f"{doc}:big"))
            self.question(f"heir{now}:x", "viewer", "user:c80", True)
            self.question(f"heir{now}:x", "viewer", "user:c3", False)
        for version in self.used if now >= 4 else ():
            if version < 2:
                continue
            # late#viewer takes out late#banned, which takes the old loop#member, which takes late#viewer.
            relations = [{"name": "banned", "subjects": [f"loop{version}#member"]},
                         {"name": "viewer", "subjects": ["user"], "rewrite": {"exclusion": {"base": {"tuples": True}, "subtract": {"relation": "banned"}}}}]
            refused = self.ask("POST", "/namespaces", 409, json={"name": f"late{version}", "relations": relations})
            has(refused["error"], {"code": "exclusion_cycle"}, "a circle through a namespace from before")

    def check_going_on(self):
        latest = max([*self.tuples.values(), *(namespace["created_at"] for namespace in self.namespaces.values())])
        doc, n = f"doc{self.first}", self.version
        # Users of whom nothing else is asked, others for each version.
        old, back, new = (f"{doc}:big", "viewer", f"user:c{85 + n}"), (f"{doc}:big", "viewer", f"user:c{5 + n}"), (f"{doc}:new{n}", "owner", "user:c3")
        same = self.ask("POST", "/tuples", 200, json=named(old))["tuple"]
        expect(same["created_at"] == self.tuples[old], old, "has another created_at when it is written again")
        self.ask("DELETE", "/tuples", 404, params=named(back))
        for triple in (back, new):
            self.write(triple)
            expect(self.tuples[triple] >= latest, "the time of the service ran backwards:", self.tuples[triple], "after", latest)
            expect(self.allowed(*triple) is True, triple, "was written and is not allowed")
        self.remove(old)
        expect(self.allowed(*old) is False, old, "was deleted and is allowed")
        expect(self.all_tuples() == self.tuples, "the tuples after some more changes")
        self.define(f"extra{self.version}", ("r", ["user"]))
        self.ask("POST", "/namespaces", 409, json={"name": doc, "relations": []})
