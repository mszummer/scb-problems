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
A request that the old version has received and not acknowledged is delivered
again, perhaps to the new one, also if its client has been answered. During this
time a client can get a `503` and asks again. Apart from that all rules hold,
then and afterwards.

Nothing is lost or doubled, and nobody has to do anything for it:

- Every customer, plan, subscription and invoice is there, with all members and
  values it had, and the lists have the same order.
- What has been invoiced does not change: neither the lines and the total of an
  invoice nor its period.
- Billing periods end at their time, whichever version runs then, also if none
  does: what has ended meanwhile is invoiced once, as if the service had never
  been away. The platform's clock can show an earlier time after a start; the
  current time does not run backwards.
- Subscriptions and invoices are numbered on without a gap.
- Bound keys stay bound, to the same bodies. A repeated request returns its
  response as it was the first time, so without the members that this part adds.
- A request that was refused is not carried out later, and one that was carried
  out is not carried out again.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 500 customers, 500 subscriptions and 2500
  invoices, and up to 200 periods have ended since the last request. No response
  shows a state that is only partly taken over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.
