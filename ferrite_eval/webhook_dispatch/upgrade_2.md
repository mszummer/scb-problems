In this part: an endpoint from before has no secret, so its `signed` is `false`.
It can be given one, which then counts for every later claim, also of deliveries
from before. Claims have `headers` whatever the age of the delivery.
