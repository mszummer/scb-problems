In this part:

- The events from before are there, the same as before, and `compact_revision` is
  `0`. A client goes on watching with the `next` that it has.
- The store can be read at revisions from before the upgrade, too. It then shows
  what the events up to that revision, as `/watch` returns them, make of an empty
  store: each key as its last put left it, unless it was deleted after that. (If
  the service was begun with a version that kept no events, this is less than
  there was at the time.)
- Those revisions can be compacted like others.
- Leases go on, and end when they are due, as in the part before.
