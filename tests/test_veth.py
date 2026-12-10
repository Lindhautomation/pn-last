"""Real sending through a virtual cable (veth pair). Linux and root only (CI uses sudo).

pnlt0 is the load adapter, pnlt1 the far end where we capture."""
import os
import shutil
import multiprocessing as mp
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from pnlast import adapters as A, cli, guards
from pnlast.engine import Engine, Stop, StepLog
from pnlast.scenario import parse
from pnlast.senders import LinuxRawSender

LOAD, FAR = "pnlt0", "pnlt1"
ON_LINUX_ROOT = sys.platform.startswith("linux") and os.geteuid() == 0


def sh(*cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def make_veth():
    if shutil.which("ip"):
        subprocess.run(["ip", "link", "del", LOAD], capture_output=True)
        sh("ip", "link", "add", LOAD, "type", "veth", "peer", "name", FAR)
        sh("ip", "link", "set", LOAD, "up")
        sh("ip", "link", "set", FAR, "up")
        return
    from pyroute2 import IPRoute  # fallback where iproute2 is missing
    ipr = IPRoute()
    for i in ipr.link_lookup(ifname=LOAD):
        ipr.link("del", index=i)
    ipr.link("add", ifname=LOAD, kind="veth", peer=FAR)
    for n in (LOAD, FAR):
        ipr.link("set", index=ipr.link_lookup(ifname=n)[0], state="up")


def del_veth():
    if shutil.which("ip"):
        subprocess.run(["ip", "link", "del", LOAD], capture_output=True)
        return
    from pyroute2 import IPRoute
    ipr = IPRoute()
    for i in ipr.link_lookup(ifname=LOAD):
        ipr.link("del", index=i)


def set_ipv4(addr):
    if shutil.which("ip"):
        sh("ip", "addr", "add", addr, "dev", LOAD)
        return
    from pyroute2 import IPRoute
    ipr = IPRoute()
    a, plen = addr.split("/")
    ipr.addr("add", index=ipr.link_lookup(ifname=LOAD)[0], address=a, prefixlen=int(plen))


def flush_ipv4():
    if shutil.which("ip"):
        subprocess.run(["ip", "addr", "flush", "dev", LOAD], capture_output=True)
        return
    from pyroute2 import IPRoute
    ipr = IPRoute()
    ipr.flush_addr(index=ipr.link_lookup(ifname=LOAD)[0])


def _capture_proc(src: bytes, ready, done, conn):
    """Runs in its own process, like a receiver on another computer (no GIL sharing)."""
    so_timestampns = 35
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3))
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024 * 1024)
    sock.setsockopt(socket.SOL_SOCKET, so_timestampns, 1)
    sock.bind((FAR, 0))
    sock.settimeout(0.1)
    times = []
    ready.set()
    while True:
        try:
            f, anc, _, _ = sock.recvmsg(2048, 64)
        except socket.timeout:
            if done.is_set():
                break
            continue
        if f[6:12] != src:
            continue
        t = None
        for level, typ, data in anc:
            if level == socket.SOL_SOCKET and typ == so_timestampns:
                sec, ns = struct.unpack("qq", data[:16])
                t = sec + ns / 1e9
        times.append(t)
    conn.send(times)
    conn.close()


class Capture:
    def __init__(self, src_mac: bytes):
        self.ready, self.done = mp.Event(), mp.Event()
        self.rx, tx = mp.Pipe(duplex=False)
        self.p = mp.Process(target=_capture_proc, args=(src_mac, self.ready, self.done, tx), daemon=True)
        self.p.start()
        self.ready.wait(5)
        self.times = []

    @property
    def frames(self):
        return self.times

    def close(self):
        time.sleep(0.3)
        self.done.set()
        self.times = self.rx.recv()
        self.p.join(5)


@unittest.skipUnless(ON_LINUX_ROOT, "needs Linux and root (veth)")
class Veth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        make_veth()
        time.sleep(0.5)
        cls.adapter = A.find_adapter(open(f"/sys/class/net/{LOAD}/address").read().strip())
        cls.mac = bytes.fromhex(cls.adapter.mac.replace(":", ""))

    @classmethod
    def tearDownClass(cls):
        del_veth()

    def _run(self, steps, stop=None, max_pct=30):
        sc = parse({"name": "veth", "network": "rigg", "step": steps}, self.mac)
        cap = Capture(self.mac)
        log = StepLog(None)
        stop = stop or Stop()
        with LinuxRawSender(LOAD) as snd:
            res = Engine(sc, snd, log, stop, max_pct).run()
        cap.close()
        return res, cap, log.records

    def test_rate_accuracy(self):
        res, cap, recs = self._run([{"module": "udp", "dst_mac": "00:1b:1b:11:22:33", "dst_ip": "192.168.1.10",
                                     "frame_size": 64, "rate_fps": 2000, "hold_s": 3}])
        self.assertEqual(res, "completed")
        self.assertAlmostEqual(len(cap.frames), 6000, delta=60)   # within 1 %
        dur = cap.times[-1] - cap.times[0]
        self.assertAlmostEqual(dur, 3.0, delta=0.05)
        end = [r for r in recs if r["event"] == "step_end"][0]
        self.assertEqual(end["frames"], len(cap.frames))

    def test_high_rate_report(self):
        """How fast this computer can send small frames (logged, a floor is checked)."""
        res, cap, recs = self._run([{"module": "unknown_unicast", "frame_size": 64, "rate_fps": 20000,
                                     "hold_s": 2}])
        got = len(cap.frames) / 2
        print(f"\n  small-frame rate: {got:.0f} frames/s of 20000 planned "
              f"({got * 68 * 8 / 1e6:.1f} Mbit/s)", file=sys.stderr)
        self.assertGreater(got, 20000 * 0.9)

    def test_peaks_are_short(self):
        res, cap, _ = self._run([{"module": "multicast", "frame_size": 128, "rate_fps": 20000,
                                  "peak": {"burst_ms": 5, "every_s": 0.5}, "hold_s": 2}])
        self.assertAlmostEqual(len(cap.frames), 4 * 100, delta=8)
        bursts, cur = [], [cap.times[0]]
        for t in cap.times[1:]:
            if t - cur[-1] > 0.1:
                bursts.append(cur)
                cur = [t]
            else:
                cur.append(t)
        bursts.append(cur)
        self.assertEqual(len(bursts), 4)
        for b in bursts:
            self.assertLess(b[-1] - b[0], 0.010)
        gaps = [bursts[i + 1][0] - bursts[i][0] for i in range(3)]
        for g in gaps:
            self.assertAlmostEqual(g, 0.5, delta=0.02)

    def test_stop_file_stops_quickly(self):
        stop = Stop()
        log = StepLog(None)
        guards.start(stop, log, keys=False)
        threading.Timer(1.0, guards.request_stop).start()
        t0 = time.perf_counter()
        res, cap, recs = self._run([{"module": "dcp_identify", "rate_fps": 100, "hold_s": 10}], stop=stop)
        self.assertEqual(res, "stopped")
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertEqual(stop.reason, "pnlast stop")
        guards.clear_stop_file()

    def test_adapter_check(self):
        flush_ipv4()
        a = A.find_adapter(self.adapter.mac)
        errs, _ = A.check_adapter(a, [])
        self.assertEqual(errs, [])
        try:
            set_ipv4("10.99.0.1/24")
            a = A.find_adapter(self.adapter.mac)
            errs, _ = A.check_adapter(a, [])
            self.assertTrue(any("has IPv4" in e for e in errs))
            errs, _ = A.check_adapter(a, ["10.99.0.20"], allow_ipv4=True)
            self.assertTrue(any("route to 10.99.0.20" in e for e in errs), errs)
        finally:
            flush_ipv4()

    def test_cli_real_run(self):
        with tempfile.TemporaryDirectory() as d:
            scen = os.path.join(d, "s.toml")
            with open(scen, "w") as f:
                f.write(f'name = "cli"\nnetwork = "rigg"\nadapter = "{self.adapter.mac}"\n'
                        '[[step]]\nmodule = "arp"\ntarget_ip = "192.168.1.1"\nrate_fps = 50\nhold_s = 1\n')
            cap = Capture(self.mac)
            self.assertEqual(cli.main(["run", scen, "--network", "wrong", "--log-dir", d, "--no-keys"]), 2)
            self.assertEqual(cli.main(["run", scen, "--network", "rigg", "--log-dir", d, "--no-keys"]), 0)
            cap.close()
            self.assertAlmostEqual(len(cap.frames), 50, delta=2)


if __name__ == "__main__":
    unittest.main()
