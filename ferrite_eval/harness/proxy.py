"""A proxy between an application and the local runtime of `ferrite dev`: it counts calls, delays them, and makes some of them go wrong.

A message is its length as four bytes, little-endian, and that many bytes of JSON. The application sends `op` with its arguments and gets a
reply. Checked against firewall counters: both see the same bytes (work/difficulty/meter_check.py).

Faults are those the platform's documentation names. A call can fail before it took effect, or after it did, and the application cannot tell
which. A message that is not acknowledged is delivered again.
"""

import asyncio
import json
import random
import threading
from collections import Counter, defaultdict

CHANGES = ("a.commit", "l.append", "s.put", "s.add", "s.delete", "q.publish")


class Faults:
    """Which calls go wrong. The seed fixes the sequence of decisions, not which request meets them."""

    def __init__(self, seed, lose=0.02, refuse=0.01, forget_ack=0.05, stall=0.003, stall_s=1.5, stubborn=0):
        """`stubborn`: how often a call whose reply was lost loses it again when the same call is repeated. The SDK repeats a call once by itself, so
        with 0 the application hardly ever sees an unknown outcome."""
        self.stubborn, self.again = stubborn, {}
        self.random = random.Random(seed)
        self.lose, self.refuse, self.forget_ack, self.stall, self.stall_s = lose, refuse, forget_ack, stall, stall_s
        self.done = Counter()

    def decide(self, op, body=b""):
        """None, "refuse" (nothing happened), "lose" (it happened, the reply is lost) or "stall"."""
        if self.again.get(body):
            self.again[body] -= 1
            self.done[f"lose again {op}"] += 1
            return "lose"
        draw = self.random.random()
        if op == "q.ack":
            verdict = "refuse" if draw < self.forget_ack else None
        elif op == "q.poll_wait":
            verdict = None  # Nothing is lost by it; the lease would only run out.
        elif draw < self.refuse:
            verdict = "refuse"
        elif draw < self.refuse + self.stall:
            verdict = "stall"
        elif op.startswith(CHANGES) and draw < self.refuse + self.stall + self.lose:
            verdict = "lose"
        else:
            verdict = None
        if verdict:
            self.done[f"{verdict} {op}"] += 1
        if verdict == "lose" and self.stubborn:
            self.again[body] = self.stubborn
        return verdict


class Proxy:
    """`counts` has [calls, bytes sent, bytes received] for each operation. `faults` and `delay_s` (one way) can be changed at any time."""

    def __init__(self, target):
        self.target = target
        self.faults = None
        self.delay_s = 0.0
        self.hold_next_ack_s = None  # Hold back the next acknowledgement for so long, then drop it.
        self.held = 0
        self.counts = defaultdict(lambda: [0, 0, 0])
        self.lock = threading.Lock()
        self.address = None
        self.loop = asyncio.new_event_loop()
        self.listening = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        if not self.listening.wait(10):
            raise RuntimeError("the proxy did not start")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._listen())
        self.loop.run_forever()

    async def _listen(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.address = "127.0.0.1:%d" % self.server.sockets[0].getsockname()[1]
        self.listening.set()

    async def _serve(self, reader, writer):
        host, port = self.target.rsplit(":", 1)
        try:
            far_reader, far_writer = await asyncio.open_connection(host, int(port))
        except OSError:
            writer.close()
            return
        # One connection carries one exchange at a time, so a reply belongs to the last call on it.
        now = {"op": "?", "verdict": None}
        pumps = [
            asyncio.ensure_future(self._calls(reader, far_writer, now)),
            asyncio.ensure_future(self._replies(far_reader, writer, now)),
        ]
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        for side in (writer, far_writer):
            side.close()

    @staticmethod
    async def _message(reader):
        head = await reader.readexactly(4)
        return head, await reader.readexactly(int.from_bytes(head, "little"))

    async def _calls(self, reader, writer, now):
        try:
            while True:
                head, body = await self._message(reader)
                now["op"] = op = str(json.loads(body).get("op", "?"))
                self._add(op, 1, len(body) + 4, 0)
                if op == "q.ack" and self.hold_next_ack_s is not None:
                    pause, self.hold_next_ack_s = self.hold_next_ack_s, None
                    self.held += 1
                    await asyncio.sleep(pause)
                    return
                now["verdict"] = self.faults.decide(op, body) if self.faults else None
                if now["verdict"] == "refuse":
                    return
                if self.delay_s:
                    await asyncio.sleep(self.delay_s)
                writer.write(head + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    async def _replies(self, reader, writer, now):
        try:
            while True:
                head, body = await self._message(reader)
                self._add(now["op"], 0, 0, len(body) + 4)
                if now["verdict"] == "lose":
                    return
                pause = self.delay_s + (self.faults.stall_s if now["verdict"] == "stall" and self.faults else 0)
                if pause:
                    await asyncio.sleep(pause)
                writer.write(head + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def _add(self, op, *amounts):
        with self.lock:
            for place, amount in enumerate(amounts):
                self.counts[op][place] += amount

    def snapshot(self):
        """Calls and bytes so far, over all operations."""
        with self.lock:
            rows = list(self.counts.values())
        return sum(row[0] for row in rows), sum(row[1] + row[2] for row in rows)
