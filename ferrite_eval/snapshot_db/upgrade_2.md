In this part:

- Tables from before have no indexes, no foreign keys and no checks, in their older
  versions too. They can get some, and these hold for the rows from before.
- A transaction that was begun before can use everything that is new. When it
  commits, it is held to the constraints that the newest version has by then, like
  any other.
- A response that is given again under a bound key, or for a repeated statement, is
  as it was the first time, so without the members that this part adds.
