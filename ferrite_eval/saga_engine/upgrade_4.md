In this part:

- The steps of a definition from before are shown with the `type` `"activity"`.
- Every step from before has `chosen` `null`.
- Delays and deadlines from before stay as they were set. Each is reached at its
  own time, also if no version ran at that time: then it has happened before the
  first request is answered. Of things due at the same millisecond, the one that
  was set first still happens first, whichever version set it. Up to 300 of them
  can have been reached by the first request in what is promised above.
- The steps that a run started before count towards its 500.
