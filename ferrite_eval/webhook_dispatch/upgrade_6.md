In this part:

- An endpoint from before has no health rule and is active: `health`,
  `disabled_at` and `disabled_reason` are `null`, and `status` is `active`.
- Its `consecutive_failures` counts the attempts from before as well, as if they
  had always been counted. Of two attempts from before that ended at the same
  time, the one with the higher `id` counts as the later one.
- If it is given a health rule, the failures from before count, each with the
  time at which it ended. Nothing is disabled before the next attempt ends.
- Deliveries that wait since before can be held, sent and skipped like others.
- A `source_id` from before stays taken. Secrets, retry rules and filters stay in
  force.
