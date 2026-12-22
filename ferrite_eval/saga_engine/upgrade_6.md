In this part:

- Every step from before has `branch` `null`: it is one of the definition's own
  list.
- A step that waits for a time or for a signal still does. A signal that is sent
  now reaches it.
- Delays, deadlines, the ends of waits and the timeouts of signals from before
  stay as they were set. Each is reached at its own time, also if no version ran
  at that time: then it has happened before the first request is answered. Of
  things due at the same millisecond, the one that was set first still happens
  first, whichever version set it. Up to 300 of them can have been reached by the
  first request in what is promised above.
- The steps that a run started before count towards its 500, and `$.steps.<name>`
  finds what a step put out before.
