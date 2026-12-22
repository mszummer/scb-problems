"""backup_vault for the evaluation harness: the right answers to a mix of requests, and what has to survive an upgrade.

What clients saw goes into a history, and `work/backup_vault/model.py` says whether it fits together. Object Storage is looked at from outside.
"""

import hashlib
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

EVAL = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(EVAL / "backup_vault"), str(EVAL.parent / "backup_vault/tests")]

import model  # noqa: E402
from _model import cut, stream  # noqa: E402
from _retention import Item, plan, policy  # noqa: E402
from _storage import Storage  # noqa: E402
from proxy import Faults  # noqa: E402
from task import PATIENCE_S, expect, has  # noqa: E402
from task import Journey as BaseJourney  # noqa: E402
from task import Load as BaseLoad  # noqa: E402

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
CLOCK_MS = 1_800_000_000_000
# How long after everything has come to rest the space may still be in use. An instance can have stood still, and a lease lasts 30 s.
FREE_WITHIN_S = 75
LARGEST_READ = 8_192
OBJECT_CHANGES = ("b.put", "b.delete")

# How the kinds of requests are called in the specification.
KINDS = {
    "backup": "a backup: `POST /vaults/{vault}/uploads`, two parts of some 5 kB, and its completion; counted as one",
    "restore": "`GET /vaults/{vault}/snapshots/{snapshot}/content`, up to 8 KiB from anywhere",
    "snapshot": "`GET /vaults/{vault}/snapshots/{snapshot}`",
    "vault": "`GET /vaults/{vault}`",
    "list": "`GET /vaults/{vault}/snapshots`, the first page",
    "delete": "`DELETE /vaults/{vault}/snapshots/{snapshot}`",
    "named": "a backup of a client that cuts by itself: begin, `POST /uploads/{upload}/chunks`, the missing chunks, completion; counted as one",
    "tidy": "a backup in parts, as above but of 2 kB, into a vault with a policy, where it lets others go; counted as one",
    "hold": "a hold is placed, a `DELETE` of its snapshot is refused, the hold is lifted; counted as one",
    "session": "a restore is opened, up to 8 KiB are read from it, it is closed; counted as one",
    "plan": "`GET /vaults/{vault}/retention/plan` of a vault with a policy",
}
EARLY_KINDS = {}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class Cutter:
    """Chunks of contents that are made of a few blocks. What was cut once is kept, because Python is slow at it."""

    def __init__(self):
        self.known = {(): ([], b"")}  # blocks -> (finished chunks, bytes since the last cut)

    def cut(self, blocks):
        """[(digest, size)] of the blocks one after the other."""
        done, rest = self._state(tuple(blocks[:-1]))
        return [*done, *((sha256(chunk), len(chunk)) for chunk in cut(rest + blocks[-1]))]

    def _state(self, blocks):
        if blocks not in self.known:
            done, rest = self._state(blocks[:-1])
            chunks = cut(rest + blocks[-1])
            # The last chunk may only have ended because nothing came after it.
            self.known[blocks] = [*done, *((sha256(chunk), len(chunk)) for chunk in chunks[:-1])], chunks[-1]
        return self.known[blocks]


def lose_objects_too(faults):
    """The faults of the harness never lose the reply to a change in Object Storage, because `CHANGES` in proxy.py does not list these calls. Here they
    are lost as often as the others, and as stubbornly."""
    if getattr(faults, "_with_objects", False):
        return
    faults._with_objects = True
    decide, chance = faults.decide, random.Random(faults.random.random())

    def decide_with_objects(op, body=b""):
        verdict = decide(op, body)
        if verdict is None and op in OBJECT_CHANGES and chance.random() < faults.lose:
            verdict = "lose"
            faults.done[f"lose {op}"] += 1
            if faults.stubborn:
                faults.again[body] = faults.stubborn
        return verdict

    faults.decide = decide_with_objects


class Load(BaseLoad):
    """Contents are small: the local runtime keeps every request and every reply with its body in the state that it writes down all the time. With 50 kB for
    each backup it could not carry 40 requests a second, and the part `efficiency` took 15 minutes."""

    MIX = {1: {"backup": 15, "restore": 35, "snapshot": 20, "vault": 15, "list": 5, "delete": 10},
           2: {"backup": 8, "named": 9, "tidy": 5, "restore": 28, "session": 5, "snapshot": 15, "vault": 11, "list": 4, "plan": 3, "delete": 8, "hold": 4}}
    SIZES = {"small": 40, "large": 400}  # Snapshots.
    VAULTS, BLOCKS, HOT = 5, 60, 4
    # The clock stands still, so nothing runs out by itself. A policy lets a snapshot go when a better one comes, and what is left in the end does not depend
    # on the order in which they came: what a rule does not choose, it does not choose either when there are more.
    POLICY = {"utc_offset_minutes": 60, "last": 3, "daily": 4, "weekly": 3, "within": {"days": 2}}

    def setup(self):
        self.vaults = [f"v{self.seed}-{number}" for number in range(self.VAULTS)]
        self.tidied = [f"t{self.seed}-{number}" for number in range(2)] if self.checkpoint >= 2 else []
        self.taken = {vault: {} for vault in self.tidied}  # vault -> {id: taken_at} of all snapshots it ever had
        self.busy = set()  # Snapshots that somebody holds or is about to.
        self.named_by_client = set()  # Labels of contents that the client has cut, each block a chunk.
        chance = random.Random(self.seed)
        self.blocks = [stream(chance.randint(1_200, 2_600), f"block{self.seed}-{n}-") for n in range(self.BLOCKS)]
        self.images = {vault: chance.sample(range(self.BLOCKS), 5) for vault in self.vaults}
        # Contents that come again byte for byte, in all vaults: the last snapshot with their chunks goes while another one comes.
        self.hot = [chance.sample(self.blocks, 3) for _ in range(self.HOT)]
        # Single-copy contents cycled 1 -> 0 -> 1 in bad times so chunk deletes genuinely drop refcounts to zero and race re-uploads.
        self.solo_labels = set()
        self.solo_snaps = set()
        self.retired = []
        self.cycle_seq = 0
        self.contents = {}  # label -> the blocks of its content
        self.snapshots = {}  # (vault, id) -> the snapshot as it was confirmed
        self.alive = []  # Those that nobody has asked to delete.
        self.going = set()  # Those that somebody has.
        self.events = []  # For the model.
        self.refused = []  # (what, function that says whether it took effect), see `refuse`.
        self.cutter = Cutter()
        for vault in self.vaults + self.tidied:
            self.answer("POST", "/vaults", 201, json={"vault": vault, "name": vault}, headers=self.keyed())
        for vault in self.tidied:
            self.answer("PUT", f"/vaults/{vault}/retention", 200, json=self.POLICY, headers=self.keyed())

    def draw(self, count):
        faults = self.server.proxy and self.server.proxy.faults
        if isinstance(faults, Faults):
            lose_objects_too(faults)
        return super().draw(count)

    def size(self):
        return len(self.alive)

    def fill_one(self, chance):
        self.backup(chance)

    def keyed(self):
        return {"Idempotency-Key": self.key()}

    def reach(self, method, path, statuses, **options):
        """Like `answer`, for requests that have several right answers. In bad times everything here is sent again: reads, requests with keys, and
        parts, which are the same however often they are sent."""
        end, sends = time.time() + PATIENCE_S, 0
        while True:
            sends += 1
            try:
                response = self.http.request(method, path, **options)
                bad, facts = response.status_code >= 500, f"{method} {path}: {response.status_code} {response.text[:200]}"
            except httpx.TransportError as error:
                bad, facts = True, f"{method} {path}: {type(error).__name__}"
            if not bad:
                expect(response.status_code in statuses, facts)
                response.extensions["sends"] = sends
                return response
            if not self.patient:
                raise ValueError(facts)
            if time.time() > end:
                with self.lock:
                    self.gave_up += 1
                raise ValueError(f"no answer for {PATIENCE_S} s, at last {facts}")
            time.sleep(0.1)

    def note(self, kind, sent, **facts):
        event = {"kind": kind, "sent": sent, "answered": None, **facts}
        with self.lock:
            self.events.append(event)
        return event

    # Contents

    def new_content(self, chance, vault, label, allow_cycle=True):
        """The image of the vault with one block changed and a text of its own at the end. In bad times often one that was just deleted or is fresh solo."""
        if self.patient and allow_cycle:
            with self.lock:
                blocks = self.retired.pop() if self.retired and chance.random() < 0.5 else None
                if blocks is not None:
                    self.solo_labels.add(label)
            if blocks is None and chance.random() < 0.45:
                with self.lock:
                    self.cycle_seq += 1
                    seq = self.cycle_seq
                    self.solo_labels.add(label)
                blocks = [stream(chance.randint(1_800, 2_600), f"cy{self.seed}-{seq}-{i}-") for i in range(3)]
            if blocks is not None:
                self.contents[label] = blocks
                return b"".join(blocks)
        if self.patient and chance.random() < 0.5:
            blocks = chance.choice(self.hot)
        else:
            with self.lock:
                image = self.images[vault]
                image[chance.randrange(len(image))] = chance.randrange(self.BLOCKS)
                blocks = [self.blocks[number] for number in image]
            blocks.append(stream(500, f"{label}-"))
        self.contents[label] = blocks
        return b"".join(blocks)

    def some(self, chance):
        """A snapshot that was there a moment ago. In bad times mostly one of the last."""
        with self.lock:
            recent = self.alive[-12:] if self.patient and chance.random() < 0.7 else self.alive
            return chance.choice(recent) if recent else None

    # The kinds of requests

    def backup(self, chance):
        vault, label = chance.choice(self.vaults), self.key()
        content = self.new_content(chance, vault, label)
        upload = self.answer("POST", f"/vaults/{vault}/uploads", 201, json={"label": label}, headers={"Idempotency-Key": f"{label}-u"})["upload"]
        path, half = f"/uploads/{upload['id']}", len(content) // 2
        if self.patient and chance.random() < 0.2:
            # A client that sent the wrong thing first. It is told so, and only then sends the right one.
            sends = self.reach("PUT", f"{path}/parts/1", (200,), content=b"wrong" * 400).extensions["sends"]
            if sends > 1:
                # The one without an answer can still take effect, also after the right part: a `PUT` has no key by which it could be known. So this
                # upload is left to expire.
                again = self.answer("POST", f"/vaults/{vault}/uploads", 201, json={"label": label}, headers={"Idempotency-Key": f"{label}-v"})
                path = f"/uploads/{again['upload']['id']}"
        for number, part in ((1, content[:half]), (2, content[half:])):
            shown = self.reach("PUT", f"{path}/parts/{number}", (200,), content=part).json()["part"]
            has(shown, {"number": number, "size": len(part), "sha256": sha256(part)}, "part")
        self.finish(vault, label, path, {"size": len(content), "sha256": sha256(content)})

    def finish(self, vault, label, path, wanted):
        event = self.note("backup", time.perf_counter(), vault=vault, label=label, id=None)
        snapshot = self.answer("POST", f"{path}/complete", 201, json=wanted, headers={"Idempotency-Key": f"{label}-c"})["snapshot"]
        event |= {"answered": time.perf_counter(), "id": snapshot["id"]}
        with self.lock:
            self.snapshots[vault, snapshot["id"]] = snapshot
            self.alive.append((vault, snapshot["id"]))
            if label in self.solo_labels:
                self.solo_snaps.add((vault, snapshot["id"]))
        has(snapshot, {"vault": vault, "label": label, "size": wanted["size"], "sha256": wanted["sha256"]}, "snapshot")

    def named(self, chance):
        """The client cuts at the borders of its blocks. What the vault was said to have need not be sent, whoever deletes what meanwhile."""
        vault, label = chance.choice(self.vaults), self.key()
        content = self.new_content(chance, vault, label, allow_cycle=False)
        blocks = self.contents[label]
        self.named_by_client.add(label)
        body = {"label": label, "mode": "chunks"}
        upload = self.answer("POST", f"/vaults/{vault}/uploads", 201, json=body, headers={"Idempotency-Key": f"{label}-u"})["upload"]
        path, digests = f"/uploads/{upload['id']}", [sha256(block) for block in blocks]
        shown = self.answer("POST", f"{path}/chunks", 200, json={"chunks": digests}, headers={"Idempotency-Key": f"{label}-n"})["chunks"]
        expect([chunk["sha256"] for chunk in shown] == digests, "chunks named", shown)
        for block, chunk in {digest: (block, chunk) for digest, block, chunk in zip(digests, blocks, shown, strict=True)}.values():
            if chunk["status"] == "missing":
                self.reach("PUT", f"{path}/chunks/{chunk['sha256']}", (200,), content=block)
        self.finish(vault, label, path, {"size": len(content), "sha256": sha256(content), "chunks": digests})

    def tidy(self, chance):
        vault, label = chance.choice(self.tidied), self.key()
        content = stream(2_000, f"{label}-")
        self.contents[label] = [content]
        body = {"label": label, "taken_at": CLOCK_MS - chance.randrange(40 * DAY_MS)}
        upload = self.answer("POST", f"/vaults/{vault}/uploads", 201, json=body, headers={"Idempotency-Key": f"{label}-u"})["upload"]
        path = f"/uploads/{upload['id']}"
        for number, part in ((1, content[:1_000]), (2, content[1_000:])):
            self.reach("PUT", f"{path}/parts/{number}", (200,), content=part)
        wanted = {"size": len(content), "sha256": sha256(content)}
        snapshot = self.answer("POST", f"{path}/complete", 201, json=wanted, headers={"Idempotency-Key": f"{label}-c"})["snapshot"]
        with self.lock:
            expect(snapshot["id"] not in self.taken[vault], "snapshot", vault, snapshot["id"], "was given twice")
            self.taken[vault][snapshot["id"]] = body["taken_at"]
        has(snapshot, {"taken_at": body["taken_at"], **wanted}, "snapshot")

    def plan(self, chance):
        vault = chance.choice(self.tidied)
        shown = self.answer("GET", f"/vaults/{vault}/retention/plan", 200)["snapshots"]
        # Whatever is there at one moment is there for a reason.
        expect(all(snapshot["keep"] for snapshot in shown), "a snapshot without a reason in", vault, shown)
        for reason, count in (("newest", 1), ("last", 3)):
            expect(sum(reason in snapshot["keep"] for snapshot in shown) == min(count, len(shown)), reason, "of", vault, shown)

    def hold(self, chance):
        with self.lock:
            free = [chosen for chosen in self.alive if chosen not in self.busy]
            if not free:
                return
            chosen = chance.choice(free)
            self.busy.add(chosen)
        vault, number = chosen
        path, name = f"/vaults/{vault}/snapshots/{number}", self.key()
        facts = {"vault": vault, "id": number, "name": name, "status": None}
        placed = self.note("hold", time.perf_counter(), **facts)
        sends = self.reach("PUT", f"{path}/holds/{name}", (200,), json={"reason": "Load"}).extensions["sends"]
        placed |= {"answered": time.perf_counter(), "status": 200, "sends": sends}
        error = self.reach("DELETE", path, (409,), headers=self.keyed()).json()["error"]
        has(error, {"code": "snapshot_held", "holds": [name]}, "refusal")
        lifted = self.note("lift", time.perf_counter(), **facts)
        self.answer("DELETE", f"{path}/holds/{name}", 200, headers=self.keyed())
        lifted |= {"answered": time.perf_counter(), "status": 200}
        if sends > 1:
            # The `PUT` that got no answer has no key, so it can place the hold again at any time (work/backup_vault/probe/stuck_put.py). Nobody deletes this
            # snapshot any more, and a hold that is left on it is no mistake.
            return
        with self.lock:
            self.busy.discard(chosen)

    def session(self, chance):
        chosen = self.some(chance)
        if chosen is None:
            return
        response = self.reach("POST", "/vaults/{}/snapshots/{}/restores".format(*chosen), (201, 404), json={}, headers=self.keyed())
        self.found(chosen, response)
        if response.status_code == 404:
            return
        path = f"/restores/{response.json()['restore']['id']}"
        content = b"".join(self.contents[self.snapshots[chosen]["label"]])
        offset = chance.randrange(len(content))
        length = chance.randint(1, min(LARGEST_READ, len(content) - offset))
        # The snapshot may go meanwhile, its content may not.
        shown = self.reach("GET", f"{path}/content", (200,), params={"offset": offset, "length": length}).content
        expect(shown == content[offset : offset + length], "other bytes in", path, offset, length)
        self.answer("DELETE", path, 200, headers=self.keyed())

    def restore(self, chance):
        chosen = self.some(chance)
        if chosen is None:
            return
        vault, number = chosen
        content = b"".join(self.contents[self.snapshots[chosen]["label"]])
        offset = chance.randrange(len(content))
        length = chance.randint(1, min(LARGEST_READ, len(content) - offset))
        event = self.note("restore", time.perf_counter(), vault=vault, id=number, status=None, is_right=False)
        path = f"/vaults/{vault}/snapshots/{number}/content"
        response = self.reach("GET", path, (200, 404), params={"offset": offset, "length": length})
        right = response.content == content[offset : offset + length]
        event |= {"answered": time.perf_counter(), "status": response.status_code, "is_right": right}
        self.found(chosen, response)
        expect(response.status_code == 404 or right, "other bytes in", path, offset, length)

    def found(self, chosen, response):
        """A snapshot may only be missing if somebody has asked to delete it."""
        if response.status_code == 404:
            with self.lock:
                expect(chosen in self.going, "snapshot", chosen, "is missing")

    def snapshot(self, chance):
        chosen = self.some(chance)
        if chosen is None:
            return
        response = self.reach("GET", "/vaults/{}/snapshots/{}".format(*chosen), (200, 404))
        self.found(chosen, response)
        if response.status_code == 200:
            has(response.json()["snapshot"], self.lasting(self.snapshots[chosen]), "snapshot")

    @staticmethod
    def lasting(snapshot):
        """Holds come and go, all else of a snapshot stays."""
        return {name: value for name, value in snapshot.items() if name != "holds"}

    def vault(self, chance):
        vault = chance.choice(self.vaults)
        sent = time.perf_counter()
        shown = self.answer("GET", f"/vaults/{vault}", 200)["vault"]
        names = "snapshots", "logical_bytes", "stored_bytes", "exclusive_bytes"
        event = self.note("numbers", sent, vault=vault, **{name: shown[name] for name in names})
        event["answered"] = time.perf_counter()
        expect(shown["exclusive_bytes"] <= shown["stored_bytes"] <= shown["logical_bytes"], "numbers of", vault, shown)

    def list(self, chance):
        vault = chance.choice(self.vaults)
        body = self.answer("GET", f"/vaults/{vault}/snapshots", 200)
        ids = [snapshot["id"] for snapshot in body["snapshots"]]
        expect(ids == sorted(set(ids)) and (body["next"] is None or len(ids) == 50), "first page of", vault, ids)
        for snapshot in body["snapshots"]:
            has(snapshot, self.lasting(self.snapshots.get((vault, snapshot["id"]), {})), "snapshot")

    def delete(self, chance):
        was_solo = False
        with self.lock:
            solo_free = [chosen for chosen in self.solo_snaps if chosen in self.alive and chosen not in self.busy] if self.patient else []
            if solo_free and chance.random() < 0.8:
                chosen = chance.choice(solo_free)
                was_solo = True
            else:
                free = [chosen for chosen in self.alive if chosen not in self.busy]
                if len(free) < 3:
                    return
                chosen = chance.choice(free)
            self.alive.remove(chosen)
            if chosen in self.solo_snaps:
                self.solo_snaps.remove(chosen)
                was_solo = True
            self.going.add(chosen)
            if was_solo:
                self.retired.append(self.contents[self.snapshots[chosen]["label"]])
                if len(self.retired) > 8:
                    del self.retired[:-8]
        vault, number = chosen
        event = self.note("delete", time.perf_counter(), vault=vault, id=number, status=None)
        shown = self.answer("DELETE", f"/vaults/{vault}/snapshots/{number}", 200, headers=self.keyed())["snapshot"]
        event |= {"answered": time.perf_counter(), "status": 200}
        has(shown, self.lasting(self.snapshots[chosen]), "snapshot")

    # For the part `refusals`

    def refuse(self, number, about_to_refuse):
        """Send a change that has to be refused, then take away the reason. Says whether it was refused; without an answer nothing is known. One of the
        kinds is not refused but answered, and then replaced: it must not come back either."""
        self.ask("/usage")  # Wait until the service is back.
        kinds = self.refusals()
        method, path, options, status, code, take_away, took_effect = kinds[number % len(kinds)](f"late-{self.seed}-{number}")
        about_to_refuse()
        try:
            response = self.http.request(method, path, **options)
        except httpx.TransportError:
            return False
        if response.status_code >= 500:
            return False
        shown = None if status < 400 else response.json()["error"]["code"]
        expect((response.status_code, shown) == (status, code), "not refused:", path, response.status_code, response.text)
        self.refused.append((f"{method} {path}: {code or 'replaced'}", took_effect))
        take_away()
        return True

    def refusals(self):
        kinds = [self.refuse_missing, self.refuse_digest, self.refuse_vault, self.refuse_old_part]
        if self.checkpoint >= 2:
            kinds += [self.refuse_held, self.refuse_in_use, self.refuse_chunks, self.refuse_old_hold]
        return kinds

    def small_backup(self, label):
        """A snapshot of its own in the first vault; returns its path."""
        upload = self.upload_of(label)
        self.send_part(upload, 1, label.encode())
        body = {"size": len(label), "sha256": sha256(label.encode())}
        number = self.does("POST", f"/uploads/{upload}/complete", 201, json=body)["snapshot"]["id"]
        return f"/vaults/{self.vaults[0]}/snapshots/{number}"

    def is_gone(self, path):
        return self.reach("GET", path, (200, 404)).status_code == 404

    def refuse_held(self, label):
        """A snapshot is deleted that somebody holds. The hold is lifted afterwards."""
        path = self.small_backup(label)
        self.reach("PUT", f"{path}/holds/h", (200,), json={"reason": "Late"})
        return "DELETE", path, {}, 409, "snapshot_held", lambda: self.does("DELETE", f"{path}/holds/h", 200), lambda: self.is_gone(path)

    def refuse_in_use(self, label):
        """A snapshot is deleted that an upload builds on. The upload is given up afterwards."""
        path = self.small_backup(label)
        upload = self.upload_of(label, parent=int(path.rsplit("/", 1)[1]))
        return ("DELETE", path, {"headers": self.keyed()}, 409, "snapshot_in_use", lambda: self.does("DELETE", f"/uploads/{upload}", 200),
                lambda: self.is_gone(path))

    def refuse_chunks(self, label):
        """A completion that lists a chunk which is sent afterwards."""
        upload, chunk = self.upload_of(label, mode="chunks"), label.encode()
        body = {"size": len(chunk), "sha256": sha256(chunk), "chunks": [sha256(chunk)]}
        return ("POST", f"/uploads/{upload}/complete", {"json": body}, 409, "chunks_missing",
                lambda: self.reach("PUT", f"/uploads/{upload}/chunks/{sha256(chunk)}", (200,), content=chunk), lambda: self.is_completed(upload))

    def refuse_old_hold(self, label):
        """Not refused: a hold that is placed, and then lifted."""
        path = self.small_backup(label)
        return ("PUT", f"{path}/holds/h", {"json": {"reason": "Old"}}, 200, None, lambda: self.does("DELETE", f"{path}/holds/h", 200),
                lambda: self.ask(path)["snapshot"]["holds"] != [])

    def upload_of(self, label, vault=None, **fields):
        body = {"label": label, **fields}
        return self.does("POST", f"/vaults/{vault or self.vaults[0]}/uploads", 201, json=body)["upload"]["id"]

    def does(self, method, path, status, **options):
        return self.answer(method, path, status, headers=self.keyed(), **options)

    def send_part(self, upload, number, content):
        self.reach("PUT", f"/uploads/{upload}/parts/{number}", (200,), content=content)

    def is_completed(self, upload):
        return self.ask(f"/uploads/{upload}")["upload"]["status"] == "completed"

    def refuse_missing(self, label):
        """A completion without the first part, which comes afterwards."""
        upload = self.upload_of(label)
        self.send_part(upload, 2, b"tail")
        body = {"size": 8, "sha256": sha256(b"headtail")}
        return ("POST", f"/uploads/{upload}/complete", {"json": body}, 409, "parts_missing",
                lambda: self.send_part(upload, 1, b"head"), lambda: self.is_completed(upload))

    def refuse_digest(self, label):
        """A completion with a wrong part, which is replaced afterwards."""
        upload = self.upload_of(label)
        self.send_part(upload, 1, b"hexd")
        body = {"size": 4, "sha256": sha256(b"head")}
        return ("POST", f"/uploads/{upload}/complete", {"json": body, "headers": self.keyed()}, 409, "digest_mismatch",
                lambda: self.send_part(upload, 1, b"head"), lambda: self.is_completed(upload))

    def refuse_vault(self, label):
        """An upload into a vault that is created afterwards."""
        return ("POST", f"/vaults/{label}/uploads", {"json": {"label": label}}, 404, "vault_not_found",
                lambda: self.does("POST", "/vaults", 201, json={"vault": label, "name": label}),
                lambda: self.ask(f"/vaults/{label}")["vault"]["open_uploads"] != 0)

    def refuse_old_part(self, label):
        """Not refused: a part that is accepted, and then replaced."""
        upload = self.upload_of(label)
        return ("PUT", f"/uploads/{upload}/parts/1", {"content": b"old"}, 200, None, lambda: self.send_part(upload, 1, b"new"),
                lambda: self.ask(f"/uploads/{upload}")["upload"]["parts"][0]["sha256"] != sha256(b"new"))

    def audit_refusals(self):
        came = [what for what, took_effect in self.refused if took_effect()]
        expect(not came, f"{len(came)} of {len(self.refused)} took effect later:", came[:12])

    # When it is quiet

    def ask(self, path, params=None):
        return self.answer("GET", path, 200, params=params)

    def pages(self, path, member, **params):
        items, after = [], {}
        while True:
            body = self.ask(path, {"limit": 200, **params, **after})
            items += body[member]
            if body["next"] is None:
                return items
            after = {"after": body["next"]}

    def audits(self):
        self.final = {}  # (vault, id) -> snapshot, as they are listed now.
        found = [("every confirmed snapshot is there once, and nothing else", self.audit_snapshots),
                 ("every snapshot can be restored", self.audit_content),
                 ("the numbers are those of the snapshots", self.audit_numbers),
                 ("every answer fits one moment", self.audit_history)]
        if self.checkpoint >= 2:
            found.append(("policies have kept what they should, and nothing else", self.audit_policies))
        return [*found, ("nothing is left open", self.audit_uploads), ("space that nobody needs is free", self.audit_space)]

    def audit_policies(self):
        for vault in self.tidied:
            shown = {number for own, number in self.final if own == vault}
            # A backup whose client got no answer may be there under a number that nobody was told.
            ever = self.taken[vault] | {number: self.final[vault, number]["taken_at"] for number in shown}
            expect(self.gave_up or len(ever) == max(ever, default=0), vault, "has given the numbers", sorted(ever)[-5:], "for", len(ever), "snapshots")
            wanted = set(plan([Item(number, taken_at) for number, taken_at in ever.items()], policy(**self.POLICY), CLOCK_MS))
            expect(shown == wanted, vault, "has not", sorted(wanted - shown)[:8], "and has", sorted(shown - wanted)[:8], "of", len(ever))

    def audit_snapshots(self):
        left = []  # Judged at the end: the other audits need the whole list.
        for vault in self.vaults + self.tidied:
            for snapshot in self.pages(f"/vaults/{vault}/snapshots", "snapshots"):
                self.final[vault, snapshot["id"]] = snapshot
                has(snapshot, self.lasting(self.snapshots.get((vault, snapshot["id"]), {})), "snapshot")
                left += [(vault, snapshot["id"], hold["hold"]) for hold in snapshot.get("holds", [])]
            count = self.ask(f"/vaults/{vault}")["vault"]["snapshots"]
            expect(count == sum(own == vault for own, _ in self.final), vault, "says it has", count)
        labels = [snapshot["label"] for snapshot in self.final.values()]
        expect(len(set(labels)) == len(labels), "made twice:", [label for label in set(labels) if labels.count(label) > 1][:5])
        expect(set(labels) <= set(self.contents), "nobody sent", list(set(labels) - set(self.contents))[:5])
        lost = [chosen for chosen in self.alive if chosen not in self.final]
        expect(not lost, len(lost), "confirmed snapshots are lost:", lost[:5])
        placed = {event["name"]: event for event in self.events if event["kind"] == "hold"}
        lifted = {event["name"]: event for event in self.events if event["kind"] == "lift"}
        # Those that had to be sent twice can come back, see `hold`.
        left = [own for own in left if placed.get(own[2], {}).get("sends", 1) == 1]
        facts = [(*own, f"sent {placed[own[2]].get('sends')} times, {placed[own[2]]['answered'] - placed[own[2]]['sent']:.1f} s to its answer,"
                        f" lifted: {lifted.get(own[2], {}).get('status')}") for own in left if own[2] in placed and placed[own[2]]["answered"]]
        expect(not left, len(left), "holds are left:", facts or left)

    def audit_content(self):
        self.broken = []
        for (vault, number), snapshot in self.final.items():
            content = b"".join(self.contents[snapshot["label"]])
            response = self.reach("GET", f"/vaults/{vault}/snapshots/{number}/content", range(200, 500))
            if response.status_code != 200 or response.content != content:
                self.broken.append((vault, number, response.status_code))
        expect(not self.broken, len(self.broken), "of", len(self.final), "cannot be restored:", self.broken[:5])

    def cut_of(self, label):
        blocks = self.contents[label]
        return [(sha256(block), len(block)) for block in blocks] if label in self.named_by_client else self.cutter.cut(blocks)

    def chunks_of(self, snapshots):
        return {digest: size for snapshot in snapshots for digest, size in self.cut_of(snapshot["label"])}

    def audit_numbers(self):
        expect(self.final, "the snapshots could not be read")
        for vault in self.vaults + self.tidied:
            own = [snapshot for (name, _), snapshot in self.final.items() if name == vault]
            chunks = self.chunks_of(own)
            others = self.chunks_of(snapshot for (name, _), snapshot in self.final.items() if name != vault)
            wanted = {"snapshots": len(own), "logical_bytes": sum(snapshot["size"] for snapshot in own), "stored_bytes": sum(chunks.values()),
                      "exclusive_bytes": sum(size for digest, size in chunks.items() if digest not in others)}
            has(self.ask(f"/vaults/{vault}")["vault"], wanted, vault)
        stored = sum(self.chunks_of(self.final.values()).values())
        has(self.ask("/usage")["usage"], {"snapshots": len(self.final), "stored_bytes": stored}, "usage")

    def audit_history(self):
        for event in self.events:
            if event["kind"] == "backup":
                event["chunks"] = self.cut_of(event["label"])
        # What never got an answer has ended by now, one way or the other.
        now = time.perf_counter()
        events = [event for event in self.events if event["answered"] is not None or event["kind"] in ("backup", "delete")]
        events = [{**event, "answered": now} if event["answered"] is None else event for event in events]
        history = model.History(events)
        wrong = history.judge()
        expect(not wrong, len(wrong), "answers do not fit:", "; ".join(wrong[:3]))
        asked = len(history.of("numbers"))
        expect(history.unjudged <= asked / 2, history.unjudged, "of", asked, "sets of numbers could not be judged")

    def audit_uploads(self):
        """Uploads that lost their client expire. After that nothing is pending."""
        self.server.clock(advance_ms=DAY_MS + 1)
        has(self.ask("/usage")["usage"], {"open_uploads": 0, "pending_bytes": 0, **({"open_restores": 0} if self.checkpoint >= 2 else {})}, "usage")

    def audit_space(self):
        needed, storage = self.ask("/usage")["usage"]["stored_bytes"], Storage(self.server.app)
        end = time.time() + FREE_WITHIN_S
        while (held := storage.object_bytes()) > model.bound(needed):
            expect(time.time() < end, f"objects have {held} bytes in all, {needed} are needed:", len(storage.objects()), "objects")
            time.sleep(0.5)
        expect(held >= needed, "objects have only", held, "bytes in all,", needed, "are needed")


def text(size, tag):
    """Content as text, because the harness writes requests down as JSON."""
    return stream(size // 2 + 1, tag).hex()[:size]


class Fuzz:
    """Random requests, right ones and wrong ones. What the specification leaves open is not asked for: the clock is never set back behind a moment at which
    something has expired."""

    VAULTS = ["a", "b", "C.c_c-1"]
    ODD_NAMES = ["-x", "", "a b", "x" * 65, 5, None]
    BLOCKS = [text(size, f"fuzz{size}") for size in (900, 2_500, 6_000, 14_000, 30_000)] + ["A" * 40_000]

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.now = CLOCK_MS
        self.floor = CLOCK_MS  # The clock may not be set back behind this.
        self.vaults = set()  # Created vaults.
        self.sent = []  # Changes with a JSON body or none, to send them again.
        self.parts = {}  # open parts-mode upload -> {number: content}
        self.uploads = 0
        self.snapshots = {}  # (vault, id) -> size
        self.moments = []  # When something ends: the clock is set to just these moments.
        self.kept = {}  # open chunks-mode upload -> blocks it keeps
        self.held = set()  # (vault, id, name) of holds placed (may expire)
        self.restores = 0
        self.kinds = {"create": 6, "begin": 14, "part": 26, "complete": 22, "abort": 3, "delete": 7, "content": 10, "read": 12, "lists": 8,
                      "again": 8, "odd": 3, "clock": 6}
        if checkpoint >= 2:
            self.kinds |= {"begin_more": 16, "name": 12, "chunk": 16, "list_chunks": 16, "hold": 11, "lift": 4, "policy": 6, "looks": 12, "read": 16, "open": 5,
                           "session": 6, "clock": 9}

    def step(self, chance):
        if (not self.vaults and chance.random() < 0.75) or (len(self.vaults) < 2 and chance.random() < 0.15):
            return self.create(chance)
        kind = chance.choices(list(self.kinds), list(self.kinds.values()))[0]
        return getattr(self, kind)(chance)

    def normal(self, step, status, body):
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            return {**body, "error": {key: value for key, value in body["error"].items() if key != "message"}}
        return body

    def learn(self, step, status, body):
        if not isinstance(body, dict):
            return  # Restored content, of which a few characters can be valid JSON.
        path = step["path"].strip("/").split("/")
        if self.checkpoint >= 2:
            self.learn_more(path, step, status, body)
        if status == 201 and "vault" in body:
            self.vaults.add(body["vault"]["vault"])
        elif status == 201 and "upload" in body:
            self.uploads = max(self.uploads, body["upload"]["id"])
            if body["upload"]["status"] == "open" and body["upload"].get("mode", "parts") == "parts":
                self.parts.setdefault(body["upload"]["id"], {})
            if body["upload"]["status"] == "open":
                self.moments.append(body["upload"]["expires_at"])
        elif status == 200 and "part" in body:
            self.parts.setdefault(int(path[1]), {})[body["part"]["number"]] = step["options"]["content"]
            self.moments.append(body["expires_at"])
        elif status == 201 and "snapshot" in body and "complete" in path:
            self.parts.pop(int(path[1]), None)
            self.kept.pop(int(path[1]), None)
            self.snapshots[body["snapshot"]["vault"], body["snapshot"]["id"]] = body["snapshot"]["size"]
        elif status == 200 and step["method"] == "DELETE" and "snapshot" in body:
            key = (body["snapshot"]["vault"], body["snapshot"]["id"])
            self.snapshots.pop(key, None)
            self.held = {item for item in self.held if item[:2] != key}
        elif step["method"] == "DELETE" and "upload" in body:
            self.parts.pop(body["upload"]["id"], None)
            self.kept.pop(body["upload"]["id"], None)
        elif status == 409 and body.get("error", {}).get("code") == "upload_not_open":
            self.parts.pop(int(path[1]), None)
            self.kept.pop(int(path[1]), None)
        elif status == 404 and body.get("error", {}).get("code") == "snapshot_not_found" and len(path) >= 4 and path[3].isdigit():
            key = (path[1], int(path[3]))
            self.snapshots.pop(key, None)
            self.held = {item for item in self.held if item[:2] != key}

    def learn_more(self, path, step, status, body):
        if status == 201 and body.get("upload", {}).get("mode") == "chunks" and body["upload"]["status"] == "open":
            self.kept.setdefault(body["upload"]["id"], set())
        elif status == 200 and "chunks" in body and path[0] == "uploads":
            known = {sha256(block.encode()): block for block in self.BLOCKS}
            kept = [chunk["sha256"] for chunk in body["chunks"] if chunk["status"] == "kept"]
            self.kept.setdefault(int(path[1]), set()).update(known[digest] for digest in kept if digest in known)
        elif status == 200 and "chunk" in body:
            self.kept.setdefault(int(path[1]), set()).add(step["options"]["content"])
        elif status == 200 and "hold" in body and len(path) >= 6 and path[3].isdigit():
            entry = (path[1], int(path[3]), body["hold"]["hold"])
            if step["method"] == "PUT":
                self.held.add(entry)
            elif step["method"] == "DELETE":
                self.held.discard(entry)
        elif status == 404 and body.get("error", {}).get("code") == "hold_not_found" and len(path) >= 6 and path[3].isdigit():
            self.held.discard((path[1], int(path[3]), path[5]))
        elif status == 201 and "restore" in body:
            self.restores = max(self.restores, body["restore"]["id"])
        moments = body.get("next_at"), body.get("hold", {}).get("until"), body.get("restore", {}).get("expires_at")
        self.moments += [moment for moment in moments if moment]

    # One function for each kind of step

    def change(self, chance, method, path, body=None):
        self.sent.append((method, path, body))
        options = {} if body is None else {"json": body}
        if chance.random() < 0.4:
            options["headers"] = {"Idempotency-Key": f"k{chance.randint(1, 12)}"}
        return {"method": method, "path": path, "options": options}

    def get(self, path, params=None):
        params = {key: value for key, value in (params or {}).items() if value is not None}
        name = path + json.dumps({key: value for key, value in params.items() if key not in ("after", "limit")})
        return {"method": "GET", "path": path, "options": {"params": params}, "list": name}

    def vault(self, chance):
        if self.vaults and chance.random() < 0.94:
            return chance.choice(sorted(self.vaults))
        return chance.choice(self.VAULTS if chance.random() < 0.9 else ["nobody", "A"])

    def upload(self, chance):
        if self.parts and chance.random() < 0.85:
            return chance.choice(list(self.parts)[-4:])
        if self.kept and chance.random() < 0.25:
            return chance.choice(list(self.kept)[-4:])
        return chance.choice([self.uploads, max(1, self.uploads - 3), self.uploads + 1, 0, "01", "x"])

    def snapshot(self, chance):
        if self.held and chance.random() < 0.35:
            vault, number, _ = chance.choice(sorted(self.held))
            return vault, number
        if self.snapshots and chance.random() < 0.9:
            return chance.choice(list(self.snapshots))
        return self.vault(chance), chance.choice([1, 2, 5, 99, 0, "01", "x"])

    def create(self, chance):
        body = {"vault": chance.choice(self.VAULTS), "name": chance.choice(["Name", "x" * 200, "\u00fc \"q\""])}
        if chance.random() < 0.3:
            field = chance.choice(list(body))
            body[field] = chance.choice({"vault": self.ODD_NAMES, "name": ["", "x" * 201, 5, None]}[field])
        return self.change(chance, "POST", "/vaults", body)

    def begin(self, chance):
        body = {"label": chance.choice(["nightly", "x" * 200])}
        if chance.random() < 0.5:
            body["taken_at"] = chance.choice([0, CLOCK_MS - DAY_MS, self.floor, None])
        if chance.random() < 0.15:
            field = chance.choice(["label", "taken_at"])
            body[field] = chance.choice(["", -1, 1.5, True, [], 10**16])
        return self.change(chance, "POST", f"/vaults/{self.vault(chance)}/uploads", body)

    def part(self, chance):
        number = chance.choice([1, 1, 1, 2, 2, 3, 64, 65, 0, "x"] if chance.random() < 0.2 else [1, 1, 1, 2, 2, 3])
        content = chance.choice(self.BLOCKS) if chance.random() < 0.95 else ""
        return {"method": "PUT", "path": f"/uploads/{self.upload(chance)}/parts/{number}", "options": {"content": content}}

    def complete(self, chance):
        upload = self.upload(chance)
        content = "".join(part for _, part in sorted(self.parts.get(upload, {1: "none"}).items())).encode()
        body = {"size": len(content), "sha256": sha256(content)}
        if chance.random() < 0.2:
            field = chance.choice(list(body))
            body[field] = chance.choice({"size": [0, 4_194_305, len(content) + 1, 1.0, None], "sha256": ["0" * 64, "0" * 63, "F" * 64, 5]}[field])
        return self.change(chance, "POST", f"/uploads/{upload}/complete", body)

    def abort(self, chance):
        return self.change(chance, "DELETE", f"/uploads/{self.upload(chance)}")

    # From checkpoint 2 on

    def begin_more(self, chance):
        vault = self.vault(chance)
        own = [number for name, number in self.snapshots if name == vault]
        parents = [None, None, *own[-3:], 999] if own else [None, None, None, None, 1, 999]
        body = {"label": "more", "mode": chance.choice(["chunks", "chunks", "parts", None]), "parent": chance.choice(parents),
                "taken_at": self.floor - chance.choice([0, 1, HOUR_MS, DAY_MS, 3 * DAY_MS, 31 * DAY_MS, 370 * DAY_MS])}
        if chance.random() < 0.1:
            field = chance.choice(["mode", "parent"])
            body[field] = chance.choice(["Chunks", 0, -1, 1.0, True, []])
        return self.change(chance, "POST", f"/vaults/{vault}/uploads", body)

    def taker(self, chance):
        """An upload that takes chunks, most of the time."""
        return chance.choice(list(self.kept)[-4:]) if self.kept and chance.random() < 0.9 else self.upload(chance)

    def small(self, chance):
        return chance.choice(self.BLOCKS[:4])

    def name(self, chance):
        chunks = [sha256(self.small(chance).encode()) for _ in range(chance.randint(1, 4))]
        if chance.random() < 0.15:
            chunks = chance.choice([[], None, "x", [*chunks, "x"], [5], chunks * 257])
        return self.change(chance, "POST", f"/uploads/{self.taker(chance)}/chunks", {"chunks": chunks})

    def chunk(self, chance):
        block = self.small(chance)
        name = sha256(block.encode()) if chance.random() < 0.93 else chance.choice(["0" * 64, "x", "A" * 64])
        content = block if chance.random() < 0.95 else chance.choice(["", "A" * 16_385])
        return {"method": "PUT", "path": f"/uploads/{self.taker(chance)}/chunks/{name}", "options": {"content": content}}

    def list_chunks(self, chance):
        upload = self.taker(chance)
        kept = sorted(self.kept.get(upload) or {self.small(chance)})
        blocks = chance.choices(kept, k=chance.randint(1, 4))
        if chance.random() < 0.1:
            blocks.append(self.small(chance))
        content = "".join(blocks).encode()
        body = {"size": len(content) + (chance.random() < 0.05), "sha256": sha256(content), "chunks": [sha256(block.encode()) for block in blocks]}
        if chance.random() < 0.1:
            body["chunks"] = chance.choice([[], None, [*body["chunks"], "x"], 5])
        return self.change(chance, "POST", f"/uploads/{upload}/complete", body)

    def hold(self, chance):
        name = chance.choice(["court", "audit", "x-1"] if chance.random() < 0.95 else ["-x", "x" * 65])
        body = {"reason": "Because", "until": chance.choice([None, self.now + 1, self.now + HOUR_MS, self.now + 2 * DAY_MS])}
        if chance.random() < 0.1:
            body[chance.choice(list(body))] = chance.choice(["", 0, 1.5, True])
        return {"method": "PUT", "path": "/vaults/{}/snapshots/{}/holds/".format(*self.snapshot(chance)) + name, "options": {"json": body}}

    def lift(self, chance):
        if self.held and chance.random() < 0.5:
            vault, number, name = chance.choice(sorted(self.held))
            return self.change(chance, "DELETE", f"/vaults/{vault}/snapshots/{number}/holds/{name}")
        name = chance.choice(["court", "audit", "x-1", "none"])
        return self.change(chance, "DELETE", "/vaults/{}/snapshots/{}/holds/".format(*self.snapshot(chance)) + name)

    def policy(self, chance):
        path = f"/vaults/{self.vault(chance)}/retention"
        if chance.random() < 0.15:
            return self.change(chance, "DELETE", path)
        body = {rule: chance.randint(0, 3) for rule in ("last", "hourly", "daily", "weekly", "monthly", "yearly") if chance.random() < 0.3}
        body["utc_offset_minutes"] = chance.choice([0, 60, -720, 840, 345])
        body["within"] = chance.choice([None, {"hours": 1}, {"days": 2}, {"months": 1}, {"months": 1, "days": 1, "hours": 1}])
        if chance.random() < 0.1:
            field = chance.choice(["last", "daily", "utc_offset_minutes", "within"])
            body[field] = chance.choice([-1, 1_001, "1", 1.0, {}, {"days": -1}, {"hours": 0}])
        if chance.random() < 0.4:
            return {"method": "POST", "path": f"{path}/preview", "options": {"json": body}}
        return {"method": "PUT", "path": path, "options": {"json": body}}

    def looks(self, chance):
        path = f"/vaults/{self.vault(chance)}/retention"
        return self.get(path) if chance.random() < 0.6 else self.get(f"{path}/plan", self.page(chance))

    def open(self, chance):
        return self.change(chance, "POST", "/vaults/{}/snapshots/{}/restores".format(*self.snapshot(chance)), {})

    def session(self, chance):
        last = self.restores
        path = f"/restores/{chance.choice([last, max(1, last - 1), max(1, last - 2), last + 1, 0, 'x'])}"
        kind = chance.randrange(4)
        if kind == 0:
            return self.change(chance, "DELETE", path)
        if kind == 1:
            return self.get(path)
        return self.get(f"{path}/content", {"offset": chance.choice([None, 0, 5, 900, "x"]), "length": chance.choice([None, 1, 700, 0])})

    def delete(self, chance):
        return self.change(chance, "DELETE", "/vaults/{}/snapshots/{}".format(*self.snapshot(chance)))

    def content(self, chance):
        vault, number = self.snapshot(chance)
        size = self.snapshots.get((vault, number), 1_000)
        if chance.random() < 0.7:
            offset = chance.choice([None, 0, 1, max(0, size - 1), chance.randrange(size)])
            rest = size - (offset or 0)
            length = chance.choice([None, 1, rest, chance.randint(1, rest)])
        else:
            offset = chance.choice([size, "x", 0])
            length = chance.choice([0, size + 1, 1_048_576, 1_048_577, "01", None])
        return self.get(f"/vaults/{vault}/snapshots/{number}/content", {"offset": offset, "length": length})

    def read(self, chance):
        vault, number = self.snapshot(chance)
        snapshot = f"/vaults/{vault}/snapshots/{number}"
        return self.get(chance.choice(["/usage", "/usage", f"/vaults/{vault}", f"/vaults/{self.vault(chance)}", snapshot, f"{snapshot}/usage", f"{snapshot}/usage",
                                       f"/uploads/{self.upload(chance)}"]))

    def page(self, chance):
        return {"limit": chance.choice([None, "1", "2", "3", "200", "0", "201", "x"]), "after": chance.choice([None, "NEXT", "NEXT", "no cursor"])}

    def lists(self, chance):
        vault, number = self.snapshot(chance)
        paths = ["/vaults", f"/vaults/{vault}/uploads", f"/vaults/{vault}/snapshots", f"/vaults/{vault}/snapshots/{number}/chunks"]
        return self.get(chance.choice(paths), self.page(chance))

    def again(self, chance):
        """An earlier change once more, perhaps with its members in another order or with a small difference."""
        if not self.sent:
            return self.create(chance)
        method, path, body = chance.choice(self.sent[-25:])
        options = {"headers": {"Idempotency-Key": f"k{chance.randint(1, 12)}"}}
        if body is not None:
            body = dict(chance.sample(list(body.items()), len(body)))
            if chance.random() < 0.15:
                body["extra"] = chance.choice([1, 1.0, None])
            options["json"] = body
        return {"method": method, "path": path, "options": options}

    def odd(self, chance):
        content = chance.choice(["", "{", "[]", "5", "null", "\"x\"", "{\"a\": 1,}"])
        return chance.choice([
            {"method": "POST", "path": chance.choice(["/vaults", "/vaults/a/uploads", "/uploads/1/complete"]), "options": {"content": content}},
            {"method": "DELETE", "path": "/vaults", "options": {}},
            {"method": "POST", "path": "/uploads/1/parts/1", "options": {"content": "x"}},
            {"method": "GET", "path": "/nothing", "options": {}},
        ])

    def clock(self, chance):
        # A mistake of one millisecond shows only at the boundary itself, and no random jump lands there.
        due = sorted({moment for moment in self.moments if moment > self.now})
        if due and chance.random() < 0.7:
            now = chance.choice(due[:2]) + chance.choice([-1, 0, 0, 0, 1])
        elif chance.random() < 0.2:
            now = max(self.floor, self.now - chance.choice([1, 1_000, 60_000]))
        else:
            now = self.now + chance.choice([1, 1, 1_000, HOUR_MS, DAY_MS // 2])
        # From checkpoint 2 on snapshots can go at moments that no answer has told.
        if self.checkpoint >= 2 or any(self.now < moment <= now for moment in self.moments):
            self.floor = max(self.floor, now)
        self.now = now
        return {"clock": {"set_ms": now}}


class Journey(BaseJourney):
    """One service through its versions. Every kind of thing is there more than 64 times, so that no single commit can take it over."""

    VAULTS, SNAPSHOTS, OPEN, FILLED = 70, 150, 70, 5
    NEW_MEMBERS = {2: {"vault": {"open_restores": 0}, "snapshot": {"parent": None, "holds": []}, "upload": {"mode": "parts", "parent": None, "kept_chunks": 0}}}

    def __init__(self, server):
        super().__init__(server)
        self.contents = {}  # (vault, id) -> content
        self.snapshots = {}  # (vault, id) -> as it was confirmed or last seen
        self.vaults = {}  # vault -> as last seen when the version was left
        self.open = {}  # upload -> (as last seen, its content, its vault, its label)
        self.bound = []  # (method, path, key, body, status, answer)
        self.usage = None
        self.lock = threading.Lock()
        self.restores = {}  # open restore -> its content
        self.cutter = Cutter()
        self.filled = ["base", *(f"vault-{number}" for number in range(1, self.FILLED))]  # The vaults with snapshots.

    # Requests

    def insist(self, method, path, statuses, **options):
        """Ask until there is an answer. All changes carry a key or are the same however often they are sent."""
        # Exceeds two 30 s long-poll cycles so a straggler during `beside` is not starved behind a shut-out old instance.
        end = time.time() + 65
        while True:
            try:
                response = self.http.request(method, path, **options)
                if response.status_code < 500:
                    expect(response.status_code in statuses, method, path, response.status_code, response.text)
                    return response
                facts = response.status_code
            except httpx.TransportError as error:
                facts = type(error).__name__
            expect(time.time() < end, method, path, "got no answer for 65 s:", facts)
            time.sleep(0.1)

    def keyed(self, method, path, key, status, body=None):
        options = {} if body is None else {"json": body}
        answer = self.insist(method, path, (status,), headers={"Idempotency-Key": key}, **options).json()
        with self.lock:
            self.bound.append((method, path, key, body, status, answer))
        return answer

    def begin(self, vault, key, content, **fields):
        upload = self.keyed("POST", f"/vaults/{vault}/uploads", f"{key}-u", 201, {"label": key, **fields})["upload"]["id"]
        size = min(100_000, (len(content) + 1) // 2)
        for number, first in enumerate(range(0, len(content), size), 1):
            self.insist("PUT", f"/uploads/{upload}/parts/{number}", (200,), content=content[first : first + size])
        return upload

    def complete(self, upload, vault, key, content):
        body = {"size": len(content), "sha256": sha256(content)}
        snapshot = self.keyed("POST", f"/uploads/{upload}/complete", f"{key}-c", 201, body)["snapshot"]
        with self.lock:
            expect((vault, snapshot["id"]) not in self.contents, "snapshot", vault, snapshot["id"], "was given twice")
            self.contents[vault, snapshot["id"]] = content
            self.snapshots[vault, snapshot["id"]] = snapshot
        return snapshot

    def back_up(self, vault, key, content, **fields):
        return self.complete(self.begin(vault, key, content, **fields), vault, key, content)

    def content(self, number, tag):
        """Much of it is shared with others."""
        return stream(3_000, f"shared{number % 9}") + stream(1_500, f"{tag}{number}")

    def each(self, function, items):
        with ThreadPoolExecutor(8) as pool:
            return list(pool.map(function, items))

    def ids_of(self, vault):
        return sorted(own for name, own in self.contents if name == vault)

    # What clients do with a version

    def use(self, version):
        self.version = version
        first = not self.vaults
        if first:
            names = self.filled + [f"vault-{number}" for number in range(self.FILLED, self.VAULTS)]
            for name in names:
                self.keyed("POST", "/vaults", f"create-{name}", 201, {"vault": name, "name": f"Vault {name}"})
        count = self.SNAPSHOTS if first else 30
        self.each(lambda n: self.back_up(self.filled[n % self.FILLED], f"v{version}-{n}", self.content(n, f"v{version}-")), range(count))
        for vault in self.filled:
            for own in self.ids_of(vault)[1:4]:
                self.drop(vault, own)
        # A backup with more chunks than one commit has keys.
        self.back_up("base", f"v{version}-large", stream(500_000, f"large{version}"))
        self.server.clock(advance_ms=HOUR_MS)
        for upload, more in self.each(self.leave_open, range(self.OPEN if first else 10)):
            self.open[upload] = None, *more
        if version >= 2:
            self.use_more(version)
        for upload, (_, *more) in self.open.items():
            self.open[upload] = self.ask("GET", f"/uploads/{upload}")["upload"], *more
        self.snapshots = {(name, own["id"]): own for name in self.filled for own in self.pages(f"/vaults/{name}/snapshots", "snapshots")}
        expect(self.snapshots.keys() == self.contents.keys(), "version", version, "has other snapshots than it confirmed")
        self.vaults = {own["vault"]: own for own in self.pages("/vaults", "vaults")}
        self.usage = self.ask("GET", "/usage")["usage"]

    def leave_open(self, number):
        vault, key, content = self.filled[number % self.FILLED], f"open{self.version}-{number}", self.content(number, f"open{self.version}-")
        return self.begin(vault, key, content), (content, vault, key)

    def use_more(self, version):
        """What came with checkpoint 2: a chain, a hold, and an open restore whose snapshot is gone."""
        root = self.back_up("base", f"root{version}", self.content(1, "root"))["id"]
        self.back_up("base", f"child{version}", self.content(2, "child"), parent=root)
        self.ask("PUT", f"/vaults/base/snapshots/{root}/holds/court", json={"reason": "Lawsuit"})
        gone = self.back_up("base", f"gone{version}", self.content(3, "gone"))["id"]
        restore = self.ask("POST", f"/vaults/base/snapshots/{gone}/restores", 201, json={})["restore"]["id"]
        self.restores[restore] = self.contents["base", gone]
        self.drop("base", gone)

    def drop(self, vault, number):
        self.keyed("DELETE", f"/vaults/{vault}/snapshots/{number}", f"drop-{vault}-{number}", 200)
        del self.contents[vault, number]
        del self.snapshots[vault, number]

    def pages(self, path, member):
        items, after = [], {}
        while True:
            body = self.ask("GET", path, params={"limit": 200, **after})
            items += body[member]
            if body["next"] is None:
                return items
            after = {"after": body["next"]}

    def first_request(self):
        return "GET", "/vaults/base"

    def meanwhile(self, number, before):
        kind = number % 3
        if kind == 0:
            self.back_up(self.filled[number % self.FILLED], f"mean{self.version}-{number}", self.content(number, "mean"))
        elif kind == 1:
            with self.lock:
                vault, own = sorted(self.contents)[number % 40]
                content = self.contents[vault, own]
            expect(self.insist("GET", f"/vaults/{vault}/snapshots/{own}/content", (200,)).content == content, "content of", vault, own)
        else:
            shown = self.insist("GET", "/vaults/base", (200,)).json()["vault"]
            expect(0 < shown["exclusive_bytes"] <= shown["stored_bytes"] <= shown["logical_bytes"], "numbers", shown)

    # The promises of the section "Upgrade"

    def checks(self, before):
        return [("snapshots are there", self.check_snapshots), ("every snapshot can be restored", self.check_content),
                ("vaults and their numbers are there", self.check_vaults), ("new members have their values", self.check_new_members),
                ("open uploads are there", self.check_uploads), ("keys stay bound", self.check_keys),
                *([("holds and restores go on", self.check_more)] if before >= 2 else []),
                ("open uploads can be completed", self.check_going_on), ("old snapshots take what is new", self.check_new_features),
                ("open uploads expire when they are due", self.check_expiry), ("space is freed", self.check_space)]

    def check_snapshots(self):
        for vault in self.filled:
            now = {own["id"]: own for own in self.pages(f"/vaults/{vault}/snapshots", "snapshots")}
            known = {own: shown for (name, own), shown in self.snapshots.items() if name == vault}
            expect(sorted(now) == sorted(known), vault, "has not", sorted(known.keys() - now.keys())[:9], "and has", sorted(now.keys() - known.keys())[:9])
            has(now, known, vault)

    def check_content(self):
        def check(item):
            (vault, own), content = item
            shown = self.http.get(f"/vaults/{vault}/snapshots/{own}/content")
            expect(shown.status_code == 200 and shown.content == content, "content of", vault, own, "gives", shown.status_code)

        self.each(check, self.contents.items())

    def check_vaults(self):
        now = {own["vault"]: own for own in self.pages("/vaults", "vaults")}
        expect(list(now) == list(self.vaults), "other vaults or another order:", list(now)[:9])
        chunks = {name: {} for name in self.filled}
        for (name, _), content in self.contents.items():
            chunks[name] |= dict(self.cutter.cut([content[:3_000], content[3_000:]]))
        for name, old in self.vaults.items():
            if name in chunks:
                # Backups may have come since the version was left.
                own = [content for (vault, _), content in self.contents.items() if vault == name]
                others = {digest for vault, found in chunks.items() if vault != name for digest in found}
                old = {**{key: old[key] for key in ("name", "created_at", "open_uploads", "pending_bytes")}, "snapshots": len(own),
                       "logical_bytes": sum(map(len, own)), "stored_bytes": sum(chunks[name].values()),
                       "exclusive_bytes": sum(size for digest, size in chunks[name].items() if digest not in others)}
            has(now[name], old, name)
        has(self.ask("GET", "/usage")["usage"], {name: self.usage[name] for name in ("vaults", "open_uploads", "pending_bytes")}, "usage")

    def check_new_members(self):
        new = self.NEW_MEMBERS.get(self.version, {})
        for path, member, kind in (("/vaults", "vaults", "vault"), ("/vaults/base/snapshots", "snapshots", "snapshot"), ("/vaults/base/uploads", "uploads", "upload")):
            for shown in self.pages(path, member):
                has(shown, new.get(kind, {}), f"{kind} {shown.get('id', shown['vault'])}")

    def check_uploads(self):
        for upload, (shown, *_) in self.open.items():
            has(self.ask("GET", f"/uploads/{upload}")["upload"], shown, f"upload {upload}")

    def check_keys(self):
        for method, path, key, body, status, answer in self.bound[:: max(1, len(self.bound) // 40)] + self.bound[-10:]:
            options = {} if body is None else {"json": body}
            again = self.http.request(method, path, headers={"Idempotency-Key": key}, **options)
            expect((again.status_code, again.json()) == (status, answer), "repetition of", key, "gives", again.status_code, again.text)
            if body is not None:
                other = self.http.request(method, path, headers={"Idempotency-Key": key}, json={**body, "more": 1})
                expect(other.status_code == 409, "another body under", key, "gives", other.status_code, other.text)
        self.check_snapshots()

    def check_more(self):
        held = [own for (name, own), shown in self.snapshots.items() if name == "base" and shown.get("holds")]
        for number in held:
            has(self.ask("DELETE", f"/vaults/base/snapshots/{number}", 409)["error"], {"code": "snapshot_held", "holds": ["court"]}, "hold")
        for restore, content in self.restores.items():
            shown = self.http.get(f"/restores/{restore}/content")
            expect(shown.status_code == 200 and shown.content == content, "content of restore", restore, "gives", shown.status_code)

    def check_going_on(self):
        """Half of the open uploads are completed. They get the next numbers."""
        last = {vault: max(self.ids_of(vault)) for vault in self.filled}
        for upload in list(self.open)[::2]:
            _, content, vault, key = self.open.pop(upload)
            self.complete(upload, vault, key, content)
        for vault in self.filled:
            new = [own for own in self.ids_of(vault) if own > last[vault]]
            expect(new and new == list(range(last[vault] + 1, last[vault] + 1 + len(new))), "numbers of", vault, new, "after", last[vault])
        self.check_content()

    def check_new_features(self):
        if self.version < 2:
            return
        vault = self.filled[1]
        oldest = self.ids_of(vault)[0]
        content = self.contents[vault, oldest]
        digests = [chunk["sha256"] for chunk in self.ask("GET", f"/vaults/{vault}/snapshots/{oldest}/chunks")["chunks"]]
        upload = self.ask("POST", f"/vaults/{vault}/uploads", 201, json={"label": "new", "mode": "chunks", "parent": oldest})["upload"]["id"]
        shown = self.ask("POST", f"/uploads/{upload}/chunks", json={"chunks": digests})["chunks"]
        expect(all(chunk["status"] == "kept" for chunk in shown), "chunks of an old snapshot are", shown[:3])
        body = {"size": len(content), "sha256": sha256(content), "chunks": digests}
        new = self.ask("POST", f"/uploads/{upload}/complete", 201, json=body)["snapshot"]
        self.contents[vault, new["id"]], self.snapshots[vault, new["id"]] = content, new
        error = self.ask("DELETE", f"/vaults/{vault}/snapshots/{oldest}", 409)["error"]
        has(error, {"code": "snapshot_in_use", "snapshots": [new["id"]]}, "parent")
        self.ask("PUT", f"/vaults/{vault}/retention", json={"last": 2})
        left = {own["id"] for own in self.pages(f"/vaults/{vault}/snapshots", "snapshots")}
        order = sorted(self.ids_of(vault), key=lambda own: (self.snapshots[vault, own]["taken_at"], own))
        expect(left == {oldest, *order[-2:]}, "the policy keeps", sorted(left), "instead of", oldest, order[-2:])
        self.ask("DELETE", f"/vaults/{vault}/retention")
        for own in set(order) - left:
            del self.contents[vault, own]
            del self.snapshots[vault, own]
        self.check_content()

    def check_expiry(self):
        due = max(shown["expires_at"] for shown, *_ in self.open.values())
        upload = next(number for number, (shown, *_) in self.open.items() if shown["expires_at"] == due)
        self.server.clock(set_ms=due - 1)
        has(self.ask("GET", f"/uploads/{upload}")["upload"], {"status": "open"}, "one millisecond before")
        self.server.clock(set_ms=due)
        for number in self.open:
            has(self.ask("GET", f"/uploads/{number}")["upload"], {"status": "expired", "parts": []}, f"upload {number}")
        self.open = {}

    def check_space(self):
        self.server.clock(advance_ms=DAY_MS)
        usage, storage = self.ask("GET", "/usage")["usage"], Storage(self.server.app)
        expect(usage["pending_bytes"] == 0, "pending bytes", usage)
        end = time.time() + FREE_WITHIN_S
        while (held := storage.object_bytes()) > model.bound(usage["stored_bytes"]):
            expect(time.time() < end, f"objects have {held} bytes in all, {usage['stored_bytes']} are needed")
            time.sleep(0.5)
        self.check_content()
