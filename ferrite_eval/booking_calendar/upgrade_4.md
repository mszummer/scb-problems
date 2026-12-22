In this part:

- `expires_at` of a booking from before is `null`. Its `status`, `revision` and
  `cancelled_at` are as they were, and the `status` parameter of a customer's
  bookings finds it.
- Bound keys stay bound, to the same bodies. A repeated request returns its
  response as it was the first time, so without the members that this part adds.
