In this part:

- A resource from before has no buffers, no notice and no horizon: the first
  three of the new members are `0`, and `max_horizon` is `null`. Its `revision`
  is `1`, and it can be changed.
- A booking from before has no buffers until it is rescheduled.
- A hold from before goes on. It can be confirmed, cancelled and rescheduled, and
  it expires at its `expires_at`, also if that time comes while one version
  replaces the other.
- Bound keys stay bound, to the same bodies. A repeated request returns its
  response as it was the first time, so without the members that this part adds.
