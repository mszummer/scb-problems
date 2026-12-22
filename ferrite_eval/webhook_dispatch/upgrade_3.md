In this part:

- An endpoint from before has no rule: its `retry` is `null`. It can be given one.
  The rule then counts for each of its attempts that ends later, also for
  deliveries and attempts from before, and the attempts that a delivery has had
  before count among its `max_attempts` and in its delay.
- An attempt that ended before has the `outcome` that the table above gives for
  it. A delivery that failed before has the `failure_reason` that follows from
  its last attempt.
- Secrets stay in force.
