In this part:

- The home currency of an account from before is `USD`. All lines and holds from
  before are in `USD`; the lines have the `origin` `given` and the `convert`
  `null`.
- Holds from before can be captured and released, and expire when they are due.
  Constraints stay in force.
- Bound keys stay bound. A repeated request returns its response as it was the
  first time, so without the members that this part adds.
