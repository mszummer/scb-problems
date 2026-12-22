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
again, perhaps to the new one, whether or not the old one has carried it out or
answered it. Clients use what this part adds as soon as an instance of the new
version runs, and an answer that is wrong by this part is wrong whichever
instance gives it. During this time a client can get a `503` and asks again.
Apart from that all rules hold, then and afterwards.

Nothing is lost, nothing comes back, and nobody has to do anything for it:

- Every namespace and every tuple is there as it was, with its `created_at`. A
  tuple that was deleted stays deleted until somebody writes it again. No
  request takes effect twice, also if the old version has answered it.
- Every check has the answer it had, as long as nothing it depends on changes.
- Bound keys stay bound, to the same requests and the same responses. A repeated
  request returns its response as it was the first time, so without members that
  this part adds.
- The time of the service does not run backwards.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 5000 tuples and 200 namespaces. No response
  shows a state that is only partly taken over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.
