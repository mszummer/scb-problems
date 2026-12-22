In this part:

- A warehouse from before has the `priority` `100`.
- An order from before named its warehouse, so its `allow_split` is `null`. Each
  of its lines has one allocation: the whole quantity in that warehouse. This
  also holds for orders that were cancelled or have lapsed.
- Holds go on. An order whose time ends while the service is replaced lapses like
  any other, at its `expires_at`, and the first response takes that into account.
  Orders from before can be extended.
