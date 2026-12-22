### Upgrade

The service is in use. Your program replaces the version before it, and starts
on the platform state that version has stored: it is put in the place of the old
one in the same project directory, with the same secrets, and served by the same
command without `--fresh`. The version before may itself have been started on the
state of an older one, and so on back to the first.

The old version is as it is and knows nothing of the new one. It may have been
stopped before, or some of its instances still run beside the new ones for a
while, on the same state, as the platform does it when it replaces a version.
Instances of the new version can be killed at any moment, also the first ones.
A request that the old version has received can be delivered again, perhaps to
the new one, even if it took effect or was answered. During this time a client
can get a `5xx` and asks again, and an instance of the old version answers a
request for something new as that version does, for example with a `404`. Apart
from that all rules hold, then and afterwards: once a change is confirmed, by
whichever version, no later response of either contradicts it.

Nothing is lost or doubled, and nobody has to do anything for it:

- Everything the version before has stored is there, with all members and values
  it had, and lists keep their order. Numbers go on without a gap.
- Every credential from before is worth what it was worth. One that could be used
  can be used until it expires or is revoked, and can be revoked like a new one.
  One that could not be used any more is not accepted again. What was to begin or
  to expire at some time does so at that time.
- The current time goes on from that of the last change the version before has
  made, even if the platform's clock now shows an earlier time.
- Idempotency keys stay bound, to the same bodies and the same responses. A
  repeated request returns its response as it was the first time, with the same
  credentials in it, and without members that were added later.
- The stored data still contains no credential in clear, whichever version has
  issued it.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 5000 of each kind of thing. No response
  shows a state that is only partly taken over.
- Only a cursor from before need not be accepted.

