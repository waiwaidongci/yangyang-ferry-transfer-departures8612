"""Balanced round-trip trial groups with partial on-time follow-up.

A counter enrolls a batch of round-trip passengers and trial-schedules half with
the original itinerary ranking and half with a direct-first ranking. The group is
permanent: a passenger keeps it for the return leg, and two counters racing on
the same person still produce one assignment.

Outbound on-time results arrive in two layers:

* an arrival-sailing report of how many of the cohort reached the island on time
  (the on-time quota for that sailing), and
* individual callbacks, which only partly cover the cohort and may be corrected
  by a later receipt.

The remaining, unattributed on-time slots can be split between the two groups in
any way. The direct arm is only shown priority to out-of-group customers when it
wins even under the split least favourable to it.
"""
from collections import Counter
from dataclasses import dataclass

from .timetable import minute, name

ARMS = ("original", "direct")
LEGS = ("outbound", "return")
MAX_QUOTA = 2000


DDL = (
    """CREATE TABLE IF NOT EXISTS trial (
        label TEXT PRIMARY KEY
    )""",
    """CREATE TABLE IF NOT EXISTS trial_assignment (
        trial TEXT NOT NULL REFERENCES trial(label),
        passenger TEXT NOT NULL,
        arm TEXT NOT NULL CHECK (arm IN ('original','direct')),
        position INTEGER NOT NULL,
        PRIMARY KEY (trial, passenger),
        UNIQUE (trial, position)
    )""",
    """CREATE TABLE IF NOT EXISTS trial_outcome (
        trial TEXT NOT NULL,
        passenger TEXT NOT NULL,
        leg TEXT NOT NULL CHECK (leg IN ('outbound','return')),
        sailing TEXT NOT NULL,
        on_time INTEGER NOT NULL CHECK (on_time IN (0, 1)),
        received INTEGER NOT NULL,
        FOREIGN KEY (trial, passenger) REFERENCES trial_assignment(trial, passenger),
        PRIMARY KEY (trial, passenger, leg)
    )""",
    """CREATE TABLE IF NOT EXISTS trial_punctuality (
        trial TEXT NOT NULL REFERENCES trial(label),
        sailing TEXT NOT NULL,
        on_time INTEGER NOT NULL CHECK (on_time BETWEEN 0 AND 2000),
        received INTEGER NOT NULL,
        PRIMARY KEY (trial, sailing)
    )""",
)


def open_trial(db, label):
    db.execute("INSERT INTO trial(label) VALUES(?) ON CONFLICT DO NOTHING", (label,))


def known(db, trial):
    return db.execute("SELECT 1 FROM trial WHERE label=?", (trial,)).fetchone() is not None


def assign(db, trial, passenger):
    """Return the passenger's permanent arm, allocating a balanced slot if new.

    Two counters may race on the same person. Every attempt computes the next
    alternating slot; both insert the same (trial, position) row, one wins on the
    unique key, and the loser re-reads the winner's row instead of opening a
    second slot. The group therefore never moves, including for the return trip.
    """
    trial, passenger = name(trial), name(passenger)
    settled = db.execute(
        "SELECT arm, position FROM trial_assignment WHERE trial=? AND passenger=?",
        (trial, passenger),
    ).fetchone()
    if settled:
        return _assignment(trial, passenger, settled["arm"], settled["position"], False)
    open_trial(db, trial)
    for _ in range(256):
        position = db.execute(
            "SELECT count(*) FROM trial_assignment WHERE trial=?", (trial,)
        ).fetchone()[0]
        arm = ARMS[position % len(ARMS)]
        inserted = db.execute(
            """INSERT INTO trial_assignment(trial,passenger,arm,position) VALUES(?,?,?,?)
               ON CONFLICT DO NOTHING""",
            (trial, passenger, arm, position),
        ).rowcount
        if inserted:
            return _assignment(trial, passenger, arm, position, True)
        settled = db.execute(
            "SELECT arm, position FROM trial_assignment WHERE trial=? AND passenger=?",
            (trial, passenger),
        ).fetchone()
        if settled:
            # Another counter got there first; its assignment is the answer.
            return _assignment(trial, passenger, settled["arm"], settled["position"], False)
    raise ValueError("Trial assignment is contended; retry the request")


def _assignment(trial, passenger, arm, position, created):
    return {"trial": trial, "passenger": passenger, "group": arm,
            "position": position, "created": created}


def group_for(db, trial, passenger):
    row = db.execute(
        "SELECT arm FROM trial_assignment WHERE trial=? AND passenger=?",
        (name(trial), name(passenger)),
    ).fetchone()
    return row["arm"] if row else None


def trial_group(db, data):
    return assign(db, data["trial"], data["passenger"])


def enroll(db, data):
    trial = name(data["trial"])
    passengers = data["passengers"]
    if not isinstance(passengers, list) or not 1 <= len(passengers) <= 2000:
        raise ValueError("Enroll 1–2000 passengers per request")
    assigned, rejected, seen = [], [], set()
    for offset, value in enumerate(passengers):
        try:
            if isinstance(value, str):
                passenger = name(value)
            elif isinstance(value, dict):
                passenger = name(value["passenger"])
            else:
                raise ValueError("Passenger row must be a name or an object")
            if passenger in seen:
                raise ValueError("Duplicate passenger within the batch")
        except (KeyError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
        else:
            seen.add(passenger)
            assigned.append(assign(db, trial, passenger))
    groups = {arm: 0 for arm in ARMS}
    groups.update(Counter(row["group"] for row in assigned))
    return {"trial": trial, "enrolled": len(assigned), "assigned": assigned,
            "rejected": rejected, "groups": groups}


@dataclass(frozen=True)
class Outcome:
    trial: str
    passenger: str
    leg: str
    sailing: str
    on_time: bool
    received: int

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Outcome row must be an object")
        trial, passenger, sailing = (name(data[key]) for key in ("trial", "passenger", "sailing"))
        leg = data.get("leg", "outbound")
        if leg not in LEGS:
            raise ValueError("Leg must be outbound or return")
        on_time = data["on_time"]
        if type(on_time) is not bool:
            raise ValueError("On-time outcome must be a boolean")
        return cls(trial, passenger, leg, sailing, on_time, minute(data["received"]))


def _verdict(existing, candidate):
    """Stale/duplicate/replacement rules shared by the two outcome feeds."""
    if existing is None:
        return "recorded"
    if candidate.received < existing.received:
        return "stale"
    if candidate.received == existing.received:
        if candidate != existing:
            raise ValueError("A correction at the same receipt time cannot change the record")
        return "duplicate"
    return "corrected"


def put(db, data):
    """Record one individual callback; a later receipt may correct the outcome."""
    outcome = Outcome.parse(data)
    if not known(db, outcome.trial):
        raise ValueError(f"Trial {outcome.trial} was never opened")
    if group_for(db, outcome.trial, outcome.passenger) is None:
        raise ValueError(f"Passenger {outcome.passenger} is not enrolled in this trial")
    row = db.execute(
        """SELECT trial,passenger,leg,sailing,on_time,received FROM trial_outcome
           WHERE trial=? AND passenger=? AND leg=?""",
        (outcome.trial, outcome.passenger, outcome.leg),
    ).fetchone()
    current = Outcome(*tuple(row)) if row else None
    verdict = _verdict(current, outcome)
    if verdict in ("stale", "duplicate"):
        return {"accepted": False, "reason": verdict, "received": current.received}
    db.execute(
        """INSERT INTO trial_outcome(trial,passenger,leg,sailing,on_time,received)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(trial,passenger,leg) DO UPDATE SET sailing=excluded.sailing,
               on_time=excluded.on_time, received=excluded.received""",
        (outcome.trial, outcome.passenger, outcome.leg, outcome.sailing,
         int(outcome.on_time), outcome.received),
    )
    return {"accepted": True, "reason": verdict, "received": outcome.received}


def record(db, data):
    outcomes = data.get("outcomes")
    if not isinstance(outcomes, list) or not 1 <= len(outcomes) <= 500:
        raise ValueError("Outcome feed expects 1–500 entries")
    receipts, rejected = [], []
    for offset, value in enumerate(outcomes):
        try:
            receipts.append(put(db, value))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    return {"receipts": receipts, "rejected": rejected,
            "applied": sum(1 for row in receipts if row["accepted"])}


@dataclass(frozen=True)
class Punctuality:
    trial: str
    sailing: str
    on_time: int
    received: int

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Punctuality row must be an object")
        trial, sailing = name(data["trial"]), name(data["sailing"])
        on_time = data["on_time"]
        if type(on_time) is not int or not 0 <= on_time <= MAX_QUOTA:
            raise ValueError("On-time headcount must be a nonnegative count")
        return cls(trial, sailing, on_time, minute(data["received"]))


def put_punctuality(db, data):
    """Counters report, per island arrival sailing, how many of the cohort were on time."""
    punctuality = Punctuality.parse(data)
    if not known(db, punctuality.trial):
        raise ValueError(f"Trial {punctuality.trial} was never opened")
    row = db.execute(
        "SELECT trial,sailing,on_time,received FROM trial_punctuality WHERE trial=? AND sailing=?",
        (punctuality.trial, punctuality.sailing),
    ).fetchone()
    current = Punctuality(*tuple(row)) if row else None
    verdict = _verdict(current, punctuality)
    if verdict in ("stale", "duplicate"):
        return {"accepted": False, "reason": verdict, "received": current.received}
    db.execute(
        """INSERT INTO trial_punctuality(trial,sailing,on_time,received) VALUES(?,?,?,?)
           ON CONFLICT(trial,sailing) DO UPDATE SET on_time=excluded.on_time,
               received=excluded.received""",
        (punctuality.trial, punctuality.sailing, punctuality.on_time, punctuality.received),
    )
    return {"accepted": True, "reason": verdict, "received": punctuality.received}


def punctuality(db, data):
    rows = data.get("sailings")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise ValueError("Punctuality feed expects 1–200 sailings")
    receipts, rejected = [], []
    for offset, value in enumerate(rows):
        try:
            receipts.append(put_punctuality(db, value))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    return {"receipts": receipts, "rejected": rejected,
            "applied": sum(1 for row in receipts if row["accepted"])}


def _rate(value, total):
    return round(value / total, 5) if total else None


def _outbound(db, trial):
    """Outbound cohort counts per arm and per arrival sailing."""
    rows = db.execute(
        """SELECT a.arm, a.position, o.sailing, o.on_time FROM trial_assignment a
           LEFT JOIN trial_outcome o
             ON o.trial=a.trial AND o.passenger=a.passenger AND o.leg='outbound'
           WHERE a.trial=? ORDER BY a.position""",
        (trial,),
    ).fetchall()
    groups = {arm: {"enrolled": 0, "observed": 0, "on_time": 0} for arm in ARMS}
    sailings = {}
    for row in rows:
        arm = groups[row["arm"]]
        arm["enrolled"] += 1
        if row["sailing"] is None:
            continue
        arm["observed"] += 1
        arm["on_time"] += row["on_time"]
        bucket = sailings.setdefault(row["sailing"], {"observed": 0, "on_time": 0})
        bucket["observed"] += 1
        bucket["on_time"] += row["on_time"]
    return groups, sailings


def _quota(db, trial):
    rows = db.execute(
        "SELECT sailing,on_time FROM trial_punctuality WHERE trial=? ORDER BY sailing", (trial,)
    ).fetchall()
    return {row["sailing"]: row["on_time"] for row in rows}


def compare(db, trial):
    """Direct's worst-case share against original's best-case share.

    The per-sailing reports carry an on-time quota for the whole cohort, but the
    individual callbacks have attributed only part of it. The unattributed slots
    are distributed between the two arms in the split least favourable to direct:
    as many as the original arm can still absorb go there, the excess falls back
    to direct. Direct keeps the advantage only if it wins at that split, so "no
    matter how the remaining on-time slots are divided" the direct rate stays
    higher.

    When no sailing has reported a quota yet, the total is unknown: the direct
    arm is credited only with the on-time results already observed, and the
    original arm is allowed every unobserved member on time. Nothing is claimed
    on faith.
    """
    groups, _ = _outbound(db, trial)
    quota = _quota(db, trial)
    direct, original = groups["direct"], groups["original"]
    unbound_direct = direct["enrolled"] - direct["observed"]
    unbound_original = original["enrolled"] - original["observed"]
    if quota:
        pool = min(max(0, sum(quota.values()) - direct["on_time"] - original["on_time"]),
                   unbound_direct + unbound_original)
        direct_low = direct["on_time"] + max(0, pool - unbound_original)
        original_high = original["on_time"] + min(pool, unbound_original)
        direct["worst_case_rate"] = _rate(direct_low, direct["enrolled"])
        direct["best_case_rate"] = _rate(
            direct["on_time"] + min(pool, unbound_direct), direct["enrolled"])
        original["worst_case_rate"] = _rate(
            original["on_time"] + max(0, pool - unbound_direct), original["enrolled"])
        original["best_case_rate"] = _rate(original_high, original["enrolled"])
        to_original = min(pool, unbound_original)
        to_direct = pool - to_original
    else:
        pool = None
        direct_low = direct["on_time"]
        original_high = original["on_time"] + unbound_original
        direct["worst_case_rate"] = _rate(direct["on_time"], direct["enrolled"])
        direct["best_case_rate"] = _rate(direct["on_time"] + unbound_direct,
                                         direct["enrolled"])
        original["worst_case_rate"] = _rate(original["on_time"], original["enrolled"])
        original["best_case_rate"] = _rate(original_high, original["enrolled"])
        to_original = to_direct = None
    for counts in groups.values():
        counts["unknown"] = counts["enrolled"] - counts["observed"]
        counts["observed_rate"] = _rate(counts["on_time"], counts["observed"])
    eligible = direct["enrolled"] > 0 and original["enrolled"] > 0
    # Exact integers so a rounded display rate cannot flip the decision.
    priority = bool(eligible and direct_low * original["enrolled"]
                    > original_high * direct["enrolled"])
    comparison = {"direct_worst_case": direct["worst_case_rate"],
                  "original_best_case": original["best_case_rate"],
                  "remaining_on_time": pool,
                  "remaining_to_direct": to_direct,
                  "remaining_to_original": to_original,
                  "direct_priority": priority}
    return {"groups": groups, "comparison": comparison, "direct_priority": priority}


def direct_priority(db, trial):
    """Whether out-of-group customers currently get the direct-first ordering."""
    if not known(db, name(trial)):
        return False
    return compare(db, name(trial))["direct_priority"]


def report(db, data):
    """On-time headcount per island arrival sailing, plus partial-observation bounds."""
    trial = name(data["trial"])
    if not known(db, trial):
        raise ValueError(f"Trial {trial} was never opened")
    groups, sailings = _outbound(db, trial)
    quota = _quota(db, trial)
    ranked = compare(db, trial)
    rows = {}
    for sailing in sorted(set(sailings) | set(quota)):
        observed = sailings.get(sailing, {"observed": 0, "on_time": 0})
        rows[sailing] = {"reported_on_time": quota.get(sailing),
                         "observed": observed["observed"],
                         "on_time": observed["on_time"]}
    return {"trial": trial,
            "on_time": sum(part["on_time"] for part in groups.values()),
            "reported_on_time": sum(quota.values()) if quota else None,
            "observed": sum(part["observed"] for part in groups.values()),
            "sailings": rows, "groups": ranked["groups"],
            "comparison": ranked["comparison"], "direct_priority": ranked["direct_priority"]}
