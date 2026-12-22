In this part:

- An order from before is `pending`. Its `confirmed_at`, `cancelled_at` and
  `cancel_reason` are `null`, and its history has one entry, whose `at` is its
  `created_at`.
- Such an order is listed and counted like any other, and it can be confirmed and
  cancelled. Its units stay reserved until it is cancelled.
