"""Bounded direct and one-transfer recall over a consistent live snapshot."""
from collections import Counter
from dataclasses import dataclass
from math import isfinite

from . import notices, timetable, transfers, trials


@dataclass(frozen=True)
class Query:
    origin: str
    destination: str
    now: int
    horizon: int
    accessible: bool
    max_age: int
    maximum_risk: float
    limit: int
    trial: str | None = None
    passenger: str | None = None

    @classmethod
    def parse(cls, data):
        origin = timetable.name(data["origin"])
        destination = timetable.name(data["destination"])
        if origin == destination:
            raise ValueError("Origin and destination must differ")
        now = timetable.minute(data["now"])
        horizon = timetable.minute(data.get("horizon", 300), limit=720)
        if not horizon:
            raise ValueError("Horizon must be positive")
        accessible = data.get("accessible", False)
        if type(accessible) is not bool:
            raise ValueError("Accessible option must be a boolean")
        max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
        maximum_risk = data.get("maximum_risk", 0.5)
        if (type(maximum_risk) not in (int, float) or not isfinite(maximum_risk)
                or not 0 <= maximum_risk <= 1):
            raise ValueError("Maximum risk must be between 0 and 1")
        limit = data.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("Limit must be between 1 and 40")
        trial = timetable.name(data["trial"]) if "trial" in data else None
        passenger = timetable.name(data["passenger"]) if "passenger" in data else None
        if passenger is not None and trial is None:
            raise ValueError("A trial label is required to identify a passenger's group")
        return cls(origin, destination, now, horizon, accessible, max_age, maximum_risk, limit,
                   trial, passenger)


def leg_result(value):
    return {"sailing": value.leg.boat, "origin": value.leg.departure_port,
            "destination": value.leg.arrival_port, "departure": value.dep,
            "arrival": value.arr, "notice_sequence": value.sequence,
            "timing_reasons": list(value.reasons)}


def itinerary(first, second=None, connection=None):
    legs = [leg_result(first)]
    if second:
        legs.append(leg_result(second))
    final = second or first
    return {
        "key": "/".join(row["sailing"] for row in legs), "legs": legs,
        "departure": first.dep, "arrival": final.arr,
        "cost": transfers.connection_cost(first.dep, final.arr, connection, 75),
        "transfer": connection.as_dict() if connection else None,
    }


class Recall:
    def __init__(self, db, release, request):
        self.db = db
        self.release = release
        self.request = request
        self.events = notices.snapshot(db)
        self.rejected = Counter()
        self.connections = {}

    def options(self, port, low, high):
        key = (port, low, high)
        if key not in self.connections:
            live = []
            for leg in timetable.departures(self.db, self.release, port, max(0, low - 360), high):
                effective, reason = notices.effective(leg, self.events, self.request.now,
                                                      self.request.max_age)
                if reason:
                    self.rejected[reason] += 1
                elif low <= effective.dep <= high:
                    live.append(effective)
            self.connections[key] = live
        return self.connections[key]

    def connect(self, first):
        port = first.leg.arrival_port
        rule = transfers.rule_for(self.db, port)
        end = min(self.request.now + self.request.horizon, first.arr + rule.maximum)
        for second in self.options(port, first.arr, end):
            if second.leg.arrival_port != self.request.destination:
                continue
            connection, rejected = transfers.estimate(first, second, rule, self.request.accessible)
            if rejected:
                self.rejected[rejected] += 1
                continue
            if connection.missed_risk > self.request.maximum_risk:
                self.rejected["risk_ceiling"] += 1
                continue
            yield itinerary(first, second, connection)

    def candidates(self):
        start = self.request.now
        for first in self.options(self.request.origin, start, start + self.request.horizon):
            if first.leg.arrival_port == self.request.destination:
                yield itinerary(first)
            else:
                yield from self.connect(first)


def preference(request, db):
    """Resolve which ranking this request gets and why.

    Enrolled passengers keep the arm they were first given, so the return leg
    follows the same group as the outbound. Out-of-group newcomers get the
    direct-first ordering only while the trial still shows a durable direct
    advantage; the original ordering resumes the moment a late correction
    removes it in the worst case for the direct arm.
    """
    trial = request.trial
    arm = trials.group_for(db, trial, request.passenger) if trial and request.passenger else None
    if arm == "direct":
        return arm, "direct-first"
    if arm == "original":
        return arm, "original"
    priority = _trial_priority(db, trial)
    return None, "direct-first" if priority else "original"


def _trial_priority(db, trial):
    # A named trial is what the request refers to; otherwise the most recently
    # opened enrollable block governs newcomers.
    if trial is not None:
        return trials.direct_priority(db, trial)
    latest = db.execute("SELECT label FROM trial ORDER BY rowid DESC LIMIT 1").fetchone()
    return trials.direct_priority(db, latest["label"]) if latest else False


def _prepare(ranked, preference_name):
    if preference_name == "direct-first":
        # Direct sailings keep their cost ordering among themselves; the
        # transfer itineraries follow. Original ordering is the plain cost order.
        direct = [row for row in ranked if row["transfer"] is None]
        return direct + [row for row in ranked if row["transfer"] is not None]
    return ranked


def search(db, data):
    request = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "status": "schedule_unavailable", "journeys": [], "keys": [],
                "notices": notices.feed_watermark(db), "suppressed": {}}
    recall = Recall(db, release, request)
    ranked = sorted(recall.candidates(), key=lambda row: (row["cost"], row["arrival"], row["key"]))
    group, ordering = preference(request, db)
    chosen = _prepare(ranked, ordering)[:request.limit]
    return {"release": release, "status": "ok" if chosen else "no_service", "journeys": chosen,
            "keys": [row["key"] for row in chosen], "notices": notices.feed_watermark(db),
            "group": group, "ordering": ordering, "suppressed": dict(recall.rejected)}


def first_departure_per_corridor(db, data):
    """List the earliest current departure along each observed route."""
    query = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "corridors": {}}
    recall = Recall(db, release, query)
    corridor = {}
    options = recall.options(query.origin, query.now, query.now + query.horizon)
    for option in sorted(options, key=lambda value: (value.dep, value.leg.boat)):
        arrival_port = option.leg.arrival_port
        if arrival_port not in corridor:
            corridor[arrival_port] = leg_result(option)
    return {"release": release, "corridors": corridor, "suppressed": dict(recall.rejected)}
