"""job_scheduler for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

The first part is a small model of the specification: what a job looks like after each thing that can happen to it. `Load` and `Journey` both
compare the service with it.

How `Load` judges answers although many clients work at once: each change to a job has a time at which it was sent and one at which its answer
came, and it took effect in between. So every state of a job is possible from the sending of the change that led to it until the answer to the
next change, and certain from its own answer until the next change is sent. A read is right if there is one moment between its sending and its
answer at which everything it shows was possible. A claim is wrong if a job that should have gone first was certainly waiting all the time.
"""

import bisect
import json
import math
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import httpx
from serve import CLOCK_MS as START_MS
from task import Journey as BaseJourney
from task import Load as BaseLoad
from task import expect, has

STATES = ("waiting", "running", "completed", "failed")
HOUR_MS = 3_600_000
LONGEST_MS = 12 * HOUR_MS  # The longest that a claim can last.
EVER = math.inf
# How the kinds of requests are called in the specification.
KINDS = {
    "enqueue": "`POST /queues/{queue}/jobs` with a key of its own",
    "work": "`POST /queues/{queue}/claims`, then in most cases `complete`, `fail` or `release`, now and then after a `heartbeat`; counted as one",
    "job": "`GET /jobs/{id}`, most of them of the latest jobs",
    "queue": "`GET /queues/{queue}` or `GET /queues`",
    "list": "`GET /queues/{queue}/jobs`, the latest 100, or `GET /queues/{queue}/waiting`, the first 50",
    "revive": "`POST /jobs/{id}/requeue` or `POST /queues/{queue}/dead-letters/requeue`",
    "change": "`POST /jobs/{id}/reschedule` or `POST /jobs/{id}/priority`",
    "fleet": "4 claims, one `POST /heartbeats` for all, then the end of each; counted as one",
    "unique": "`POST /queues/{queue}/jobs` with `unique`, for a few keys",
}
# `waiting` comes with checkpoint 3, `release` and `heartbeat` with 4, `priority` with 5. The ones before must not speak of them.
EARLY_KINDS = {
    "list": (3, "`GET /queues/{queue}/jobs`, the latest 100"),
    "work": (4, "`POST /queues/{queue}/claims`, then in most cases `complete` or `fail`; counted as one"),
    "change": (5, "`POST /jobs/{id}/reschedule`"),
}


class OneOf:
    """Stands for a status where more than one is right: `Load.answer` compares with ==."""

    def __init__(self, *statuses):
        self.statuses = statuses

    def __eq__(self, status):
        return status in self.statuses

    __hash__ = None


class Between:
    """A time that an answer did not tell exactly."""

    def __init__(self, low, high):
        self.low, self.high = low, high

    def __repr__(self):
        return f"{self.low} to {self.high}"


def between(low, high):
    return low if low == high else Between(low, high)


def alike(shown, known):
    """Everything of `known` is shown with the same value."""
    if isinstance(known, dict):
        return isinstance(shown, dict) and all(key in shown and alike(shown[key], value) for key, value in known.items())
    if isinstance(known, Between):
        return type(shown) is int and known.low <= shown <= known.high
    return shown == known and type(shown) is type(known)


def unlike(shown, known):
    """The members in which they differ, for a message."""
    return {key: (shown.get(key, "missing"), value) for key, value in known.items() if key not in shown or not alike(shown[key], value)}


# The model: a job is the object that the service shows, without its payload.


def policy_shown(policy):
    if policy is None:
        return None
    longest = policy.get("max_delay_ms", 86_400_000) if policy["backoff"] == "exponential" else None
    return {**policy, "max_delay_ms": longest}


def delay_after(policy, attempt):
    """How long a job waits after a failed attempt, or None if there is no other."""
    if policy is None or attempt >= policy["max_attempts"]:
        return None
    if policy["backoff"] == "fixed":
        return policy["delay_ms"]
    return min(policy_shown(policy)["max_delay_ms"], policy["delay_ms"] * 2 ** (attempt - 1))


def chosen_time(body, at):
    return max(at, body["run_at"]) if "run_at" in body else at + body.get("delay_ms", 0)


def born(version, number, queue, body, at):
    job = {"id": number, "queue": queue, "state": "waiting", "created_at": at, "attempts": 0, "claim": None, "finished_at": None, "error": None}
    return job | later_members(version) | said(version, body, at)


def later_members(version):
    """What the members added after the first part are on a job that nothing has happened to."""
    added = {2: {"retry": None, "requeues": 0}, 4: {"expirations": 0}, 5: {"priority": 0}, 6: {"unique_key": None}}
    return {name: value for since, members in added.items() if since <= version for name, value in members.items()}


def said(version, body, at):
    """The members that a request to enqueue decides."""
    told = {}
    if version >= 2:
        told |= {"ready_at": chosen_time(body, at), "retry": policy_shown(body.get("retry"))}
    if version >= 5:
        told["priority"] = body.get("priority", 0)
    if version >= 6:
        told["unique_key"] = body["unique"]["key"] if "unique" in body else None
    return told


def claimed(job, worker, at, lasts):
    claim = {"worker": worker, "claimed_at": at, "expires_at": at + lasts}
    if "expirations" in job:
        claim |= {"visibility_ms": lasts, "heartbeats": 0}
    return job | {"state": "running", "attempts": job["attempts"] + 1, "claim": claim}


def extended(job, at, lasts=None):
    claim = job["claim"]
    lasts = lasts or claim["visibility_ms"]
    return job | {"claim": claim | {"expires_at": at + lasts, "visibility_ms": lasts, "heartbeats": claim["heartbeats"] + 1}}


def finished(job, state, at, error=None):
    return job | {"state": state, "claim": None, "finished_at": at, "error": error}


def failed(job, at, error, policy):
    delay = delay_after(policy, job["attempts"])
    if delay is None:
        return finished(job, "failed", at, error)
    return job | {"state": "waiting", "claim": None, "ready_at": at + delay, "error": error}


def released(job, at, delay=None):
    ready = {} if delay is None else {"ready_at": at + delay}
    return job | {"state": "waiting", "claim": None, "attempts": job["attempts"] - 1} | ready


def expired(job, queue_policy):
    """The claim of the job has run out."""
    over = job | ({"expirations": job["expirations"] + 1} if "expirations" in job else {})
    policy = job.get("retry") or queue_policy
    if policy and delay_after(policy, job["attempts"]) is None:
        return finished(over, "failed", job["claim"]["expires_at"], "claim_expired")
    return over | {"state": "waiting", "claim": None}


def requeued(job, at):
    return job | {"state": "waiting", "attempts": 0, "finished_at": None, "ready_at": at, "requeues": job["requeues"] + 1}


def rank(job, now, ageing_ms=None):
    """The job with the lowest rank is claimed first. Before the second part this is the order of the ids."""
    ready = job.get("ready_at", 0)
    risen = (now - ready) // ageing_ms if ageing_ms else 0
    return -min(9, job.get("priority", 0) + risen), ready, job["id"]


def in_order(jobs):
    """As the list of waiting jobs has them."""
    return sorted(jobs, key=lambda job: (job.get("ready_at", 0), job["id"]))


def pages(ask, path, member, **params):
    """All items of a list. `ask(path, params)` returns the JSON of a page."""
    items, after = [], {}
    while True:
        body = ask(path, {"limit": 200, **params, **after})
        items += body[member]
        if body["next"] is None:
            return items
        after = {"after": body["next"]}


class Clock:
    """The clock of the platform. While it is being moved nobody knows what it shows, only what it can show."""

    def __init__(self, server):
        self.server, self.lock = server, Lock()
        now = server.clock(advance_ms=0)
        self.asked = [(0.0, now)]  # (real time, what it can show from then on)
        self.reached = [(0.0, now)]  # (real time, what it shows at least from then on)

    def advance(self, by_ms):
        with self.lock:
            self.asked.append((time.perf_counter(), self.asked[-1][1] + by_ms))
        now = self.server.clock(advance_ms=by_ms)
        with self.lock:
            self.reached.append((time.perf_counter(), max(now, self.reached[-1][1])))

    @staticmethod
    def _shown(marks, at):
        return marks[bisect.bisect_right(marks, (at, EVER)) - 1][1]

    def span(self, sent, answered):
        """The lowest and the highest current time that a request can have had."""
        with self.lock:
            return self._shown(self.reached, sent), self._shown(self.asked, answered)

    def moment(self, at_ms):
        """The first real time at which it can have shown `at_ms`, and the one from which on it certainly did."""
        with self.lock:
            found = []
            for marks in (self.asked, self.reached):
                place = bisect.bisect_left(marks, at_ms, key=lambda mark: mark[1])
                found.append(marks[place][0] if place < len(marks) else EVER)
            return tuple(found)


class Event:
    """Something that happened to a job between two real times. `after` is the job as it was then, or a function of the job before."""

    def __init__(self, sent, answered, after):
        self.sent, self.answered, self.after = sent, answered, after


class Taken:
    """A claim, as its worker knows it."""

    def __init__(self, token, event, lasts):
        self.token, self.event, self.lasts = token, event, lasts
        self.beats = []
        self.end = None  # What the worker made of it. None: it ran out, or still lasts.
        self.released = False

    @property
    def job(self):
        """The job as the worker saw it last."""
        return (self.beats[-1] if self.beats else self.event).after


class Known:
    """What the clients were told of a job."""

    def __init__(self):
        self.birth = None
        self.texts = []  # Its payloads, the latest one last.
        self.changes = []  # Changes to it while it waited, before anybody claimed it.
        self.claims = []
        self.revivals = []  # Times that it was put back after it had failed.


class State:
    """A job as it was for a time: possible from `first` to `last`, certain from `begun` to `over`."""

    def __init__(self, job, first, begun, over, last):
        self.job, self.first, self.begun, self.over, self.last = job, first, begun, over, last


class Tally:
    """How many jobs of a queue were in a state at a time: at least `least`, at most `most`."""

    def __init__(self):
        self.first, self.begun, self.over, self.last = [], [], [], []

    def add(self, state):
        self.first.append(state.first)
        self.last.append(state.last)
        if state.begun < state.over:
            self.begun.append(state.begun)
            self.over.append(state.over)

    def close(self):
        for times in (self.first, self.begun, self.over, self.last):
            times.sort()

    def least(self, at):
        return bisect.bisect_right(self.begun, at) - bisect.bisect_right(self.over, at)

    def most(self, at):
        return bisect.bisect_right(self.first, at) - bisect.bisect_left(self.last, at)

    def times(self, sent, answered):
        for times in (self.first, self.begun, self.over, self.last):
            yield from times[bisect.bisect_left(times, sent) : bisect.bisect_right(times, answered)]


class Load(BaseLoad):
    MIX = {
        1: {"enqueue": 34, "work": 36, "job": 12, "queue": 8, "list": 10},
        2: {"enqueue": 32, "work": 34, "job": 12, "queue": 8, "list": 10, "revive": 4},
        3: {"enqueue": 30, "work": 33, "job": 11, "queue": 8, "list": 10, "revive": 4, "change": 4},
        4: {"enqueue": 29, "work": 31, "job": 10, "queue": 8, "list": 10, "revive": 4, "change": 4, "fleet": 4},
        6: {"enqueue": 23, "work": 31, "job": 10, "queue": 8, "list": 10, "revive": 4, "change": 4, "fleet": 4, "unique": 6},
    }
    # Jobs in all queues, nearly all of them waiting. The local runtime writes its whole state again and again, so 10,000 would take six minutes.
    SIZES = {"small": 200, "large": 4000}
    # The queues with their share of the jobs, and settings as far as the checkpoint knows them.
    QUEUES = {
        "main": (70, {"visibility_ms": 60_000}),
        "retry": (12, {"visibility_ms": 60_000, "retry": {"max_attempts": 3, "backoff": "exponential", "delay_ms": 1000, "max_delay_ms": 3000}}),
        "ageing": (12, {"visibility_ms": 60_000, "ageing_ms": 4000}),
        "side": (6, {}),
    }
    SETTING_SINCE = {"visibility_ms": 1, "retry": 2, "ageing_ms": 5}
    LASTS_MS, VANISHED_MS, TICK_MS = 60_000, 5_000, 1_000
    UNIQUE_KEYS, UNIQUE_MS = 9, 12_000

    def setup(self):
        self.clock = Clock(self.server)
        self.jobs = defaultdict(Known)  # id -> what is known of it
        self.sent = {}  # text of a payload -> (when it was sent first, queue, body)
        self.asked = {}  # worker -> queue; every claim has a worker of its own
        self.told = set()  # workers that got an answer
        self.tokens = set()
        self.empty = []  # (queue, sent, answered): claims that found nothing
        self.looks = []  # (sent, answered, jobs that were shown)
        self.waited, self.listed, self.counted = [], [], []  # the other answers to reads, see the audits
        self.refused = []  # (id, sent, answered, state): it was said not to be in that state
        self.batches = []  # (queue, sent, answered, ids): dead letters that were put back together
        self.wishes = []  # (queue, key, policy, sent, answered, outcome, id): requests for unique jobs
        self.replays = []  # (path, body, headers, status, answer)
        self.untouched = defaultdict(dict)  # queue -> ids that nobody has claimed or changed, as far as known
        self.dead = []  # ids of jobs that failed for good
        self.noes = []  # (what was refused, a path, what has to be shown there in the end), see `refuse`
        self.tails = {}  # queue -> (cursor, the id that it follows)
        self.histories = None
        self.settings, self.names = {}, {}
        for name, (_, settings) in self.QUEUES.items():
            own = {key: value for key, value in settings.items() if self.SETTING_SINCE[key] <= self.checkpoint}
            self.names[name] = f"{name}-{self.seed}"
            self.settings[self.names[name]] = {"visibility_ms": 30_000, "retry": None, "ageing_ms": None} | own
            self.answer("PUT", f"/queues/{self.names[name]}", 201, json=own)
        self.queues = list(self.names.values())
        self.shares = [share for share, _ in self.QUEUES.values()]

    def size(self):
        return len(self.jobs)

    def fill_one(self, chance):
        self.enqueue(chance)
        if chance.random() < 0.05:
            self.work(chance)

    # Asking, and remembering what was said

    def asks(self, method, path, status, **options):
        """(when it was sent, when the answer came, the answer)."""
        sent = time.perf_counter()
        answer = self.answer(method, path, status, **options)
        return sent, time.perf_counter(), answer

    def some_queue(self, chance):
        """In bad times most requests meet on a queue that is nearly empty, so that many workers want the last job."""
        if self.patient and chance.random() < 0.6:
            return self.names["retry"]
        return chance.choices(self.queues, self.shares)[0]

    def right_time(self, at, sent, answered, what):
        low, high = self.clock.span(sent, answered)
        expect(type(at) is int and low <= at <= high, what, at, "is not between", low, "and", high)
        return at

    def maybe_replay(self, chance, path, body, headers, status, answer):
        if chance.random() < 0.1:
            with self.lock:
                self.replays.append((path, body, headers, status, answer))

    def confirm_birth(self, answer, queue, body, sent, answered):
        """A new job was made of this request."""
        job = answer["job"]
        at = self.right_time(job["created_at"], sent, answered, "created_at")
        after = born(self.checkpoint, job["id"], queue, body, at)
        expect(alike(job, after | {"payload": body["payload"]}), "the new job is wrong:", unlike(job, after | {"payload": body["payload"]}))
        with self.lock:
            known = self.jobs[job["id"]]
            expect(known.birth is None, "job", job["id"], "was given twice")
            known.birth = Event(sent, answered, after)
            known.texts.insert(0, body["payload"]["text"])
            if not known.claims:
                self.untouched[queue][job["id"]] = None

    # The kinds of requests

    def body_of_job(self, chance, plain=False):
        body = {"payload": {"text": self.key(), "note": "x" * chance.randint(10, 300)}}
        if self.checkpoint >= 2 and chance.random() < 0.1:
            body["retry"] = {"max_attempts": 2, "backoff": "fixed", "delay_ms": 2000}
        if self.checkpoint >= 3 and chance.random() < 0.1 and not plain:
            body["delay_ms"] = chance.choice((1000, 3000, HOUR_MS))
        if self.checkpoint >= 5 and chance.random() < 0.5:
            body["priority"] = chance.randint(0, 9)
        return body

    def twice(self, asks):
        """The client does not trust the line and asks twice at once: (when the first was sent, when the last answer came, both answers)."""
        with ThreadPoolExecutor(2) as twins:
            answers = list(twins.map(lambda _: asks(), range(2)))
        return min(a[0] for a in answers), max(a[1] for a in answers), [a[2] for a in answers]

    def enqueue(self, chance):
        queue, body = self.some_queue(chance), self.body_of_job(chance)
        path, options = f"/queues/{queue}/jobs", {"headers": {"Idempotency-Key": self.key()}}
        if self.patient and chance.random() < 0.2:
            options = {}  # In bad times some clients do without a key. Whether such a change happened may stay unknown.
        with self.lock:
            self.sent[body["payload"]["text"]] = (time.perf_counter(), queue, body)
        asks = lambda: self.asks("POST", path, 201, json=body, **options)  # noqa: E731
        if self.patient and options and chance.random() < 0.5:
            sent, answered, (answer, other) = self.twice(asks)
            expect(answer == other, "two answers to one enqueue:", answer, other)
        else:
            sent, answered, answer = asks()
        self.confirm_birth(answer, queue, body, sent, answered)
        if options:
            self.maybe_replay(chance, path, body, options["headers"], 201, answer)

    def take(self, chance, queue, lasts=None):
        """Claim a job. Returns (id, what the worker knows), or None if there was none."""
        worker, path = self.key(), f"/queues/{queue}/claims"
        body = {"worker": worker} | ({"visibility_ms": lasts} if lasts else {})
        keyed = not (self.patient and chance.random() < 0.2)
        options = {"headers": {"Idempotency-Key": worker}} if keyed else {}
        with self.lock:
            self.asked[worker] = queue
        asks = lambda: self.asks("POST", path, 200, json=body, **options)  # noqa: E731
        if keyed and chance.random() < (0.5 if self.patient else 0.15):
            # A claim that finds nothing binds no key, so one of the two can still find a job.
            sent, answered, answers = self.twice(asks)
            given = [one for one in answers if one["job"] is not None]
            expect(len(given) < 2 or given[0] == given[1], "two answers to one claim")
            answer = given[0] if given else answers[0]
        else:
            sent, answered, answer = asks()
        with self.lock:
            self.told.add(worker)
        if answer["job"] is None:
            expect(answer["token"] is None, "a token without a job")
            with self.lock:
                self.empty.append((queue, sent, answered))
            return None
        if keyed:
            self.maybe_replay(chance, path, body, options["headers"], 200, answer)
        return self.confirm_claim(answer, queue, worker, lasts or self.settings[queue]["visibility_ms"], sent, answered)

    def confirm_claim(self, answer, queue, worker, lasts, sent, answered):
        job, token = answer["job"], answer["token"]
        at = self.right_time(job["claim"]["claimed_at"], sent, answered, "claimed_at")
        # What the job was before is not known here. That it follows from what came before is a matter of the audits.
        shown = {name: value for name, value in job.items() if name in born(self.checkpoint, 0, queue, {}, 0)}
        wanted = claimed(shown | {"attempts": job["attempts"] - 1}, worker, at, lasts) | {"queue": queue, "finished_at": None}
        expect(alike(job, wanted), "the claimed job is wrong:", unlike(job, wanted))
        expect(type(token) is str and 1 <= len(token) <= 200, "token", token)
        taken = Taken(token, Event(sent, answered, shown), lasts)
        with self.lock:
            expect(job["payload"]["text"] in self.sent, "nobody sent the payload", job["payload"])
            expect(token not in self.tokens, "the token", token, "was given twice")
            self.tokens.add(token)
            self.jobs[job["id"]].claims.append(taken)
            self.untouched[queue].pop(job["id"], None)
        return job["id"], taken

    def with_token(self, taken, number, action, more, foresee):
        """Do something under a claim. `foresee(answered job)` says what the job has to be then. Returns an event, or None if the claim had
        run out, which has to be true."""
        path, body = f"/jobs/{number}/{action}", {"token": taken.token, **more}
        headers = {"Idempotency-Key": self.key()}
        sent, answered, answer = self.asks("POST", path, OneOf(200, 409), json=body, headers=headers)
        low, high = self.clock.span(sent, answered)
        ends = taken.job["claim"]["expires_at"]
        if "error" in answer:
            has(answer["error"], {"code": "claim_lost"}, action)
            expect(high >= ends, f"{action} of job {number}: the claim lasts until {ends} and was lost by {high}")
            return None
        expect(low < ends, f"{action} of job {number}: the claim had run out at {ends}, and it was {low}")
        after = foresee(answer["job"], lambda at: self.right_time(at, sent, answered, f"the time of {action}"))
        expect(alike(answer["job"], after), action, "of job", number, "is wrong:", unlike(answer["job"], after))
        return Event(sent, answered, after)

    def beat(self, chance, number, taken):
        lasts = chance.choice((None, self.LASTS_MS, 2 * self.LASTS_MS))
        used = lasts or taken.job["claim"]["visibility_ms"]
        event = self.with_token(taken, number, "heartbeat", {"visibility_ms": lasts} if lasts else {},
                                lambda job, at: extended(taken.job, at(job["claim"]["expires_at"] - used), used))
        if event:
            taken.beats.append(event)
        return event is not None

    def finish(self, chance, number, taken):
        """Say how it went: done, failed, failed for good, or given back."""
        way = chance.random()
        if way < 0.65:
            end = self.with_token(taken, number, "complete", {}, lambda job, at: finished(taken.job, "completed", at(job["finished_at"])))
        elif way < 0.92 or self.checkpoint < 4:
            error = f"broken {self.key()}"
            final = self.checkpoint >= 2 and chance.random() < 0.4
            policy = None if final else taken.job.get("retry") or self.settings[taken.job["queue"]]["retry"]
            delay = delay_after(policy, taken.job["attempts"])
            end = self.with_token(taken, number, "fail", {"error": error} | ({"retry": False} if final else {}), lambda job, at: failed(
                taken.job, at(job["finished_at"] if delay is None else job["ready_at"] - delay), error, policy))
            if end and delay is None:
                with self.lock:
                    self.dead.append(number)
        else:
            delay = chance.choice((0, 2000))
            end = self.with_token(taken, number, "release", {"delay_ms": delay},
                                  lambda job, at: released(taken.job, at(job["ready_at"] - delay), delay))
            taken.released = end is not None
        taken.end = end

    def work(self, chance):
        """A worker takes a job, does it and says how it went. Some vanish, and time goes on now and then so that their claims run out."""
        if chance.random() < 0.1:
            self.clock.advance(self.TICK_MS)
        vanishes = chance.random() < 0.12
        found = self.take(chance, self.some_queue(chance), self.VANISHED_MS if vanishes else chance.choice((None, self.LASTS_MS)))
        if found is None or vanishes:
            return
        if self.checkpoint >= 4 and chance.random() < 0.3 and not self.beat(chance, *found):
            return
        self.finish(chance, *found)

    def fleet(self, chance):
        """A worker with several jobs keeps all its claims alive with one request."""
        queue = self.some_queue(chance)
        found = [one for one in (self.take(chance, queue, self.LASTS_MS) for _ in range(4)) if one]
        if not found:
            return
        body = {"claims": [{"job_id": number, "token": taken.token} for number, taken in found], "visibility_ms": 2 * self.LASTS_MS}
        sent, answered, answer = self.asks("POST", "/heartbeats", 200, json=body, headers={"Idempotency-Key": self.key()})
        expect([entry["job_id"] for entry in answer["results"]] == [number for number, _ in found], "results of the heartbeats")
        for (number, taken), entry in zip(found, answer["results"]):
            ends = taken.job["claim"]["expires_at"]
            low, high = self.clock.span(sent, answered)
            if entry["ok"]:
                expect(low < ends, "heartbeat of job", number, "after the claim had run out")
                at = self.right_time(entry["expires_at"] - 2 * self.LASTS_MS, sent, answered, "the time of the heartbeat")
                taken.beats.append(Event(sent, answered, extended(taken.job, at, 2 * self.LASTS_MS)))
                self.finish(chance, number, taken)
            else:
                expect(entry["code"] == "claim_lost" and high >= ends, "heartbeat of job", number, entry)

    def revive(self, chance):
        """Put back one job that failed, or the first ones of a queue."""
        headers = {"Idempotency-Key": self.key()}
        with self.lock:
            number = self.dead.pop(chance.randrange(len(self.dead))) if self.dead else None
        if number is None or chance.random() < 0.4:
            queue = self.some_queue(chance)
            sent, answered, answer = self.asks("POST", f"/queues/{queue}/dead-letters/requeue", 200, json={"limit": 5}, headers=headers)
            expect(len(set(answer["requeued"])) == len(answer["requeued"]) <= 5, "requeued", answer["requeued"])
            at = between(*self.clock.span(sent, answered))
            with self.lock:
                self.batches.append((queue, sent, answered, answer["requeued"]))
                for one in answer["requeued"]:
                    self.jobs[one].revivals.append(Event(sent, answered, lambda job: requeued(job, at)))
                if number is not None and number not in answer["requeued"]:
                    self.dead.append(number)
            return
        sent, answered, answer = self.asks("POST", f"/jobs/{number}/requeue", OneOf(200, 409), json={}, headers=headers)
        if "error" in answer:
            has(answer["error"], {"code": "job_not_failed"}, "requeue")
            with self.lock:
                self.refused.append((number, sent, answered, "failed"))
            return
        self.right_time(answer["job"]["ready_at"], sent, answered, "ready_at")
        with self.lock:
            self.jobs[number].revivals.append(Event(sent, answered, lambda job: requeued(job, answer["job"]["ready_at"])))
            self.looks.append((sent, answered, [answer["job"]]))

    def change(self, chance):
        """Give a waiting job another time or another priority, now and then one that is about to be claimed."""
        queue = self.some_queue(chance)
        with self.lock:
            ids = self.untouched[queue]
            if not ids:
                return
            number = next(iter(ids)) if chance.random() < 0.5 else chance.choice(list(ids))
            del ids[number]
        body = {"delay_ms": chance.choice((0, 2000))}
        if self.checkpoint >= 5 and chance.random() < 0.6:
            body = {"priority": chance.randint(0, 9)}
        path = f"/jobs/{number}/{'priority' if 'priority' in body else 'reschedule'}"
        sent, answered, answer = self.asks("POST", path, OneOf(200, 409), json=body, headers={"Idempotency-Key": self.key()})
        if "error" in answer:
            has(answer["error"], {"code": "job_not_waiting"}, path)
            with self.lock:
                self.refused.append((number, sent, answered, "waiting"))
            return
        if "priority" in body:
            told = body
        else:
            at = self.right_time(answer["job"]["ready_at"] - body["delay_ms"], sent, answered, "the time of the change")
            told = {"ready_at": at + body["delay_ms"]}
        has(answer["job"], {"id": number, "state": "waiting", **told}, "the changed job")
        with self.lock:
            self.jobs[number].changes.append((self.stage(answer["job"]), Event(sent, answered, lambda job: job | told)))

    @staticmethod
    def stage(job):
        """Where a waiting job is in its history: how often it was put back, and claimed since. A job that was put back begins with 0 attempts again."""
        return job.get("requeues", 0), job["attempts"]

    def unique(self, chance):
        """Producers that ask for the same work again and again."""
        number = chance.randrange(self.UNIQUE_KEYS)
        policy = "replace" if number % 3 == 0 else chance.choice(("reject", "coalesce"))
        queue, key = self.queues[number % len(self.queues)], f"key-{number}"
        body = self.body_of_job(chance, plain=True) | {"unique": {"key": key, "window_ms": self.UNIQUE_MS, "policy": policy}}
        text, headers = body["payload"]["text"], {"Idempotency-Key": self.key()}
        with self.lock:
            self.sent[text] = (time.perf_counter(), queue, body)
        path = f"/queues/{queue}/jobs"
        sent, answered, answer = self.asks("POST", path, OneOf(200, 201, 409), json=body, headers=headers)
        if "error" in answer:
            expect(policy == "reject", "refused with the policy", policy)
            has(answer["error"], {"code": "duplicate_job"}, "unique")
            outcome, job = "rejected", {"id": answer["error"]["job_id"]}
        else:
            outcome, job = answer["outcome"], answer["job"]
            expect(outcome in ("created", {"coalesce": "coalesced", "replace": "replaced"}.get(policy)), outcome, "with", policy)
        if outcome == "created":
            self.confirm_birth(answer, queue, body, sent, answered)
        elif outcome == "coalesced":
            expect(job["payload"]["text"] in self.sent, "nobody sent the payload", job["payload"])
        elif outcome == "replaced":
            at = self.right_time(job["ready_at"], sent, answered, "ready_at")
            told = said(self.checkpoint, body, at)
            has(job, {"payload": body["payload"], "state": "waiting", **told}, "the replaced job")
        with self.lock:
            self.wishes.append((queue, key, policy, sent, answered, outcome, job))
            if outcome == "coalesced":
                self.looks.append((sent, answered, [job]))
            elif outcome == "replaced":
                self.untouched[queue].pop(job["id"], None)
                known = self.jobs[job["id"]]
                known.texts.append(text)
                known.changes.append((self.stage(job), Event(sent, answered, lambda before: before | told)))

    def job(self, chance):
        with self.lock:
            number = chance.choice(list(self.jobs)[-200:] if chance.random() < 0.7 else list(self.jobs))
        sent, answered, answer = self.asks("GET", f"/jobs/{number}", 200)
        expect(answer["job"]["id"] == number, "another job than", number)
        expect(answer["job"]["payload"]["text"] in self.sent, "nobody sent the payload", answer["job"]["payload"])
        with self.lock:
            self.looks.append((sent, answered, [answer["job"]]))

    def queue(self, chance):
        """One queue with its counts, or all of them, which have to be true at the same moment."""
        if chance.random() < 0.6:
            queue = self.some_queue(chance)
            sent, answered, answer = self.asks("GET", f"/queues/{queue}", 200)
            shown = [answer["queue"]]
        else:
            sent, answered, answer = self.asks("GET", "/queues", 200)
            shown = answer["queues"]
            expect([q["name"] for q in shown] == sorted(self.queues), "the queues are", [q["name"] for q in shown])
        with self.lock:
            self.counted.append((sent, answered, {q["name"]: q["counts"] for q in shown}))

    def list(self, chance):
        """The latest jobs of a queue, or those that are next. Both change all the time. An answer that is put together from two moments only shows if
        somebody commits between two reads of one request, so in bad times there are more of them."""
        for _ in range(5 if self.patient else 1):
            self.one_list(chance)

    def one_list(self, chance):
        queue = self.some_queue(chance)
        if self.checkpoint >= 3 and chance.random() < 0.5:
            sent, answered, answer = self.asks("GET", f"/queues/{queue}/waiting", 200, params={"limit": 50})
            jobs, after = answer["jobs"], None
            expect(jobs == in_order(jobs) and all(job["state"] == "waiting" for job in jobs), "the waiting jobs of", queue)
        else:
            cursor, after = self.tails.get(queue, (None, 0))
            params = {"limit": 100} | ({"after": cursor} if cursor else {})
            sent, answered, answer = self.asks("GET", f"/queues/{queue}/jobs", 200, params=params)
            jobs = answer["jobs"]
            expect([job["id"] for job in jobs] == sorted({job["id"] for job in jobs} - set(range(after + 1))), "the jobs of", queue)
            if answer["next"]:
                with self.lock:
                    self.tails[queue] = max(self.tails.get(queue, (None, 0)), (answer["next"], jobs[-1]["id"]), key=lambda tail: tail[1])
        limit = 100 if after is not None else 50
        expect(len(jobs) == limit if answer["next"] else len(jobs) <= limit, "a page has", len(jobs), "jobs and next", answer["next"])
        expect(all(job["queue"] == queue and "payload" not in job for job in jobs), "the jobs of", queue)
        with self.lock:
            self.looks.append((sent, answered, jobs))
            if after is None:
                self.waited.append((queue, sent, answered, jobs, answer["next"] is None))
            else:
                self.listed.append((queue, sent, answered, after, [job["id"] for job in jobs], answer["next"] is None))

    # For the part `refusals`

    # What a client is told no about, and since which checkpoint. The first hurts most: its client is told that there is no job, and if the claim is
    # carried out later, a job runs of which no worker knows.
    NOES = {"nothing_to_claim": 1, "no_such_queue": 1, "not_failed": 2, "not_waiting": 3, "key_is_held": 6}

    def refuse(self, number, about_to_refuse):
        """Send a request that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known.
        `about_to_refuse` is called right before that request, when everything before it is answered."""
        self.ask("/queues")  # Wait until the service is back.
        kinds = [kind for kind, since in self.NOES.items() if since <= self.checkpoint]
        return getattr(self, kinds[number % len(kinds)])(f"late-{self.seed}-{number}", about_to_refuse)

    def is_refused(self, about_to_refuse, path, body, status, code=None):
        about_to_refuse()
        headers = {"Idempotency-Key": self.key()} if self.random.random() < 0.5 else {}
        try:
            response = self.http.post(path, json=body, headers=headers)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        expect(response.status_code == status, path, "was not refused:", response.status_code, response.text)
        answer = response.json()
        expect(answer["error"]["code"] == code if code else answer["job"] is None, path, "was not refused:", answer)
        return True

    def does(self, path, body, status=200):
        return self.answer("POST", path, status, json=body, headers={"Idempotency-Key": self.key()})

    def new_queue(self, queue):
        self.answer("PUT", f"/queues/{queue}", OneOf(200, 201), json={})

    def running_job(self, queue, **more):
        """(id, token) of a job in a queue of its own that a worker has."""
        self.new_queue(queue)
        self.does(f"/queues/{queue}/jobs", {"payload": queue, **more}, 201)
        got = self.does(f"/queues/{queue}/claims", {"worker": queue, "visibility_ms": HOUR_MS})
        return got["job"]["id"], got["token"]

    def stays(self, what, number, answer):
        """In the end the job has to be as this answer shows it."""
        self.noes.append((what, f"/jobs/{number}", {"job": answer["job"]}))
        return True

    def nothing_to_claim(self, queue, about_to_refuse):
        self.new_queue(queue)
        if not self.is_refused(about_to_refuse, f"/queues/{queue}/claims", {"worker": "was told no", "visibility_ms": HOUR_MS}, 200):
            return False
        made = self.does(f"/queues/{queue}/jobs", {"payload": queue}, 201)
        return self.stays("a claim that found nothing", made["job"]["id"], made)

    def no_such_queue(self, queue, about_to_refuse):
        if not self.is_refused(about_to_refuse, f"/queues/{queue}/jobs", {"payload": queue}, 404, "queue_not_found"):
            return False
        self.new_queue(queue)
        self.noes.append(("a job for a queue that was not there", f"/queues/{queue}/jobs", {"jobs": []}))
        return True

    def not_failed(self, queue, about_to_refuse):
        number, token = self.running_job(queue)
        if not self.is_refused(about_to_refuse, f"/jobs/{number}/requeue", {}, 409, "job_not_failed"):
            return False
        return self.stays("a requeue of a job that had not failed", number, self.does(f"/jobs/{number}/fail", {"token": token}))

    def not_waiting(self, queue, about_to_refuse):
        number, token = self.running_job(queue, retry={"max_attempts": 5, "backoff": "fixed", "delay_ms": 0})
        if not self.is_refused(about_to_refuse, f"/jobs/{number}/reschedule", {"delay_ms": HOUR_MS}, 409, "job_not_waiting"):
            return False
        return self.stays("another time for a job that was not waiting", number, self.does(f"/jobs/{number}/fail", {"token": token}))

    def key_is_held(self, queue, about_to_refuse):
        self.new_queue(queue)
        body = {"payload": queue, "unique": {"key": queue, "window_ms": 1000, "policy": "reject"}}
        first = self.does(f"/queues/{queue}/jobs", body, 201)
        if not self.is_refused(about_to_refuse, f"/queues/{queue}/jobs", body, 409, "duplicate_job"):
            return False
        # The refused request keeps its stamp. Only a change makes the later time the current one for it too.
        self.clock.advance(1000)
        second = self.does(f"/queues/{queue}/jobs", {"payload": "later"}, 201)
        jobs = [{name: value for name, value in one["job"].items() if name != "payload"} for one in (first, second)]
        self.noes.append(("a job whose key was held", f"/queues/{queue}/jobs", {"jobs": jobs}))
        return True

    def audit_refusals(self):
        expect(self.noes, "nothing was refused")
        undone = []
        for what, path, wanted in self.noes:
            shown = self.ask(path)
            if not alike({name: shown[name] for name in wanted}, wanted) or len(shown.get("jobs", ())) != len(wanted.get("jobs", ())):
                undone.append(what)
        expect(not undone, len(undone), "of", len(self.noes), "refusals did not last:", dict(Counter(undone)))

    # When it is quiet

    def audits(self):
        found = [("every confirmed job is there once, and nothing else", self.audit_jobs),
                 ("every job went from state to state as its clients were told", self.audit_histories),
                 ("no job was given to two workers", self.audit_claims),
                 ("counts and lists agree with the jobs", self.audit_lists),
                 ("claims got the job that was first", self.audit_order),
                 ("every job that was shown was so at one moment", self.audit_looks),
                 ("all counts were true at one moment", self.audit_counts),
                 ("repeated requests get the same answer", self.audit_replays)]
        if self.checkpoint >= 4:
            found.append(("the attempts of a job are its claims", self.audit_attempts))
        if self.checkpoint >= 6:
            found.append(("a unique key has one job at a time", self.audit_unique))
        # This one changes everything, so it comes last.
        found.append(("every job that waits can be claimed, in the right order", self.audit_drain))
        return found

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def read_all(self):
        return {job["id"]: job for queue in self.queues for job in pages(self.ask, f"/queues/{queue}/jobs", "jobs")}

    def audit_jobs(self):
        self.stored = self.read_all()
        stored = self.stored
        expect(sorted(stored) == list(range(1, len(stored) + 1)), "jobs are not numbered without gaps:", len(stored), "up to", max(stored))
        lost = [number for number, known in self.jobs.items() if known.birth and number not in stored]
        expect(not lost, len(lost), "confirmed jobs are lost:", lost[:10])
        # Of a job that nobody was told of the payload says who sent it. Of the others some are looked at again.
        silent = [number for number in stored if not self.jobs[number].birth]
        others = sorted(set(stored) - set(silent))
        looked = silent + (others if self.patient else self.random.sample(others, min(400, len(others))))
        with ThreadPoolExecutor(8) as pool:
            payloads = dict(zip(looked, pool.map(lambda number: self.ask(f"/jobs/{number}")["job"]["payload"], looked)))
        for number in silent:
            text = payloads[number]["text"]
            expect(text in self.sent, "nobody sent", text)
            sent, queue, body = self.sent[text]
            known = self.jobs[number]
            after = born(self.checkpoint, number, queue, body, stored[number]["created_at"])
            known.birth, known.texts = Event(sent, EVER, after), [text]
        for number, payload in payloads.items():
            texts = self.jobs[number].texts
            expect(payload["text"] in texts, "job", number, "has the payload", payload["text"], "and not", texts)
            expect(payload == self.sent[payload["text"]][2]["payload"], "payload of job", number)
        texts = Counter(text for number in stored for text in self.jobs[number].texts)
        expect(max(texts.values()) == 1, "enqueued twice:", [text for text, count in texts.items() if count > 1][:5])
        times = [stored[number]["created_at"] for number in sorted(stored)]
        expect(times == sorted(times), "the time ran backwards from one job to the next")

    def told_all(self):
        """The states of every job, from all that its clients were told: {id: [State]}. None for a job of which something is unknown, because a claim
        got no answer. Fails if they do not follow from each other."""
        if self.histories is None:
            expect(getattr(self, "stored", None), "the jobs could not be read")
            wrong = []
            self.histories = {}
            for number, known in self.jobs.items():
                try:
                    self.histories[number] = self.states(number, known)
                except AssertionError as error:
                    self.histories[number] = None
                    wrong.append(str(error))
            self.wrong = wrong
        return self.histories

    def states(self, number, known):
        events = self.events(number, known)
        if events is None:
            return None
        states, job = [], None
        for place, event in enumerate(events):
            before = job
            job = event.after(before) if callable(event.after) else event.after
            following = events[place + 1] if place + 1 < len(events) else Event(EVER, EVER, None)
            states.append(State(job, event.sent, event.answered, following.sent, following.answered))
        return states

    def events(self, number, known):
        """What happened to a job, in its order. The numbers of attempts and requeues give the order of the claims."""
        policy = self.settings[known.birth.after["queue"]]["retry"]
        events, changes = [known.birth], list(known.changes)
        lives = defaultdict(list)
        for taken in known.claims:
            lives[taken.event.after.get("requeues", 0)].append(taken)
        if any(taken.released for taken in known.claims) and changes:
            return None  # Whether it was changed before or after it was given back is not always clear.

        def add_changes(*stage):
            events.extend(event for at, event in sorted(changes, key=lambda change: change[1].answered) if at == stage)

        overlapping = sorted((event.sent, event.answered) for _, event in changes)
        if any(later[0] < earlier[1] for earlier, later in zip(overlapping, overlapping[1:])):
            return None
        for life in range(len(known.revivals) + 1):
            if life:
                events.append(sorted(known.revivals, key=lambda event: event.answered)[life - 1])
            add_changes(life, 0)
            count = 0
            for taken in sorted(lives.pop(life, []), key=lambda one: (one.event.after["attempts"], not one.released, one.event.sent)):
                attempts = taken.event.after["attempts"]
                if attempts != count + 1:
                    expect(attempts > count, "job", number, "was given twice in attempt", attempts)
                    return None  # Somebody claimed it and was not told.
                self.follows(number, events, taken)
                events.append(taken.event)
                events.extend(taken.beats)
                if taken.end:
                    events.append(taken.end)
                else:
                    begun, over = self.clock.moment(taken.job["claim"]["expires_at"])
                    if begun < EVER:
                        events.append(Event(begun, over, lambda job: expired(job, policy)))
                count = attempts - 1 if taken.released else attempts
                add_changes(life, count)
        if lives:
            return None  # It was put back by a request that got no answer. There is no such request so far.
        if self.stored[number]["attempts"] != count or self.stored[number].get("requeues", 0) != len(known.revivals):
            return None
        return events

    def follows(self, number, events, taken):
        """The job that a worker got is the one that was there before."""
        job = None
        for event in events:
            job = event.after(job) if callable(event.after) else event.after
        now = taken.event.after
        wanted = claimed(job, now["claim"]["worker"], now["claim"]["claimed_at"], taken.lasts)
        expect(alike(now, wanted), "job", number, "was given with", unlike(now, wanted))
        expect(job["state"] == "waiting", "job", number, "was given although it was", job["state"])

    def audit_histories(self):
        histories = self.told_all()
        expect(not self.wrong, len(self.wrong), "jobs, for example:", self.wrong[:3])
        unclear = 0
        for number, states in histories.items():
            if states is None:
                unclear += 1
                self.legal(self.stored[number], self.jobs[number])
            else:
                last = states[-1].job
                expect(alike(self.stored[number], last), "job", number, "is not as it was left:", unlike(self.stored[number], last))
        silent = len(set(self.asked) - self.told)
        possible = silent + sum(bool(known.changes) for known in self.jobs.values())
        expect(unclear <= possible, unclear, "jobs have a history that nobody can explain, and only", possible, "may")
        # Claims that nobody was told of: no more than there were claims without an answer.
        counted = sum(job["attempts"] for number, job in self.stored.items() if job.get("requeues", 0) == 0)
        told = sum(1 for number, known in self.jobs.items() if self.stored[number].get("requeues", 0) == 0
                   for taken in known.claims if not taken.released)
        expect(told <= counted <= told + silent, "jobs count", counted, "claims, and", told, "were answered,", silent, "not")

    def legal(self, job, known):
        """A job with a claim that nobody was told of can still not be anything."""
        expect(job["state"] in STATES and (job["claim"] is None) == (job["state"] != "running"), "job", job["id"], "is", job)
        expect((job["finished_at"] is None) == (job["state"] in ("waiting", "running")), "job", job["id"], "is", job)
        ended = [taken.end.after["state"] for taken in known.claims if taken.end]
        if "completed" in ended:
            expect(job["state"] == "completed", "job", job["id"], "was completed and is", job["state"])
        if job["claim"]:
            expect(job["claim"]["worker"] in self.asked, "nobody is called", job["claim"]["worker"])

    def audit_claims(self):
        """For each job, no claim was made before the one before it was over."""
        for number, known in self.jobs.items():
            claims = sorted(known.claims, key=lambda taken: (taken.event.after["claim"]["claimed_at"], taken.event.answered))
            for one, two in zip(claims, claims[1:]):
                since = two.event.after["claim"]["claimed_at"]
                if one.end:
                    over = one.end.sent <= two.event.answered or two.end and two.end.sent <= one.event.answered
                else:
                    over = one.job["claim"]["expires_at"] <= since
                expect(over, "job", number, "was given to", two.job["claim"]["worker"], "while", one.job["claim"]["worker"], "had it")
            completions = sum(1 for taken in claims if taken.end and taken.end.after["state"] == "completed")
            expect(completions <= 1, "job", number, "was completed", completions, "times")

    def audit_lists(self):
        for queue in self.queues:
            jobs = [job for job in self.stored.values() if job["queue"] == queue]
            shown = self.ask(f"/queues/{queue}")["queue"]
            counts = Counter(job["state"] for job in jobs)
            wanted = {"counts": {state: counts[state] for state in STATES}}
            wanted |= {name: value for name, value in self.settings[queue].items() if self.SETTING_SINCE[name] <= self.checkpoint}
            if "retry" in wanted:
                wanted["retry"] = policy_shown(wanted["retry"])
            waiting = in_order(job for job in jobs if job["state"] == "waiting")
            if self.checkpoint >= 3:
                wanted["next_ready_at"] = waiting[0]["ready_at"] if waiting else None
                expect(pages(self.ask, f"/queues/{queue}/waiting", "jobs") == waiting, "the waiting jobs of", queue)
            has(shown, wanted, queue)
            if self.checkpoint >= 2:
                dead = sorted((job for job in jobs if job["state"] == "failed"), key=lambda job: (job["finished_at"], job["id"]))
                expect(pages(self.ask, f"/queues/{queue}/dead-letters", "jobs") == dead, "the dead letters of", queue)

    def surely(self, state):
        """{queue: [State]}: the times in which jobs were certainly in this state."""
        found = defaultdict(list)
        for states in self.told_all().values():
            for one in states or ():
                if one.job["state"] == state and one.begun < one.over:
                    found[one.job["queue"]].append(one)
        return found

    def audit_order(self):
        """No claim passed over a job that was certainly waiting and came first, and none was told that there is nothing."""
        sure = self.surely("waiting")
        for queue in self.queues:
            asked = [(taken.event.sent, taken.event.answered, taken.event.after) for known in self.jobs.values() for taken in known.claims
                     if taken.event.after["queue"] == queue]
            asked += [(sent, answered, None) for name, sent, answered in self.empty if name == queue]
            begins = sorted(sure[queue], key=lambda one: one.begun)
            ends = sorted(sure[queue], key=lambda one: one.over)
            lanes, begun, ended = defaultdict(list), 0, 0  # priority -> [(ready_at, id, certain until)] of the jobs that wait now
            for sent, answered, got in sorted(asked, key=lambda claim: claim[0]):
                while begun < len(begins) and begins[begun].begun <= sent:
                    bisect.insort(lanes[begins[begun].job.get("priority", 0)], self.standing(begins[begun]))
                    begun += 1
                while ended < len(ends) and ends[ended].over < sent:
                    lane, place = lanes[ends[ended].job.get("priority", 0)], self.standing(ends[ended])
                    del lane[bisect.bisect_left(lane, place)]
                    ended += 1
                self.passed_over(queue, lanes, sent, answered, got)

    @staticmethod
    def standing(state):
        ready = state.job.get("ready_at", 0)
        return (ready.high if isinstance(ready, Between) else ready), state.job["id"], state.over

    def passed_over(self, queue, lanes, sent, answered, got):
        ageing = self.settings[queue]["ageing_ms"]
        now = got["claim"]["claimed_at"] if got else self.clock.span(sent, answered)[0]
        for priority, lane in lanes.items():
            for ready, number, until in lane:
                waiting = {"id": number, "ready_at": ready, "priority": priority}
                if ready > now or got and rank(waiting, now, ageing) >= rank(got, now, ageing):
                    break
                expect(until < answered, f"a claim on {queue} at {now} got", got and rank(got, now, ageing), "although", rank(waiting, now, ageing), "waited")

    def audit_looks(self):
        histories = self.told_all()
        for sent, answered, jobs in self.looks:
            windows = []
            for job in jobs:
                states = histories.get(job["id"], ())
                expect(states != (), "job", job["id"], "was shown and does not exist")
                if states is None:
                    continue
                fitting = [(one.first, one.last) for one in states if one.first <= answered and one.last >= sent and alike(job, one.job)]
                expect(fitting, "job", job["id"], "was never as shown while it was asked for:", {k: v for k, v in job.items() if k != "payload"})
                windows.append(fitting)
            moments = [sent] + [first for window in windows for first, _ in window if sent < first <= answered]
            expect(any(all(any(first <= at <= last for first, last in window) for window in windows) for at in moments),
                   "the jobs", [job["id"] for job in jobs][:5], "... were never all as shown at one moment")
        self.audit_pages()

    def audit_pages(self):
        """Nothing is missing on a page."""
        births = defaultdict(list)
        for number, known in self.jobs.items():
            births[known.birth.after["queue"]].append((number, known.birth.answered))
        for queue, sent, _, after, ids, whole in self.listed:
            shown, last = set(ids), EVER if whole else ids[-1]
            missing = [number for number, since in births[queue] if since < sent and after < number <= last and number not in shown]
            expect(not missing, "the list of", queue, "left out", missing[:5])
        for kind, answers in (("waiting", self.waited),):
            sure = self.surely(kind) if answers else {}
            for queue, sent, answered, jobs, whole in answers:
                shown = {job["id"] for job in jobs}
                last = (EVER, 0) if whole else (jobs[-1]["ready_at"], jobs[-1]["id"])
                missing = [one.job["id"] for one in sure[queue] if one.begun <= sent and one.over >= answered and self.standing(one)[:2] < last
                           and one.job["id"] not in shown]
                expect(not missing, "the waiting jobs of", queue, "left out", missing[:5])
        for number, sent, answered, state in self.refused:
            states = histories = self.told_all()[number]
            expect(states is None or any(one.job["state"] != state and one.first <= answered and one.last >= sent for one in histories),
                   "job", number, "was refused for not being", state, "and was")
        dead = self.surely("failed")
        for queue, sent, answered, ids in self.batches:
            # A job can fail, be put back and fail again. What counts is the failure that this request has ended.
            sure = {one.job["id"]: one.job["finished_at"] for one in dead[queue] if one.begun <= sent <= one.over}
            order = [(sure[number], number) for number in ids if number in sure]
            expect(order == sorted(order), "dead letters of", queue, "were put back in the order", ids)
            kept = [one.job["id"] for one in dead[queue] if one.begun <= sent and one.over >= answered and one.job["id"] not in ids
                    and (len(ids) < 5 or (one.job["finished_at"], one.job["id"]) < max(order, default=(0, 0)))]
            expect(not kept, "dead letters of", queue, "were passed over:", kept[:5])

    def audit_counts(self):
        """There is one moment at which all the numbers of an answer were possible."""
        tallies = {(queue, state): Tally() for queue in self.queues for state in STATES}
        for number, states in self.told_all().items():
            birth = self.jobs[number].birth
            for one in states or ():
                tallies[one.job["queue"], one.job["state"]].add(one)
            if states is None:
                for state in STATES:
                    tallies[birth.after["queue"], state].add(State(None, birth.sent, EVER, EVER, EVER))
        for tally in tallies.values():
            tally.close()
        for sent, answered, shown in self.counted:
            numbers = [(tallies[queue, state], count) for queue, counts in shown.items() for state, count in counts.items()]
            moments = {sent} | {at for tally, _ in numbers for at in tally.times(sent, answered)}
            expect(any(all(tally.least(at) <= count <= tally.most(at) for tally, count in numbers) for at in moments), "never true:", shown)

    def audit_replays(self):
        for path, body, headers, status, answer in self.replays[:400]:
            again = self.answer("POST", path, status, json=body, headers=headers)
            expect(again == answer, "replay of", path, headers, "is", again, "and was", answer)
        if self.replays:
            path, body, headers, _, _ = self.replays[0]
            has(self.answer("POST", path, 409, json=body | {"more": 1}, headers=headers)["error"], {"code": "idempotency_conflict"}, "another body")

    def audit_attempts(self):
        """Each claim that a worker was told of is there once, with its end, and there are no others but those that got no answer."""
        numbers = [number for number, known in self.jobs.items() if known.claims or self.stored[number]["attempts"]]
        if not self.patient:
            numbers = self.random.sample(numbers, min(300, len(numbers)))
        with ThreadPoolExecutor(8) as pool:
            lists = list(pool.map(lambda number: pages(self.ask, f"/jobs/{number}/attempts", "attempts"), numbers))
        workers = Counter(entry["worker"] for entries in lists for entry in entries)
        expect(max(workers.values(), default=1) == 1, "one claim, several attempts:", [w for w, count in workers.items() if count > 1][:5])
        for number, entries in zip(numbers, lists):
            expect([entry["number"] for entry in entries] == list(range(1, len(entries) + 1)), "numbers of the attempts of job", number)
            shown = {entry["worker"]: entry for entry in entries}
            for taken in self.jobs[number].claims:
                has(shown.pop(taken.job["claim"]["worker"], None), self.attempt(taken), f"attempt of job {number}")
            strange = [worker for worker in shown if worker in self.told or worker not in self.asked]
            expect(not strange, "job", number, "has attempts of", strange)
            since = [entry["claimed_at"] for entry in entries]
            until = [entry["ended_at"] for entry in entries if entry["ended_at"] is not None]
            expect(all(over <= begun for over, begun in zip(until, since[1:])), "attempts of job", number, "overlap")

    def attempt(self, taken):
        job, claim = taken.job, taken.job["claim"]
        entry = {"claimed_at": claim["claimed_at"], "heartbeats": claim["heartbeats"], "error": None}
        if taken.end is None:
            over = self.clock.moment(claim["expires_at"])[0] < EVER
            return entry | ({"outcome": "expired", "ended_at": claim["expires_at"]} if over else {"outcome": "running", "ended_at": None})
        after = taken.end.after
        if taken.released:
            return entry | {"outcome": "released"}
        if after["state"] == "completed":
            return entry | {"outcome": "completed", "ended_at": after["finished_at"]}
        return entry | {"outcome": "failed", "error": after["error"]} | ({"ended_at": after["finished_at"]} if after["state"] == "failed" else job and {})

    def audit_unique(self):
        held = defaultdict(list)  # (queue, key) -> [(id, when it got hold of the key, sent, answered)]
        for queue, key, _, sent, answered, outcome, job in self.wishes:
            if outcome in ("created", "replaced"):
                held[queue, key].append((job["id"], job["created_at"] if outcome == "created" else job["ready_at"], sent, answered))
        for holders in held.values():
            holders.sort()
        for queue, key, policy, sent, answered, outcome, job in self.wishes:
            low, high = self.clock.span(sent, answered)
            holders = held[queue, key]
            if outcome in ("coalesced", "rejected"):
                fitting = [h for h in holders if h[0] == job["id"] and h[2] <= answered and h[1] <= high and low < h[1] + self.UNIQUE_MS]
                expect(fitting, f"{key} of {queue}: job {job['id']} was named and did not hold it at {low} to {high}")
            elif outcome == "created" and policy != "replace":
                # Jobs are numbered in the order in which they were made, so whoever has a lower number was there before.
                before = [h for h in holders if h[0] < job["id"] and h[1] <= job["created_at"] < h[1] + self.UNIQUE_MS]
                expect(not before, f"{key} of {queue}: job {job['id']} was made at {job['created_at']} while a job held it:", before)
            elif outcome == "created":
                self.not_replaced(key, holders, job, sent, answered)

    def not_replaced(self, key, holders, job, sent, answered):
        """With `replace` there is a new job only if the last one that held the key was not waiting, or did not hold it any more."""
        before = [h for h in holders if h[0] < job["id"]]
        if before and before[-1][3] <= sent and job["created_at"] < before[-1][1] + self.UNIQUE_MS:
            states = self.told_all()[before[-1][0]] or ()
            waited = any(one.job["state"] == "waiting" and one.begun <= sent and one.over >= answered for one in states)
            expect(not waited, f"{key}: job {job['id']} was made although job {before[-1][0]} held the key and waited")

    def audit_drain(self):
        """Claim what waits, one after the other. Then let all claims run out, and do it again."""
        jobs = self.read_all()
        self.drain(jobs, "now")
        if self.patient:
            self.clock.advance(2 * HOUR_MS)
            for number, job in jobs.items():
                if job["state"] == "running":
                    jobs[number] = expired(job, self.settings[job["queue"]]["retry"])
            now = self.read_all()
            for number, job in jobs.items():
                expect(alike(now[number], job), "job", number, "after all claims ran out:", unlike(now[number], job))
            self.drain(jobs, "later")

    def drain(self, jobs, when):
        now = self.clock.span(EVER, EVER)[0]
        for queue in self.queues:
            ageing = self.settings[queue]["ageing_ms"]
            due = [job for job in jobs.values() if job["queue"] == queue and job["state"] == "waiting" and job.get("ready_at", 0) <= now]
            due.sort(key=lambda job: rank(job, now, ageing))
            for job in due if self.patient else due[:80]:
                worker = f"last {when} {job['id']}"
                got = self.answer("POST", f"/queues/{queue}/claims", 200, json={"worker": worker, "visibility_ms": HOUR_MS},
                                  headers={"Idempotency-Key": worker})["job"]
                wanted = claimed(job, worker, now, HOUR_MS)
                expect(got is not None, "job", job["id"], "waits in", queue, "and cannot be claimed")
                expect(alike(got, wanted), "a claim on", queue, "got job", got["id"], "and not", job["id"], unlike(got, wanted))
                jobs[job["id"]] = wanted
            if self.patient:
                nothing = self.answer("POST", f"/queues/{queue}/claims", 200, json={"worker": f"too late {when}"},
                                      headers={"Idempotency-Key": f"too late {when}"})
                expect(nothing["job"] is None, "a claim on", queue, "got job", nothing["job"], "and nothing was due")


class OwnTokens(str):
    """Puts into a request the tokens that this side has given out. A token is any string, so those of two programs differ, and `differ.py` sends both
    the same request. httpx has `auth` change a request before it is sent, and the port says which side it goes to. This is a string so that a
    difference can be printed."""

    fuzz = None

    def __call__(self, request):
        self.fuzz.ports.add(request.url.port)
        if b"TOKEN:" not in request.content:
            return request
        given = self.fuzz.given[request.url.port != min(self.fuzz.ports)]
        content = re.sub(rb"TOKEN:(\d+):", lambda found: json.dumps(given[int(found[1])])[1:-1].encode(), request.content)
        headers = [(name, value) for name, value in request.headers.items() if name != "content-length"]
        return httpx.Request(request.method, request.url, headers=headers, content=content, extensions=request.extensions)


class Fuzz:
    """Random requests for checkpoints 1 to 6, right ones and wrong ones. What the specification leaves open is not asked for:

    - The clock only goes back right after a change: whether a claim is over for good that only a read has come across is open.
    - A list whose items can move is only read on if nothing has happened since its last page.
    """

    QUEUES = ["a", "b", "Q-1_x"]
    LASTS = [1, 2, 500, 1000, 60_000, 43_200_000]
    DELAYS = [0, 1, 700, 1000, 60_000]
    YEAR_MS = 31_536_000_000
    NO_INTEGERS = [-1, 1.5, 1.0, "5", True, None, [], {}]
    FACE = "\U0001f600"

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.own_tokens = OwnTokens("the tokens of each side")
        self.own_tokens.fuzz = self
        self.ports, self.given, self.side = set(), ([], []), 1
        self.clock = self.time = START_MS  # What the platform shows, and the time of the last change if that is later.
        self.changed_at = 0
        self.jobs = {}  # id -> as last shown by the reference
        self.settings = {}  # queue -> as last shown
        self.held = {}  # id -> the number of its last token
        self.moments = set()  # Times at which something falls due.
        self.sent = []  # Changes, to send them again.
        self.last_list = None
        kinds = {"configure": 4, "enqueue": 24, "claim": 24, "finish": 17, "job": 8, "queue": 4, "lists": 9, "odd": 4, "tick": 13, "again": 6}
        if checkpoint >= 2:
            kinds["requeue"] = 5
        if checkpoint >= 3:
            kinds["reschedule"] = 4
        if checkpoint >= 4:
            kinds |= {"heartbeat": 6, "release": 4, "attempts": 5}
        if checkpoint >= 5:
            kinds["priority"] = 5
        self.kinds = kinds

    def step(self, chance):
        last, self.last_list = self.last_list, None
        missing = [queue for queue in self.QUEUES if queue not in self.settings]
        if last and chance.random() < 0.6:
            step = last
        elif missing and chance.random() < 0.4:
            step = self.change(chance, f"/queues/{missing[0]}", {}, "PUT")
        else:
            kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
            step = getattr(self, kind)(chance)
        if "clock" not in step:
            step["options"]["auth"] = self.own_tokens
        return step

    def normal(self, step, status, body):
        self.side = 1 - self.side  # The solution comes first, then the reference.
        if not isinstance(body, dict):
            return body
        if isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        if isinstance(body.get("token"), str):
            given = self.given[self.side]
            if body["token"] not in given:
                given.append(body["token"])
            return {**body, "token": given.index(body["token"])}
        return body

    def learn(self, step, status, body):
        shown = [body["job"]] if body.get("job") else body.get("jobs", [])
        for job in shown:
            self.jobs[job["id"]] = {**self.jobs.get(job["id"], {}), **job}
            self.learn_moments(job)
        if body.get("token"):
            self.held[body["job"]["id"]] = self.given[1].index(body["token"])
        if "queue" in body:
            self.settings[body["queue"]["name"]] = body["queue"]
        for result in body.get("results", []):
            if result["ok"]:
                self.moments.add(result["expires_at"])
        if step["method"] == "GET":
            if body.get("next"):
                self.last_list = {**step, "options": {"params": {**step["options"]["params"], "after": "NEXT"}}}
        elif shown and (status == 201 or "token" in body) and "headers" not in step["options"]:
            # Certainly a change, and made now.
            self.time = max(self.time, self.clock)
            self.changed_at = self.clock
            unique = step["options"].get("json", {}).get("unique")
            if unique:
                self.moments.add(self.time + unique["window_ms"])

    def learn_moments(self, job):
        if job["claim"]:
            self.moments.add(job["claim"]["expires_at"])
        if job["state"] == "waiting" and self.checkpoint >= 2:
            self.moments.add(job["ready_at"])
            ageing = self.settings.get(job["queue"], {}).get("ageing_ms")
            if ageing:
                self.moments.add(job["ready_at"] + ageing * (1 + max(0, self.clock - job["ready_at"]) // ageing))

    # Values

    def some_queue(self, chance):
        return chance.choice(["nobody", "-", "x" * 65]) if chance.random() < 0.03 else chance.choice(self.QUEUES)

    def number(self, chance, state=None):
        """The id of a job, most of the time of one in this state."""
        if chance.random() < 0.05:
            return chance.choice([len(self.jobs) + 5, 0, "01", "x", "-1", "1.0", 10**25])
        fitting = [number for number, job in self.jobs.items() if job["state"] == state
                   and (state != "running" or job["claim"]["expires_at"] > max(self.clock, self.time) or chance.random() < 0.1)]
        if fitting and chance.random() < 0.85:
            return chance.choice(fitting)
        return chance.choice(list(self.jobs)[-12:]) if self.jobs else 1

    def token(self, chance, number):
        if number in self.held and chance.random() < 0.88:
            return f"TOKEN:{self.held[number]}:"
        if self.held and chance.random() < 0.6:
            return f"TOKEN:{chance.choice(list(self.held.values()))}:"
        return chance.choice(["wrong", "x" * 200])

    def policy(self, chance):
        policy = {"max_attempts": chance.choice([1, 2, 2, 3, 100]), "backoff": "fixed", "delay_ms": chance.choice([*self.DELAYS, 86_400_000])}
        if chance.random() < 0.5:
            policy["backoff"] = "exponential"
            if chance.random() < 0.6:
                policy["max_delay_ms"] = policy["delay_ms"] + chance.choice([0, 1, 1500])
        if chance.random() < 0.12:
            broken = [{"max_attempts": 0}, {"max_attempts": 101}, {"backoff": "linear"}, {"backoff": None}, {"delay_ms": -1}, {"delay_ms": 86_400_001},
                      {"backoff": "fixed", "max_delay_ms": 86_400_000}, {"backoff": "exponential", "max_delay_ms": policy["delay_ms"] - 1},
                      {"backoff": "exponential", "max_delay_ms": 604_800_001}, {"backoff": "exponential", "max_delay_ms": None}]
            policy |= chance.choice(broken)
        elif chance.random() < 0.05:
            del policy[chance.choice(["max_attempts", "backoff", "delay_ms"])]
        return policy

    def spoil(self, chance, body, wrong, share=0.1):
        """Now and then one or two fields are wrong, or a required one is missing."""
        while wrong and chance.random() < share:
            field = chance.choice(list(wrong))
            value = chance.choice([*wrong[field], "nothing"])
            if value == "nothing":
                body.pop(field, None)
            else:
                body[field] = value
            share = 0.3
        if chance.random() < 0.04:
            body["more"] = [1, {"b": None}]
        return body

    # Steps

    def change(self, chance, path, body, method="POST"):
        options = {"json": body}
        if method == "POST" and chance.random() < 0.2:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 25)}"}
        step = {"method": method, "path": path, "options": options}
        self.sent.append(step)
        return step

    def read(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def again(self, chance):
        """An earlier change once more. With a key the first answer comes again, or a conflict if the key was used for something else."""
        if not self.sent:
            return self.configure(chance)
        keyed = [step for step in self.sent[-60:] if "headers" in step["options"]]
        step = chance.choice(keyed if keyed and chance.random() < 0.8 else self.sent[-20:])
        return {**step, "options": dict(step["options"])}

    def configure(self, chance):
        body = {}
        if chance.random() < 0.7:
            body["visibility_ms"] = chance.choice(self.LASTS)
        if self.checkpoint >= 2 and chance.random() < 0.7:
            body["retry"] = self.policy(chance) if chance.random() < 0.8 else None
        if self.checkpoint >= 5 and chance.random() < 0.7:
            body["ageing_ms"] = chance.choice([1000, 1001, 60_000, 86_400_000, None])
        wrong = {"visibility_ms": [0, 43_200_001, *self.NO_INTEGERS]}
        if self.checkpoint >= 2:
            wrong["retry"] = [5, "fixed", [], {}]
        if self.checkpoint >= 5:
            wrong["ageing_ms"] = [999, 86_400_001, 1.5, True, "1000"]
        return self.change(chance, f"/queues/{self.some_queue(chance)}", self.spoil(chance, body, wrong), "PUT")

    def payload(self, chance):
        some = [None, 0, -1, 1.0, 2.5, 1e300, True, "", "\u00fc\u20ac\n\"", self.FACE, [], {}, [[1, None], {"a": {"b": []}}], {"to": "ana", "n": 2**53}]
        if chance.random() < 0.02:
            # At the limit in bytes, which is not one of characters.
            return self.FACE * 8191 + "x" * chance.choice([1, 2, 3])
        return chance.choice(some)

    def wish_for_time(self, chance, body):
        if chance.random() < 0.6:
            body["delay_ms"] = chance.choice([*self.DELAYS, self.YEAR_MS])
        else:
            now = max(self.time, self.clock)
            body["run_at"] = chance.choice([0, now - 1, now, now + 1, now + 1000, now + self.YEAR_MS, now + self.YEAR_MS + 1])
        if chance.random() < 0.04:
            body |= {"delay_ms": 5, "run_at": 5}

    def enqueue(self, chance):
        body, wrong = {"payload": self.payload(chance)}, {"payload": ["nothing", "x" * 32_767]}
        if self.checkpoint >= 2:
            wrong["retry"] = [None, 5, {}]
            if chance.random() < 0.3:
                body["retry"] = self.policy(chance)
        if self.checkpoint >= 3:
            wrong |= {"run_at": [-1, 1.5, "0", None], "delay_ms": [self.YEAR_MS + 1, *self.NO_INTEGERS]}
            if chance.random() < 0.35:
                self.wish_for_time(chance, body)
        if self.checkpoint >= 5:
            wrong["priority"] = [10, *self.NO_INTEGERS]
            if chance.random() < 0.6:
                body["priority"] = chance.choice([0, 1, 2, 3, 8, 9])
        if self.checkpoint >= 6:
            wrong["unique"] = [None, {}, "k", {"key": "", "window_ms": 1, "policy": "reject"}, {"key": "x" * 129, "window_ms": 1, "policy": "reject"},
                               {"key": "k", "window_ms": 0, "policy": "reject"}, {"key": "k", "window_ms": 2_592_000_001, "policy": "reject"},
                               {"key": "k", "window_ms": 1, "policy": "Reject"}, {"key": "k", "policy": "reject"}]
            if chance.random() < 0.45:
                body["unique"] = {"key": chance.choice(["k", "k", "K", self.FACE * 128]), "window_ms": chance.choice([1, 1000, 5000, 2_592_000_000]),
                                  "policy": chance.choice(["reject", "coalesce", "replace", "replace"])}
        return self.change(chance, f"/queues/{self.some_queue(chance)}/jobs", self.spoil(chance, body, wrong))

    def claim(self, chance):
        body = {"worker": chance.choice(["w1", "w2", self.FACE * 64])}
        if chance.random() < 0.6:
            body["visibility_ms"] = chance.choice(self.LASTS)
        wrong = {"worker": ["", "x" * 65, 5, None], "visibility_ms": [0, 43_200_001, *self.NO_INTEGERS]}
        return self.change(chance, f"/queues/{self.some_queue(chance)}/claims", self.spoil(chance, body, wrong, 0.06))

    WRONG_TOKENS = ("", "x" * 201, 5, None)

    def finish(self, chance):
        number = self.number(chance, "running")
        body, wrong = {"token": self.token(chance, number)}, {"token": self.WRONG_TOKENS}
        if chance.random() < 0.4:
            return self.change(chance, f"/jobs/{number}/complete", self.spoil(chance, body, wrong, 0.05))
        wrong["error"] = ["", "x" * 1001, 5, None]
        if chance.random() < 0.7:
            body["error"] = chance.choice(["broken", self.FACE * 1000])
        if self.checkpoint >= 2:
            wrong["retry"] = [1, "true", None]
            if chance.random() < 0.3:
                body["retry"] = chance.random() < 0.4
        return self.change(chance, f"/jobs/{number}/fail", self.spoil(chance, body, wrong, 0.05))

    def release(self, chance):
        number = self.number(chance, "running")
        body = {"token": self.token(chance, number)}
        if chance.random() < 0.6:
            body["delay_ms"] = chance.choice([*self.DELAYS, self.YEAR_MS])
        wrong = {"token": self.WRONG_TOKENS, "delay_ms": [self.YEAR_MS + 1, *self.NO_INTEGERS]}
        return self.change(chance, f"/jobs/{number}/release", self.spoil(chance, body, wrong))

    def heartbeat(self, chance):
        wrong = {"visibility_ms": [0, 43_200_001, *self.NO_INTEGERS]}
        more = {"visibility_ms": chance.choice(self.LASTS)} if chance.random() < 0.6 else {}
        if chance.random() < 0.6:
            number = self.number(chance, "running")
            body = {"token": self.token(chance, number)} | more
            return self.change(chance, f"/jobs/{number}/heartbeat", self.spoil(chance, body, wrong | {"token": self.WRONG_TOKENS}))
        ids = [number for number in (self.number(chance, "running") for _ in range(chance.choice([1, 2, 3, 25]))) if type(number) is int and number < 10**9]
        claims = [{"job_id": number or 1, "token": self.token(chance, number)} for number in ids]
        wrong["claims"] = [None, [], {}, [5], [{"job_id": 1}], [{"job_id": 0, "token": "x"}], [{"job_id": "1", "token": "x"}], [{"job_id": 1, "token": ""}],
                           [{"job_id": 1, "token": "x"}] * 26]
        return self.change(chance, "/heartbeats", self.spoil(chance, {"claims": claims} | more, wrong))

    def requeue(self, chance):
        if chance.random() < 0.6:
            return self.change(chance, f"/jobs/{self.number(chance, 'failed')}/requeue", {})
        body = {} if chance.random() < 0.4 else {"limit": chance.choice([1, 2, 25])}
        return self.change(chance, f"/queues/{self.some_queue(chance)}/dead-letters/requeue", self.spoil(chance, body, {"limit": [0, 26, *self.NO_INTEGERS]}))

    def reschedule(self, chance):
        body = {}
        if chance.random() < 0.95:
            self.wish_for_time(chance, body)
        wrong = {"run_at": [-1, 1.5, "0", None], "delay_ms": [self.YEAR_MS + 1, *self.NO_INTEGERS]}
        return self.change(chance, f"/jobs/{self.number(chance, 'waiting')}/reschedule", self.spoil(chance, body, wrong))

    def priority(self, chance):
        body = self.spoil(chance, {"priority": chance.choice([0, 1, 5, 9])}, {"priority": [10, *self.NO_INTEGERS]})
        return self.change(chance, f"/jobs/{self.number(chance, 'waiting')}/priority", body)

    def job(self, chance):
        return self.read(f"/jobs/{self.number(chance, chance.choice(STATES))}")

    def queue(self, chance):
        return self.read(f"/queues/{self.some_queue(chance)}")

    def page(self, chance):
        return {"limit": chance.choice([None, None, "1", "2", "2", "3", "3", "200", chance.choice(["0", "201", "x", "1.5"])])}

    def lists(self, chance):
        params = self.page(chance)
        if chance.random() < 0.15:
            return self.read("/queues", params)
        kinds = ["jobs"] + (["dead-letters"] if self.checkpoint >= 2 else []) + (["waiting", "waiting"] if self.checkpoint >= 3 else [])
        kind = chance.choice(kinds)
        if kind == "waiting" and chance.random() < 0.6:
            coming = [job["ready_at"] for job in self.jobs.values() if job["state"] == "waiting"] or [self.clock]
            params["until"] = str(chance.choice([chance.choice(coming), chance.choice(coming), chance.choice(coming) - 1, 0]))
            if chance.random() < 0.1:
                params["until"] = chance.choice(["-1", "01", "x", "1.0"])
        elif kind == "jobs" and chance.random() < 0.3:
            params["after"] = "NEXT"  # Jobs keep their places in this list, so an old cursor is as good as a new one.
        return self.read(f"/queues/{self.some_queue(chance)}/{kind}", params)

    def attempts(self, chance):
        return self.read(f"/jobs/{self.number(chance, chance.choice(STATES))}/attempts", self.page(chance))

    def odd(self, chance):
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}", "{\"payload\": 1, \"worker\": \"w\", \"visibility_ms\": 1e3}"])
        path = chance.choice(["/queues/a/jobs", "/queues/a/claims", "/queues/nobody/jobs", "/jobs/1/complete", "/jobs/1/fail", "/jobs/999/fail"])
        return chance.choice([
            {"method": "POST", "path": path, "options": {"content": content}},
            {"method": "PUT", "path": "/queues/b", "options": {"content": content}},
            {"method": "PUT", "path": f"/queues/{chance.choice(['x' * 65, 'a.b', 'ab~'])}", "options": {"json": {"visibility_ms": 0}}},
            {"method": chance.choice(["DELETE", "PUT"]), "path": path, "options": {}},
            {"method": "POST", "path": chance.choice(["/queues", "/queues/a", "/jobs/1"]), "options": {"json": {}}},
            {"method": "GET", "path": chance.choice(["/nothing", "/queues/a/claims", "/jobs/1/complete", "/queues/a/nothing", "/jobs/1/nothing"]), "options": {}},
        ])

    def tick(self, chance):
        """Most of the time to a moment at which something falls due, a millisecond before it or one after."""
        now = self.clock
        coming = sorted(at for at in self.moments if at > now)
        self.moments = set(coming)
        if self.changed_at == now and chance.random() < 0.15:
            self.clock = now - chance.choice([1, 1000, 100_000])
        elif coming and chance.random() < 0.8:
            at = coming[0] if chance.random() < 0.7 else chance.choice(coming[:6])
            self.clock = max(now, at + chance.choice([-1, -1, 0, 0, 0, 1]))
        else:
            self.clock = now + chance.choice([1, 1, 999, 60_000, 3_600_000])
        return {"clock": {"set_ms": self.clock}}


class Journey(BaseJourney):
    """Keeps a model of all jobs: what the service showed last, and what has to follow from each change. The store that it leaves has more than one
    commit can take (64) of queues, of running, failed and completed jobs, and more than one read can take (256) of waiting jobs."""

    SMALL_QUEUES = 70
    FIRST = {"jobs": 700, "claims": 240}
    LATER = {"jobs": 120, "claims": 60}
    # What the members that a version adds have to be on things from before: {version: (of a job, of a queue)}
    DEFAULTS = {
        2: ({"retry": None, "requeues": 0}, {"retry": None}),
        4: ({"expirations": 0}, {}),
        5: ({"priority": 0}, {"ageing_ms": None}),
        6: ({"unique_key": None}, {}),
    }

    def __init__(self, server):
        super().__init__(server)
        self.time = None  # The current time, as the last change had it.
        self.lock = Lock()
        self.queues = {}  # name -> as last seen
        self.jobs = {}  # id -> as last seen, or as it has to be since
        self.payloads = {}
        self.tokens = {}  # id -> token of its last claim
        self.attempts = {}  # id -> list of its attempts, for some jobs
        self.bound = []  # (path, key, body, status, answer)

    # Asking, and keeping the model

    def pages(self, path, member, **params):
        return pages(lambda p, q: self.ask("GET", p, params=q), path, member, **params)

    def now_is(self, at):
        """Set the clock, and let run out what does."""
        self.server.clock(set_ms=at)
        self.time = at
        for number, job in self.jobs.items():
            if job["claim"] and job["claim"]["expires_at"] <= at:
                self.jobs[number] = expired(job, self.queues[job["queue"]].get("retry"))

    def post(self, path, body, key, status=200):
        answer = self.ask("POST", path, status, json=body, headers={"Idempotency-Key": key})
        self.remember(path, key, body, status, answer)
        return answer

    def remember(self, path, key, body, status, answer):
        with self.lock:
            if status < 400 and answer.get("job", 1) is not None:
                self.bound.append((path, key, body, status, answer))
            job = answer.get("job")
            if job:
                job = dict(job)
                if "payload" in job:
                    self.payloads[job["id"]] = job.pop("payload")
                # With many clients the answer to an enqueue can come after a worker has claimed the job. Then it is the older one. All other
                # answers for a job come to one client, one after the other.
                if not (path.endswith("/jobs") and job["id"] in self.jobs):
                    self.jobs[job["id"]] = job
                if answer.get("token"):
                    expect(answer["token"] not in self.tokens.values(), "the token", answer["token"], "was given twice")
                    self.tokens[job["id"]] = answer["token"]

    def put(self, queue, **settings):
        self.queues[queue] = self.ask("PUT", f"/queues/{queue}", OneOf(200, 201), json=settings)["queue"]

    def enqueue(self, queue, key, **more):
        return self.post(f"/queues/{queue}/jobs", {"payload": {"text": key}, **more}, key, 201)["job"]

    def claim(self, queue, key, lasts):
        return self.post(f"/queues/{queue}/claims", {"worker": key, "visibility_ms": lasts}, key)["job"]

    def end(self, number, action, key, status=200, **more):
        return self.post(f"/jobs/{number}/{action}", {"token": self.tokens[number], **more}, key, status)

    def check_job(self, number, what):
        """The job is as the model has it."""
        has(self.ask("GET", f"/jobs/{number}")["job"], self.jobs[number], f"{what}: job {number}")

    def those(self, queue, state=None, **members):
        """Jobs of the model, by id."""
        with self.lock:
            jobs = sorted(self.jobs.items())
        return [job for _, job in jobs if job["queue"] == queue and (state is None or job["state"] == state)
                and all(job[name] == value for name, value in members.items())]

    # Using a version

    def use(self, version):
        self.version = version
        first = not self.queues
        self.now_is((self.time or self.server.clock(advance_ms=0)) + 1000)
        counts = self.FIRST if first else self.LATER
        if first:
            self.put("work", visibility_ms=10 * HOUR_MS)
            self.put("busy")
            for number in range(self.SMALL_QUEUES):
                self.put(f"small-{number:02}", visibility_ms=20_000 + number)
        with ThreadPoolExecutor(8) as pool:
            if first:
                list(pool.map(lambda n: self.enqueue(f"small-{n:02}", f"small-{n}"), range(self.SMALL_QUEUES)))
            list(pool.map(lambda n: self.enqueue("work", f"v{version}-job-{n}", **self.wishes(version, n)), range(counts["jobs"])))
            list(pool.map(lambda n: self.enqueue("busy", f"v{version}-busy-{n}"), range(10)))
            list(pool.map(lambda n: self.one_claim(version, n), range(counts["claims"])))
        self.vanish(version)
        if version >= 2:
            self.use_retries(version)
        if version >= 3:
            self.use_delays(version)
        if version >= 4:
            self.use_heartbeats(version)
        if version >= 5:
            self.use_priorities(version)
        if version >= 6:
            self.use_unique_keys(version)
        self.enqueue("work", f"v{version}-last")
        self.look()

    def look(self):
        self.queues = {queue["name"]: queue for queue in self.pages("/queues", "queues")}
        self.jobs = self.read_jobs()
        if self.version >= 4:
            claimed_ones = [number for number in self.tokens if self.jobs[number]["attempts"]]
            self.attempts = {number: self.pages(f"/jobs/{number}/attempts", "attempts") for number in claimed_ones[-60:]}

    def read_jobs(self):
        """All jobs of the queues that have any."""
        used = [name for name, queue in self.queues.items() if sum(queue["counts"].values())] or list(self.queues)
        with ThreadPoolExecutor(8) as pool:
            lists = list(pool.map(lambda name: self.pages(f"/queues/{name}/jobs", "jobs"), used))
        return {job["id"]: job for jobs in lists for job in jobs}

    def wishes(self, version, number):
        """What some jobs have that this version can do."""
        more = {}
        if version >= 2 and number % 10 == 1:
            more["retry"] = {"max_attempts": 3, "backoff": "exponential", "delay_ms": 2 * HOUR_MS}
        if version >= 3 and number % 10 == 2:
            more["delay_ms"] = 3 * HOUR_MS
        if version >= 5 and number % 4 == 3:
            more["priority"] = number % 10
        return more

    def one_claim(self, version, number):
        """A third is completed and a third fails. Of those that go on some run out in an hour."""
        key = f"v{version}-claim-{number}"
        job = self.claim("work", key, HOUR_MS if number % 6 == 0 else 10 * HOUR_MS)
        if number % 3 == 1:
            self.end(job["id"], "complete", key)
        elif number % 3 == 2:
            self.end(job["id"], "fail", key, error=f"broken {number}")

    def vanish(self, version):
        """Workers that never come back. Their jobs wait again, with the attempt counted. Some are claimed once more."""
        for number in range(4):
            self.claim("work", f"v{version}-vanished-{number}", 1000)
        self.now_is(self.time + 1000)
        for number in range(2):
            self.claim("work", f"v{version}-once-more-{number}", 10 * HOUR_MS)

    def use_retries(self, version):
        queue = f"retry-{version}"
        self.put(queue, retry={"max_attempts": 2, "backoff": "fixed", "delay_ms": 2 * HOUR_MS})
        for number in range(4):
            self.enqueue(queue, f"{queue}-{number}")
        self.end(self.claim(queue, f"{queue}-again", HOUR_MS)["id"], "fail", f"{queue}-again", error="not yet")
        final = self.claim(queue, f"{queue}-final", HOUR_MS)["id"]
        self.end(final, "fail", f"{queue}-final", error="never", retry=False)
        back = self.those("work", "failed")[-1]["id"]
        self.post(f"/jobs/{back}/requeue", {}, f"{queue}-back")

    def use_delays(self, version):
        queue = f"later-{version}"
        self.put(queue)
        self.enqueue(queue, f"{queue}-at", run_at=self.time + 3 * HOUR_MS)
        moved = self.enqueue(queue, f"{queue}-moved", delay_ms=5 * HOUR_MS)["id"]
        self.post(f"/jobs/{moved}/reschedule", {"delay_ms": 4 * HOUR_MS}, f"{queue}-moved")

    def use_heartbeats(self, version):
        queue = f"beats-{version}"
        self.put(queue)
        for number in range(3):
            self.enqueue(queue, f"{queue}-{number}")
        kept = self.claim(queue, f"{queue}-kept", 60_000)["id"]
        self.end(kept, "heartbeat", f"{queue}-kept", visibility_ms=9 * HOUR_MS)
        given_back = self.claim(queue, f"{queue}-back", 60_000)["id"]
        self.end(given_back, "release", f"{queue}-back", delay_ms=2 * HOUR_MS)

    def use_priorities(self, version):
        queue = f"ranks-{version}"
        self.put(queue, ageing_ms=HOUR_MS)
        for number, priority in enumerate((0, 5, 2, 9, 5, 1)):
            self.enqueue(queue, f"{queue}-{number}", priority=priority, delay_ms=number * HOUR_MS // 4)
        changed = self.those(queue, "waiting", priority=2)[0]["id"]
        self.post(f"/jobs/{changed}/priority", {"priority": 7}, f"{queue}-changed")

    def use_unique_keys(self, version):
        queue = f"unique-{version}"
        self.put(queue)
        self.enqueue(queue, f"{queue}-held", unique={"key": "held", "window_ms": 20 * HOUR_MS, "policy": "reject"})
        self.enqueue(queue, f"{queue}-short", unique={"key": "short", "window_ms": 2 * HOUR_MS, "policy": "reject"})

    # While instances die or two versions run

    def first_request(self):
        return "GET", "/queues/work"

    def meanwhile(self, number, before):
        """Producers and workers go on in the queue `busy`. Nobody touches the others, so everything that is shown of them is known."""
        # What shows a store that is only partly taken over is asked for first.
        kind, key = (number + number // 4 + 5) % 7, f"meanwhile-{self.version}-{number}"
        if kind in (0, 1):
            answer = self.insist("POST", "/queues/busy/jobs", 201, key, {"payload": {"text": key}})
            expect(answer["job"]["payload"] == {"text": key}, "the payload of the new job", answer["job"])
            expect(answer["job"]["created_at"] == self.time, "the time is", answer["job"]["created_at"], "after", self.time)
        elif kind in (2, 3):
            answer = self.insist("POST", "/queues/busy/claims", 200, key, {"worker": key, "visibility_ms": 10 * HOUR_MS})
            job = answer["job"]
            if job and number % 5:
                expect(job["attempts"] == 1 and job["claim"]["worker"] == key, "job", job["id"], "was given a second time:", job)
                self.insist("POST", f"/jobs/{job['id']}/complete", 200, key, {"token": answer["token"]})
        elif kind == 4:
            wanted = self.those("work", ("waiting", "running", "failed", "completed")[number % 4])[number % 50]
            has(self.insist("GET", f"/jobs/{wanted['id']}", 200)["job"], wanted, f"job {wanted['id']}")
        elif kind == 5:
            has(self.insist("GET", "/queues/work", 200)["queue"], self.queues["work"], "queue")
            if self.version >= 3:
                self.meanwhile_list("waiting", in_order(self.those("work", "waiting")), before >= 3)
        else:
            if self.version >= 2:
                dead = sorted(self.those("work", "failed"), key=lambda job: (job["finished_at"], job["id"]))
                self.meanwhile_list("dead-letters", dead, before >= 2)
            self.meanwhile_list("jobs", self.those("work"))

    def meanwhile_list(self, name, wanted, is_known=True):
        """The first page of a list, which is complete from the first answer on. The version before may not know it yet."""
        answer = self.insist("GET", f"/queues/work/{name}?limit=200", 200 if is_known else OneOf(200, 404))
        if "error" in answer:
            has(answer["error"], {"code": "not_found"}, name)
        else:
            has(answer["jobs"], wanted[:200], f"the list {name}")

    def insist(self, method, path, status, key=None, body=None):
        """Ask until there is an answer."""
        options = {"json": body, "headers": {"Idempotency-Key": key}} if key else {}
        end = time.time() + 40
        while True:
            response = self.http.request(method, path, **options)
            if response.status_code < 500:
                expect(response.status_code == status, method, path, response.status_code, response.text)
                if key:
                    self.remember(path, key, body, status, response.json())
                return response.json()
            expect(time.time() < end, method, path, "got no answer for 40 s:", response.status_code)
            time.sleep(0.1)

    # The promises of the section "Upgrade"

    def checks(self, before):
        found = [("queues are there", self.check_queues), ("jobs are there", self.check_jobs),
                 ("new members have their values", lambda: self.check_new_members(before))]
        if self.version >= 2:
            found.append(("dead letters are there", self.check_dead_letters))
        if self.version >= 3:
            found.append(("waiting jobs are listed", self.check_waiting))
        if self.version >= 4:
            found.append(("attempts are listed", lambda: self.check_attempts(before)))
        found += [("keys stay bound", self.check_keys), ("numbers and time go on", self.check_going_on), ("claims get the job that is first", self.check_order),
                  ("workers go on with their jobs", self.check_workers)]
        if self.version >= 2:
            found += [("an old queue takes a policy", self.check_new_policy), ("dead letters can be requeued", self.check_requeue)]
        if self.version >= 3:
            found.append(("an old job can be rescheduled", self.check_reschedule))
        if self.version >= 5:
            found.append(("old jobs take a priority, old queues ageing", self.check_new_priority))
        if self.version >= 6:
            found.append(("old jobs hold no keys, new ones do", lambda: self.check_new_keys(before)))
        found.append(("claims run out in time", lambda: self.check_running_out(before)))
        if before >= 2:
            found.append(("delays end in time", lambda: self.check_delays(before)))
        if before >= 5:
            found.append(("priorities and ageing stay in force", lambda: self.check_ranks(before)))
        found.append(("in the end everything adds up", self.check_all))
        return found

    def check_queues(self):
        shown = self.pages("/queues", "queues")
        expect([queue["name"] for queue in shown] == sorted(self.queues), "the queues are", [queue["name"] for queue in shown][:9])
        old, self.queues = self.queues, {queue["name"]: queue for queue in shown}
        for name, queue in old.items():
            # In `busy` clients went on.
            has(self.queues[name], {key: value for key, value in queue.items() if name != "busy" or key not in ("counts", "next_ready_at")}, name)

    def check_jobs(self):
        shown = self.read_jobs()
        old, self.jobs = self.jobs, shown
        expect(sorted(shown) == list(range(1, len(shown) + 1)), "jobs are not numbered without gaps:", len(shown), "up to", max(shown))
        missing = sorted(set(old) - set(shown))
        expect(not missing, len(missing), "jobs are lost:", missing[:9])
        for number, job in old.items():
            has(shown[number], job, f"job {number}")
        expect(len(shown) == len(old), "jobs that nobody was told of:", sorted(set(shown) - set(old))[:9])
        for number in list(self.payloads)[:: max(1, len(self.payloads) // 60)]:
            expect(self.ask("GET", f"/jobs/{number}")["job"]["payload"] == self.payloads[number], "payload of job", number)
        self.check_counts()

    def check_counts(self):
        counts = Counter((job["queue"], job["state"]) for job in self.jobs.values())
        for queue in self.pages("/queues", "queues"):
            waiting = in_order(self.those(queue["name"], "waiting"))
            wanted = {"counts": {state: counts[queue["name"], state] for state in STATES}}
            if self.version >= 3:
                wanted["next_ready_at"] = waiting[0]["ready_at"] if waiting else None
            has(queue, wanted, queue["name"])

    def check_new_members(self, before):
        of_job, of_queue = self.DEFAULTS.get(self.version, ({}, {}))
        for job in self.jobs.values():
            has(job, of_job, f"job {job['id']}")
            if self.version == 2:
                expect(job["ready_at"] == job["created_at"], "ready_at of job", job["id"], "is", job["ready_at"])
            if self.version == 4 and job["claim"]:
                claim = job["claim"]
                has(claim, {"heartbeats": 0, "visibility_ms": claim["expires_at"] - claim["claimed_at"]}, f"claim of job {job['id']}")
        for queue in self.queues.values():
            has(queue, of_queue, queue["name"])

    def check_dead_letters(self):
        for queue in ("work", *(name for name in self.queues if name.startswith("retry"))):
            dead = sorted(self.those(queue, "failed"), key=lambda job: (job["finished_at"], job["id"]))
            has(self.pages(f"/queues/{queue}/dead-letters", "jobs"), dead, f"dead letters of {queue}")

    def check_waiting(self):
        for queue in ("work", "busy", *(name for name in self.queues if name.startswith(("retry", "later", "ranks")))):
            has(self.pages(f"/queues/{queue}/waiting", "jobs"), in_order(self.those(queue, "waiting")), f"waiting jobs of {queue}")

    def check_attempts(self, before):
        if before >= 4:
            for number, entries in self.attempts.items():
                has(self.pages(f"/jobs/{number}/attempts", "attempts"), entries, f"attempts of job {number}")
            return
        some = [job for state in STATES for job in self.those("work", state)[:15]] + [job for job in self.those("work", "running") if job["attempts"] > 1]
        for job in some:
            wanted = [{"number": 1, "worker": job["claim"]["worker"], "claimed_at": job["claim"]["claimed_at"], "ended_at": None, "outcome": "running",
                       "error": None, "heartbeats": 0}] if job["claim"] else []
            has(self.pages(f"/jobs/{job['id']}/attempts", "attempts"), wanted, f"attempts of job {job['id']}")

    def check_keys(self):
        some = self.bound[:: max(1, len(self.bound) // 80)] + self.bound[-20:]
        for place, (path, key, body, status, answer) in enumerate(some):
            again = self.http.post(path, json=body, headers={"Idempotency-Key": key})
            expect((again.status_code, again.json()) == (status, answer), "replay of", path, key, "gives", again.status_code, again.text)
            if place % 5 == 0:
                other = self.http.post(path, json={**body, "more": 1}, headers={"Idempotency-Key": key})
                expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)

    def check_going_on(self):
        last = max(self.jobs)
        with ThreadPoolExecutor(8) as pool:
            made = list(pool.map(lambda n: self.enqueue("work", f"on-{self.version}-{n}"), range(20)))
        expect(sorted(job["id"] for job in made) == list(range(last + 1, last + 21)), "numbers", sorted(job["id"] for job in made)[:5], "after", last)
        # The clock of the platform began anew, so this is the time of the last change before.
        expect({job["created_at"] for job in made} == {self.time}, "the time is", {job["created_at"] for job in made}, "after", self.time)
        self.now_is(self.time)

    def next_of(self, queue):
        due = [job for job in self.those(queue, "waiting") if job.get("ready_at", 0) <= self.time]
        return min(due, key=lambda job: rank(job, self.time, self.queues[queue].get("ageing_ms")), default=None)

    def check_next(self, queue, key):
        """A claim gets the job that is first."""
        wanted = self.next_of(queue)
        key = f"{key}-{self.version}"
        got = self.claim(queue, key, LONGEST_MS)
        expect((got and got["id"]) == (wanted and wanted["id"]), "a claim on", queue, "got", got and got["id"], "and not", wanted and wanted["id"])
        if wanted:
            has(got, claimed(wanted, key, self.time, LONGEST_MS), f"job {got['id']}")
        return got

    def check_order(self):
        for number in range(12):
            self.check_next("work", f"first-{number}")
        self.check_next("small-07", "small")
        self.check_next("small-07", "small-empty")

    def long_claims(self):
        """Claims from before that go on for hours."""
        return [job for job in self.those("work", "running") if job["claim"]["expires_at"] - job["claim"]["claimed_at"] == 10 * HOUR_MS]

    def check_workers(self):
        done, broken, *others = self.long_claims()
        key = f"goes-on-{self.version}"
        self.model(done, self.end(done["id"], "complete", key), finished(done, "completed", self.time))
        self.end(done["id"], "fail", key, 409)
        policy = broken.get("retry")
        self.model(broken, self.end(broken["id"], "fail", key, error="after all"), failed(broken, self.time, "after all", policy))
        if self.version >= 4:
            kept, back, one, two = others[:4]
            self.model(kept, self.end(kept["id"], "heartbeat", key), extended(kept, self.time))
            self.model(back, self.end(back["id"], "release", key), released(back, self.time))
            claims = [{"job_id": job["id"], "token": self.tokens[job["id"]]} for job in (one, two)]
            results = self.post("/heartbeats", {"claims": claims}, key)["results"]
            for job, result in zip((one, two), results):
                self.jobs[job["id"]] = extended(job, self.time)
                has(result, {"job_id": job["id"], "ok": True, "expires_at": self.time + 10 * HOUR_MS}, "heartbeats")
                self.check_job(job["id"], "heartbeats")

    def model(self, before, answer, wanted):
        """The answer shows the job as it has to be after this change."""
        has(answer["job"], wanted, f"job {before['id']}")
        self.jobs[before["id"]] = wanted

    def check_new_policy(self):
        """The attempts from before count."""
        queue = f"small-{10 + self.version:02}"
        self.put(queue, visibility_ms=HOUR_MS)
        job = self.check_next(queue, "policy")
        # The first claim of this job, so with two attempts there is one more.
        self.put(queue, retry={"max_attempts": 2, "backoff": "exponential", "delay_ms": 700}, visibility_ms=HOUR_MS)
        job = self.jobs[job["id"]]
        self.model(job, self.end(job["id"], "fail", f"policy-{self.version}", error="once"), failed(job, self.time, "once", self.queues[queue]["retry"]))
        # A job whose worker vanished is in its second attempt since before the upgrade, and there is no third.
        self.put("work", visibility_ms=10 * HOUR_MS, retry={"max_attempts": 2, "backoff": "fixed", "delay_ms": 5})
        tried = self.those("work", "running", attempts=2, retry=None)[0]
        self.model(tried, self.end(tried["id"], "fail", f"tried-{self.version}"), failed(tried, self.time, None, self.queues["work"]["retry"]))
        self.put("work", visibility_ms=10 * HOUR_MS)

    def check_requeue(self):
        dead = sorted(self.those("work", "failed"), key=lambda job: (job["finished_at"], job["id"]))
        one, many = dead[-1], dead[:25]
        self.model(one, self.post(f"/jobs/{one['id']}/requeue", {}, f"requeue-{self.version}"), requeued(one, self.time))
        answer = self.post("/queues/work/dead-letters/requeue", {}, f"requeue-all-{self.version}")
        expect(answer == {"requeued": [job["id"] for job in many], "remaining": len(dead) - 26}, "requeued", answer, "of", [job["id"] for job in many])
        for job in many:
            self.jobs[job["id"]] = requeued(job, self.time)
        self.check_job(many[-1]["id"], "requeue")

    def check_reschedule(self):
        job = self.those("small-05", "waiting")[0]
        body = {"delay_ms": 30_000}
        self.model(job, self.post(f"/jobs/{job['id']}/reschedule", body, f"reschedule-{self.version}"), job | {"ready_at": self.time + 30_000})
        self.check_next("small-05", "too-early")

    def check_new_priority(self):
        job = self.those("work", "waiting", priority=0)[-1]
        self.model(job, self.post(f"/jobs/{job['id']}/priority", {"priority": 9}, f"priority-{self.version}"), job | {"priority": 9})
        for number in range(3):
            self.check_next("work", f"priority-{number}")
        # A new job of priority 3 comes after an old one that has waited for four steps.
        self.put("small-06", ageing_ms=1000)
        old = self.those("small-06", "waiting")[0]
        self.now_is(max(self.time, old["ready_at"] + 4000))
        self.enqueue("small-06", f"young-{self.version}", priority=3)
        self.check_next("small-06", "old")
        self.check_next("small-06", "young")

    def check_new_keys(self, before):
        queue = "small-08"
        unique = {"key": "one", "window_ms": 1000, "policy": "reject"}
        job = self.enqueue(queue, f"unique-{self.version}", unique=unique)
        refused = self.ask("POST", f"/queues/{queue}/jobs", 409, json={"payload": 1, "unique": unique})
        has(refused["error"], {"code": "duplicate_job", "job_id": job["id"]}, "unique")
        if before >= 6:
            [held, short] = self.those(f"unique-{before}", "waiting")
            for one, window in ((held, 20 * HOUR_MS), (short, 2 * HOUR_MS)):
                wish = {"payload": 1, "unique": {"key": one["unique_key"], "window_ms": window, "policy": "reject"}}
                refused = self.ask("POST", f"/queues/unique-{before}/jobs", 409, json=wish)
                has(refused["error"], {"job_id": one["id"]}, "unique")

    def check_running_out(self, before):
        """Claims from before that last an hour: a millisecond before their end, and at it."""
        short = [job for job in self.those("work", "running") if job["claim"]["expires_at"] - job["claim"]["claimed_at"] == HOUR_MS]
        ends = max(job["claim"]["expires_at"] for job in short)
        one = [job for job in short if job["claim"]["expires_at"] == ends][0]["id"]
        self.now_is(ends - 1)
        self.check_job(one, "a moment before the claim runs out")
        self.now_is(ends)
        self.check_job(one, "when the claim has run out")
        self.end(one, "complete", f"too-late-{self.version}", 409)
        if self.version >= 4:
            last = self.pages(f"/jobs/{one}/attempts", "attempts")[-1]
            has(last, {"outcome": "expired", "ended_at": ends} | ({"number": 1} if before < 4 else {}), f"attempt of job {one}")
        for number in range(8):
            self.check_next("work", f"after-{number}")

    def check_delays(self, before):
        """Jobs from before that wait for their time can be claimed from then on, and not a millisecond earlier."""
        queues = [f"retry-{before}"] + ([f"later-{before}"] if before >= 3 else []) + ([f"beats-{before}"] if before >= 4 else [])
        for queue in queues:
            while self.next_of(queue):
                self.check_next(queue, f"due-{self.next_of(queue)['id']}")
        coming = sorted((job["ready_at"], queue, job["id"]) for queue in queues for job in self.those(queue, "waiting"))
        expect(coming, "nothing waits in", queues)
        for at, queue, number in coming:
            if at > self.time:
                self.now_is(at - 1)
                self.check_next(queue, f"early-{number}")
                self.now_is(at)
            self.check_next(queue, f"in-time-{number}")

    def check_ranks(self, before):
        queue = f"ranks-{before}"
        while self.next_of(queue):
            self.check_next(queue, f"rank-{self.next_of(queue)['id']}")

    def check_all(self):
        shown = self.read_jobs()
        expect(sorted(shown) == sorted(self.jobs), "jobs that nobody was told of or that are gone:", sorted(set(shown) ^ set(self.jobs))[:9])
        for number, job in self.jobs.items():
            has(shown[number], job, f"job {number}")
        self.check_counts()
        if self.version >= 2:
            self.check_dead_letters()
        if self.version >= 3:
            self.check_waiting()
