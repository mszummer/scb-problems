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

- Every key is there, with its value, its version, both its revisions and its
  time. Revisions go on without a gap.
- The service's time does not run backwards. The platform's clock can show an
  earlier time after the change than before it.
- Bound idempotency keys stay bound, to the same bodies and the same responses.
  A repeated request returns its response as it was the first time, so without
  the members that later parts have added.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if the store has had up to 5000 revisions and has up to 2000
  keys. No response shows a state that is only partly taken over.
- What clients could do before, they can do with what was there before.
