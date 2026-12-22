In this part:

- A job from before has the `priority` `0`, and a waiting one can be given
  another.
- A queue from before has no ageing and can be given it. Then the whole time since
  the `ready_at` of a job counts, also the time before the upgrade.
- The attempts of a job, and claims that were extended, are as they were.
