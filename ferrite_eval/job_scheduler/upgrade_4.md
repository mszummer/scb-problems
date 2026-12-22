In this part:

- The claim of a job that is running has not been extended: its `heartbeats` is
  `0`, and its `visibility_ms` is the length it was made with. It can be
  extended and released like any other.
- `expirations` of a job from before is `0`, and counts from the upgrade on.
- The version before did not keep the attempts of a job, so the list begins with
  the upgrade. Claims that had ended before are not in it and are not numbered.
  A claim that has not ended is number `1`. The `attempts` of the job stay as they
  are.
- If a claim runs out while the versions change, it is left open whether it had
  ended before.
