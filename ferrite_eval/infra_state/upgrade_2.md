In this part:

- Every object from before is current and not tainted. Its number `object` is, as
  for every other one, the serial at which it was created. Earlier states show it
  with the same number, and with nothing in `deposed`.
- Resources from before have a `lifecycle` with `false` twice, plans have `null` for
  `targets` and `max_attempts` and `0` for `deposed`, changes of plans have `false` for
  their two new members, and steps have `null` for `error` and the number of their
  object. Changes of a state have the number of their object and `late` `false`.
- An apply from before has no `max_attempts`. Its steps can fail, be reported
  late, and it can be cancelled, as every other one. Who had an attempt that was
  lost before need not be known any more: the change from such a late result may
  have `null` as its `worker`.
