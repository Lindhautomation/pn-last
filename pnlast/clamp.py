"""Control of the shield current injector clamp (step 3 of the Chaos Box).

The first version of the box comes without the injector, but its control is in the program
from the beginning (Mattias 19 Dec 2026): the fault "Shield current" with a level in mA, the
measured value, a slow loop that holds the level, and the relay as hard stop. Until the parts
are built in, the only backend is the simulated one, and a real box says "injector not connected".

A backend is the hardware side: the relay in the 12 V feed (open at rest), the signal level to
the amplifier (0..1) and the current read back from the sensor on the return wire. The real
backend (USB relay + USB audio adapter) is written when the parts are here and measured.
"""
from __future__ import annotations

import threading
import time

from .box import BoxError

HOLD_PERIOD_S = 0.2        # the loop adjusts this often
RAMP_S = 2.0               # the level is reached in about this time, never in one jump
OVER_FACTOR = 1.3          # measured current this much above the asked level: hard stop
NO_CURRENT_S = 3.0         # full drive and still no current for this long: hard stop (open circuit)


class SimBackend:
    """Stands in for the hardware: the current follows the drive with a small lag."""
    name = "simulated"

    def __init__(self, ma_at_full: float = 250.0):
        self.ma_at_full = ma_at_full
        self.relay_closed = False
        self.drive = 0.0
        self._ma = 0.0
        self.open_circuit = False     # tests set this: no current whatever the drive

    def relay(self, closed: bool) -> None:
        self.relay_closed = closed
        if not closed:
            self._ma = 0.0

    def set_drive(self, drive: float) -> None:
        self.drive = min(1.0, max(0.0, drive))

    def read_ma(self) -> float:
        target = 0.0 if (self.open_circuit or not self.relay_closed) else self.drive * self.ma_at_full
        self._ma += (target - self._ma) * 0.6
        return self._ma


class Clamp:
    def __init__(self, simulate: bool = False, backend=None):
        self.backend = backend or (SimBackend() if simulate else None)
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

    def start(self, level_ma: float) -> None:
        if not self.connected:
            raise BoxError("the injector clamp is not connected to this box")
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
        drive, t_full = 0.0, None
        step_up = HOLD_PERIOD_S / RAMP_S * 0.5
        try:
            while not self._stop.wait(HOLD_PERIOD_S):
                ma = self.measured_ma = self.backend.read_ma()
                if ma > self.set_ma * OVER_FACTOR + 5:
                    self.problem = f"measured {ma:.0f} mA, far above the asked {self.set_ma:.0f} mA: stopped"
                    return
                err = (self.set_ma - ma) / max(self.set_ma, 1.0)
                drive = min(1.0, max(0.0, drive + max(-0.2, min(step_up, err * 0.1))))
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

    def status(self) -> dict:
        return {"connected": self.connected, "backend": getattr(self.backend, "name", "none"),
                "on": self.on, "set_ma": self.set_ma, "measured_ma": round(self.measured_ma, 1),
                "relay_closed": bool(self.backend and getattr(self.backend, "relay_closed", False)),
                "problem": self.problem or ("" if self.connected else "injector clamp not connected (comes in step 3)")}
