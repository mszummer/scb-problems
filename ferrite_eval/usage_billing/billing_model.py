"""What a subscription of usage_billing comes to, computed from what was confirmed. Written from the specifications, not from the reference.

A `Subscription` is given its creation, the changes and other acts in the order in which they happened, and the recorded events by period. It says
what the service has to show at any time: the subscription, the usage and the invoices, in the form of the version asked for.

    python3 work/pilot/usage_billing/billing_model.py       checks the examples of the specifications
"""

import calendar
import copy
from datetime import datetime, timedelta, timezone

DAY_MS = 86_400_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NEVER = float("inf")


def rounded(numerator, denominator):
    """The nearest integer, halves up; for values that are not negative."""
    return (2 * numerator + denominator) // (2 * denominator)


def months_later(time_ms, months):
    """The same time of day and day of the month, or the last day of a shorter month."""
    moment = EPOCH + timedelta(milliseconds=time_ms)
    number = moment.year * 12 + moment.month - 1 + months
    year, month = divmod(number, 12)
    day = min(moment.day, calendar.monthrange(year, month + 1)[1])
    return (moment.replace(year=year, month=month + 1, day=day) - EPOCH) // timedelta(milliseconds=1)


def boundaries(interval, anchor, after):
    """The last boundary not later than `after`, and the first one later."""
    count = interval["count"]
    if interval["unit"] == "day":
        length = count * DAY_MS
        start = anchor + (after - anchor) // length * length
        return start, start + length
    k = (after - anchor) // (count * 31 * DAY_MS) - 1 if after >= anchor else (after - anchor) // (count * 28 * DAY_MS) - 1
    while months_later(anchor, (k + 1) * count) <= after:
        k += 1
    return months_later(anchor, k * count), months_later(anchor, (k + 1) * count)


def charge(price, quantity):
    """(billable, amount) of a metered price."""
    billable = max(0, quantity - price.get("included", 0))
    per = price.get("per", 1)
    if billable == 0:
        return 0, 0
    if price["model"] == "per_unit":
        return billable, rounded(billable * price["unit_amount"], per)
    if price["model"] == "volume":
        tier = next(t for t in price["tiers"] if t["up_to"] is None or billable <= t["up_to"])
        return billable, rounded(billable * tier["unit_amount"], per) + tier.get("flat_amount", 0)
    scaled = flat = below = 0
    for tier in price["tiers"]:
        top = billable if tier["up_to"] is None else min(billable, tier["up_to"])
        if top > below:
            scaled += (top - below) * tier["unit_amount"]
            flat += tier.get("flat_amount", 0)
            below = top
    return billable, rounded(scaled, per) + flat


def quantity_of(aggregation, values):
    if aggregation == "sum":
        return sum(values)
    return max(values, default=0) if aggregation == "max" else len(set(values))


class Refused(AssertionError):
    """An act that the rules of this moment do not allow; the text is the code. If a service has carried it out all the same, that is a failed check."""


class Subscription:
    """`shown` is the answer to its creation, `plans` and `meters` are what those requests answered, by id."""

    is_fork = False

    def __init__(self, plans, meters, shown):
        self.plans, self.meters = plans, meters
        self.id, self.customer, self.created_at = shown["id"], shown["customer"], shown["created_at"]
        self.anchor, self.review_ms = shown["anchor"], shown.get("review_ms", 0)
        self.terms = (shown["plan"], shown.get("seats", 1))
        self.trial_end = shown.get("trial_end")
        self.cancel_at = self.canceled_at = self.paused_at = self.resume_at = None
        self.periods, self.invoices, self.changes = [], [], []
        if self.trial_end:
            self.status = "trialing"
            self._add_period(0, self.created_at, self.trial_end, self.trial_end - self.created_at)
        else:
            self._start(1, self.created_at)

    @property
    def period(self):
        return self.periods[-1]

    def is_running(self):
        return self.status in ("trialing", "active")

    def fork(self):
        """A copy to try acts and times with. It shares the usage and all periods that are over, so nothing can be recorded in it: an audit makes
        thousands of these."""
        other = copy.copy(self)
        other.is_fork = True
        other.periods = [*self.periods[:-1], {**self.period, "changes": list(self.period["changes"])}]
        other.invoices, other.changes = list(self.invoices), list(self.changes)
        if other.invoices and other.invoices[-1] is self.period:
            other.invoices[-1] = other.period
        return other

    # What happens by itself

    def _add_period(self, index, start, end, full):
        self.periods.append({"index": index, "start": start, "end": end, "planned_end": end, "full": full, "terms": self.terms,
                             "changes": [], "used": {}})

    def _start(self, index, at):
        before, after = boundaries(self.plans[self.terms[0]]["interval"], self.anchor, at)
        self.status = "active"
        self._add_period(index, at, after, after - before)

    def _end(self, at):
        self.period["end"] = at
        if self.period["index"]:
            self.invoices.append(self.period)

    def _restart(self, at):
        self.anchor = at
        self.canceled_at = self.paused_at = self.resume_at = None
        self._start(self.period["index"] + 1, at)

    def due(self):
        """When something happens by itself next."""
        if self.is_running():
            return self.period["end"]
        return self.resume_at if self.status == "paused" and self.resume_at else NEVER

    def advance(self, now):
        while self.due() <= now:
            at = self.due()
            if self.status == "paused":
                self._restart(at)
                continue
            self._end(at)
            if self.cancel_at is not None:
                self.status, self.canceled_at, self.cancel_at = "canceled", at, None
            else:
                self._start(self.period["index"] + 1, at)
        return self

    # What is asked for

    def change(self, at, plan=None, seats=None):
        """Returns what the answer has to show as `change`."""
        self.advance(at)
        old, new = self.terms, (plan or self.terms[0], seats or self.terms[1])
        if not self.is_running():
            raise Refused("subscription_inactive")
        if self.plans[old[0]]["interval"] != self.plans[new[0]]["interval"]:
            raise Refused("interval_mismatch")
        if old == new:
            raise Refused("no_change")
        if len(self.period["changes"]) == 20:
            raise Refused("too_many_changes")
        is_trial = self.status == "trialing"
        shown = {"period": self.period["index"], "at": at, "from": named(old), "to": named(new),
                 "credit": 0 if is_trial else self._rest(self.period, old, at), "charge": 0 if is_trial else self._rest(self.period, new, at)}
        self.period["changes"].append((at, new))
        self.terms = new
        self.changes.append(shown)
        return shown

    def act(self, at, what, **body):
        """cancel, pause, resume or reactivate."""
        self.advance(at)
        return getattr(self, what)(at, **body)

    def cancel(self, at, when):
        if self.status == "canceled":
            raise Refused("subscription_canceled")
        if when == "period_end":
            if self.status == "paused":
                raise Refused("subscription_paused")
            if self.cancel_at is not None:
                raise Refused("cancel_scheduled")
            self.cancel_at = self.period["end"]
            return
        if self.is_running():
            self._end(at)
        self.status, self.canceled_at = "canceled", at
        self.cancel_at = self.paused_at = self.resume_at = None

    def pause(self, at, resume_at=None):
        codes = {"canceled": "subscription_canceled", "paused": "subscription_paused", "trialing": "subscription_trialing"}
        if self.status in codes:
            raise Refused(codes[self.status])
        if self.cancel_at is not None:
            raise Refused("cancel_scheduled")
        self._end(at)
        self.status, self.paused_at, self.resume_at = "paused", at, resume_at

    def resume(self, at):
        if self.status != "paused":
            raise Refused("subscription_not_paused")
        self._restart(at)

    def reactivate(self, at):
        if self.cancel_at is not None:
            self.cancel_at = None
        elif self.status == "canceled":
            self._restart(at)
        else:
            raise Refused("subscription_not_canceled")

    def numbered(self, index):
        found = [period for period in self.periods if period["index"] == index]
        assert found, f"subscription {self.id} has no period {index}"
        return found[0]

    def use(self, index, meter, value):
        """An event was recorded for the period with this index."""
        assert not self.is_fork, "a fork shares its usage with the original"
        self.numbered(index)["used"].setdefault(meter, []).append(value)

    # What it costs

    def _price(self, terms):
        plan = self.plans[terms[0]]
        return plan["amount"] + terms[1] * plan.get("seat_amount", 0)

    def _rest(self, period, terms, since):
        return rounded(self._price(terms) * (period["planned_end"] - since), period["full"])

    def lines(self, period):
        terms = period["terms"]
        lines = [{"kind": "flat", **named(terms), "amount": self._rest(period, terms, period["start"])}]

        def part(kind, sign, terms, since):
            lines.append({"kind": kind, **named(terms), "from": since, "to": period["planned_end"],
                          "amount": sign * self._rest(period, terms, since)})

        for at, new in period["changes"]:
            part("proration_credit", -1, terms, at)
            part("proration_charge", 1, new, at)
            terms = new
        if period["end"] < period["planned_end"]:
            part("unused_credit", -1, terms, period["end"])
        for price in self.plans[terms[0]].get("metered", []):
            quantity = self.quantity(period, price["meter"])
            billable, amount = charge(price, quantity)
            lines.append({"kind": "usage", "meter": price["meter"], "quantity": quantity, "billable": billable, "amount": amount})
        return lines

    def quantity(self, period, meter):
        return quantity_of(self.meters[meter]["aggregation"], period["used"].get(meter, []))

    # What is shown

    def shown(self, version):
        current = {name: self.period[name] for name in ("index", "start", "end")} if self.is_running() else None
        shown = {"id": self.id, "customer": self.customer, "plan": self.terms[0], "status": self.status, "created_at": self.created_at,
                 "anchor": self.anchor, "current_period": current}
        if version >= 4:
            shown["seats"] = self.terms[1]
        if version >= 5:
            shown["review_ms"] = self.review_ms
        if version >= 6:
            shown |= {name: getattr(self, name) for name in ("trial_end", "cancel_at", "canceled_at", "paused_at", "resume_at")}
        return shown

    def usage(self, index):
        period = self.numbered(index)
        meters = [{"meter": meter, "aggregation": self.meters[meter]["aggregation"], "quantity": self.quantity(period, meter),
                   "events": len(values)} for meter, values in sorted(period["used"].items())]
        return {"period": {name: period[name] for name in ("index", "start", "end")}, "meters": meters}

    def invoice(self, place, version, acts=(), now=NEVER):
        """The invoice at this place, from 0, at a time after some `acts` on it: (at, name, argument). It has no `id`, and `number` only as long
        as it is null."""
        period = self.invoices[place]
        lines, issued = self.lines(period), period["end"]
        if version < 4:
            lines = [{name: value for name, value in line.items() if name != "seats"} for line in lines]
        shown = {"customer": self.customer, "subscription": self.id, "issued_at": issued, "lines": lines,
                 "period": {name: period[name] for name in ("index", "start", "end")}, "total": sum(line["amount"] for line in lines)}
        return shown if version < 5 else lived(shown, issued + self.review_ms, acts, now)


def named(terms):
    return {"plan": terms[0], "seats": terms[1]}


def lived(shown, finalizes_at, acts, now):
    """An issued invoice after these acts, at the time `now`."""
    one = {**shown, "lines": list(shown["lines"]), "status": "draft", "finalizes_at": finalizes_at, "finalized_at": None, "paid_at": None,
           "voided_at": None, "credited": 0}

    def settle(at):
        if one["status"] == "open" and one["total"] == one["credited"]:
            one["status"], one["paid_at"] = "paid", at

    def finalize(at):
        one["status"], one["finalized_at"] = "open", at
        settle(at)

    for at, name, argument in [*acts, (now, None, None)]:
        if one["status"] == "draft" and finalizes_at <= at:
            finalize(finalizes_at)
        if name == "lines":
            one["lines"].append({"kind": "manual", **argument})
            one["total"] += argument["amount"]
        elif name == "finalize":
            finalize(at)
        elif name == "pay":
            one["status"], one["paid_at"] = "paid", at
        elif name == "void":
            one["status"], one["voided_at"] = "void", at
        elif name == "credit-notes":
            one["credited"] += argument["amount"]
            settle(at)
    one["amount_due"] = one["total"] - one["credited"] if one["status"] == "open" else 0
    if one["status"] == "draft":
        one["number"] = None
    return one


def examples():
    """The worked examples of checkpoints 1, 3, 4, 5 and 6."""
    start, month, day = 1_800_000_000_000, {"unit": "month", "count": 1}, {"unit": "day", "count": 1}
    made = {"id": 1, "customer": "acme", "created_at": start}
    tiers = [{"up_to": 1000, "unit_amount": 10}, {"up_to": 5000, "unit_amount": 6, "flat_amount": 500},
             {"up_to": None, "unit_amount": 3, "flat_amount": 200}]
    storage = {"meter": "storage", "included": 100, "per": 10, "tiers": tiers}
    calls = {"meter": "calls", "model": "per_unit", "per": 1000, "unit_amount": 5}
    assert [charge(calls, 1250), charge(calls, 1300)] == [(1250, 6), (1300, 7)]
    assert charge({**storage, "model": "graduated"}, 100) == (0, 0)
    assert charge({**storage, "model": "graduated"}, 6100) == (6000, 4400)
    assert charge({**storage, "model": "volume"}, 6100) == (6000, 2000)

    plans = {"basic": {"amount": 3000, "interval": month}, "team": {"amount": 3000, "seat_amount": 500, "interval": month},
             "daily": {"amount": 3000, "interval": day}}
    basic = Subscription(plans, {}, {**made, "plan": "basic", "anchor": 1801440000000}).advance(1801440000000)
    assert basic.shown(1)["current_period"] == {"index": 2, "start": 1801440000000, "end": 1803859200000}
    assert basic.invoice(0, 1)["lines"] == [{"kind": "flat", "plan": "basic", "amount": 1613}]

    team = Subscription(plans, {}, {**made, "plan": "team", "seats": 2, "anchor": 1801440000000})
    change = team.change(1800604800000, seats=5)
    assert (change["credit"], change["charge"]) == (1247, 1715)
    assert team.advance(1801440000000).invoice(0, 4)["total"] == 2619

    short = Subscription(plans, {}, {**made, "plan": "daily", "seats": 1, "anchor": start})
    short.act(start + 6 * 3_600_000, "cancel", when="now")
    assert [line["amount"] for line in short.invoice(0, 6)["lines"]] == [3000, -2250]

    whole = Subscription(plans, {}, {**made, "plan": "daily", "anchor": start}).advance(start + DAY_MS)
    acts = [(start + DAY_MS, "credit-notes", {"amount": 700})]
    assert whole.invoice(0, 5, acts)["amount_due"] == 2300
    acts += [(start + DAY_MS + 1, "pay", None), (start + DAY_MS + 2, "credit-notes", {"amount": 2300})]
    last = whole.invoice(0, 5, acts)
    assert (last["status"], last["amount_due"], last["credited"], last["paid_at"]) == ("paid", 0, 3000, start + DAY_MS + 1)

    january_31 = 1801353600000
    ends, at = [], january_31
    for _ in range(3):
        at = boundaries(month, january_31, at)[1]
        ends.append((EPOCH + timedelta(milliseconds=at)).strftime("%m-%d"))
    assert ends == ["02-28", "03-31", "04-30"]


if __name__ == "__main__":
    examples()
    print("the examples of the specifications agree")
