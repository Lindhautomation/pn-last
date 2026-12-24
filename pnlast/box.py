"""The inline part of the Chaos Box (Linux only).

Two ports are joined into a transparent bridge without any address. The box listens to the
LLDP frames of both neighbours to learn where it is connected (the placement), and can
measure its own path with probe frames sent from a third port to a fourth (bench loop).

Nothing here sends anything into the bridged link. The probe frames are only sent when a
first-day test is started from the web page, and only out of the test port.
"""
from __future__ import annotations

import ctypes
import json
import os
import random
import re
import socket
import struct
import subprocess
import threading
import time

from . import frames as F

BRIDGE = "cbbr0"
ETH_P_ALL = 0x0003
ETH_P_LLDP = 0x88CC
PROBE_TYPE = 0x88B5            # IEEE 802 local experimental ethertype 1
PROBE_MAGIC = b"CBOX"
PROBE_SRC = bytes.fromhex("02cb00000001")
PROBE_DST = bytes.fromhex("02cb00000002")
LLDP_MAC = bytes.fromhex("0180c200000e")
GROUP_FWD_LLDP = 0x4000        # bit 14: forward 01:80:C2:00:00:0E (LLDP, PTCP delay) through the bridge
NEIGHBOUR_MAX_AGE_S = 120.0    # a neighbour not heard for this long is no longer "heard now"
PACKET_OUTGOING = 4
SO_ATTACH_FILTER = 26


class BoxError(Exception):
    pass


def sh(*cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if check and r.returncode != 0:
        raise BoxError(f"{' '.join(cmd)}: {(r.stderr or r.stdout).strip()}")
    return r


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _write(path: str, value: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write(value)
        return True
    except OSError:
        return False


def filtered_socket(ifname: str, ethertype: int) -> socket.socket:
    """Raw socket that receives only frames of one ethertype on one port.

    A tap for all protocols with a kernel filter is used, because a bridge takes the frames
    of its ports before a socket bound to a single protocol would see them."""
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    prog = [(0x28, 0, 0, 12), (0x15, 0, 1, ethertype), (0x06, 0, 0, 0x40000), (0x06, 0, 0, 0)]
    buf = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *i) for i in prog))
    s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, struct.pack("HL", len(prog), ctypes.addressof(buf)))
    s.bind((ifname, ETH_P_ALL))
    return s


# ---------------------------------------------------------------- LLDP

def _text(b: bytes) -> str:
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in b.decode("latin-1")).strip()


def _lldp_id(v: bytes) -> str:
    sub, body = v[0], v[1:]
    if sub in (3, 4) and len(body) == 6:      # MAC address
        return F.mac_str(body)
    if sub == 5 and len(body) == 5 and body[0] == 1:   # network address, IPv4
        return socket.inet_ntoa(body[1:5])
    return _text(body)


def parse_lldp(frame: bytes) -> dict | None:
    """Neighbour from one LLDP frame: name, ip, port, mac. None if it is not LLDP."""
    if len(frame) < 16:
        return None
    off = 12
    if frame[12:14] == b"\x81\x00":
        off = 16
    if frame[off:off + 2] != b"\x88\xcc":
        return None
    off += 2
    out = {"mac": F.mac_str(frame[6:12]), "name": "", "ip": "", "port": "", "chassis": "", "ttl": 20}
    while off + 2 <= len(frame):
        hdr = int.from_bytes(frame[off:off + 2], "big")
        t, n = hdr >> 9, hdr & 0x1FF
        v = frame[off + 2:off + 2 + n]
        off += 2 + n
        if t == 0:
            break
        if t == 1 and len(v) > 1:
            out["chassis"] = _lldp_id(v)
        elif t == 2 and len(v) > 1:
            out["port"] = _lldp_id(v)
        elif t == 3 and len(v) == 2:
            out["ttl"] = int.from_bytes(v, "big")
        elif t == 5 and v:
            out["sysname"] = _text(v)
        elif t == 8 and len(v) >= 6 and v[0] == 5 and v[1] == 1:
            out["ip"] = socket.inet_ntoa(v[2:6])
    # PROFINET: the port id is "port-001.station-name" (or only "port-001" with the name as chassis id)
    port, _, tail = out["port"].partition(".")
    if tail:
        out["port"], out["name"] = port, tail
    if not out["name"]:
        ch = out["chassis"]
        out["name"] = ch if ch and ch != out["mac"] and " " not in ch else out.get("sysname", "")
    return out


def lldp_frame(src_mac: bytes, name: str, port: str, ip: str = "") -> bytes:
    """A small PROFINET-style LLDP frame (used by the tests and the LLDP pass-through check)."""
    def tlv(t: int, v: bytes) -> bytes:
        return struct.pack("!H", (t << 9) | len(v)) + v
    body = tlv(1, b"\x07" + name.encode()) + tlv(2, b"\x07" + f"{port}.{name}".encode()) + tlv(3, b"\x00\x14")
    if ip:
        body += tlv(8, b"\x05\x01" + socket.inet_aton(ip) + b"\x01\x00\x00\x00\x00\x00")
    frame = LLDP_MAC + src_mac + b"\x88\xcc" + body + tlv(0, b"")
    return frame.ljust(60, b"\x00")


def same_neighbour(stored: dict, heard: dict) -> bool:
    """Is the neighbour heard now the one in the stored placement? Name first, then MAC."""
    if stored.get("name") and heard.get("name"):
        return stored["name"].lower() == heard["name"].lower()
    if stored.get("mac") and heard.get("mac"):
        return stored["mac"].lower() == heard["mac"].lower()
    if stored.get("ip") and heard.get("ip"):
        return stored["ip"] == heard["ip"]
    return True   # nothing to compare with (typed by hand with other fields): cannot say it differs


# ---------------------------------------------------------------- probe

def probe_summary(sent: int, got: dict[int, tuple[float, int]], order: list[int]) -> dict:
    """Result of a probe run. got: seq -> (delay_s, arrival index)."""
    lost = [i for i in range(sent) if i not in got]
    longest = run = 0
    runs: list[int] = []          # length of every gap (frames in a row that are missing)
    for i in range(sent):
        if i not in got:
            run += 1
        elif run:
            runs.append(run)
            run = 0
        longest = max(longest, run)
    cut_by_end = run              # frames missing at the very end: a gap the end of the run cut short
    if run:
        runs.append(run)
    # where every gap starts (frame number) and how long it is, for fault finding
    where, start = [], None
    for i in range(sent + 1):
        if i < sent and i not in got:
            start = i if start is None else start
        elif start is not None:
            where.append([start, i - start])
            start = None
    delays = sorted(d for d, _ in got.values())
    out_of_order = sum(1 for a, b in zip(order, order[1:]) if b < a)
    res = {"sent": sent, "received": len(got), "lost": len(lost),
           "lost_pct": round(100.0 * len(lost) / sent, 3) if sent else 0.0,
           "longest_gap": longest, "gaps": len(runs), "gap_lengths": sorted(set(runs)), "out_of_order": out_of_order,
           "gap_at": where[:40], "cut_by_end": cut_by_end}
    if delays:
        res.update(delay_min_us=round(delays[0] * 1e6), delay_avg_us=round(sum(delays) / len(delays) * 1e6),
                   delay_p99_us=round(delays[min(len(delays) - 1, int(len(delays) * 0.99))] * 1e6),
                   delay_max_us=round(delays[-1] * 1e6), spread_us=round((delays[-1] - delays[0]) * 1e6))
    return res


def probe(send_if: str, recv_if: str, count: int = 1000, interval_s: float = 0.001,
          settle_s: float = 0.5, stop: threading.Event | None = None) -> dict:
    """Send `count` numbered frames out of send_if and count them on recv_if.

    The delay is measured with the computer's own clock on both ends, so it includes the
    time in the program and is a coarse value (tens of microseconds), not a cable measurement."""
    run_id = os.urandom(4)
    rx = filtered_socket(recv_if, PROBE_TYPE)
    rx.settimeout(0.05)
    tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    tx.bind((send_if, 0))
    got: dict[int, tuple[float, int]] = {}
    order: list[int] = []
    done = threading.Event()

    def receive():
        while not done.is_set():
            try:
                data, addr = rx.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            now = time.monotonic()
            if addr[2] == PACKET_OUTGOING or data[14:18] != PROBE_MAGIC or data[18:22] != run_id:
                continue
            seq, t_send = struct.unpack("!Id", data[22:34])
            if seq not in got:
                got[seq] = (now - t_send, len(order))
                order.append(seq)

    th = threading.Thread(target=receive, daemon=True)
    th.start()
    head = PROBE_DST + PROBE_SRC + struct.pack("!H", PROBE_TYPE) + PROBE_MAGIC + run_id
    sent = 0
    t0 = time.monotonic()
    try:
        for i in range(count):
            if stop is not None and stop.is_set():
                break
            wait = t0 + i * interval_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            tx.send((head + struct.pack("!Id", i, time.monotonic())).ljust(60, b"\x00"))
            sent += 1
        time.sleep(settle_s)
    finally:
        done.set()
        th.join(1)
        tx.close()
        rx.close()
    return probe_summary(sent, got, order)


# ---------------------------------------------------------------- the box

class Box:
    """Bridge, neighbours and placement. `simulate` gives a box without hardware for the web
    page tests and for looking at the page on a laptop."""

    def __init__(self, port_a: str, port_b: str, state_dir: str, test_ports: tuple[str, str] | None = None,
                 simulate: bool = False):
        self.port_a, self.port_b = port_a, port_b     # a = towards the PLC, b = towards the devices
        self.test_ports = test_ports                  # (sender, receiver) for the bench loop
        self.state_dir = state_dir
        self.simulate = simulate
        self.lock = threading.Lock()
        self.heard: dict[str, dict] = {}              # "a"/"b" -> neighbour with "seen"
        self.problem = ""
        self._stop = threading.Event()
        os.makedirs(state_dir, exist_ok=True)
        self.placement: dict = self._load("placement.json") or {}
        self.sim_follows_move = False    # simulated box shown from the command line: a "move" always succeeds
        if simulate:
            now = time.time()
            self.heard = {"a": {"name": "plc-1", "ip": "192.168.1.3", "port": "port-002",
                                "mac": "28:63:36:00:00:03", "seen": now},
                          "b": {"name": "et200sp", "ip": "192.168.1.10", "port": "port-001",
                                "mac": "28:63:36:00:00:10", "seen": now}}

    # ------------------------------------------------------------ files
    def _load(self, name: str):
        try:
            with open(os.path.join(self.state_dir, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, name: str, data) -> None:
        path = os.path.join(self.state_dir, name)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)

    # ------------------------------------------------------------ bridge
    def bridge_up(self) -> None:
        """Join the two ports into a transparent bridge without address. Safe to call again."""
        if self.simulate:
            return
        a, b = self.port_a, self.port_b
        for p in (a, b):
            if not os.path.isdir(f"/sys/class/net/{p}"):
                raise BoxError(f"port {p} does not exist")
        if not os.path.isdir(f"/sys/class/net/{BRIDGE}"):
            sh("ip", "link", "add", BRIDGE, "type", "bridge")
        # no spanning tree, no waiting, no multicast filtering, LLDP passes
        sh("ip", "link", "set", BRIDGE, "type", "bridge", "stp_state", "0", "forward_delay", "0",
           "mcast_snooping", "0", "group_fwd_mask", str(GROUP_FWD_LLDP))
        for dev in (BRIDGE, a, b):   # the box itself must never speak on these ports
            _write(f"/proc/sys/net/ipv6/conf/{dev}/disable_ipv6", "1")
        for p in (a, b):
            sh("ip", "addr", "flush", "dev", p)
            sh("ip", "link", "set", p, "master", BRIDGE)
            # a two-port wire: nothing is learned, everything goes out of the other port
            # (broadcast flooding is on by default; Ubuntu 22.04's `ip` cannot set it)
            sh("ip", "link", "set", p, "type", "bridge_slave", "learning", "off", "flood", "on",
               "mcast_flood", "on")
            sh("ip", "link", "set", p, "up")
        _write(f"/proc/sys/net/ipv6/conf/{BRIDGE}/disable_ipv6", "1")
        sh("ip", "link", "set", BRIDGE, "up")

    def bridge_down(self) -> None:
        if self.simulate:
            return
        sh("ip", "link", "del", BRIDGE, check=False)

    def _port_status(self, p: str) -> dict:
        base = f"/sys/class/net/{p}"
        speed = _read(f"{base}/speed")
        st = {k: int(_read(f"{base}/statistics/{k}") or 0)
              for k in ("rx_packets", "tx_packets", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped",
                        "rx_crc_errors")}
        return {"name": p, "exists": os.path.isdir(base), "link": _read(f"{base}/carrier") == "1",
                "speed_mbit": int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                "duplex": _read(f"{base}/duplex"), "in_bridge": os.path.isdir(f"{base}/brport"),
                "mac": _read(f"{base}/address"),
                "ipv4": " ".join(x.split()[3] for x in sh("ip", "-4", "-o", "addr", "show", "dev", p, check=False)
                                 .stdout.splitlines() if len(x.split()) > 3), **st}

    def status(self) -> dict:
        if self.simulate:
            ports = {s: {"name": p, "exists": True, "link": True, "speed_mbit": 100, "duplex": "full",
                         "in_bridge": True, "mac": "", "rx_packets": 0, "tx_packets": 0, "rx_errors": 0,
                         "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0, "rx_crc_errors": 0}
                     for s, p in (("a", self.port_a), ("b", self.port_b))}
            bridge = {"name": BRIDGE, "up": True, "lldp_passes": True, "has_address": False}
        else:
            ports = {"a": self._port_status(self.port_a), "b": self._port_status(self.port_b)}
            mask = _read(f"/sys/class/net/{BRIDGE}/bridge/group_fwd_mask")
            try:
                lldp = bool(int(mask, 0) & GROUP_FWD_LLDP)
            except ValueError:
                lldp = False
            addr = sh("ip", "-4", "-o", "addr", "show", "dev", BRIDGE, check=False).stdout.strip()
            bridge = {"name": BRIDGE, "up": _read(f"/sys/class/net/{BRIDGE}/operstate") in ("up", "unknown"),
                      "lldp_passes": lldp, "has_address": bool(addr)}
        problems = []
        if not bridge["up"]:
            problems.append("the bridge is not up")
        if not bridge["lldp_passes"]:
            problems.append("LLDP does not pass the bridge")
        if bridge["has_address"]:
            problems.append("the bridge has an IP address; it must have none")
        for side, label in (("a", "port A (towards the PLC)"), ("b", "port B (towards the devices)")):
            p = ports[side]
            if not p["exists"]:
                problems.append(f"{label} {p['name']} is missing")
            elif not p["in_bridge"]:
                problems.append(f"{label} {p['name']} is not in the bridge")
            elif not p["link"]:
                problems.append(f"{label} {p['name']} has no link")
            if p.get("ipv4"):
                problems.append(f"{label} {p['name']} has the IP address {p['ipv4']}; it must have none "
                                "(remove the port from the network settings of the computer)")
        la, lb = ports["a"], ports["b"]
        if la["link"] and lb["link"] and la["speed_mbit"] != lb["speed_mbit"]:
            problems.append(f"the two ports link at different speeds ({la['speed_mbit']} and {lb['speed_mbit']} Mbit/s)")
        if self.problem:
            problems.append(self.problem)
        return {"simulate": self.simulate, "bridge": bridge, "ports": ports, "problems": problems,
                "test_ports": list(self.test_ports) if self.test_ports else None,
                "placement": self.placement_view()}

    # ------------------------------------------------------------ neighbours
    def start_listening(self) -> None:
        if self.simulate:
            return
        for side, port in (("a", self.port_a), ("b", self.port_b)):
            threading.Thread(target=self._listen, args=(side, port), daemon=True).start()

    def close(self) -> None:
        self._stop.set()

    def _listen(self, side: str, port: str) -> None:
        while not self._stop.is_set():
            try:
                s = filtered_socket(port, ETH_P_LLDP)
            except OSError as e:
                self.problem = f"cannot listen for LLDP on {port}: {e}"
                if self._stop.wait(5):
                    return
                continue
            self.problem = ""
            s.settimeout(1.0)
            try:
                while not self._stop.is_set():
                    try:
                        data, addr = s.recvfrom(2048)
                    except socket.timeout:
                        continue
                    if addr[2] == PACKET_OUTGOING:    # the other side's frame on its way out: not this side's neighbour
                        continue
                    n = parse_lldp(data)
                    if n:
                        n["seen"] = time.time()
                        with self.lock:
                            self.heard[side] = n
            except OSError:
                pass
            finally:
                s.close()

    def heard_now(self) -> dict:
        now = time.time()
        with self.lock:
            if self.simulate:
                for n in self.heard.values():
                    n["seen"] = now
            return {side: dict(n) for side, n in self.heard.items()
                    if now - n["seen"] <= max(NEIGHBOUR_MAX_AGE_S, 3 * n.get("ttl", 20))}

    # ------------------------------------------------------------ placement
    @staticmethod
    def _clean(n: dict) -> dict:
        return {k: str(n.get(k) or "").strip()[:80] for k in ("name", "ip", "port", "mac")}

    def placement_view(self) -> dict:
        heard = self.heard_now()
        stored = self.placement
        differs = []
        if stored:
            for side in ("a", "b"):
                if side in heard and not same_neighbour(stored.get(side, {}), heard[side]):
                    differs.append(side)
        proposal = None
        if "a" in heard and "b" in heard:
            proposal = {"a": self._clean(heard["a"]), "b": self._clean(heard["b"])}
        return {"stored": stored or None, "heard": {s: {**self._clean(n), "age_s": round(time.time() - n["seen"])}
                                                   for s, n in heard.items()},
                "proposal": proposal, "differs": differs,
                "ok": bool(stored) and not differs,
                "text": self.placement_text()}

    def placement_text(self) -> str:
        p = self.placement
        if not p:
            return ""

        def one(n: dict) -> str:
            main = n.get("ip") or n.get("name") or n.get("mac") or "?"
            extra = [x for x in (n.get("name") if n.get("ip") else "", n.get("port")) if x]
            return main + (f" ({', '.join(extra)})" if extra else "")
        return f"between {one(p['a'])} and {one(p['b'])}"

    def confirm_placement(self, body: dict) -> dict:
        """Store the placement: the neighbours heard now ("heard") or typed by hand ("manual")."""
        source = body.get("source") or "heard"
        if source == "heard":
            heard = self.heard_now()
            if "a" not in heard or "b" not in heard:
                missing = [s for s in ("a", "b") if s not in heard]
                raise BoxError("no LLDP neighbour heard on port " + " and ".join(x.upper() for x in missing)
                               + ". Wait a minute, or type the placement by hand.")
            a, b = self._clean(heard["a"]), self._clean(heard["b"])
        elif source == "manual":
            a, b = self._clean(body.get("a") or {}), self._clean(body.get("b") or {})
            for side, n in (("A", a), ("B", b)):
                if not (n["ip"] or n["name"] or n["mac"]):
                    raise BoxError(f"give the IP address or the PROFINET name of the neighbour on port {side}")
        else:
            raise BoxError("source must be heard or manual")
        tap = body.get("tap") or "unknown"
        if tap not in ("after_box", "before_box", "none", "unknown"):
            raise BoxError("tap must be after_box, before_box, none or unknown")
        utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.placement = {"kind": "inline", "a": a, "b": b, "source": source, "tap": tap,
                          "note": str(body.get("note") or "")[:200], "confirmed_utc": utc}
        self._save("placement.json", self.placement)
        return self.placement_view()

    def clear_placement(self) -> dict:
        self.placement = {}
        try:
            os.remove(os.path.join(self.state_dir, "placement.json"))
        except OSError:
            pass
        return self.placement_view()

    def check_placement(self) -> None:
        """Raise unless the placement is confirmed and still matches what the box hears."""
        v = self.placement_view()
        if not v["stored"]:
            raise BoxError("say where the box is connected first (confirm the placement)")
        if v["differs"]:
            sides = " and ".join(f"port {s.upper()}" for s in v["differs"])
            raise BoxError(f"the neighbour on {sides} is not the one in the confirmed placement. "
                           "Has the box been moved? Confirm the placement again.")

    # ------------------------------------------------------------ placement asked by a script
    @staticmethod
    def is_neighbour(want: str, n: dict) -> bool:
        """Is the neighbour n the one a script names by IP address, PROFINET name or MAC?"""
        w = want.strip().lower()
        return bool(w) and w in {str(n.get(k) or "").strip().lower() for k in ("ip", "name", "mac")}

    def place_state(self, want: dict) -> dict:
        """Compare what a script wants with what the box hears now.
        Per side: "ok", "differs" (another neighbour is heard) or "unheard" (nothing heard yet)."""
        heard = self.heard_now()
        sides = {}
        for side in ("a", "b"):
            n = heard.get(side)
            sides[side] = "unheard" if not n else "ok" if self.is_neighbour(want[side], n) else "differs"
        return {"sides": sides, "heard": {s: self._clean(n) for s, n in heard.items()},
                "ok": all(v == "ok" for v in sides.values()),
                "differs": [s for s, v in sides.items() if v == "differs"]}

    def sim_move(self, want: dict) -> None:
        """Simulated box only: pretend the operator moved it, so the page can be tried without hardware."""
        if self.simulate and self.sim_follows_move:
            with self.lock:
                for side in ("a", "b"):
                    w = want[side]
                    ip = w if re.fullmatch(r"[0-9.]+", w) else ""
                    self.heard[side] = {"name": "" if ip else w, "ip": ip, "port": "port-001",
                                        "mac": "", "seen": time.time()}

    def placed_by_script(self, want: dict, state: dict) -> dict:
        """Store the placement after the operator moved the box for a script. A side the box
        heard is stored as heard; a side it did not hear is stored as the script names it."""
        def one(side):
            if state["sides"][side] == "ok":
                return state["heard"][side]
            w = want[side]
            return self._clean({"ip": w} if re.fullmatch(r"[0-9.]+", w) else {"name": w})
        tap = (self.placement or {}).get("tap", "unknown")
        self.placement = {"kind": "inline", "a": one("a"), "b": one("b"), "source": "script", "tap": tap,
                          "verified": state["ok"], "note": "moved for a script step",
                          "confirmed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        self._save("placement.json", self.placement)
        return self.placement

    # ------------------------------------------------------------ probe
    def run_probe(self, count: int = 1000, interval_s: float = 0.001, fault: dict | None = None) -> dict:
        if self.simulate:
            return simulated_probe(count, fault)
        if not self.test_ports:
            raise BoxError("no test ports are set up for the bench loop")
        return probe(self.test_ports[0], self.test_ports[1], count, interval_s)


def simulated_probe(count: int, fault: dict | None) -> dict:
    """What the bench loop would roughly show, for the box without hardware."""
    rnd = random.Random(1)
    got: dict[int, tuple[float, int]] = {}
    order: list[int] = []
    f = fault or {}
    for i in range(count):
        if f.get("fault") == "drop" and rnd.random() * 100 < f.get("level", 0):
            continue
        if f.get("fault") == "gap" and i % 1000 < int(f.get("level", 0)):
            continue
        if f.get("fault") == "break" and 200 <= i < 200 + int(f.get("level", 0)):
            continue
        d = 60e-6 + rnd.random() * 20e-6
        if f.get("fault") == "jitter":
            d += rnd.random() * f.get("level", 0) / 1e6
        got[i] = (d, len(order))
        order.append(i)
    return probe_summary(count, got, order)
