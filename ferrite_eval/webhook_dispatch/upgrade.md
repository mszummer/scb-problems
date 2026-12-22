### Upgrade

The service is in use. Your program replaces the version before it, and starts
on the platform state that version has stored: it is put in the place of the old
one in the same project directory and served by the same command without
`--fresh`. The version before may itself have been started on the state of an
older one, and so on back to the first.

The old version is as it is and knows nothing of the new one. It may have been
stopped before, or some of its instances still run beside the new ones for a
while, on the same state, as the platform does it when it replaces a version.
Instances of the new version can be killed at any moment, also the first ones.
A request that the old version has received and not answered is delivered again,
perhaps to the new one. During this time a client can get a `503` and asks
again. Apart from that all rules hold, then and afterwards.

Nothing is lost or doubled, and nobody has to do anything for it:

- Every endpoint, event, delivery and attempt is there, with all members and
  values it had. Each kind is numbered on without a gap.
- What waits goes on waiting, with the same `next_attempt_at`, and is claimed in
  the same order as before, ahead of what comes later.
- An attempt under way stays so. It can get its result from the new version, and
  its lease ends when it was to end. What fell due while nobody served happens at
  its own time, not at that of the next request.
- The time of the service does not run backwards, also if the platform's
  timestamps after the start are earlier than those before.
- Bound idempotency keys stay bound, to the same bodies. A repeated request
  returns its response as it was the first time, so without the members that
  this part adds.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 500 endpoints, 2000 events, 10000
  deliveries and 5000 attempts. No response shows a state that is only partly
  taken over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.
