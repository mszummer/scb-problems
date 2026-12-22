In this part:

- A workload from before has `update` `null` and `paused` `false`, a node has
  `drain` `false`. There are no budgets.
- The templates of a workload from before are numbered as far as they are still
  known: first those that its pods have, whatever their phase, in the order of
  the lowest number of a pod with each; then its present one, if no pod has it.
  `created_at` of a release is that of this pod, or that of the workload if
  there is none. Pods that are left over from a workload that is gone get their
  `release` in the same way.
