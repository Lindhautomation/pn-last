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

import socket
import struct

from . import VERSION, bpfmap
from .box import Box, BoxError
from .clamp import Clamp
from .engine import Stop, StepLog
from .faults import ANALYZER, DIRECTIONS, FAULTS, LIMITS, MARKS, ON_LINK, DisturbLimits, check_request, describe  # noqa: F401

GAP_OBJ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bpf", "gap.o")
GAP_MAPS = ("cb_gap_cfg", "cb_gap_stat", "cb_gap_flow")


class Tc:
    """Runs `tc`. The simulated one only remembers what is set."""

    def __init__(self, simulate: bool = False):
        self.simulate = simulate
        self.active: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []
        self.gap_ports: list[str] = []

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
        """Take the netem disturbance off a port. The frame gap filter stays (see gap_attach)."""
        if self.active.get(dev) != ["gap"]:
            self.active.pop(dev, None)
        self._run("qdisc", "del", "dev", dev, "root", check=False)

    # ---- exact frame gaps: the kernel filter pnlast/bpf/gap.c on the outgoing side of a port.
    # It is put on the bridge ports once, when the program starts, and stays there switched off.
    # Putting it on while traffic passes can cost one frame (measured on kernel 7.0: one frame lost
    # in about one start of eight), so a disturbance only writes the filter's table.
    def gap_load(self, dev: str) -> None:
        self._run("qdisc", "replace", "dev", dev, "clsact")
        self._run("filter", "replace", "dev", dev, "egress", "prio", "1", "handle", "1", "bpf", "da", "obj", GAP_OBJ, "sec", "tc")

    def gap_attach(self, devs: list[str]) -> None:
        """Fresh tables, the filter on these ports, switched off."""
        self.gap_detach(devs)
        self.gap_ports = list(devs)
        if self.simulate:
            return
        for d in devs:
            self.gap_load(d)
        self.gap_set(0, 0, [])

    def gap_detach(self, devs: list[str]) -> None:
        for d in devs:
            if self.active.get(d) == ["gap"]:
                self.active.pop(d, None)
            self._run("qdisc", "del", "dev", d, "clsact", check=False)
        self.gap_ports = []
        self.gap_unload()

    def gap_set(self, gen: int, n: int, devs: list[str] | None = None) -> None:
        """New event number: every flow on these ports loses its next n frames. n = 0 switches the filter off."""
        devs = list(devs or []) if n else []
        self.gap_gen = (gen, n)
        for d in list(self.active):
            if self.active[d] == ["gap"] and d not in devs:
                del self.active[d]
        for d in devs:
            self.active[d] = ["gap"]
        if self.simulate:
            return
        idx = [socket.if_nametoindex(d) for d in devs[:2]] + [0, 0]
        m = bpfmap.Map("cb_gap_cfg")
        try:
            m.update(struct.pack("I", 0), struct.pack("IIII", gen & 0xFFFFFFFF, n, idx[0], idx[1]))
        finally:
            m.close()

    def gap_off(self) -> None:
        if getattr(self, "gap_ports", None):
            try:
                self.gap_set(0, 0, [])
            except OSError:
                pass

    def gap_stats(self) -> dict:
        if self.simulate:
            return {}
        try:
            m = bpfmap.Map("cb_gap_stat")
        except OSError:
            return {}
        try:
            return {"deleted": struct.unpack("Q", m.lookup(struct.pack("I", 0), 8))[0],
                    "cyclic_frames": struct.unpack("Q", m.lookup(struct.pack("I", 1), 8))[0]}
        finally:
            m.close()

    def gap_unload(self) -> None:
        if not self.simulate:
            bpfmap.unpin(*GAP_MAPS)

    def gap_available(self) -> tuple[bool, str]:
        """Can the frame gap filter be loaded here? Tried on a throw-away virtual port."""
        if self.simulate:
            return True, ""
        name = "cbprobe0"
        try:
            subprocess.run(["ip", "link", "del", name], capture_output=True, timeout=5)
            r = subprocess.run(["ip", "link", "add", name, "type", "veth", "peer", "name", "cbprobe1"], capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                return False, "cannot create a test port: " + r.stderr.strip()
            self.gap_load(name)
            self.gap_set(1, 1, [name])
            self.gap_set(0, 0)
            return True, ""
        except (BoxError, OSError, subprocess.SubprocessError) as e:
            return False, "the frame gap filter cannot be loaded: " + str(e)[-300:]
        finally:
            self.active.pop(name, None)
            subprocess.run(["ip", "link", "del", name], capture_output=True)
            self.gap_unload()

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
    def __init__(self, box: Box, log_dir: str, tc: Tc | None = None, clamp: Clamp | None = None):
        self.box = box
        self.clamp = clamp or Clamp(box.simulate, state_file=os.path.join(box.state_dir, "clamp-calibration.json"))
        self.log_dir = log_dir
        self.tc = tc or Tc(box.simulate)
        self.lock = threading.Lock()
        self.stop: Stop | None = None
        self.thread: threading.Thread | None = None
        self.current: dict = {}
        self.last: dict = {}
        self.netem_ok, self.netem_problem = self.tc.available()
        self.gap_ok, self.gap_problem = self.tc.gap_available()
        self.clear_all()
        if self.gap_ok:      # the frame gap filter goes on the two bridge ports now and stays, switched off
            try:
                self.tc.gap_attach([box.port_a, box.port_b])
            except (BoxError, OSError, subprocess.SubprocessError) as e:
                self.gap_ok, self.gap_problem = False, "the frame gap filter cannot be put on the ports: " + str(e)[-300:]

    # ------------------------------------------------------------
    def ports(self, direction: str) -> list[str]:
        a, b = self.box.port_a, self.box.port_b
        return {"both": [a, b], "to_devices": [b], "to_plc": [a]}[direction]

    def clear_all(self, final: bool = False) -> None:
        """Remove every disturbance from both ports. Called at start, stop and exit.
        `final`: the program ends, so the switched-off frame gap filter is taken off the ports too."""
        self.tc.gap_off()
        for p in (self.box.port_a, self.box.port_b):
            try:
                self.tc.clear(p)
            except (BoxError, OSError, subprocess.SubprocessError):
                pass
        if final or not getattr(self.tc, "gap_ports", None):
            try:
                self.tc.gap_detach([self.box.port_a, self.box.port_b])
            except (BoxError, OSError, subprocess.SubprocessError):
                pass
        self.clamp.off()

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
            if d["fault"] in ("drop", "break", "jitter") and not self.netem_ok:
                raise BoxError("this box cannot disturb yet: " + self.netem_problem)
            if d["fault"] == "gap" and not self.gap_ok:
                raise BoxError("this box cannot make exact frame gaps: " + self.gap_problem)
            if d["fault"] == "shield" and not self.clamp.connected:
                raise BoxError("the injector clamp is not connected to this box (it comes in step 3)")
            if d["fault"] == "shield" and self.clamp.calibrating:
                raise BoxError("the calibration of the injector is running: finish or cancel it first")
            if d["fault"] == "shield" and not self.clamp.calibrated:
                raise BoxError("the injector is not calibrated: do the calibration under Hälsa first")
            if check_placement and d["fault"] in ON_LINK:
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
        ports = self.ports(d["direction"]) if d["fault"] in ON_LINK else []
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
            elif d["fault"] == "gap":
                # the filter is already on the ports, switched off: each event is one new event number
                # written to its table, for the ports of the chosen direction
                gen = int(time.time()) & 0x7FFFFFFF
                self.gap_before = self.tc.gap_stats()
                while not stop.is_set() and time.monotonic() < t_end:
                    t0 = time.monotonic()
                    gen += 1
                    self.tc.gap_set(gen, int(d["level"]), ports)
                    self.current["breaks"] += 1
                    log.write("gap_event", number=self.current["breaks"], frames_in_a_row=int(d["level"]))
                    if not d["every_s"]:
                        stop.wait(min(2.0, max(0.0, t_end - t0)))   # time for every flow to lose its frames
                        break
                    stop.wait(max(0.0, min(t0 + d["every_s"], t_end) - time.monotonic()))
            elif d["fault"] == "shield":
                self.clamp.start(d["level"])
                t_log = 0.0
                while not stop.is_set() and time.monotonic() < t_end:
                    stop.wait(0.2)
                    self.current["measured_ma"] = self.clamp.measured_ma
                    if not self.clamp.on:
                        raise BoxError(self.clamp.problem or "the injector stopped")
                    if time.monotonic() - t_log >= 1.0:
                        t_log = time.monotonic()
                        log.write("shield_ma", asked=d["level"], measured=round(self.clamp.measured_ma, 1))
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
            stats = {p: self.tc.stats(p) for p in ports} if d["fault"] in ("drop", "jitter") else {}
            if d["fault"] == "gap":      # counted during this disturbance (the tables live as long as the program)
                now, was = self.tc.gap_stats(), getattr(self, "gap_before", {})
                stats = {k: v - was.get(k, 0) for k, v in now.items()}
            self.clear_all()
            log.write("disturb_stop", result=result, reason=stop.reason, counted=stats,
                      **({} if step is None else {"step": step}))
            if own_log:
                log.close()
            self.last = {**self.current, "result": result, "reason": stop.reason, "ended": time.time(), "counted": stats}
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
                "gap_ok": self.gap_ok, "gap_problem": self.gap_problem, "clamp": self.clamp.status(),
                "analyzer": ANALYZER, "marks": MARKS,
                "faults": {k: {"unit": u, "meaning": m, "rules": r} for k, (u, m, r) in FAULTS.items()},
                "limits": LIMITS.__dict__}


LOG_NAME_RE = re.compile(r"^pnlast-[0-9\-]+-storning-[a-z]+\.jsonl$")
