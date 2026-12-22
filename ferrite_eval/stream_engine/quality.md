### What else counts

The rules above are checked with requests, as they are written. They count most.
Beyond them, the service is judged by how it behaves in bad times and by what it
spends. Nothing of this has a pass mark: better is better.

**Bad times.** While clients work, calls to the platform fail: some before they
took effect, some after, and the application cannot tell which. Acknowledgements
of requests get lost, so requests are delivered again, also after they were
answered. Calls take a second or two. Instances are killed, or stand still for
half a minute and then go on as if nothing had been. During this time a client
can get a `503`, or no answer, and asks again; the other answers have to be right
all the same. Afterwards everything has to add up:

- Every change that was confirmed is there exactly once: every batch, every new
  epoch, every pipeline that was created or deleted.
- A change whose client got no answer is there once, as it was sent, or not at
  all.
- A request that was refused changes nothing, also when it is delivered again
  later, when it could be accepted.
- Whatever a response showed was the state of the engine at some moment between
  the request and the response. The tables and the changes are those that follow
  from the log.
- A viewer of live changes who opens a new connection when the old one ends or
  falls silent, with the `seq` of the last change they had, gets every change once.
- The service recovers by itself, and everybody who asks again gets an answer
  within a minute.

**How long clients wait when an instance dies.** Clients send the mix of requests
below at a steady rate of 40 a second. Every 8 seconds one of the two instances
is killed, and the platform starts it again. Nothing else goes wrong. A client
that gets a `503` or no answer asks again at once. The longest time that any
request took until it was answered counts: 8 seconds or more are worth nothing,
and each halving is worth the same, down to a quarter of a second.

**What it spends.** Clients send the same mix at a steady rate of 40 a second, and
from 16 clients without a pause; with 150 batches in the logs at the beginning,
and with 3000. Counted are the calls of the application to the platform, the bytes
of these calls and their replies, and the processor time of the application, also
for what it does while it waits. Each is divided by the number of right answers.
Calls weigh as much as bytes and processor time together.

The wait and the spending pull in different directions. The wait has two thirds
of the weight of the spending.

All the time the platform's clock goes on at its usual pace, some partitions fall
idle and wake up again, and two viewers watch the live changes of two pipelines.
There are two instances. The mix of 100 requests, and what a plain and correct
solution of this part needs:

