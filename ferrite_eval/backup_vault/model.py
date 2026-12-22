"""Do the answers of a vault service fit together? Written from the specification, not from a solution.

A history is a list of events. Each says what a client asked, when it sent the request, when it got the answer (`None`: never) and what the answer was. The
order in which the service did things is not known, only that each took effect at one moment between the two times. `judge` returns what cannot be explained by
any such order: a list of sentences, empty if all is well.

| Event | Members besides `sent` and `answered` |
| --- | --- |
| `backup` | `vault`, `label`, `chunks` (list of (digest, size)), `id` or `None` if there was no answer |
| `delete` | `vault`, `id`, `status`: 200, 404, 409 or `None` |
| `restore` | `vault`, `id`, `status`, `is_right` |
| `numbers` | `vault`, `snapshots`, `logical_bytes`, `stored_bytes`, `exclusive_bytes` |
| `hold`, `lift` | `vault`, `id`, `name`, `status` |
| `name` | `upload`, `kept` (digests), `status` |
| `finish` | `upload`, `chunks` (digests), `status`, `code` |

`final` describes the service when it is quiet: `snapshots` {(vault, id): label}, `restored` {(vault, id): bool}, `held_bytes`, `needed_bytes`.

    python3 work/backup_vault/model.py        tries it on histories that are wrong in known ways
"""

import itertools
import sys
from collections import defaultdict

FOREVER = float("inf")
MOST_UNCERTAIN = 9  # More snapshots that may or may not be there make a read too vague to judge.


def bound(needed):
    """What all objects together may have when it is quiet."""
    return needed * 5 // 4 + 65_536


class History:
    def __init__(self, events, final=None):
        self.events, self.final = events, final
        self.wrong, self.unjudged = [], 0
        self.backups = {(e["vault"], e["id"]): e for e in self.of("backup") if e["id"] is not None}
        self.deletes = defaultdict(list)
        for event in self.of("delete"):
            self.deletes[event["vault"], event["id"]].append(event)

    def of(self, kind):
        return [event for event in self.events if event["kind"] == kind]

    def say(self, *facts):
        self.wrong.append(" ".join(str(fact) for fact in facts))

    # What is known of a snapshot

    def can_be_gone_by(self, snapshot, time):
        """Whether a delete that may have taken effect was sent before `time`."""
        return any(event["sent"] < time and event["status"] in (200, None) for event in self.deletes[snapshot])

    def must_be_gone_by(self, snapshot, time):
        return any(event["status"] == 200 and event["answered"] < time for event in self.deletes[snapshot])

    def existed_before(self, snapshot, time):
        backup = self.backups.get(snapshot)
        return backup is not None and backup["answered"] < time

    # The rules

    def ids(self):
        """Numbers without a double, and in the order of completion as far as that is known."""
        seen = defaultdict(list)
        for event in self.of("backup"):
            if event["id"] is not None:
                seen[event["vault"]].append(event)
        for vault, events in seen.items():
            numbers = [event["id"] for event in events]
            if len(set(numbers)) < len(numbers):
                self.say("vault", vault, "gave a number twice")
            events.sort(key=lambda event: event["id"])
            latest = 0.0  # The latest time at which a backup with a lower number was sent.
            for event in events:
                if event["answered"] < latest:
                    self.say("snapshot", vault, event["id"], "was complete before one with a lower number was asked for")
                latest = max(latest, event["sent"])

    def deletions(self):
        """A snapshot goes once, and is not missed while it has to be there."""
        for snapshot, events in self.deletes.items():
            if sum(event["status"] == 200 for event in events) > 1:
                self.say("snapshot", *snapshot, "was deleted twice")
            for event in events:
                others = [other for other in events if other is not event and other["status"] in (200, None)]
                explained = any(other["sent"] < event["answered"] for other in others) if event["status"] == 404 else True
                if not explained and self.existed_before(snapshot, event["sent"]):
                    self.say("snapshot", *snapshot, "was not found by a delete, though nobody had deleted it")

    def restores(self):
        for event in self.of("restore"):
            snapshot = event["vault"], event["id"]
            if event["status"] == 200 and not event["is_right"]:
                self.say("snapshot", *snapshot, "was restored with other bytes")
            elif event["status"] == 200 and self.must_be_gone_by(snapshot, event["sent"]):
                self.say("snapshot", *snapshot, "was restored after it was deleted")
            elif event["status"] == 404 and self.existed_before(snapshot, event["sent"]) and not self.can_be_gone_by(snapshot, event["answered"]):
                self.say("snapshot", *snapshot, "was lost: it could not be restored")
            elif event["status"] not in (200, 404, None):
                self.say("snapshot", *snapshot, "was answered with", event["status"])

    def holds(self):
        """What somebody is holding cannot be deleted."""
        for snapshot, deletes in self.deletes.items():
            for event in (event for event in deletes if event["status"] == 200):
                for hold in self.of("hold"):
                    if (hold["vault"], hold["id"]) != snapshot or hold["status"] != 200 or hold["answered"] >= event["sent"]:
                        continue
                    lifted = any(
                        (lift["vault"], lift["id"], lift["name"]) == (*snapshot, hold["name"])
                        and lift["status"] in (200, None)
                        # It can have come after the hold and before the delete.
                        and (lift["answered"] or FOREVER) > hold["sent"]
                        and lift["sent"] < event["answered"]
                        for lift in self.of("lift")
                    )
                    if not lifted:
                        self.say("snapshot", *snapshot, "was deleted although", hold["name"], "held it")

    def kept_chunks(self):
        """What an upload was said to keep is there when it is completed."""
        kept = defaultdict(dict)  # upload -> {digest: when the answer came}
        for event in self.of("name"):
            if event["status"] == 200:
                for digest in event["kept"]:
                    kept[event["upload"]].setdefault(digest, event["answered"])
        for event in self.of("finish"):
            if event.get("code") == "chunks_missing":
                own = kept[event["upload"]]
                if all(own.get(digest, FOREVER) < event["sent"] for digest in event["chunks"]):
                    self.say("upload", event["upload"], "was said to keep all its chunks, and then one was missing")

    def numbers(self):
        """Every set of numbers is that of one moment."""
        for event in self.of("numbers"):
            sure, unsure = {}, {}
            for backup in self.of("backup"):
                snapshot = backup["vault"], backup["id"] if backup["id"] is not None else backup["label"]
                if backup["sent"] > event["answered"] or self.must_be_gone_by(snapshot, event["sent"]):
                    continue
                is_sure = self.existed_before(snapshot, event["sent"]) and not self.can_be_gone_by(snapshot, event["answered"])
                (sure if is_sure else unsure)[snapshot] = dict(backup["chunks"]), sum(size for _, size in backup["chunks"])
            # A backup without an answer whose snapshot was seen under a number later on is told with that number, so it is not counted twice here.
            if len(unsure) > MOST_UNCERTAIN:
                self.unjudged += 1
                continue
            wanted = tuple(event[name] for name in ("snapshots", "logical_bytes", "stored_bytes", "exclusive_bytes"))
            choices = itertools.chain.from_iterable(itertools.combinations(unsure.items(), count) for count in range(len(unsure) + 1))
            base = Counted(event["vault"], sure.items())
            if not any(base.with_more(more) == wanted for more in choices):
                self.say("vault", event["vault"], "was shown with", wanted, "which it never had; for sure there were", len(sure), "snapshots, perhaps", len(unsure))

    def end(self):
        """When it is quiet: everything confirmed is there, whole, once, and nothing is left over."""
        final = self.final
        labels = {event["label"]: event for event in self.of("backup")}
        seen = list(final["snapshots"].values())
        for label in {label for label in seen if seen.count(label) > 1}:
            self.say("backup", label, "is there twice")
        for snapshot, label in final["snapshots"].items():
            if label not in labels:
                self.say("nobody asked for snapshot", *snapshot)
            elif labels[label]["vault"] != snapshot[0]:
                self.say("snapshot", *snapshot, "belongs into vault", labels[label]["vault"])
            elif snapshot in self.backups and self.backups[snapshot]["label"] != label:
                self.say("snapshot", *snapshot, "was confirmed as", self.backups[snapshot]["label"], "and is now", label)
            elif self.must_be_gone_by(snapshot, FOREVER):
                self.say("snapshot", *snapshot, "is there although it was deleted")
            if not final["restored"].get(snapshot, False):
                self.say("snapshot", *snapshot, "cannot be restored")
        for snapshot in self.backups:
            if snapshot not in final["snapshots"] and not self.can_be_gone_by(snapshot, FOREVER):
                self.say("snapshot", *snapshot, "was confirmed and is lost")
        if final["held_bytes"] > bound(final["needed_bytes"]):
            self.say("all objects have", final["held_bytes"], "bytes, though only", final["needed_bytes"], "are needed")
        if final["held_bytes"] < final["needed_bytes"]:
            self.say("only", final["held_bytes"], "bytes are stored of", final["needed_bytes"], "that are needed")

    def judge(self):
        for rule in (self.ids, self.deletions, self.restores, self.holds, self.kept_chunks, self.numbers):
            rule()
        if self.final is not None:
            self.end()
        return self.wrong


class Counted:
    """The numbers of a vault for some snapshots, and quickly for these and a few more."""

    def __init__(self, vault, snapshots):
        self.vault, self.count, self.logical, self.chunks, self.others = vault, 0, 0, {}, set()
        for (name, _), (found, size) in snapshots:
            if name == vault:
                self.count, self.logical = self.count + 1, self.logical + size
                self.chunks |= found
            else:
                self.others |= found.keys()
        self.stored = sum(self.chunks.values())
        self.alone = sum(size for digest, size in self.chunks.items() if digest not in self.others)

    def with_more(self, more):
        own = [entry for (name, _), entry in more if name == self.vault]
        new = {digest: size for found, _ in own for digest, size in found.items() if digest not in self.chunks}
        others = {digest for (name, _), (found, _) in more if name != self.vault for digest in found} - self.others
        alone = self.alone - sum(self.chunks[digest] for digest in others if digest in self.chunks)
        alone += sum(size for digest, size in new.items() if digest not in others and digest not in self.others)
        return self.count + len(own), self.logical + sum(size for _, size in own), self.stored + sum(new.values()), alone


def judge(events, final=None):
    return History(events, final).judge()


# Made-up histories


A, B, C = ("a", 1000), ("b", 2000), ("c", 4000)


def backup(vault, number, chunks, sent, answered, label=None):
    return {"kind": "backup", "vault": vault, "id": number, "label": label or f"{vault}{number}", "chunks": chunks, "sent": sent, "answered": answered}


def about(kind, vault, number, sent, answered, status=200, **more):
    return {"kind": kind, "vault": vault, "id": number, "sent": sent, "answered": answered, "status": status, **more}


def numbers(vault, sent, answered, *values):
    names = "snapshots", "logical_bytes", "stored_bytes", "exclusive_bytes"
    return {"kind": "numbers", "vault": vault, "sent": sent, "answered": answered, **dict(zip(names, values, strict=True))}


def quiet(snapshots, needed, held=None, broken=()):
    there = {(name[0], int(name[1:])): name for name in snapshots}
    return {"snapshots": there, "restored": {key: name not in broken for key, name in there.items()}, "needed_bytes": needed,
            "held_bytes": needed if held is None else held}


TWO = [backup("x", 1, [A, B], 0, 1), backup("y", 1, [B, C], 2, 3)]
NAMED = {"kind": "name", "upload": 7, "kept": ["a", "b"], "sent": 4, "answered": 5, "status": 200}
# name: (events, final, words that the complaint has to contain; None: nothing is wrong)
TRIALS = {
    "all is well": (
        [*TWO, numbers("x", 4, 5, 1, 3000, 3000, 1000), about("restore", "x", 1, 4, 5, is_right=True), about("delete", "y", 1, 6, 9),
         numbers("x", 7, 8, 1, 3000, 3000, 1000), numbers("x", 7, 8, 1, 3000, 3000, 3000), about("restore", "y", 1, 7, 8, 404, is_right=False)],
        quiet(["x1"], 3000), None),
    "an answer that never came": (
        [*TWO, backup("x", None, [C], 4, None, "x2"), numbers("x", 5, 6, 2, 7000, 7000, 1000), numbers("x", 5, 6, 1, 3000, 3000, 1000)],
        quiet(["x1", "x2", "y1"], 7000), None),
    "a chunk collected while an upload named it": (
        [*TWO, about("delete", "x", 1, 4, 6), backup("y", 2, [A], 5, 7)], quiet(["y1", "y2"], 7000, broken=["y2"]), "cannot be restored"),
    "a snapshot that names a missing chunk": (
        [*TWO, about("restore", "y", 1, 5, 6, 503, is_right=False)], None, "answered with 503"),
    "a kept chunk that is gone": (
        [*TWO, NAMED, {"kind": "finish", "upload": 7, "chunks": ["a", "b"], "sent": 6, "answered": 7, "status": 409, "code": "chunks_missing"}],
        None, "then one was missing"),
    "a chunk that was never kept": (
        [*TWO, NAMED, {"kind": "finish", "upload": 7, "chunks": ["a", "c"], "sent": 6, "answered": 7, "status": 409, "code": "chunks_missing"}], None, None),
    "a hold that was ignored": ([*TWO, about("hold", "x", 1, 4, 5, name="court"), about("delete", "x", 1, 6, 7)], None, "court held it"),
    "a hold that was lifted meanwhile": (
        [*TWO, about("hold", "x", 1, 4, 5, name="court"), about("lift", "x", 1, 6, 9, name="court"), about("delete", "x", 1, 7, 8)], None, None),
    "a hold placed again after it was lifted": (
        [*TWO, about("lift", "x", 1, 4, 5, name="court"), about("hold", "x", 1, 6, 7, name="court"), about("delete", "x", 1, 8, 9)],
        None, "court held it"),
    "two snapshots that changed places": (
        [*TWO, backup("x", 2, [A, B], 4, 5)],
        {**quiet(["x1", "x2", "y1"], 7000), "snapshots": {("x", 1): "x2", ("x", 2): "x1", ("y", 1): "y1"}}, "was confirmed as x1"),
    "a snapshot in the wrong vault": (
        [*TWO, backup("x", None, [A], 4, None, "x2")],
        {**quiet(["x1", "y1"], 7000), "snapshots": {("x", 1): "x1", ("y", 1): "y1", ("y", 2): "x2"},
         "restored": {("x", 1): True, ("y", 1): True, ("y", 2): True}}, "belongs into vault x"),
    "space counted twice": ([*TWO, numbers("x", 4, 5, 1, 3000, 3000, 3000)], None, "which it never had"),
    "a duplicate in one snapshot counted twice": ([backup("x", 1, [A, A], 0, 1), numbers("x", 2, 3, 1, 2000, 2000, 2000)], None, "which it never had"),
    "an old number after a confirmed backup": ([*TWO, numbers("y", 4, 5, 0, 0, 0, 0)], None, "which it never had"),
    "half a backup": ([backup("x", 1, [A, B], 0, 9), numbers("x", 2, 3, 1, 3000, 1000, 1000)], None, "which it never had"),
    "a confirmed snapshot that is lost": (TWO, quiet(["x1"], 3000), "confirmed and is lost"),
    "a deleted snapshot that came back": ([*TWO, about("delete", "x", 1, 4, 5)], quiet(["x1", "y1"], 7000), "although it was deleted"),
    "a backup made twice": (TWO, {**quiet(["x1", "y1"], 7000), "snapshots": {("x", 1): "x1", ("x", 2): "x1", ("y", 1): "y1"},
                                  "restored": {("x", 1): True, ("x", 2): True, ("y", 1): True}}, "is there twice"),
    "a number given twice": ([*TWO, backup("x", 1, [C], 4, 5, "again")], None, "a number twice"),
    "numbers in the wrong order": ([backup("x", 2, [A], 0, 1), backup("x", 1, [B], 2, 3)], None, "lower number"),
    "a restore of something deleted": ([*TWO, about("delete", "x", 1, 4, 5), about("restore", "x", 1, 6, 7, is_right=True)], None, "after it was deleted"),
    "wrong bytes": ([*TWO, about("restore", "x", 1, 6, 7, is_right=False)], None, "other bytes"),
    "a snapshot that is not found": ([*TWO, about("restore", "x", 1, 6, 7, 404, is_right=False)], None, "was lost"),
    "deleted twice": ([*TWO, about("delete", "x", 1, 4, 5), about("delete", "x", 1, 6, 7)], None, "deleted twice"),
    "objects left over": (TWO, quiet(["x1", "y1"], 7000, held=200_000), "are needed"),
    "content kept elsewhere": (TWO, quiet(["x1", "y1"], 7000, held=100), "bytes are stored of"),
}


def main():
    unexpected = []
    for name, (events, final, words) in TRIALS.items():
        wrong = judge(events, final)
        good = not wrong if words is None else any(words in text for text in wrong)
        print(f"{'ok  ' if good else 'FAIL'} {name}: {wrong or 'nothing wrong'}"[:240])
        if not good:
            unexpected.append(name)
    print(f"unexpected: {unexpected}" if unexpected else f"all {len(TRIALS)} as expected")
    sys.exit(1 if unexpected else 0)


if __name__ == "__main__":
    main()
