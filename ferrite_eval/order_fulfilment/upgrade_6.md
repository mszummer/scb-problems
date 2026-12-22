In this part:

- Nothing is picked of the stock from before: `picked` is `0`. No order from
  before has a shipment, and `shipped` is `0` on each of its lines.
- A confirmed order from before can be shipped from the warehouses in which its
  units are allocated.
- Holds go on. An order whose time ends while the service is replaced lapses like
  any other, at its `expires_at`, and the first response takes that into account.
  Orders from before can be extended.
