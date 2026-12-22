In this part:

- Leases from before go on, with their numbers, times and keys, and the next one
  granted has the next number. They end when they are due, also if that is while
  the version is replaced: then in the usual order, each at its `expires_at`.
  Whoever waits or follows a stream sees that in time, as with new leases.
- The version before has kept no events. For the revisions before the upgrade the
  service has those that the keys still show: for each key that exists, the put
  that left it as it is, with the `updated_at` of the key as its `at`. If a
  revision has several of them, they come in ascending order of their keys.
  Other events of those revisions are not there, and a revision without any is
  passed over like one without a matching event. So whoever takes up all events
  from revision 1 on has the keys that the store has.
