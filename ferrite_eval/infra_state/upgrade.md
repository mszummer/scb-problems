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

- Every type, workspace, configuration, plan and state is there, also the
  earlier states, with all members and values it had.
- Numbers, versions and serials go on without a gap, and the time of a
  workspace does not run backwards.
- An apply that is under way goes on. Whoever has a step keeps it until its
  lease ends, and can renew it and report its result.
- Bound keys stay bound. A repeated request returns its response as it was the
  first time, so without the members that this part adds.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if there are up to 100 workspaces with 3000 objects and
  10000 serials in all. No response shows a state that is only partly taken
  over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.
