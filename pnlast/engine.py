"""The engine: plays a scenario step by step, paces the frames, watches the safety
locks and writes the step log."""
from __future__ import annotations

import heapq
import json
import math
import threading
import time
from datetime import datetime, timezone

from .scenario import FCS, Scenario, Step, Stream


class Stop:
    """Shared stop flag. Anything (key, Ctrl+C, watchdog, guard, API) can set it."""

    def __init__(self):
        self._ev = threading.Event()
        self.reason = ""

    def set(self, reason: str):
        if not self._ev.is_set():
            self.reason = reason
            self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set()

    def wait(self, timeout: float) -> bool:
        return self._ev.wait(timeout)


def iso(t: float) -> tuple[str, str]:
    utc = datetime.fromtimestamp(t, timezone.utc)
    return (utc.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            utc.astimezone().isoformat(timespec="milliseconds"))


class StepLog:
    """JSONL step log: one line per event, UTC and local time on every line."""

    def __init__(self, path: str | None):
        self.path = path
        self.f = open(path, "w", encoding="utf-8") if path else None
        self.records: list[dict] = []
        self.lock = threading.Lock()
        self.listeners: list = []

    def write(self, event: str, t: float | None = None, **fields):
        t = time.time() if t is None else t
        utc, local = iso(t)
        rec = {"t_utc": utc, "t_local": local, "event": event, **fields}
        with self.lock:
            self.records.append(rec)
            if self.f:
                self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self.f.flush()
        for fn in self.listeners:
            fn(rec)
        return rec

    def close(self):
        if self.f and not self.f.closed:
            self.f.close()


def _times(stream: Stream, t0: float, t_end: float):
    """Planned send times for one stream between t0 and t_end."""
    period = 1.0 / stream.fps
    if stream.burst_ms is None:
        n = 0
        while True:
            t = t0 + n * period
            if t >= t_end:
                return
            yield t
            n += 1
    burst_s = stream.burst_ms / 1000.0
    per_burst = max(1, math.ceil(stream.fps * burst_s - 1e-9))
    k = 0
    while True:
        b0 = t0 + k * stream.every_s
        if b0 >= t_end:
            return
        for i in range(per_burst):
            t = b0 + i * period
            if t >= t_end or t >= b0 + burst_s:
                break
            yield t
        k += 1


def _disturb_text(st: Step) -> str:
    if not st.disturb:
        return ""
    from .faults import describe
    return describe(st.disturb).rsplit(", for ", 1)[0]


class Engine:
    def __init__(self, scenario: Scenario, sender, log: StepLog, stop: Stop, max_pct: float,
                 virtual: bool | None = None):
        self.sc = scenario
        self.sender = sender
        self.log = log
        self.stop = stop
        self.max_pct = max_pct
        self.virtual = sender.virtual if virtual is None else virtual
        self.totals = {"frames": 0, "bytes": 0}
        self.lag_events = 0
        self.disturber = None        # set by the server on the box: runs the disturbance steps
        self.mover = None            # set by the server on the box: asks the operator to move the box

    # ------------------------------------------------------------------
    def run(self) -> str:
        sc = self.sc
        wall0 = time.time()
        self.log.write("run_start", wall0, scenario=sc.name, network=sc.network, file=sc.path,
                       reference_link_mbit=sc.reference_link_mbit, steps=len(sc.steps),
                       planned_s=sc.duration_s, dry_run=self.virtual, cap_pct=self.max_pct)
        vt = wall0  # virtual clock
        result = "completed"
        placed = None
        for st in sc.steps:
            if self.stop.is_set():
                break
            if st.place and st.place != placed:
                # the step needs the box in another link: ask the operator and wait for "I moved it"
                if self.virtual:
                    self.log.write("move_box", vt, step=st.index, **st.place)
                elif not self.mover:
                    self.stop.set(f"step {st.index} needs the box moved: run this scenario from the web page of the box")
                    break
                elif not self.mover(st, self.log, self.stop):
                    break
                placed = st.place
            if self.virtual:
                vt = self._run_step_virtual(st, vt)
                continue
            if st.disturb:
                if not self.disturber:
                    self.stop.set(f"step {st.index} is a disturbance: run this scenario from the web page of the box")
                    break
                try:
                    self.disturber.start({**st.disturb, "time_s": st.hold_s}, check_placement=False,
                                         log=self.log, step=st.index)
                except Exception as e:
                    self.stop.set(f"step {st.index}: the disturbance did not start: {e}")
                    break
            try:
                self._run_step_real(st)
            finally:
                if st.disturb:
                    self.disturber.request_stop("the step ended")
                    self.disturber.join(5)
        if self.stop.is_set():
            result = "stopped"
            self.log.write("stop", vt if self.virtual else None, reason=self.stop.reason)
        self.log.write("run_end", vt if self.virtual else None, result=result,
                       frames=self.totals["frames"], bytes=self.totals["bytes"], lag_events=self.lag_events)
        return result

    # ------------------------------------------------------------------
    def _step_start(self, st: Step, t: float):
        self.log.write("step_start", t, step=st.index, name=st.name, hold_s=st.hold_s,
                       streams=[{"module": s.source.module, "fps": round(s.fps, 3), "frame_bytes": s.frame_len + FCS,
                                 "mbit": round(s.mbit(), 4), "pct": round(self.sc.pct(s.mbit()), 4),
                                 "peak": ({"burst_ms": s.burst_ms, "every_s": s.every_s} if s.burst_ms else None),
                                 "params": {k: v for k, v in s.source.params.items()
                                            if k not in ("module", "rate_fps", "rate_mbit", "rate_pct", "peak")}}
                                for s in st.streams],
                       disturb=st.disturb, disturb_text=_disturb_text(st),
                       expect=st.expect, expect_not=st.expect_not,
                       check_before_end_s=st.check_before_end_s)

    def _rate_record(self, st: Step, t: float, window: float, counts: dict):
        out = {}
        total_bytes = 0
        for mod, (n, b) in counts.items():
            mbit = b * 8 / 1e6 / window
            out[mod] = {"frames": n, "fps": round(n / window, 2), "mbit": round(mbit, 4),
                        "pct": round(self.sc.pct(mbit), 4)}
            total_bytes += b
        total_pct = self.sc.pct(total_bytes * 8 / 1e6 / window)
        self.log.write("rate", t, step=st.index, window_s=round(window, 3), total_pct=round(total_pct, 4),
                       modules=out)
        return total_pct

    def _step_end(self, st: Step, t: float, frames: int, nbytes: int, sent_s: float):
        mbit = nbytes * 8 / 1e6 / sent_s if sent_s > 0 else 0.0
        self.log.write("step_end", t, step=st.index, name=st.name, frames=frames, bytes=nbytes,
                       avg_mbit=round(mbit, 4), avg_pct=round(self.sc.pct(mbit), 4),
                       planned_avg_pct=round(sum(self.sc.pct(s.mbit(s.avg_fps)) for s in st.streams), 4),
                       stopped=self.stop.is_set())

    # ------------------------------------------------------------------
    def _run_step_virtual(self, st: Step, t0: float) -> float:
        """Dry run: frames get their planned timestamps, nothing waits."""
        self._step_start(st, t0)
        t_end = t0 + st.hold_s
        heap = []
        gens = [_times(s, t0, t_end) for s in st.streams]
        for i, g in enumerate(gens):
            t = next(g, None)
            if t is not None:
                heap.append((t, i))
        heapq.heapify(heap)
        frames = nbytes = 0
        win_start, counts = t0, {}
        while heap:
            t, i = heapq.heappop(heap)
            while t >= win_start + 1.0:
                self._rate_record(st, win_start + 1.0, 1.0, counts)
                win_start, counts = win_start + 1.0, {}
            s = st.streams[i]
            f = s.source.next_frame()
            self.sender.send(f, t)
            frames += 1
            nbytes += len(f) + FCS
            c = counts.setdefault(s.source.module, [0, 0])
            c[0] += 1
            c[1] += len(f) + FCS
            nt = next(gens[i], None)
            if nt is not None:
                heapq.heappush(heap, (nt, i))
        while win_start + 1.0 <= t_end + 1e-9 and st.streams:
            self._rate_record(st, win_start + 1.0, 1.0, counts)
            win_start, counts = win_start + 1.0, {}
        self.totals["frames"] += frames
        self.totals["bytes"] += nbytes
        self._step_end(st, t_end, frames, nbytes, st.hold_s)
        return t_end

    # ------------------------------------------------------------------
    def _run_step_real(self, st: Step):
        wall0 = time.time()
        p0 = time.perf_counter()
        wall = lambda p: wall0 + (p - p0)  # noqa: E731
        self._step_start(st, wall0)
        hold = st.hold_s
        if not st.streams:
            self.stop.wait(hold)
            self._step_end(st, wall(time.perf_counter()), 0, 0, time.perf_counter() - p0)
            return
        gens = [_times(s, 0.0, hold) for s in st.streams]
        heap = []
        for i, g in enumerate(gens):
            t = next(g, None)
            if t is not None:
                heap.append((t, i))
        heapq.heapify(heap)
        frames = nbytes = 0
        win_start, counts = 0.0, {}
        guard_limit = self.max_pct * 1.1 + 0.5
        stop = self.stop
        while heap and not stop.is_set():
            t, i = heapq.heappop(heap)
            now = time.perf_counter() - p0
            ahead = t - now
            if ahead > 0.0015:
                stop.wait(ahead - 0.001)
                if stop.is_set():
                    break
            while time.perf_counter() - p0 < t:
                pass
            now = time.perf_counter() - p0
            if now - t > 0.05:   # more than 50 ms behind: don't burst to catch up
                self.lag_events += 1
                g = gens[i]
                nt = next(g, None)
                while nt is not None and nt < now:
                    nt = next(g, None)
                if nt is not None:
                    heapq.heappush(heap, (nt, i))
                continue
            while now >= win_start + 1.0:
                pct = self._rate_record(st, wall(p0 + win_start + 1.0), 1.0, counts)
                win_start, counts = win_start + 1.0, {}
                if pct > guard_limit:
                    stop.set(f"rate guard: {pct:.1f} % sent in one second, cap {self.max_pct:.0f} %")
            if stop.is_set():
                break
            s = st.streams[i]
            f = s.source.next_frame()
            self.sender.send(f, t)
            frames += 1
            nbytes += len(f) + FCS
            c = counts.setdefault(s.source.module, [0, 0])
            c[0] += 1
            c[1] += len(f) + FCS
            nt = next(gens[i], None)
            if nt is not None:
                heapq.heappush(heap, (nt, i))
        if not stop.is_set():   # wait out the last part of the step (e.g. after the last burst)
            rest = hold - (time.perf_counter() - p0)
            if rest > 0:
                stop.wait(rest)
        end = time.perf_counter() - p0
        if counts and end - win_start > 0.05:
            self._rate_record(st, wall(p0 + end), end - win_start, counts)
        self.totals["frames"] += frames
        self.totals["bytes"] += nbytes
        self._step_end(st, wall(p0 + end), frames, nbytes, end)
