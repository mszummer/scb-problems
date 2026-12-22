In this part:

- An order from before never lapses. Its `expires_at` and `lapsed_at` are `null`,
  and extending it is a `409 no_hold` while it is `pending`.
- Orders keep their status and their history. Those that are `pending` or
  `confirmed` keep their units.
