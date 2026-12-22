In this part:

- All bids from before are manual bids: their history entries have the `kind`
  `manual`, and the ceiling of a leader from before is the amount of their last
  bid.
- A ceiling holds from the moment it is confirmed, also while instances of the
  old version still run and whichever instance gets the next bid.
- Listings that have ended stay closed, with the same results. Those that fall
  due during the upgrade end on time.
