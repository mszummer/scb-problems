### Upgrade

The service is in use. Your program replaces the version before it, and starts
on the platform state that version has stored: it is put in the place of the
old one in the same project directory and served by the same command without
`--fresh`. The version before may itself have been started on the state of an
older one, and so on back to the first.

The old version is as it is and knows nothing of the new one. It may have been
stopped before, or some of its instances still run beside the new ones for a
while, on the same state, as the platform does it when it replaces a version.
Instances of the new version can be killed at any moment, also the first ones.
A request that the old version has received and not answered is delivered
again, perhaps to the new one, also if the old version had carried it out
already. During this time a client can get a `503` and asks again; so can
everybody whose request reaches an old instance. Apart from that all rules
hold, then and afterwards.

Nothing is lost or doubled, and nobody has to do anything for it:

- Every object is there, with all members and values it had, also its
  `resource_version`. New members do not count as a change, and the upgrade
  makes no revision.
- Revisions, pods and sessions are numbered on. Sessions go on, with their
  leases and the numbers of their syncs. The rule about the current time goes
  on too, also if the clock was set back in between.
- What was to happen at a certain time happens at that time.
- Keys stay bound.
- When the old version has been stopped before, the first request is answered
  within 8 seconds with up to 200 nodes, 200 workloads and 6000 pods. No
  response shows a state that is only partly taken over.
- What clients could do before, they can do with what was there before. Only
  looking back need not be possible: a cursor or an `after` from before the
  upgrade can be a `410 revision_gone`. Then `oldest` is not later than the
  first revision that the new version makes.
