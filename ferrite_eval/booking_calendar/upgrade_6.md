In this part:

- The `capacity` of a resource from before is `1`. Its settings and its
  `revision` are as they were.
- A booking from before has one seat, and its `promoted_at` is `null`. It keeps
  the buffers it has.
- A hold from before goes on, and expires at its `expires_at`, also if that time
  comes while one version replaces the other. When it or another booking from
  before gives up its time, those who wait for that time move up.
- Bound keys stay bound, to the same bodies, also those of a `PATCH`. A repeated
  request returns its response as it was the first time, so without the members
  that this part adds.
