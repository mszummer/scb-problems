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
perhaps to the new one. During this time a client can get a 5xx response, and
asks again with the same key. An old instance answers a request that only the new
version understands as it always did, for example with a 404; then the client
asks again too. Apart from that all rules hold, then and afterwards, also for
what only the new version can do.

Nothing is lost or doubled, and nobody has to do anything for it:

- Everything that was stored is there, with all members and values it had, and
  the lists have it in the same order. Members that this part adds are there
  too, with the values given below.
- No unit of stock is lost, and none is promised twice.
- What is numbered is numbered on without a gap. The current time does not run
  backwards, even if the clock of the platform was set back meanwhile.
- Bound idempotency keys stay bound, to the same bodies and the same responses.
  A repeated request returns its response as it was the first time, so without
  the members that this part adds.
- A cursor that a client got from the version before is still good for the next
  page of the same list.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 500 products, 100 warehouses, 5000
  adjustments and 3000 orders with 6000 lines. No response shows a state that is
  only partly taken over.
- What clients could do before, they can do with what was there before.
