In this part:

- A `rewrite` from before is shown as it was given and means what it did.
- Namespaces from before count when a chain of dependencies is looked for: a new
  one that closes a circle through them with a `subtract` is refused.
