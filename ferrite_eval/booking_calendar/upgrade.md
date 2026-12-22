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
perhaps to the new one, also if the old version had carried it out already.
During this time a client can get a `503` and asks again. Apart from that all
rules hold, then and afterwards.

Nothing is lost or doubled, and nobody has to do anything for it:

- Every resource and every booking is there, with all members and values it had,
  and every list shows what it has to show, also from before.
- Resources and bookings are numbered on without a gap. The rule about the
  current time goes on too: no request has an earlier one than a change that
  the old version made, also if the clock was set back in between.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 5000 bookings, 500 resources and 500
  customers. No response shows a state that is only partly taken over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.

