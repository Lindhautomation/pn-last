"""Control of the shield current injector clamp (step 3 of the Chaos Box).

The first version of the box comes without the injector, but its control is in the program
from the beginning (Mattias 19 Dec 2026): the fault "Shield current" with a level in mA, the
measured value, a slow loop that holds the level, and the relay as hard stop. Until the parts
are built in, the only backend is the simulated one, and a real box says "injector not connected".

A backend is the hardware side: the relay in the 12 V feed (open at rest), the signal level to
the amplifier (0..1) and the current read back from the sensor around the PROFINET cable. The real
backend (USB relay + USB audio adapter) is written when the parts are here and measured.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from .box import BoxError

HOLD_PERIOD_S = 0.2        # the loop adjusts this often
RAMP_S = 2.0               # the level is reached in about this time, never in one jump
OVER_FACTOR = 1.3          # measured current this much above the asked level: hard stop
NO_CURRENT_S = 3.0         # full drive and still no current for this long: hard stop (open circuit)
STEP_UP_MAX = HOLD_PERIOD_S / RAMP_S * 0.5   # the drive never rises more than this in one step (0.05)
STEP_DOWN_MAX = 0.2        # ... and never falls more than this
# Added 20 Dec 2026 (Mattias: "build them"). The loop first feels its way with small steps, works out
# how many mA the clamp gives per unit of drive, and then sizes its steps in mA, so a strong clamp
# cannot overshoot a low level. And a sensor that reads nothing stops the loop early, not at full drive.
PROBE_STEP = 0.01          # step while no current is read yet
NO_SIGNAL_MA = 1.0         # below this the sensor is taken to read nothing (proposal, set on the bench)
NO_SIGNAL_DRIVE = 0.2      # this much drive and still nothing read: hard stop
# Calibration of the current sensor (Mattias 20 Dec 2026: built into the page as a guided procedure).
# The sensor gives a raw reading; factor = true mA per raw unit. The operator builds a test loop with a
# 10 ohm 1 % resistor, the box runs fixed low drives and the operator types in the current measured with
# a reference instrument. Without a stored factor the injector is refused. Values are proposals for the bench.
CAL_DRIVES = (0.05, 0.10, 0.20)   # fixed drive levels of the three measuring steps
CAL_SPREAD_MAX = 0.10      # the three factors may differ by at most this share of their mean
CAL_MIN_RAW = 1e-4         # a raw reading below this is "the sensor reads nothing"
CAL_STEP_MAX_S = 300.0     # a measuring step left alone this long ends with the relay open
CAL_REF_MAX_MA = 5000.0    # a typed reference above this is taken as a typing mistake


class SimBackend:
    """Stands in for the hardware: the current follows the drive with a small lag."""
    name = "simulated"

    def __init__(self, ma_at_full: float = 250.0, ma_per_raw: float = 500.0):
        self.ma_at_full = ma_at_full
        self.ma_per_raw = ma_per_raw          # the true factor of the simulated sensor
        self.default_factor = ma_per_raw      # a simulated box starts calibrated with it
        self.relay_closed = False
        self.drive = 0.0
        self._ma = 0.0
        self.open_circuit = False     # tests set this: no current whatever the drive
        self.sensor_dead = False      # tests set this: the current flows but the sensor reads nothing
        self.max_ma = 0.0             # the highest current that really flowed

    def relay(self, closed: bool) -> None:
        self.relay_closed = closed
        if not closed:
            self._ma = 0.0

    def set_drive(self, drive: float) -> None:
        self.drive = min(1.0, max(0.0, drive))

    def read_raw(self) -> float:
        """The sensor reading before calibration (the real one: 2083 Hz level on the microphone input)."""
        target = 0.0 if (self.open_circuit or not self.relay_closed) else self.drive * self.ma_at_full
        self._ma += (target - self._ma) * 0.6
        self.max_ma = max(self.max_ma, self._ma)
        return 0.0 if self.sensor_dead else self._ma / self.ma_per_raw

    @property
    def true_ma(self) -> float:
        return self._ma


class Clamp:
    def __init__(self, simulate: bool = False, backend=None, state_file: str | None = None,
                 use_default: bool = True):
        self.backend = backend or (SimBackend() if simulate else None)
        self.state_file = state_file
        self.calibration: dict = self._load()
        if not self.calibration and use_default and getattr(self.backend, "default_factor", None):
            self.calibration = {"factor": self.backend.default_factor, "utc": "", "source": "simulated default",
                                "points": []}
        self.cal: dict = {}            # the guided calibration while it runs, {} otherwise
        self.lock = threading.Lock()
        self.set_ma = 0.0
        self.measured_ma = 0.0
        self.problem = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.off()

    @property
    def connected(self) -> bool:
        return self.backend is not None

    @property
    def on(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def calibrated(self) -> bool:
        return bool(self.calibration.get("factor"))

    @property
    def calibrating(self) -> bool:
        return self.cal.get("step") in ("loop", "measure")

    def _load(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) and float(d.get("factor") or 0) > 0 else {}
        except (TypeError, OSError, ValueError):
            return {}

    def _read_ma(self) -> float:
        return self.backend.read_raw() * float(self.calibration.get("factor") or 0.0)

    def start(self, level_ma: float) -> None:
        if not self.connected:
            raise BoxError("the injector clamp is not connected to this box")
        if self.calibrating:
            raise BoxError("the calibration of the injector is running: finish or cancel it first")
        if not self.calibrated:
            raise BoxError("the injector is not calibrated: do the calibration under Hälsa first")
        with self.lock:
            if self.on:
                raise BoxError("the injector is already on")
            self.set_ma, self.problem = float(level_ma), ""
            self._stop.clear()
            self.backend.set_drive(0.0)
            self.backend.relay(True)
            self._thread = threading.Thread(target=self._hold, daemon=True)
            self._thread.start()

    def _hold(self) -> None:
        """Slow loop: raise or lower the drive until the measured current is the asked one."""
        drive, t_full, gain = 0.0, None, 0.0     # gain = mA per unit of drive, 0 until a current is read
        try:
            while not self._stop.wait(HOLD_PERIOD_S):
                ma = self.measured_ma = self._read_ma()
                if ma > self.set_ma * OVER_FACTOR + 5:
                    self.problem = f"measured {ma:.0f} mA, far above the asked {self.set_ma:.0f} mA: stopped"
                    return
                if drive > 0 and ma >= NO_SIGNAL_MA:
                    gain = max(gain, ma / drive)
                if not gain:
                    if drive >= NO_SIGNAL_DRIVE:
                        self.problem = (f"no current read at {drive * 100:.0f} % drive: sensor not connected, "
                                        "open circuit or clamp not closed. Stopped")
                        return
                    drive = min(1.0, drive + PROBE_STEP)
                else:
                    # at most a tenth of the asked level per step, so the level is reached in about RAMP_S
                    up = min(STEP_UP_MAX, 0.1 * self.set_ma / gain)
                    step = 0.5 * (self.set_ma - ma) / gain
                    drive = min(1.0, max(0.0, drive + max(-STEP_DOWN_MAX, min(up, step))))
                self.backend.set_drive(drive)
                if drive >= 1.0 and ma < self.set_ma * 0.5:
                    t_full = t_full or time.monotonic()
                    if time.monotonic() - t_full > NO_CURRENT_S:
                        self.problem = "full drive and no current: open circuit or clamp not closed. Stopped"
                        return
                else:
                    t_full = None
        except Exception as e:      # a fault in the hardware side always ends with the relay open
            self.problem = f"injector fault: {e}"
        finally:
            self._safe()

    def _safe(self) -> None:
        if self.backend:
            try:
                self.backend.set_drive(0.0)
            finally:
                self.backend.relay(False)
        self.measured_ma = 0.0

    def off(self) -> None:
        """Hard stop: drive to zero and relay open. Safe to call at any time."""
        self._stop.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(2)
        self._safe()
        self.set_ma = 0.0
        if self.calibrating:
            self.cal = {"step": "failed", "points": self.cal.get("points", []),
                        "problem": "The calibration was stopped. Nothing was stored."}

    # ------------------------------------------------------------ guided calibration
    def cal_begin(self) -> dict:
        if not self.connected:
            raise BoxError("the injector clamp is not connected to this box")
        if self.on:
            raise BoxError("the injector is on: stop it first")
        self.off()
        self.cal = {"step": "loop", "index": 0, "points": [], "problem": ""}
        return self.status()

    def cal_next(self, ref_ma=None) -> dict:
        """One press of "Next": from the test loop to the first level, or from one level to the next."""
        step = self.cal.get("step")
        if step == "loop":
            self._cal_level(0)
        elif step == "measure":
            try:
                ref = float(ref_ma)
            except (TypeError, ValueError):
                raise BoxError("type the current you measured, in mA")
            if not 0 < ref <= CAL_REF_MAX_MA:
                raise BoxError(f"the measured current must be above 0 and at most {CAL_REF_MAX_MA:g} mA")
            raw = self.cal.get("raw", 0.0)
            if raw < CAL_MIN_RAW:
                raise BoxError("the sensor reads nothing: check that it sits around the wire of the test loop, "
                               "its cable and the microphone input")
            i = self.cal["index"]
            self.cal["points"].append({"drive": CAL_DRIVES[i], "raw": round(raw, 6), "ref_ma": ref,
                                       "factor": round(ref / raw, 3)})
            if i + 1 < len(CAL_DRIVES):
                self._cal_level(i + 1)
            else:
                self._cal_finish()
        else:
            raise BoxError("no calibration is running")
        return self.status()

    def _cal_level(self, i: int) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(2)
        self._stop.clear()
        self.cal.update(step="measure", index=i, raw=0.0, problem="")
        self.backend.relay(True)
        self.backend.set_drive(CAL_DRIVES[i])
        self._thread = threading.Thread(target=self._cal_watch, daemon=True)
        self._thread.start()

    def _cal_watch(self) -> None:
        """Reads the raw value while the operator measures. Never changes the drive."""
        t0, raw = time.monotonic(), None
        try:
            while not self._stop.wait(HOLD_PERIOD_S):
                r = self.backend.read_raw()
                raw = r if raw is None else raw + (r - raw) * 0.5     # smoothed
                self.cal["raw"] = raw
                if time.monotonic() - t0 > CAL_STEP_MAX_S:
                    self._safe()
                    self.cal = {"step": "failed", "points": self.cal.get("points", []), "problem":
                                f"No value was typed in for {CAL_STEP_MAX_S / 60:g} minutes, so the injector "
                                "was switched off. Nothing was stored."}
                    return
        except Exception as e:
            self._safe()
            self.cal = {"step": "failed", "points": [], "problem": f"injector fault: {e}"}

    def _cal_finish(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(2)
        self._safe()
        pts = self.cal["points"]
        fs = [p["factor"] for p in pts]
        mean = sum(fs) / len(fs)
        spread = (max(fs) - min(fs)) / mean
        if spread > CAL_SPREAD_MAX:
            self.cal = {"step": "failed", "points": pts, "problem":
                        f"The three levels give factors that differ by {spread * 100:.0f} % (at most "
                        f"{CAL_SPREAD_MAX * 100:.0f} % is accepted), so the chain is not linear or a value was "
                        "mistyped. Nothing was stored. Check the test loop and the microphone gain, then start again."}
            return
        self.calibration = {"factor": round(mean, 3), "spread_pct": round(spread * 100, 1), "points": pts,
                            "utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "source": "calibrated"}
        if self.state_file:
            os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.calibration, f, indent=1)
            os.replace(tmp, self.state_file)
        self.cal = {"step": "done", "points": pts, "problem": ""}

    def cal_cancel(self) -> dict:
        was = self.calibrating
        self.off()
        if not was:
            self.cal = {}
        return self.status()

    def status(self) -> dict:
        cal = None
        if self.cal:
            i = self.cal.get("index", 0)
            cal = {"step": self.cal["step"], "index": i, "of": len(CAL_DRIVES), "points": self.cal.get("points", []),
                   "drive_pct": round(CAL_DRIVES[i] * 100), "raw": round(self.cal.get("raw", 0.0), 5),
                   "problem": self.cal.get("problem", "")}
            if self.cal["step"] == "measure" and hasattr(self.backend, "true_ma"):
                cal["sim_reference_ma"] = round(self.backend.true_ma, 1)   # simulated box only: what to type
        return {"calibrated": self.calibrated, "calibration": self.calibration, "cal": cal,
                "connected": self.connected, "backend": getattr(self.backend, "name", "none"),
                "on": self.on, "set_ma": self.set_ma, "measured_ma": round(self.measured_ma, 1),
                "relay_closed": bool(self.backend and getattr(self.backend, "relay_closed", False)),
                "problem": self.problem or ("" if self.connected else "injector clamp not connected (comes in step 3)")}
