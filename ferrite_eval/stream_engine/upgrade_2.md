In this part:

- A pipeline from before has the `join` `null`.
- New pipelines can read sources from before. With `earliest` they take all their
  events, those from before included, and have the same table and changes as if they
  had been there from the first event on. A table of versions has all versions that
  were accepted before, also by the old version.

