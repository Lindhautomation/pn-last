"""Runtime safety locks: stop key, Ctrl+C, stop file, watchdog ping."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .engine import Stop

STOP_FILE = os.path.join(tempfile.gettempdir(), "pnlast.stop")


def request_stop() -> str:
    with open(STOP_FILE, "w") as f:
        f.write(str(time.time()))
    return STOP_FILE


def clear_stop_file():
    try:
        os.remove(STOP_FILE)
    except FileNotFoundError:
        pass


def install_ctrl_c(stop: Stop):
    def handler(signum, frame):
        stop.set("Ctrl+C")
    signal.signal(signal.SIGINT, handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda s, f: stop.set("SIGTERM"))


def _stop_file_watch(stop: Stop):
    while not stop.wait(0.1):
        if os.path.exists(STOP_FILE):
            stop.set("pnlast stop")
            return


def _key_watch(stop: Stop):
    """Esc (or q) stops. Only when a keyboard is attached to the console."""
    if sys.platform.startswith("win"):
        import msvcrt
        while not stop.wait(0.05):
            while msvcrt.kbhit():
                if msvcrt.getwch() in ("\x1b", "q", "Q"):
                    stop.set("Esc key")
                    return
        return
    if not sys.stdin.isatty():
        return
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while not stop.is_set():
            r, _, _ = select.select([fd], [], [], 0.05)
            if r and os.read(fd, 1) in (b"\x1b", b"q", b"Q"):
                stop.set("Esc key")
                return
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def ping_once(ip: str) -> bool:
    if sys.platform.startswith("win"):
        cmd = ["ping", "-n", "1", "-w", "1000", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _watchdog(stop: Stop, ip: str, misses: int, log, ping=ping_once, interval: float = 1.0):
    missed = 0
    while not stop.wait(interval):
        if ping(ip):
            missed = 0
        else:
            missed += 1
            log.write("watchdog_miss", ip=ip, missed=missed)
            if missed >= misses:
                stop.set(f"watchdog: {ip} missed {missed} pings in a row")
                return


def start(stop: Stop, log, watchdog_ip: str | None = None, misses: int = 3, keys: bool = True) -> list[threading.Thread]:
    clear_stop_file()
    threads = [threading.Thread(target=_stop_file_watch, args=(stop,), daemon=True)]
    if keys:
        threads.append(threading.Thread(target=_key_watch, args=(stop,), daemon=True))
    if watchdog_ip:
        threads.append(threading.Thread(target=_watchdog, args=(stop, watchdog_ip, misses, log), daemon=True))
    for t in threads:
        t.start()
    return threads
