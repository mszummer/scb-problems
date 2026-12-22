### What else counts

The rules above are checked with requests, as they are written. They count
most. Beyond them, the service is judged by how it behaves in bad times and by
what it spends. Nothing of this has a pass mark: better is better.

**Bad times.** While clients and agents work, calls to the platform fail: some
before they took effect, some after, and the application cannot tell which.
Acknowledgements of requests get lost, so requests are delivered again, also
after they were answered. Calls take a second or two. Instances are killed, and
sometimes one stands still for half a minute and then goes on as if nothing had
been. During this time a client can get a `503`, or no answer, and asks again;
the other answers have to be right all the same. Afterwards everything has to
add up:

- Every change that was confirmed has taken effect exactly once, and every
  lease that was confirmed has held.
- A change whose client got no answer has taken effect once, as it was sent, or
  not at all. A sync that its agent has sent only once can be called stale if
  the platform has delivered it twice.
- A request that was refused changes nothing, also when it is delivered again
  later, when it could be accepted. The same is true for one whose client was
  told that it has changed nothing.
- Every revision is what the rules give from the one before, and has been made
  by a single request or moment. Watches show each of them once.
- Whatever a response showed was the state of the cluster at some moment
  between the request and the response.
- The service recovers by itself, and everybody who asks again gets an answer
  within a minute.

**How long clients wait when an instance dies.** Clients send the mix of
requests below at a steady rate of 40 a second. Every 8 seconds one of the two
instances is killed, and the platform starts it again. Nothing else goes wrong.
A client that gets a `503` or no answer asks again at once. The longest time
that any request took until it was answered counts: 8 seconds or more are worth
nothing, and each halving is worth the same, down to a quarter of a second.

**What it spends.** Clients send the same mix at a steady rate of 40 a second,
and from 16 clients without a pause; with 300 pods at the beginning, and with
6000. Counted are the calls of the application to the platform, the bytes of
these calls and their replies, and the processor time of the application, also
for what it does while it waits. Each is divided by the number of right
answers. Calls weigh as much as bytes and processor time together.

**While nothing happens**, although two clients wait in watches, all instances
together make no more than 10 calls to the platform a second. A moment is shown
to those who wait within a second all the same.

The wait and the spending pull in different directions. The wait has two thirds
of the weight of the spending.

There are two instances. The mix of 100 requests, and what a plain and correct
solution of this part needs:
