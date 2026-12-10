"""Traffic modules. Each module turns its scenario parameters into a frame source.

A module only builds frames. Rate, timing and safety are handled by the engine, so
the disturbance box can later add inline modules behind the same interface.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from . import frames as F


class ScenarioError(ValueError):
    """A scenario or step is invalid or breaks a safety limit."""


@dataclass
class Source:
    module: str
    params: dict
    src_mac: bytes
    rng: random.Random = field(default_factory=lambda: random.Random(1))
    seq: int = 0
    disruptive: bool = False
    # app rules this traffic is meant to exercise (used for facit "inte" lists)
    rules: tuple = ()

    _cache: list | None = None

    def cycle(self) -> int | None:
        """How many different frames this source sends in turn (None = every frame differs)."""
        return 1

    def build(self, n: int) -> bytes:  # pragma: no cover - overridden
        raise NotImplementedError

    def next_frame(self) -> bytes:
        n = self.seq
        self.seq += 1
        c = self.cycle()
        if c is None:
            return self.build(n)
        if self._cache is None:
            self._cache = [self.build(i) for i in range(c)]  # built once: fast sending
        return self._cache[n % c]

    def nominal_size(self) -> int:
        """Frame size used to convert Mbit/s and % into frames/s (without FCS)."""
        return len(self.peek())

    def peek(self) -> bytes:
        save_seq, save_state = self.seq, self.rng.getstate()
        try:
            return self.build(0)
        finally:
            self.seq = save_seq
            self.rng.setstate(save_state)


def _get(p: dict, key: str, default=None, required=False):
    if key in p:
        return p[key]
    if required:
        raise ScenarioError(f"module {p.get('module')!r} needs '{key}'")
    return default


class UdpSource(Source):
    def build(self, n: int) -> bytes:
        p = self.params
        return F.udp_frame(F.mac(_get(p, "dst_mac", required=True)), self.src_mac,
                           _get(p, "src_ip", "192.168.1.250"), _get(p, "dst_ip", required=True),
                           int(_get(p, "frame_size", 1514)),
                           int(_get(p, "src_port", 50000)), int(_get(p, "dst_port", 50000)))


class MulticastSource(Source):
    def build(self, n: int) -> bytes:
        p = self.params
        group = _get(p, "group", "239.255.80.1")
        return F.udp_frame(F.multicast_mac(group), self.src_mac, _get(p, "src_ip", "192.168.1.250"),
                           group, int(_get(p, "frame_size", 1514)), 50000,
                           int(_get(p, "dst_port", 50000)))


class UnknownUnicastSource(Source):
    """Unicast to a MAC no switch has learned, so every switch floods it to all ports."""

    def build(self, n: int) -> bytes:
        p = self.params
        dst = F.mac(_get(p, "dst_mac", F.DEFAULT_UNKNOWN_MAC))
        if dst[0] & 1:
            raise ScenarioError("unknown_unicast: dst_mac must be a unicast MAC")
        return F.udp_frame(dst, self.src_mac, _get(p, "src_ip", "192.168.1.250"),
                           _get(p, "dst_ip", "192.0.2.1"), int(_get(p, "frame_size", 1514)),
                           50000, 50000)


class ArpSource(Source):
    def cycle(self):
        if _get(self.params, "random_source", False):
            return None
        return len(_get(self.params, "target_ips") or [0])

    def build(self, n: int) -> bytes:
        p = self.params
        if _get(p, "random_source", False):
            subnet = _get(p, "random_subnet", "192.168.1.0/24")
            m = F.random_local_mac(self.rng)
            return F.arp_request(m, F.random_ip_in(subnet, self.rng),
                                 _get(p, "target_ip") or F.random_ip_in(subnet, self.rng))
        targets = _get(p, "target_ips") or [_get(p, "target_ip", "192.168.1.254")]
        target = targets[n % len(targets)]
        return F.arp_request(self.src_mac, _get(p, "sender_ip", "192.168.1.250"), target)


class DcpIdentifySource(Source):
    def cycle(self):
        names = _get(self.params, "names", "unresolved")
        if names == "unresolved":
            return max(1, int(_get(self.params, "name_count", 10)))
        if isinstance(names, list) and names:
            return len(names)
        return 1

    def build(self, n: int) -> bytes:
        p = self.params
        names = _get(p, "names", "unresolved")
        delay = int(_get(p, "response_delay", 1))
        if names == "all":
            name = None
        elif names == "unresolved":
            count = max(1, int(_get(p, "name_count", 10)))
            name = f"pnlast-missing-{n % count + 1:04d}"
        elif isinstance(names, list) and names:
            name = str(names[n % len(names)])
        else:
            raise ScenarioError("dcp_identify: names must be 'all', 'unresolved' or a list of names")
        return F.dcp_identify(self.src_mac, 0x504E0000 + n, name, delay)  # Xid differs per name


class DuplicateIpSource(Source):
    def build(self, n: int) -> bytes:
        return F.gratuitous_arp(self.src_mac, _get(self.params, "claimed_ip", required=True))


MODULES = {
    # name: (class, rules it exercises in Profinet-analys, disruptive by default)
    "udp": (UdpSource, ("last", "lastpeak", "planlast"), False),
    "multicast": (MulticastSource, ("last", "lastpeak"), False),
    "unknown_unicast": (UnknownUnicastSource, ("last", "lastpeak"), False),
    "arp": (ArpSource, ("storm", "nyenhet"), False),
    "dcp_identify": (DcpIdentifySource, ("dcp",), False),
    "duplicate_ip": (DuplicateIpSource, ("nyenhet",), True),
}

KNOWN_PARAMS = {
    "udp": {"dst_mac", "dst_ip", "src_ip", "src_port", "dst_port", "frame_size"},
    "multicast": {"group", "src_ip", "dst_port", "frame_size"},
    "unknown_unicast": {"dst_mac", "dst_ip", "src_ip", "frame_size"},
    "arp": {"target_ip", "target_ips", "sender_ip", "random_source", "random_subnet"},
    "dcp_identify": {"names", "name_count", "response_delay"},
    "duplicate_ip": {"claimed_ip"},
}


def make_source(params: dict, src_mac: bytes, seed: int = 1) -> Source:
    name = params.get("module")
    if name not in MODULES:
        raise ScenarioError(f"unknown module {name!r}; known: {', '.join(sorted(MODULES))}, pause")
    cls, rules, disruptive = MODULES[name]
    src = cls(module=name, params=params, src_mac=src_mac, rng=random.Random(seed), rules=rules)
    src.disruptive = disruptive or (name == "arp" and bool(params.get("random_source")))
    src.peek()  # builds one frame: catches bad addresses before anything is sent
    return src
