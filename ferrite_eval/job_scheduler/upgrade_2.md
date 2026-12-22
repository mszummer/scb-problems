In this part:

- A queue from before has no retry policy, and can be given one. It then counts
  for the jobs that are there, and their `attempts` are counted on.
- A job from before has no policy of its own. Its `requeues` is `0`, and its
  `ready_at` is its `created_at`.
- The failed jobs from before are dead letters and can be requeued.
