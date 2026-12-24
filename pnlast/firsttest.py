"""First-day tests of the box, started one by one from the web page (Hälsa).

They use the bench loop: a patch cable from the test sender port to port A and one from
port B to the test receiver port. Numbered probe frames go through the bridge, with and
without a disturbance, and the result is a yes or no that is saved on the box.
Never run them with the box connected to a PROFINET network: the disturbance tests
disturb the bridged link for a few seconds.
"""
from __future__ import annotations

import socket
import threading
import time

from .box import (Box, BoxError, ETH_P_LLDP, PACKET_OUTGOING, PROBE_SRC, filtered_socket, lldp_frame,
                  parse_lldp)
from .disturb import Disturber

# id -> (title, what a yes means)
TESTS = {
    "bridge": ("Bridge and ports", "Both ports are in the bridge with link, no address, LLDP passes."),
    "transparent": ("Transparent", "2000 probe frames pass the box, none lost, none out of order."),
    "lldp": ("LLDP passes", "An LLDP frame sent into port A comes out of port B."),
    "netem": ("Disturbance function", "The Linux function used for the disturbances is installed."),
    "drop": ("Deleted frames 10 %", "With 10 % set, between 7 and 13 % of the probe frames are lost."),
    "break": ("Silent break 200 ms", "One break of 200 ms deletes 150 to 300 probe frames in a row."),
    "jitter": ("Jitter 2000 µs", "99 of 100 frames are delayed 800 to 3500 µs more than the fastest, nothing out of order, nothing lost after the start (a frame lost at the moment of the start is shown as lost_at_start)."),
    "gapfilter": ("Frame gap function", "The kernel filter for exact frame gaps can be loaded."),
    "gap": ("Frame gaps 3 in a row", "Once a second exactly 3 probe frames in a row are deleted, nothing else."),
}
NOT_BUILT = {
    "shield": "Shield current from the injector clamp (control is built, the injector comes in step 3)",
    "error_frames": "Frames with a wrong checksum (needs the driver change, decided after this day)",
    "link_down": "Real link down and speed change",
}
NEEDS_LOOP = {"transparent", "lldp", "drop", "break", "jitter", "gap"}


class FirstTests:
    def __init__(self, box: Box, dist: Disturber):
        self.box, self.dist = box, dist
        self.results: dict = box._load("firsttests.json") or {}
        self.running: str | None = None
        self.thread: threading.Thread | None = None
        self.abort = threading.Event()
        self.lock = threading.Lock()

    def view(self) -> dict:
        return {"tests": [{"id": k, "title": t, "pass_when": w, "needs_loop": k in NEEDS_LOOP,
                           **self.results.get(k, {})} for k, (t, w) in TESTS.items()],
                "not_built": NOT_BUILT, "running": self.running,
                "loop": "Patch cable from the test sender port to port A, and from port B to the test "
                        "receiver port. Nothing else connected."}

    def start(self, test: str, confirm_bench: bool) -> dict:
        if test not in TESTS:
            raise BoxError("unknown test")
        with self.lock:
            if self.running:
                raise BoxError(f"the test '{TESTS[self.running][0]}' is still running")
            if self.dist.running:
                raise BoxError("a disturbance is running: stop it first")
            if test in NEEDS_LOOP:
                if not self.box.simulate and not self.box.test_ports:
                    raise BoxError("no test ports are set up for the bench loop")
                if not confirm_bench:
                    raise BoxError("confirm that the box is on the bench loop and not in a PROFINET network")
            self.abort.clear()
            self.running = test
            self.thread = threading.Thread(target=self._run, args=(test,), daemon=True)
            self.thread.start()
        return {"ok": True}

    def request_stop(self) -> bool:
        if self.running:
            self.abort.set()
            self.dist.request_stop("Stop during a first-day test")
            return True
        return False

    def _run(self, test: str) -> None:
        try:
            ok, detail = getattr(self, "_t_" + test)()
            if self.abort.is_set():
                ok, detail = None, {"note": "stopped before the test was finished"}
        except Exception as e:
            ok, detail = False, {"error": str(e)}
        finally:
            self.dist.request_stop("test ended")
            self.dist.join(3)
        self.results[test] = {"ok": ok, "detail": detail,
                              "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              "simulate": self.box.simulate}
        self.box._save("firsttests.json", self.results)
        self.running = None

    # ------------------------------------------------------------ the tests
    def _probe(self, fault: dict | None = None, count: int = 2000) -> dict:
        if self.box.simulate:
            return self.box.run_probe(count, fault=fault)
        from .box import probe
        return probe(self.box.test_ports[0], self.box.test_ports[1], count, 0.001, stop=self.abort)

    def _t_bridge(self):
        st = self.box.status()
        return not st["problems"], {"problems": st["problems"],
                                    "ports": {s: {k: p[k] for k in ("name", "link", "speed_mbit", "duplex")}
                                              for s, p in st["ports"].items()}}

    def _t_transparent(self):
        r = self._probe()
        return r["sent"] > 0 and r["lost"] == 0 and r["out_of_order"] == 0, r

    def _t_lldp(self):
        if self.box.simulate:
            return True, {"note": "simulated"}
        tx_if, rx_if = self.box.test_ports
        rx = filtered_socket(rx_if, ETH_P_LLDP)
        rx.settimeout(0.2)
        tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
        tx.bind((tx_if, 0))
        try:
            got = None
            end = time.monotonic() + 3
            tx.send(lldp_frame(PROBE_SRC, "chaosbox-test", "port-001"))
            while time.monotonic() < end and not got:
                try:
                    data, addr = rx.recvfrom(2048)
                except socket.timeout:
                    continue
                n = parse_lldp(data)
                if addr[2] != PACKET_OUTGOING and n and n["name"] == "chaosbox-test":
                    got = n
            heard = self.box.heard_now().get("a", {})
            return bool(got), {"came_out_of_port_b": bool(got),
                               "box_heard_it_on_port_a": heard.get("name") == "chaosbox-test"}
        finally:
            tx.close()
            rx.close()

    def _t_netem(self):
        return self.dist.netem_ok, {"problem": self.dist.netem_problem}

    def _with_fault(self, fault: dict, delay_s: float = 0.0, count: int = 2000):
        fault = {"direction": "both", "time_s": 30, **fault}
        if delay_s:
            threading.Timer(delay_s, lambda: self.dist.start(dict(fault), check_placement=False)).start()
        else:
            self.dist.start(dict(fault), check_placement=False)
        r = self._probe(fault, count)
        self.dist.request_stop("test ended")
        self.dist.join(3)
        return r

    def _t_drop(self):
        r = self._with_fault({"fault": "drop", "level": 10})
        return 7 <= r["lost_pct"] <= 13, r

    def _t_break(self):
        r = self._with_fault({"fault": "break", "level": 200, "every_s": 0}, delay_s=0.0 if self.box.simulate else 0.5)
        return 150 <= r["longest_gap"] <= 300 and r["lost"] - r["longest_gap"] <= 5, r

    def _t_jitter(self):
        r = self._with_fault({"fault": "jitter", "level": 2000})
        # Judged on 99 of 100 frames: one frame that the computer itself held back for some milliseconds
        # (seen once on a test machine: 6 ms on one frame of 2000) is not the disturbance. The largest
        # delay is still shown.
        r["spread_p99_us"] = r.get("delay_p99_us", 0) - r.get("delay_min_us", 0)
        # Putting the delay function on a port while traffic passes can cost a frame at that moment (seen on
        # a test machine: frame 3 of 2000). It is counted on its own and shown, and the disturbance itself
        # is judged on everything after its start.
        r["lost_at_start"] = sum(n for at, n in r["gap_at"] if at < 50)
        return (r["lost"] - r["lost_at_start"] == 0 and r["lost_at_start"] <= 2 and r["out_of_order"] == 0
                and 800 <= r["spread_p99_us"] <= 3500), r

    def _t_gapfilter(self):
        return self.dist.gap_ok, {"problem": self.dist.gap_problem}

    def _t_gap(self):
        # 3500 frames, one a millisecond: the events come at about 0, 1, 2 and 3 s, so none falls on the end of the run
        r = self._with_fault({"fault": "gap", "level": 3, "every_s": 1}, count=3500)
        counted = self.dist.last.get("counted") or {}
        if "deleted" in counted:    # what the filter itself says it deleted, against what the probe misses
            r["filter_deleted"] = counted["deleted"]
        # A gap that the end of the run cut short (the event came on the last frames) is not a fault of the
        # filter: it is judged on the gaps that lie wholly inside the run.
        whole = [n for at, n in r["gap_at"] if at + n < r["sent"]]
        return bool(whole) and set(whole) == {3} and 3 <= r["gaps"] <= 5 and r["out_of_order"] == 0, r
