### What else counts

The rules above are checked with requests, as they are written. They count most.
Beyond them, the service is judged by how it behaves in bad times and by what it
spends. Nothing of this has a pass mark: better is better.

**Bad times.** While clients work, calls to the platform fail: some before they
took effect, some after, and the application cannot tell which. Acknowledgements
of requests get lost, so requests are delivered again. Calls take a second or
two. Instances are killed. During this time a client can get a `503`, or no
answer, and asks again; the other answers have to be right all the same.
Afterwards everything has to add up:

- Every change that was confirmed is there exactly once.
- A change whose client got no answer is there once, as it was sent, or not at
  all.
- Whatever a response showed was the state of the ledger at some moment between
  the request and the response.
- The service recovers by itself, and everybody who asks again gets an answer
  within a minute.

**What it spends.** Clients send a mix of requests: at a steady rate of 40 a
second, and from 16 clients without a pause; on a small ledger, with 300 entries
at the beginning, and on a large one, with 6000. Counted are the calls of the
application to the platform, the bytes of these calls and their replies, and the
processor time of the application, also for what it does while it waits. Each is
divided by the number of right answers. Calls weigh as much as bytes and
processor time together.

**Speed.** The same mix, while every call to the platform takes 3 milliseconds,
as it does when the service is hosted: the time of a request when there is one
client, and the requests a second with 48 clients.

There are two instances. The mix of 100 requests, and what a plain and correct
solution of this part needs:

