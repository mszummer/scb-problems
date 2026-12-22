In this part:

- A subscription from before has the `review_ms` 0.
- An invoice from before counts as finalised when it was issued, as it is now for
  such a subscription. So its `number` is its `id`, `finalizes_at` and
  `finalized_at` are its `issued_at`, `credited` is 0, and it is `open`, or `paid`
  since then if its `total` is 0. Its customer owes it: it counts for `amount_due`,
  and it can be paid, made void or credited. Numbers go on after it.
- Changes, meters, events and the usage of all periods are there. An event from
  before is a duplicate if it is sent again. Usage and changes from both versions in
  one period count together.
