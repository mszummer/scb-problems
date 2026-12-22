In this part:

- Listings from before end too. One whose `ends_at` has passed is closed, with
  `ends_at` as its `closed_at`, also when that was before the upgrade or during
  it. The version before went on taking bids after `ends_at`; these bids stay,
  they count for the result, and their `placed_at` stays as it is.
- From the first answer of the new version on, no listing takes a bid at or
  after its `ends_at`, whichever instance gets the request. A bid that was
  received before `ends_at` and is delivered again after it is judged by its own
  timestamp.
- Bidder views cover all bids, also those from before there were such views.
