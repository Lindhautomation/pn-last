"""Network adapters: list them, find the one the OS uses for an address, and run the
adapter check (no IPv4 on the load adapter, not the analyzer's route)."""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import struct
import subprocess
import sys
from dataclasses import dataclass, field

from . import frames as F

IS_WINDOWS = sys.platform.startswith("win")


@dataclass
class Adapter:
    name: str               # OS name (eth0 / "Ethernet 2")
    mac: str                # aa:bb:cc:dd:ee:ff
    description: str = ""
    ipv4: list[str] = field(default_factory=list)
    up: bool = True
    speed_mbit: int | None = None
    pcap_name: str = ""     # Windows: \Device\NPF_{GUID}
    index: int | None = None

    @property
    def real_ipv4(self) -> list[str]:
        return [a for a in self.ipv4 if not ipaddress.IPv4Address(a).is_link_local]


# ---------------------------------------------------------------- Linux

def _linux_ipv4(ifname: str) -> list[str]:
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show", "dev", ifname],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            data = json.loads(out.stdout or "[]")
            return [a["local"] for d in data for a in d.get("addr_info", []) if a.get("family") == "inet"]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:  # fallback without iproute2: primary address only
        import fcntl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            res = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", ifname.encode()[:15]))
            return [socket.inet_ntoa(res[20:24])]
        finally:
            s.close()
    except OSError:
        return []


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _linux_adapters() -> list[Adapter]:
    out = []
    base = "/sys/class/net"
    for name in sorted(os.listdir(base)):
        if name == "lo":
            continue
        mac = _read(f"{base}/{name}/address")
        if not mac or mac == "00:00:00:00:00:00":
            continue
        speed = _read(f"{base}/{name}/speed")
        out.append(Adapter(name, mac.lower(), _read(f"{base}/{name}/device/uevent").split("\n")[0][7:],
                           _linux_ipv4(name), _read(f"{base}/{name}/operstate") in ("up", "unknown"),
                           int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                           name))
    return out


def _linux_route_dev(dest: str) -> str | None:
    try:
        out = subprocess.run(["ip", "-j", "route", "get", dest], capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            data = json.loads(out.stdout or "[]")
            if data:
                return data[0].get("dev")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # fallback: longest prefix match in /proc/net/route
    best, best_len = None, -1
    d = int(ipaddress.IPv4Address(dest))
    for line in _read("/proc/net/route").splitlines()[1:]:
        p = line.split()
        if len(p) < 8:
            continue
        net = socket.ntohl(int(p[1], 16))
        mask = socket.ntohl(int(p[7], 16))
        if d & mask == net & mask:
            plen = bin(mask).count("1")
            if plen > best_len:
                best, best_len = p[0], plen
    return best


# ---------------------------------------------------------------- Windows

def _ps(cmd: str):
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0 or not out.stdout.strip():
        return []
    data = json.loads(out.stdout)
    return data if isinstance(data, list) else [data]


def _windows_adapters() -> list[Adapter]:
    nics = _ps("Get-NetAdapter | Select-Object Name,InterfaceDescription,MacAddress,InterfaceGuid,"
               "Status,LinkSpeed,ifIndex | ConvertTo-Json")
    ips = _ps("Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
              "Select-Object InterfaceIndex,IPAddress | ConvertTo-Json")
    by_idx: dict[int, list[str]] = {}
    for a in ips:
        by_idx.setdefault(a.get("InterfaceIndex"), []).append(a.get("IPAddress"))
    out = []
    for n in nics:
        speed = None
        ls = str(n.get("LinkSpeed") or "")
        try:
            num, unit = ls.split()
            speed = int(float(num) * {"Gbps": 1000, "Mbps": 1, "Kbps": 0.001}.get(unit, 0)) or None
        except ValueError:
            pass
        out.append(Adapter(n.get("Name", ""), (n.get("MacAddress") or "").replace("-", ":").lower(),
                           n.get("InterfaceDescription", ""), by_idx.get(n.get("ifIndex"), []),
                           n.get("Status") == "Up", speed,
                           "\\Device\\NPF_" + str(n.get("InterfaceGuid", "")), n.get("ifIndex")))
    return out


def _windows_route_dev(dest: str) -> str | None:
    r = _ps(f"Find-NetRoute -RemoteIPAddress {ipaddress.IPv4Address(dest)} -ErrorAction SilentlyContinue | "
            "Select-Object -First 1 InterfaceAlias | ConvertTo-Json")
    return r[0].get("InterfaceAlias") if r else None


# ---------------------------------------------------------------- common

def list_adapters() -> list[Adapter]:
    return _windows_adapters() if IS_WINDOWS else _linux_adapters()


def route_adapter(dest: str) -> str | None:
    """Name of the adapter the OS would use to reach dest."""
    return _windows_route_dev(dest) if IS_WINDOWS else _linux_route_dev(dest)


def find_adapter(mac: str, adapters: list[Adapter] | None = None) -> Adapter:
    want = F.mac_str(F.mac(mac))
    for a in adapters if adapters is not None else list_adapters():
        if a.mac == want:
            return a
    raise LookupError(f"no adapter with MAC {want}. Run 'pnlast adapters' to see them.")


def check_adapter(a: Adapter, protect_ips: list[str], allow_ipv4: bool = False,
                  route_of=route_adapter) -> tuple[list[str], list[str]]:
    """Return (errors, warnings). Errors stop the run."""
    errs, warns = [], []
    if not a.up:
        errs.append(f"adapter {a.name} has no link")
    if a.real_ipv4 and not allow_ipv4:
        errs.append(f"adapter {a.name} has IPv4 {', '.join(a.real_ipv4)}. Unbind IPv4 on the load adapter "
                    "(or use --allow-ipv4), otherwise Windows may route the analyzer's traffic through it")
    elif a.ipv4 and not a.real_ipv4:
        warns.append(f"adapter {a.name} has only a link-local address ({', '.join(a.ipv4)}); "
                     "unbinding IPv4 is cleaner")
    for ipaddr in protect_ips:
        dev = route_of(ipaddr)
        if dev and dev == a.name:
            errs.append(f"the route to {ipaddr} (INspektor/analyzer) goes through the load adapter {a.name}")
    if a.speed_mbit and a.speed_mbit > 100:
        warns.append(f"{a.name} links at {a.speed_mbit} Mbit/s. Load % in PN-Last is of the scenario's "
                     "reference link, not of this card")
    return errs, warns
