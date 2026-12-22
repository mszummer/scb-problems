In this part:

- Uploads from before have the `mode` `parts`. Uploads and snapshots from before
  have the `parent` `null`, `holds` is empty, and there are no open restores.
- Vaults from before have no policy. A policy, holds, restores and uploads that
  build on them or name their chunks work with the snapshots from before as with
  new ones.

