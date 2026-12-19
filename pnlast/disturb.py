"""Disturbances on the bridged link: deleted frames, silent breaks and jitter.

First form: the Linux traffic control queue `netem` on the outgoing side of a bridge port.
A frame towards the devices leaves through port B, a frame towards the PLC through port A,
so the direction is chosen by the port. Exact gaps of N frames in a row need the kernel
filter that comes in a later step; here a silent break is timed in milliseconds.

One disturbance runs at a time. It always ends by itself (time limit), on Stop, when the
controlling page stops sending its heartbeat, and when the program starts or exits.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from . import VERSION
from .box import Box, BoxError
from .engine import Stop, StepLog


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


class Tc:
    """Runs `tc`. The simulated one only remembers what is set."""

    def __init__(self, simulate: bool = False):
        self.simulate = simulate
        self.active: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []

    def _run(self, *args: str, check: bool = True) -> str:
        self.calls.append(list(args))
        del self.calls[:-200]
        if self.simulate:
            return ""
        r = subprocess.run(["tc", *args], capture_output=True, text=True, timeout=5)
        if check and r.returncode != 0:
            raise BoxError(f"tc {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r.stdout

    def netem(self, dev: str, args: list[str], keep_order: bool = False) -> None:
        self._run("qdisc", "replace", "dev", dev, "root", "handle", "1:", "netem", *args)
        self.active[dev] = args
        if keep_order:   # a plain queue inside netem: delayed frames are never overtaken
            self._run("qdisc", "replace", "dev", dev, "parent", "1:1", "pfifo", "limit", "1000")

    def stats(self, dev: str) -> dict:
        if self.simulate:
            return {}
        try:
            for q in json.loads(self._run("-s", "-j", "qdisc", "show", "dev", dev, check=False) or "[]"):
                if q.get("kind") == "netem":
                    return {"packets": q.get("packets"), "drops": q.get("drops")}
        except ValueError:
            pass
        return {}

    def clear(self, dev: str) -> None:
        self.active.pop(dev, None)
        self._run("qdisc", "del", "dev", dev, "root", check=False)

    def available(self) -> tuple[bool, str]:
        """Can netem be used here? Tried on a throw-away virtual port, never on a real one."""
        if self.simulate:
            return True, ""
        name = "cbprobe0"
        try:
            subprocess.run(["ip", "link", "del", name], capture_output=True, timeout=5)
            r = subprocess.run(["ip", "link", "add", name, "type", "veth", "peer", "name", "cbprobe1"], capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                return False, "cannot create a test port: " + r.stderr.strip()
            r = subprocess.run(["tc", "qdisc", "add", "dev", name, "root", "netem", "delay", "1ms"],
                               capture_output=True, text=True, timeout=5)
            return (True, "") if r.returncode == 0 else (False, "netem is missing: " + r.stderr.strip())
        except (OSError, subprocess.SubprocessError) as e:
            return False, str(e)
        finally:
            subprocess.run(["ip", "link", "del", name], capture_output=True)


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


class Disturber:
    def __init__(self, box: Box, log_dir: str, tc: Tc | None = None):
        self.box = box
        self.log_dir = log_dir
        self.tc = tc or Tc(box.simulate)
        self.lock = threading.Lock()
        self.stop: Stop | None = None
        self.thread: threading.Thread | None = None
        self.current: dict = {}
        self.last: dict = {}
        self.netem_ok, self.netem_problem = self.tc.available()
        self.clear_all()

    # ------------------------------------------------------------
    def ports(self, direction: str) -> list[str]:
        a, b = self.box.port_a, self.box.port_b
        return {"both": [a, b], "to_devices": [b], "to_plc": [a]}[direction]

    def clear_all(self) -> None:
        """Remove every disturbance from both ports. Called at start, stop and exit."""
        for p in (self.box.port_a, self.box.port_b):
            try:
                self.tc.clear(p)
            except (BoxError, OSError, subprocess.SubprocessError):
                pass

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, body: dict, check_placement: bool = True) -> dict:
        d = check_request(body)
        with self.lock:
            if self.running:
                raise BoxError("a disturbance is already running: stop it first")
            if not self.netem_ok:
                raise BoxError("this box cannot disturb yet: " + self.netem_problem)
            if check_placement:
                self.box.check_placement()
            os.makedirs(self.log_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            base = f"pnlast-{stamp}-storning-{d['fault']}"
            log = StepLog(os.path.join(self.log_dir, base + ".jsonl"))
            stop = Stop()
            self.current = {**d, "text": describe(d), "started": time.time(), "base": base,
                            "placement": self.box.placement_text(), "breaks": 0}
            log.write("tool", version=VERSION, mode="disturb", simulate=self.box.simulate,
                      ports={"a": self.box.port_a, "b": self.box.port_b}, client=body.get("_client"))
            log.write("placement", **(self.box.placement or {"kind": "not confirmed"}))
            self.stop = stop
            self.thread = threading.Thread(target=self._run, args=(d, log, stop), daemon=True)
            self.thread.start()
            return {"ok": True, "base": base, "text": self.current["text"]}

    def _run(self, d: dict, log: StepLog, stop: Stop) -> None:
        ports = self.ports(d["direction"])
        t_end = time.monotonic() + d["time_s"]
        result = "completed"
        try:
            log.write("disturb_start", **d, ports=ports)
            if d["fault"] == "drop":
                for p in ports:
                    self.tc.netem(p, ["loss", f"{d['level']:g}%"])
                stop.wait(d["time_s"])
            elif d["fault"] == "jitter":
                half = d["level"] / 2.0
                for p in ports:
                    self.tc.netem(p, ["delay", f"{half:g}us", f"{half:g}us"], keep_order=True)
                stop.wait(d["time_s"])
            else:
                while not stop.is_set() and time.monotonic() < t_end:
                    t0 = time.monotonic()
                    for p in ports:
                        self.tc.netem(p, ["loss", "100%"])
                    log.write("break_on")
                    stop.wait(min(d["level"] / 1000.0, max(0.0, t_end - t0)))
                    stats = {p: self.tc.stats(p) for p in ports}
                    for p in ports:
                        self.tc.clear(p)
                    log.write("break_off", ms=round((time.monotonic() - t0) * 1000, 1), deleted=stats)
                    self.current["breaks"] += 1
                    if not d["every_s"]:
                        break
                    stop.wait(max(0.0, min(t0 + d["every_s"], t_end) - time.monotonic()))
            if stop.is_set():
                result = "stopped"
        except Exception as e:   # whatever happens, the link is cleaned below
            result = "error"
            stop.set(f"error: {e}")
            log.write("error", message=str(e))
        finally:
            stats = {p: self.tc.stats(p) for p in ports} if d["fault"] != "break" else {}
            self.clear_all()
            log.write("disturb_stop", result=result, reason=stop.reason, counted=stats)
            log.close()
            self.last = {**self.current, "result": result, "reason": stop.reason, "ended": time.time()}
            self.current = {}

    def request_stop(self, reason: str) -> bool:
        if self.running and self.stop:
            self.stop.set(reason)
            return True
        return False

    def join(self, timeout: float = 5) -> None:
        if self.thread:
            self.thread.join(timeout)

    def status(self) -> dict:
        cur = dict(self.current)
        return {"running": self.running, "current": cur, "last": self.last,
                "netem_ok": self.netem_ok, "netem_problem": self.netem_problem,
                "faults": {k: {"unit": u, "meaning": m, "rules": r} for k, (u, m, r) in FAULTS.items()},
                "limits": LIMITS.__dict__}


LOG_NAME_RE = re.compile(r"^pnlast-[0-9\-]+-storning-[a-z]+\.jsonl$")
