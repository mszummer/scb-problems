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
perhaps to the new one. During this time a client can get a `503` or no answer and
asks again, and live connections can end. Apart from that all rules hold, then and
afterwards.

Nothing is lost or doubled, and nobody has to do anything for it:

- Every source, every event and every pipeline is there, with all members and values
  it had, and in the same order in the lists. Positions, offsets and the `seq` of
  each pipeline go on without a gap, and the time of the engine does not run
  backwards.
- Changes that were made before are read as they were, under the same `seq`. Tables
  are the sum of all changes, old and new.
- Windows that were open go on with all their rows: also `min`, `max`, `first` and
  `last` are those over the rows from before and after. What was too late stays so.
- Producers keep their epochs and sequences. A batch from before that is sent again
  gets its first answer, and another one under its sequence is refused.
- A partition falls idle when it would have done so without the change of version,
  whether or not anybody asks then.
- A pipeline that was deleted stays deleted, and its id is free.
- When the old version has been stopped before, the first request is answered
  within 8 seconds if the logs have up to 50,000 events, with 100 sources, 100
  pipelines and 20,000 rows in all tables. No response shows a state that is only
  partly taken over.
- What clients could do before, they can do with what was there before. Only a
  cursor from before need not be accepted.

