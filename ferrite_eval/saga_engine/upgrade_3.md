In this part:

- A task from before is the first attempt of its step, so its `attempt` is `1`.
  It has no deadline. Its `id` does not change, whatever the ids of new tasks
  look like, and it is found under it everywhere: in its step, by itself and in
  reports.
- A step from before has `next_attempt_at` `null`, and its `attempts` say how many
  tasks it has: `1`, or `0` if its input could not be made.
- The steps of a definition from before have no `retry` and no timeouts, also in
  runs that start now. A report of a failure on them ends the run, whatever
  `retryable` says.
