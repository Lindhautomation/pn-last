"""What a disturbance is: the fault types, their limits and the check of a request.
Kept apart from the part that touches the network, so the scenario files can use it too."""
from __future__ import annotations

from dataclasses import dataclass

from .box import BoxError


@dataclass(frozen=True)
class DisturbLimits:
    """Safety limits (proposed 19 Dec 2026, awaiting Mattias's approval).
    Each range reaches from below to above the analyzer's limit for that value (Mattias 19 Dec)."""
    time_s: float = 900.0          # longest disturbance, also for "until stop"
    drop_pct: float = 100.0
    break_ms: float = 10_000.0     # longest single silent break
    break_every_min_s: float = 0.2  # shortest time between two breaks
    jitter_us: float = 50_000.0
    gap_frames: float = 10.0       # most frames in a row deleted per flow (analyzer: red at 2, watchdog default 3)
    gap_every_min_s: float = 1.0   # shortest time between two gap events (3600 per hour)
    shield_ma: float = 150.0       # highest shield current asked of the injector (analyzer: 30 warning, 100 critical)


LIMITS = DisturbLimits()

# fault -> (unit of the level, what the level means, rules of the analyzer it is meant to exercise)
FAULTS = {
    "drop": ("%", "share of the frames that is deleted at random", ["frame gaps", "cable"]),
    "break": ("ms", "length of each silent break: everything is deleted, the link stays up", ["frame gaps", "outage"]),
    "jitter": ("µs", "frames are held back a random time between 0 and this value", ["jitter"]),
    "gap": ("frames", "this many cyclic frames in a row are deleted for every device, each time", ["frame gaps", "gaps in a row"]),
    "shield": ("mA", "current the injector clamp drives through the cable shield", ["shield current"]),
}
EVERY = {"break", "gap"}            # faults that repeat with a time between
ON_LINK = {"drop", "break", "jitter", "gap"}   # faults on the bridged link (need the placement)

# The limits the analyzer checks, read from Profinet-analys 0.2.81 (app/index.html: M, MEAS, WD_PI_DEFAULT).
# They are the marks on the knobs. Change them here when the analyzer changes; never the other way round.
ANALYZER = "Profinet-analys 0.2.81"
MARKS = {
    "gap": {"level": [(1, "yellow", "any frame gap"), (2, "red", "2 gaps in a row"),
                      (3, "info", "PLC watchdog, default 3 cycles: the device drops out")],
            "frames_per_hour": [(10, "red", "10 frame gaps per hour")]},
    "jitter": {"pct_of_cycle": [(50, "yellow", "jitter 50 % of the cycle"), (100, "red", "jitter 100 % of the cycle")]},
    "shield": {"level": [(30, "yellow", "shield current 30 mA (PI 8102)"), (100, "red", "shield current 100 mA")]},
    "load": {"pct": [(20, "yellow", "net load 20 %"), (50, "red", "net load 50 %")]},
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
    if not every_s and body.get("per_hour"):
        try:
            every_s = 3600.0 / float(body["per_hour"])
        except (TypeError, ValueError, ZeroDivisionError):
            raise BoxError("per_hour must be a number above 0")
    top = {"drop": LIMITS.drop_pct, "break": LIMITS.break_ms, "jitter": LIMITS.jitter_us,
           "gap": LIMITS.gap_frames, "shield": LIMITS.shield_ma}[fault]
    if not 0 < level <= top:
        raise BoxError(f"the level must be above 0 and at most {top:g} {FAULTS[fault][0]}")
    if fault == "gap":
        if level != int(level):
            raise BoxError("frames in a row must be a whole number")
        if every_s and every_s < LIMITS.gap_every_min_s:
            raise BoxError(f"gaps can come at most every {LIMITS.gap_every_min_s:g} s")
    elif fault == "shield":
        direction, every_s = "both", 0.0
    if fault == "break":
        if every_s and every_s < LIMITS.break_every_min_s:
            raise BoxError(f"breaks can come at most every {LIMITS.break_every_min_s:g} s")
        if every_s and level / 1000.0 >= every_s:
            raise BoxError("the break is as long as the time between breaks: that is a constant break")
    elif fault not in EVERY:
        every_s = 0.0
    return {"fault": fault, "level": level, "every_s": every_s, "time_s": time_s, "direction": direction}


def describe(d: dict) -> str:
    where = {"both": "both directions", "to_devices": "towards the devices", "to_plc": "towards the PLC"}[d["direction"]]
    if d["fault"] == "drop":
        what = f"{d['level']:g} % of the frames deleted at random"
    elif d["fault"] == "break":
        what = f"silent break of {d['level']:g} ms" + (f" every {d['every_s']:g} s" if d["every_s"] else ", once")
    elif d["fault"] == "gap":
        n = int(d["level"])
        what = f"{n} frame{'s' if n > 1 else ''} in a row deleted for every device" + (
            f", {3600 / d['every_s']:.4g} times per hour (every {d['every_s']:g} s)" if d["every_s"] else ", once")
    elif d["fault"] == "shield":
        return f"shield current {d['level']:g} mA from the injector clamp, for {d['time_s']:g} s"
    else:
        what = f"jitter up to {d['level']:g} µs"
    return f"{what}, {where}, for {d['time_s']:g} s"
