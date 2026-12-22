In this part:

- A booking from before is `confirmed`, its `revision` is `1` and its
  `cancelled_at` is `null`. It can be cancelled and rescheduled like any other.
- An `Idempotency-Key` that was sent to the version before had no meaning there,
  so it is not bound.
