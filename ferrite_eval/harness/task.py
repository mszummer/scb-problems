"""What a task has to bring so that the harness can evaluate it. work/pilot/tasks/ledger_core.py is the example.

`Load` sends requests and knows what the right answers are. It is used for efficiency, speed and faults.
`Journey` uses one version after the other on the same store. It is used for the upgrades.
"""

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

PATIENCE_S = 60


class Unknown(Exception):
    """A change without a key got no answer: it may have happened or not."""


def expect(condition, *facts):
    if not condition:
        raise AssertionError(" ".join(str(fact)[:300] for fact in facts))


def has(new, old, where=""):
    """Everything of `old` is in `new` with the same value. `new` may have more members."""
    if isinstance(old, dict):
        expect(isinstance(new, dict), where, "is no object:", new)
        for key, value in old.items():
            expect(key in new, f"{where}.{key} is missing")
            has(new[key], value, f"{where}.{key}")
    elif isinstance(old, list):
        expect(isinstance(new, list) and len(new) == len(old), where, "has another length")
        for place, value in enumerate(old):
            has(new[place], value, f"{where}[{place}]")
    else:
        expect(new == old and type(new) is type(old), where, "is", new, "instead of", old)


WRONG = (AssertionError, httpx.HTTPError, KeyError, TypeError, ValueError, IndexError)


def outcomes(checks):
    """Run the checks, each by itself: {name: "ok" or what was wrong}."""
    result = {}
    for name, check in checks:
        try:
            check()
            result[name] = "ok"
        except WRONG as error:
            result[name] = f"{type(error).__name__}: {error}"[:400]
    return result


class Load:
    """Subclasses have MIX and SIZES, `setup`, one method for each kind of request, `fill_one`, `size` and `audits`."""

    # {checkpoint from which on: {kind: how many of 100}}
    MIX = {}
    # How much is stored before the measurement, in the unit of `size`.
    SIZES = {"small": 300, "large": 6000}

    def __init__(self, server, checkpoint, seed, patient=False):
        limits = httpx.Limits(max_connections=128, max_keepalive_connections=128)
        self.http = httpx.Client(base_url=server.url, timeout=30, limits=limits)
        self.server, self.checkpoint, self.seed = server, checkpoint, seed
        self.patient = patient  # Ask again when an answer is a 5xx or does not come, as clients do in bad times.
        self.random = random.Random(seed)
        self.lock = threading.Lock()
        self.last_error = None
        self.gave_up = 0
        self.numbers = 0
        self.setup()

    # To be written for each task

    def setup(self):
        raise NotImplementedError

    def fill_one(self, number):
        """Make the store larger by one. Drawn arguments come from self.random before threads start: see `fill`."""
        raise NotImplementedError

    def size(self):
        raise NotImplementedError

    def audits(self):
        """[(name, function)]: when it is quiet, does everything stored agree with everything that was confirmed?"""
        raise NotImplementedError

    # Common

    def key(self):
        with self.lock:
            self.numbers += 1
            return f"r{self.seed}-{self.numbers}"

    def answer(self, method, path, status, **options):
        """The JSON of a right answer. With patience a read, and a change that has a key, is sent again until it is answered."""
        repeatable = method == "GET" or "Idempotency-Key" in options.get("headers", {})
        end = time.time() + PATIENCE_S
        while True:
            try:
                response = self.http.request(method, path, **options)
                bad = response.status_code >= 500
                facts = f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                bad, facts = True, f"{method} {path}: {type(error).__name__}"
            if not bad:
                expect(response.status_code == status, facts)
                return response.json()
            if not self.patient:
                raise ValueError(facts)
            if not repeatable:
                raise Unknown(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)

    def draw(self, count):
        """The next requests, drawn before they are sent, so that every solution gets the same ones: (kind, a random generator)."""
        mix = self.MIX[max(stage for stage in self.MIX if stage <= self.checkpoint)]
        kinds = self.random.choices(list(mix), list(mix.values()), k=count)
        return [(kind, random.Random(self.random.random())) for kind in kinds]

    def send(self, request):
        """Send one request of the mix and say whether the answer was right. `None`: its outcome is unknown."""
        kind, chance = request
        try:
            result = getattr(self, kind)(chance)
            expect(result is not False, "wrong answer")
            return True
        except Unknown:
            return None
        except WRONG as error:
            with self.lock:
                self.last_error = f"{kind}: {type(error).__name__} {error}"[:300]
            return False

    def fill(self, target, clients=16):
        missing = max(0, target - self.size())
        chances = [random.Random(self.random.random()) for _ in range(missing)]
        with ThreadPoolExecutor(clients) as pool:
            list(pool.map(self.fill_one, chances))


class Journey:
    """Subclasses have `use`, `checks` and `meanwhile`. They keep everything the clients were told, over all versions."""

    def __init__(self, server):
        self.http = httpx.Client(base_url=server.url, timeout=30)
        self.server = server
        self.version = 0

    def ask(self, method, path, status=200, **options):
        response = self.http.request(method, path, **options)
        expect(response.status_code == status, method, path, response.status_code, response.text)
        return response.json()

    def use(self, version):
        """Do with this version all that clients can do with it, and remember every answer."""
        raise NotImplementedError

    def first_request(self):
        """(method, path) of a read that has to show something from before."""
        raise NotImplementedError

    def checks(self, before):
        """[(name, function)] for the present version on what the version `before` left: one for each promise, looking before changing."""
        raise NotImplementedError

    def meanwhile(self, number, before):
        """One request that every version since `before` understands, for the time in which instances are killed or two versions run side
        by side. Changes carry a key once there are keys. Ask again after a 5xx; remember the answer."""
        raise NotImplementedError
