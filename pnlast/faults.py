"""What a disturbance is: the fault types, their limits and the check of a request.
Kept apart from the part that touches the network, so the scenario files can use it too."""
from __future__ import annotations

from dataclasses import dataclass

from .box import BoxError


@dataclass(frozen=True)
class DisturbLimits:
    """Safety limits (proposed 19 Dec 2026, awaiting Mattias's approval)."""
    time_s: float = 900.0          # longest disturbance, also for "until stop"
    drop_pct: float = 100.0
    break_ms: float = 10_000.0     # longest single silent break
    break_every_min_s: float = 0.2  # shortest time between two breaks
    jitter_us: float = 50_000.0


LIMITS = DisturbLimits()

# fault -> (unit of the level, what the level means, rules of the analyzer it is meant to exercise)
FAULTS = {
    "drop": ("%", "share of the frames that is deleted at random", ["frame gaps", "cable"]),
    "break": ("ms", "length of each silent break: everything is deleted, the link stays up", ["frame gaps", "outage"]),
    "jitter": ("µs", "frames are held back a random time between 0 and this value", ["jitter"]),
}
DIRECTIONS = ("both", "to_devices", "to_plc")


def check_request(body: dict) -> dict:
    """Validated disturbance from a request. Raises BoxError with a plain reason."""
    fault = body.get("fault")
    if fault not in FAULTS:
        raise BoxError("fault must be one of: " + ", ".join(FAULTS))
    direction = body.get("direction") or "both"
    if direction not in DIRECTIONS:
        raise BoxError("direction must be both, to_devices or to_plc")
    try:
        level = float(body.get("level"))
        time_s = float(body.get("time_s") or LIMITS.time_s)
        every_s = float(body.get("every_s") or 0)
    except (TypeError, ValueError):
        raise BoxError("level, time_s and every_s must be numbers")
    if not 0 < time_s <= LIMITS.time_s:
        raise BoxError(f"the time must be between 1 s and {LIMITS.time_s:g} s")
    top = {"drop": LIMITS.drop_pct, "break": LIMITS.break_ms, "jitter": LIMITS.jitter_us}[fault]
    if not 0 < level <= top:
        raise BoxError(f"the level must be above 0 and at most {top:g} {FAULTS[fault][0]}")
    if fault == "break":
        if every_s and every_s < LIMITS.break_every_min_s:
            raise BoxError(f"breaks can come at most every {LIMITS.break_every_min_s:g} s")
        if every_s and level / 1000.0 >= every_s:
            raise BoxError("the break is as long as the time between breaks: that is a constant break")
    else:
        every_s = 0.0
    return {"fault": fault, "level": level, "every_s": every_s, "time_s": time_s, "direction": direction}


def describe(d: dict) -> str:
    where = {"both": "both directions", "to_devices": "towards the devices", "to_plc": "towards the PLC"}[d["direction"]]
    if d["fault"] == "drop":
        what = f"{d['level']:g} % of the frames deleted at random"
    elif d["fault"] == "break":
        what = f"silent break of {d['level']:g} ms" + (f" every {d['every_s']:g} s" if d["every_s"] else ", once")
    else:
        what = f"jitter up to {d['level']:g} µs"
    return f"{what}, {where}, for {d['time_s']:g} s"
