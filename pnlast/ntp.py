"""Minimal SNTP query: clock offset of this computer against an NTP server, so the
step log can be lined up with the analyzer's log on another computer."""
from __future__ import annotations

import socket
import struct
import time

NTP_DELTA = 2208988800


def offset(server: str, timeout: float = 2.0) -> dict:
    """Return {"server", "offset_s", "delay_s"} or {"server", "error"}."""
    pkt = b"\x23" + 47 * b"\x00"  # LI=0, VN=4, mode=3 (client)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            t1 = time.time()
            s.sendto(pkt, (server, 123))
            data, _ = s.recvfrom(48)
            t4 = time.time()
    except OSError as e:
        return {"server": server, "error": str(e)}
    if len(data) < 48:
        return {"server": server, "error": "short reply"}

    def ts(off):
        sec, frac = struct.unpack("!II", data[off:off + 8])
        return sec - NTP_DELTA + frac / 2**32

    t2, t3 = ts(32), ts(40)
    return {"server": server, "offset_s": round(((t2 - t1) + (t3 - t4)) / 2, 4),
            "delay_s": round((t4 - t1) - (t3 - t2), 4)}
