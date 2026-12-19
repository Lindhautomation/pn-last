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
from datetime import datetime

from . import VERSION
from .box import Box, BoxError
from .engine import Stop, StepLog
from .faults import DIRECTIONS, FAULTS, LIMITS, DisturbLimits, check_request, describe  # noqa: F401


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

    def start(self, body: dict, check_placement: bool = True, log: StepLog | None = None,
              step: int | None = None) -> dict:
        """Start a disturbance. With `log` it is one step of a scenario and writes into that log."""
        d = check_request(body)
        own_log = log is None
        with self.lock:
            if self.running:
                raise BoxError("a disturbance is already running: stop it first")
            if not self.netem_ok:
                raise BoxError("this box cannot disturb yet: " + self.netem_problem)
            if check_placement:
                self.box.check_placement()
            base = ""
            if own_log:
                os.makedirs(self.log_dir, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                base = f"pnlast-{stamp}-storning-{d['fault']}"
                log = StepLog(os.path.join(self.log_dir, base + ".jsonl"))
            stop = Stop()
            self.current = {**d, "text": describe(d), "started": time.time(), "base": base,
                            "placement": self.box.placement_text(), "breaks": 0}
            if own_log:
                log.write("tool", version=VERSION, mode="disturb", simulate=self.box.simulate,
                          ports={"a": self.box.port_a, "b": self.box.port_b}, client=body.get("_client"))
                log.write("placement", **(self.box.placement or {"kind": "not confirmed"}))
            self.stop = stop
            self.thread = threading.Thread(target=self._run, args=(d, log, stop, own_log, step), daemon=True)
            self.thread.start()
            return {"ok": True, "base": base, "text": self.current["text"]}

    def _run(self, d: dict, log: StepLog, stop: Stop, own_log: bool = True, step: int | None = None) -> None:
        ports = self.ports(d["direction"])
        t_end = time.monotonic() + d["time_s"]
        result = "completed"
        try:
            log.write("disturb_start", **d, ports=ports, **({} if step is None else {"step": step}))
            if d["fault"] == "drop":
                for p in ports:
                    self.tc.netem(p, ["loss", f"{d['level']:g}%"])
                stop.wait(d["time_s"])
            elif d["fault"] == "jitter":
                # "slot": frames are let out only at moments that come at random intervals up to the
                # level, so each frame waits a random time and no frame overtakes another. (A random
                # delay per frame, `netem delay D J`, lets frames overtake each other: measured on
                # Ubuntu 22.04, 252 of 2000 frames out of order, also with a plain queue inside.)
                low = max(1.0, d["level"] / 20.0)
                for p in ports:
                    self.tc.netem(p, ["slot", f"{low:g}us", f"{d['level']:g}us"])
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
            log.write("disturb_stop", result=result, reason=stop.reason, counted=stats,
                      **({} if step is None else {"step": step}))
            if own_log:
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
