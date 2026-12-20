"""Reading and writing the small tables ("maps") of the frame gap filter in the kernel.

`tc` loads the filter (pnlast/bpf/gap.o) and pins its maps as files under /sys/fs/bpf.
This module opens such a file and reads or writes one entry with the bpf() system call.
Linux only, needs root. No other program on the box is needed.
"""
from __future__ import annotations

import ctypes
import os
import platform
import struct

_NR = {"x86_64": 321, "aarch64": 280}
_MAP_LOOKUP, _MAP_UPDATE, _OBJ_GET = 1, 2, 7
PIN_ROOTS = ("/sys/fs/bpf/tc/globals", "/sys/fs/bpf")


def _bpf(cmd: int, attr: bytes) -> int:
    nr = _NR.get(platform.machine())
    if nr is None:
        raise OSError(f"no bpf() number known for {platform.machine()}")
    libc = ctypes.CDLL(None, use_errno=True)
    buf = ctypes.create_string_buffer(attr, max(len(attr), 128))
    r = libc.syscall(nr, cmd, buf, len(buf))
    if r < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return r


def find(name: str) -> str:
    """Path of a pinned map. tc versions put them in slightly different places."""
    for root in PIN_ROOTS:
        p = os.path.join(root, name)
        if os.path.exists(p):
            return p
    for d, _dirs, files in os.walk("/sys/fs/bpf"):
        if name in files:
            return os.path.join(d, name)
    raise OSError(f"the map {name} is not there: the frame gap filter is not loaded")


class Map:
    def __init__(self, name: str):
        self.path = find(name)
        p = ctypes.create_string_buffer(self.path.encode() + b"\0")
        self._keep = p
        self.fd = _bpf(_OBJ_GET, struct.pack("QII", ctypes.addressof(p), 0, 0))

    def update(self, key: bytes, value: bytes) -> None:
        k, v = ctypes.create_string_buffer(key, len(key)), ctypes.create_string_buffer(value, len(value))
        _bpf(_MAP_UPDATE, struct.pack("IIQQQ", self.fd, 0, ctypes.addressof(k), ctypes.addressof(v), 0))

    def lookup(self, key: bytes, size: int) -> bytes:
        k, v = ctypes.create_string_buffer(key, len(key)), ctypes.create_string_buffer(size)
        _bpf(_MAP_LOOKUP, struct.pack("IIQQQ", self.fd, 0, ctypes.addressof(k), ctypes.addressof(v), 0))
        return v.raw

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def unpin(*names: str) -> None:
    for n in names:
        try:
            os.unlink(find(n))
        except OSError:
            pass
