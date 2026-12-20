"""Scenario files (TOML) and the safety limits checked before anything is sent."""
from __future__ import annotations

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 (Ubuntu 22.04): pip install tomli
    import tomli as tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import frames as F
from .modules import KNOWN_PARAMS, ScenarioError, Source, make_source
from . import faults
from .box import BoxError

FCS = 4  # bytes; Mbit/s and % count the frame including FCS, like switch octet counters


@dataclass(frozen=True)
class Limits:
    """Safety defaults (proposed 10 Dec 2026, awaiting Mattias's approval)."""
    max_pct: float = 70.0          # total average load, % of the reference link (Mattias 19 Dec 2026: at least 60, max about 70; the analyzer turns red at 50)
    dcp_fps: float = 200.0         # DCP Identify frames/s
    arp_fps: float = 1000.0        # ARP frames/s
    step_s: float = 60.0           # longest step with traffic
    run_s: float = 900.0           # longest whole scenario
    deadman_s: float = 5.0         # remote control heartbeat (phase 2)
    watchdog_misses: int = 3       # missed pings in a row before stop

    # ceilings with --allow-high
    HIGH_PCT = 100.0
    HIGH_DCP_FPS = 5000.0
    HIGH_ARP_FPS = 20000.0
    HIGH_STEP_S = 600.0
    HIGH_RUN_S = 3600.0

    def effective(self, allow_high: bool) -> "Limits":
        if not allow_high:
            return self
        return Limits(self.HIGH_PCT, self.HIGH_DCP_FPS, self.HIGH_ARP_FPS, self.HIGH_STEP_S,
                      self.HIGH_RUN_S, self.deadman_s, self.watchdog_misses)


DEFAULT_LIMITS = Limits()


@dataclass
class Stream:
    source: Source
    fps: float                       # frames/s while sending (inside a burst for peaks)
    frame_len: int                   # nominal frame length without FCS
    burst_ms: float | None = None    # peaks: burst length
    every_s: float | None = None     # peaks: one burst every N seconds

    @property
    def duty(self) -> float:
        if self.burst_ms is None:
            return 1.0
        return min(1.0, self.burst_ms / 1000.0 / self.every_s)

    @property
    def avg_fps(self) -> float:
        return self.fps * self.duty

    def mbit(self, fps: float | None = None) -> float:
        return (self.fps if fps is None else fps) * (self.frame_len + FCS) * 8 / 1e6


@dataclass
class Step:
    index: int
    name: str
    hold_s: float
    streams: list[Stream]
    expect: list[dict] = field(default_factory=list)
    expect_not: list = field(default_factory=list)
    check_before_end_s: float = 10.0
    disturb: dict | None = None      # a disturbance on the bridged link during the step (Chaos Box)
    place: dict | None = None        # where the box must sit from this step on: {"a": .., "b": ..}

    @property
    def is_pause(self) -> bool:
        return not self.streams and not self.disturb


@dataclass
class Scenario:
    name: str
    network: str
    adapter: str | None
    reference_link_mbit: float
    steps: list[Step]
    path: str = ""

    @property
    def duration_s(self) -> float:
        return sum(s.hold_s for s in self.steps)

    def pct(self, mbit: float) -> float:
        return 100.0 * mbit / self.reference_link_mbit


RATE_KEYS = ("rate_fps", "rate_mbit", "rate_pct")
STEP_KEYS = {"name", "module", "hold_s", "streams", "expect", "expect_not", "check_before_end_s", "disturb", "place"}
STREAM_KEYS = set(RATE_KEYS) | {"module", "peak"}


def _stream(d: dict, src_mac: bytes, ref_mbit: float, seed: int) -> Stream:
    module = d.get("module")
    allowed = STREAM_KEYS | KNOWN_PARAMS.get(module, set())
    extra = set(d) - allowed - STEP_KEYS
    if extra:
        raise ScenarioError(f"module {module!r}: unknown setting(s) {', '.join(sorted(extra))}")
    src = make_source(d, src_mac, seed)
    flen = src.nominal_size()
    given = [k for k in RATE_KEYS if k in d]
    if len(given) != 1:
        raise ScenarioError(f"module {module!r}: give exactly one of rate_fps, rate_mbit, rate_pct")
    k = given[0]
    v = float(d[k])
    if v <= 0:
        raise ScenarioError(f"module {module!r}: {k} must be above 0")
    if k == "rate_fps":
        fps = v
    else:
        mbit = v if k == "rate_mbit" else v * ref_mbit / 100.0
        fps = mbit * 1e6 / ((flen + FCS) * 8)
    burst_ms = every_s = None
    if "peak" in d:
        pk = d["peak"]
        try:
            burst_ms, every_s = float(pk["burst_ms"]), float(pk["every_s"])
        except (KeyError, TypeError, ValueError):
            raise ScenarioError("peak needs burst_ms and every_s, e.g. peak = { burst_ms = 5, every_s = 1 }")
        if not (0 < burst_ms and 0 < every_s and burst_ms / 1000.0 <= every_s):
            raise ScenarioError("peak: burst_ms must be above 0 and fit inside every_s")
    return Stream(src, fps, flen, burst_ms, every_s)


def parse(data: dict, src_mac: bytes = F.DEFAULT_SRC_MAC, path: str = "") -> Scenario:
    for key in ("name", "network"):
        if not str(data.get(key, "")).strip():
            raise ScenarioError(f"scenario needs '{key}'")
    ref = float(data.get("reference_link_mbit", 100))
    if ref not in (10.0, 100.0, 1000.0):
        raise ScenarioError("reference_link_mbit must be 10, 100 or 1000")
    raw_steps = data.get("step") or []
    if not raw_steps:
        raise ScenarioError("scenario has no [[step]]")
    steps = []
    for i, s in enumerate(raw_steps, 1):
        extra = set(s) - STEP_KEYS - STREAM_KEYS - set().union(*KNOWN_PARAMS.values())
        if extra:
            raise ScenarioError(f"step {i}: unknown setting(s) {', '.join(sorted(extra))}")
        if "hold_s" not in s:
            raise ScenarioError(f"step {i}: needs hold_s")
        hold = float(s["hold_s"])
        if hold <= 0:
            raise ScenarioError(f"step {i}: hold_s must be above 0")
        if "streams" in s and "module" in s:
            raise ScenarioError(f"step {i}: use either module or streams, not both")
        defs = s.get("streams") or ([s] if s.get("module") not in (None, "pause") else [])
        streams = [_stream(d, src_mac, ref, seed=i * 100 + j) for j, d in enumerate(defs)]
        expect_not = s.get("expect_not", [])
        disturb = None
        if "disturb" in s:
            if not isinstance(s["disturb"], dict) or set(s["disturb"]) - {"fault", "level", "every_s", "per_hour", "direction"}:
                raise ScenarioError(f"step {i}: disturb takes fault, level, every_s (or per_hour) and direction, "
                                    'e.g. disturb = { fault = "break", level = 200, every_s = 10 }')
            try:
                disturb = faults.check_request({**s["disturb"], "time_s": hold})
            except BoxError as e:
                raise ScenarioError(f"step {i}: disturbance: {e}")
        place = None
        if "place" in s:
            pl = s["place"]
            if (not isinstance(pl, dict) or set(pl) != {"a", "b"}
                    or not all(isinstance(pl[k], str) and pl[k].strip() for k in ("a", "b"))):
                raise ScenarioError(f"step {i}: place takes the two neighbours of the box by IP address or PROFINET "
                                    'name, a towards the PLC and b towards the devices, '
                                    'e.g. place = { a = "192.168.1.1", b = "192.168.1.5" }')
            place = {"a": pl["a"].strip(), "b": pl["b"].strip()}
        steps.append(Step(i, s.get("name") or (s.get("module") or (disturb["fault"] if disturb else "pause")),
                          hold, streams, list(s.get("expect", [])), list(expect_not),
                          float(s.get("check_before_end_s", 10)), disturb, place))
    return Scenario(str(data["name"]), str(data["network"]).strip(), data.get("adapter"), ref, steps, path)


def load(path: str | Path, src_mac: bytes = F.DEFAULT_SRC_MAC) -> Scenario:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return parse(data, src_mac, str(path))


def check_limits(sc: Scenario, limits: Limits = DEFAULT_LIMITS, allow_high: bool = False,
                 allow_disruptive: bool = False) -> list[str]:
    """Return a list of broken limits (empty = OK). Nothing may be sent if it isn't empty."""
    lim = limits.effective(allow_high)
    errs = []
    if sc.duration_s > lim.run_s:
        errs.append(f"scenario lasts {sc.duration_s:.0f} s, limit {lim.run_s:.0f} s"
                    + ("" if allow_high else " (--allow-high raises it)"))
    for st in sc.steps:
        tag = f"step {st.index} ({st.name})"
        if st.is_pause:
            continue
        if st.streams and st.hold_s > lim.step_s:
            errs.append(f"{tag}: {st.hold_s:.0f} s, limit {lim.step_s:.0f} s per step"
                        + ("" if allow_high else " (--allow-high raises it)"))
        avg_pct = sum(sc.pct(s.mbit(s.avg_fps)) for s in st.streams)
        burst_pct = sum(sc.pct(s.mbit()) for s in st.streams)
        if avg_pct > lim.max_pct + 1e-9:
            errs.append(f"{tag}: average load {avg_pct:.1f} % of {sc.reference_link_mbit:.0f} Mbit, "
                        f"cap {lim.max_pct:.0f} %" + ("" if allow_high else " (--allow-high raises it)"))
        if burst_pct > 100.0 + 1e-9:
            errs.append(f"{tag}: {burst_pct:.0f} % of the reference link is more than the link can carry")
        elif burst_pct > lim.max_pct + 1e-9 and burst_pct > avg_pct + 1e-9 and not allow_disruptive:
            errs.append(f"{tag}: peaks reach {burst_pct:.1f} %, above the cap {lim.max_pct:.0f} % "
                        "(needs --allow-disruptive)")
        dcp = sum(s.avg_fps for s in st.streams if s.source.module == "dcp_identify")
        arp = sum(s.avg_fps for s in st.streams if s.source.module in ("arp", "duplicate_ip"))
        if dcp > lim.dcp_fps:
            errs.append(f"{tag}: DCP {dcp:.0f} frames/s, cap {lim.dcp_fps:.0f}/s")
        if arp > lim.arp_fps:
            errs.append(f"{tag}: ARP {arp:.0f} frames/s, cap {lim.arp_fps:.0f}/s")
        for s in st.streams:
            if s.source.disruptive and not allow_disruptive:
                what = ("random-source ARP fills switch MAC tables" if s.source.module == "arp"
                        else f"{s.source.module} disturbs real devices")
                errs.append(f"{tag}: {what} (needs --allow-disruptive)")
    return errs


def describe(sc: Scenario) -> list[str]:
    lines = [f"Scenario: {sc.name}", f"Network: {sc.network}   Reference link: {sc.reference_link_mbit:.0f} Mbit/s",
             f"Steps: {len(sc.steps)}   Duration: {sc.duration_s:.0f} s"]
    placed = None
    for st in sc.steps:
        if st.place and st.place != placed:
            placed = st.place
            lines.append(f"      box between {placed['a']} and {placed['b']} (the operator is asked to move it if needed)")
        if st.is_pause:
            lines.append(f"  {st.index:>2}. {st.name}: pause {st.hold_s:.0f} s")
            continue
        parts = [faults.describe(st.disturb).rsplit(", for ", 1)[0]] if st.disturb else []
        for s in st.streams:
            p = f"{s.source.module} {s.fps:.1f} frames/s, {s.frame_len + FCS} B, {s.mbit():.2f} Mbit/s ({sc.pct(s.mbit()):.2f} %)"
            if s.burst_ms:
                p += f", bursts {s.burst_ms:g} ms every {s.every_s:g} s (average {sc.pct(s.mbit(s.avg_fps)):.3f} %)"
            parts.append(p)
        lines.append(f"  {st.index:>2}. {st.name}: {st.hold_s:.0f} s: " + "; ".join(parts))
    return lines
