"""Senders: where the frames go. Linux raw socket, Npcap on Windows, a pcap file for
--dry-run, or memory for tests."""
from __future__ import annotations

import ctypes
import os
import socket
import struct
import sys


class Sender:
    virtual = False   # True: no real network, the engine uses a virtual clock

    def send(self, frame: bytes, t: float) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class MemorySender(Sender):
    virtual = True

    def __init__(self):
        self.frames: list[tuple[float, bytes]] = []

    def send(self, frame, t):
        self.frames.append((t, frame))


class PcapFileSender(Sender):
    """--dry-run: write every frame with its planned time to a .pcap file (open it in Wireshark)."""
    virtual = True

    def __init__(self, path: str):
        self.f = open(path, "wb")
        self.f.write(struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 65535, 1))  # nanosecond pcap, Ethernet
        self.count = 0

    def send(self, frame, t):
        sec = int(t)
        ns = int(round((t - sec) * 1e9))
        if ns >= 1_000_000_000:
            sec, ns = sec + 1, ns - 1_000_000_000
        self.f.write(struct.pack("<IIII", sec, ns, len(frame), len(frame)) + frame)
        self.count += 1

    def close(self):
        if not self.f.closed:
            self.f.close()


class LinuxRawSender(Sender):
    def __init__(self, ifname: str):
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
        self.sock.bind((ifname, 0))

    def send(self, frame, t):
        while True:
            try:
                self.sock.send(frame)
                return
            except BlockingIOError:   # queue full for a moment: retry
                continue
            except OSError as e:
                if e.errno == 105:   # ENOBUFS: driver queue full, retry
                    continue
                raise

    def close(self):
        self.sock.close()


class NpcapSender(Sender):
    """Windows: send through Npcap (wpcap.dll). Npcap must be installed."""

    def __init__(self, pcap_name: str):
        npcap_dir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "Npcap")
        if os.path.isdir(npcap_dir):
            os.add_dll_directory(npcap_dir)
        try:
            self.lib = ctypes.CDLL("wpcap.dll")
        except OSError as e:
            raise RuntimeError("Npcap not found (wpcap.dll). Install Npcap from npcap.com") from e
        self.lib.pcap_open_live.restype = ctypes.c_void_p
        self.lib.pcap_open_live.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_char_p]
        self.lib.pcap_sendpacket.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        self.lib.pcap_geterr.restype = ctypes.c_char_p
        self.lib.pcap_geterr.argtypes = [ctypes.c_void_p]
        self.lib.pcap_close.argtypes = [ctypes.c_void_p]
        err = ctypes.create_string_buffer(256)
        self.h = self.lib.pcap_open_live(pcap_name.encode(), 65536, 0, 1, err)
        if not self.h:
            raise RuntimeError(f"Npcap could not open {pcap_name}: {err.value.decode(errors='replace')}")
        try:  # 1 ms timer resolution for the pacing loop
            ctypes.windll.winmm.timeBeginPeriod(1)
            self._timer = True
        except Exception:
            self._timer = False

    def send(self, frame, t):
        if self.lib.pcap_sendpacket(self.h, frame, len(frame)) != 0:
            raise RuntimeError("Npcap send failed: " + (self.lib.pcap_geterr(self.h) or b"").decode(errors="replace"))

    def close(self):
        if self.h:
            self.lib.pcap_close(self.h)
            self.h = None
        if self._timer:
            ctypes.windll.winmm.timeEndPeriod(1)
            self._timer = False


def open_sender(adapter) -> Sender:
    if sys.platform.startswith("win"):
        return NpcapSender(adapter.pcap_name)
    return LinuxRawSender(adapter.name)


class NullSender(Sender):
    """--simulate: real timing, but the frames go nowhere (UI work and tests without a network)."""

    def send(self, frame, t):
        pass
