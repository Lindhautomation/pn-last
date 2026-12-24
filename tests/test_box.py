"""The inline part: LLDP, placement, disturbances and first-day tests.

The first classes need no hardware (simulated box). The last one builds a real bridge on
virtual cables and needs Linux and root (CI uses sudo); the disturbance cases in it also
need the netem function and are skipped where it is missing."""
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from pnlast import box as B
from pnlast.box import Box, BoxError
from pnlast.disturb import Disturber, Tc, check_request, describe
from pnlast.firsttest import FirstTests
from pnlast.server import Controller, make_server

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ON_LINUX_ROOT = sys.platform.startswith("linux") and os.geteuid() == 0
TOKEN = "t0k3n"


class Lldp(unittest.TestCase):
    def test_profinet_frame(self):
        n = B.parse_lldp(B.lldp_frame(bytes.fromhex("286336000010"), "et200sp", "port-001", "192.168.1.10"))
        self.assertEqual((n["name"], n["port"], n["ip"], n["mac"]),
                         ("et200sp", "port-001", "192.168.1.10", "28:63:36:00:00:10"))

    def test_not_lldp(self):
        self.assertIsNone(B.parse_lldp(b"\x00" * 60))

    def test_name_as_chassis(self):   # port id without the name, name in the chassis id
        def tlv(t, v):
            return ((t << 9) | len(v)).to_bytes(2, "big") + v
        f = B.LLDP_MAC + bytes(6) + b"\x88\xcc" + tlv(1, b"\x07plc-1") + tlv(2, b"\x07port-002") + tlv(0, b"")
        n = B.parse_lldp(f)
        self.assertEqual((n["name"], n["port"]), ("plc-1", "port-002"))

    def test_same_neighbour(self):
        self.assertTrue(B.same_neighbour({"name": "ET200SP"}, {"name": "et200sp", "mac": "x"}))
        self.assertFalse(B.same_neighbour({"name": "a"}, {"name": "b"}))
        self.assertFalse(B.same_neighbour({"name": "", "mac": "aa"}, {"name": "b", "mac": "bb"}))
        self.assertTrue(B.same_neighbour({"ip": "192.168.1.5"}, {"name": "b", "mac": "bb"}))   # typed IP only

    def test_probe_summary(self):
        got = {i: (0.0001, i) for i in range(10) if i not in (3, 4, 5, 8)}
        r = B.probe_summary(10, got, [0, 1, 2, 6, 7, 9])
        self.assertEqual((r["lost"], r["longest_gap"], r["out_of_order"]), (4, 3, 0))


class Requests(unittest.TestCase):
    def test_limits(self):
        ok = check_request({"fault": "break", "level": 200, "every_s": 10, "time_s": 60})
        self.assertIn("silent break of 200 ms every 10 s", describe(ok))
        for bad in ({"fault": "x", "level": 1}, {"fault": "drop", "level": 0}, {"fault": "drop", "level": 101},
                    {"fault": "drop", "level": 1, "time_s": 901}, {"fault": "jitter", "level": 60000},
                    {"fault": "break", "level": 500, "every_s": 0.5}, {"fault": "break", "level": 100, "every_s": 0.1},
                    {"fault": "drop", "level": 1, "direction": "up"}, {"fault": "drop", "level": "a"}):
            with self.assertRaises(BoxError, msg=str(bad)):
                check_request(bad)


class SimulatedBox(unittest.TestCase):
    """The whole flow through the REST API with a box without hardware."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = Box("portA", "portB", os.path.join(self.tmp.name, "state"), simulate=True)
        self.ctl = Controller(None, os.path.join(HERE, "scenarios"), self.tmp.name, [], simulate=True, deadman_s=1.5,
                              box=self.box)
        self.srv = make_server(self.ctl, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.ctl.stop_all("test end")
        self.ctl.dist.join(5)
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None, token=TOKEN):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-PNLast-Token": token or ""})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(self, fn, timeout=6):
        t = time.time()
        while time.time() - t < timeout:
            if fn():
                return True
            time.sleep(0.05)
        return False

    def test_placement_then_disturb(self):
        drop = {"fault": "drop", "level": 5, "time_s": 30}
        code, j = self.call("/api/disturb", drop)
        self.assertEqual(code, 400)
        self.assertIn("where the box is connected", j["error"])
        code, j = self.call("/api/placement", {"source": "heard", "tap": "after_box"}, token="wrong")
        self.assertEqual(code, 401)
        code, j = self.call("/api/placement", {"source": "heard", "tap": "after_box"})
        self.assertEqual(code, 200)
        self.assertEqual(j["placement"]["text"],
                         "between 192.168.1.3 (plc-1, port-002) and 192.168.1.10 (et200sp, port-001)")
        # survives a restart of the program
        self.assertEqual(Box("portA", "portB", self.box.state_dir, simulate=True).placement["b"]["name"], "et200sp")

        code, j = self.call("/api/disturb", drop)
        self.assertEqual(code, 200, j)
        self.wait(lambda: len(self.ctl.dist.tc.active) == 2)
        self.assertEqual(self.ctl.dist.tc.active, {"portA": ["loss", "5%"], "portB": ["loss", "5%"]})
        _, st = self.call("/api/status")
        self.assertTrue(st["box"]["disturbing"])
        self.assertEqual(self.call("/api/disturb", drop)[0], 400)            # one at a time
        code, j = self.call("/api/stop", {}, token="")                        # stop needs no token
        self.assertTrue(j["what"]["disturbance"])
        self.assertTrue(self.wait(lambda: not self.ctl.dist.running))
        self.assertEqual(self.ctl.dist.tc.active, {})
        self.assertEqual(self.ctl.dist.last["result"], "stopped")
        logs = [l["name"] for l in self.call("/api/logs")[1]["logs"]]
        self.assertTrue(any("storning-drop" in n for n in logs), logs)
        with open(os.path.join(self.tmp.name, [n for n in logs if "storning" in n][0]), encoding="utf-8") as f:
            events = [json.loads(x) for x in f]
        self.assertEqual([e["event"] for e in events], ["tool", "placement", "disturb_start", "disturb_stop"])
        self.assertEqual(events[1]["a"]["ip"], "192.168.1.3")

    def test_direction(self):
        self.call("/api/placement", {"source": "heard"})
        self.call("/api/disturb", {"fault": "jitter", "level": 500, "time_s": 30, "direction": "to_devices"})
        # the disturbance is put on by its own thread, a moment after the answer
        self.wait(lambda: bool(self.ctl.dist.tc.active))
        self.assertEqual(self.ctl.dist.tc.active, {"portB": ["slot", "25us", "500us"]})

    def test_moved_box_is_refused(self):
        self.call("/api/placement", {"source": "heard"})
        self.box.heard["b"]["name"] = "another-device"
        code, j = self.call("/api/disturb", {"fault": "drop", "level": 5})
        self.assertEqual(code, 400)
        self.assertIn("port B", j["error"])
        self.assertEqual(self.call("/api/box")[1]["placement"]["differs"], ["b"])

    def test_manual_placement(self):
        code, j = self.call("/api/placement", {"source": "manual", "a": {"ip": "192.168.1.5"}, "b": {}})
        self.assertEqual(code, 400)
        code, j = self.call("/api/placement", {"source": "manual", "a": {"ip": "192.168.1.3"},
                                               "b": {"ip": "192.168.1.10"}})
        self.assertEqual(j["placement"]["text"], "between 192.168.1.3 and 192.168.1.10")
        self.assertTrue(j["placement"]["ok"])
        # typed 192.168.1.5, but the box hears 192.168.1.3 on port A: shown as a difference
        code, j = self.call("/api/placement", {"source": "manual", "a": {"ip": "192.168.1.5"},
                                               "b": {"ip": "192.168.1.10"}})
        self.assertEqual(j["placement"]["differs"], ["a"])
        self.assertFalse(self.call("/api/placement", {"action": "clear"})[1]["placement"]["ok"])

    def test_deadman_and_time_limit(self):
        self.call("/api/placement", {"source": "heard"})
        self.call("/api/disturb", {"fault": "break", "level": 100, "every_s": 0.3, "time_s": 30})
        self.assertTrue(self.wait(lambda: not self.ctl.dist.running, 5))      # no heartbeat: ends by itself
        self.assertIn("dead-man", self.ctl.dist.last["reason"])
        self.assertGreaterEqual(self.ctl.dist.last["breaks"], 2)
        self.assertEqual(self.ctl.dist.tc.active, {})
        self.call("/api/disturb", {"fault": "drop", "level": 1, "time_s": 1})
        self.assertTrue(self.wait(lambda: not self.ctl.dist.running, 3))
        self.assertEqual(self.ctl.dist.last["result"], "completed")

    def test_disturbance_steps_in_a_scenario(self):
        text = ('name = "Stegtest"\nnetwork = "rigg"\n'
                '[[step]]\nname = "tappar"\nhold_s = 1\ndisturb = { fault = "drop", level = 2 }\n'
                'expect = [{ rule = "luckor", severity = "varning" }]\ncheck_before_end_s = 0\n'
                '[[step]]\nmodule = "pause"\nhold_s = 1\n'
                '[[step]]\nname = "avbrott"\nhold_s = 1\n'
                'disturb = { fault = "break", level = 100, every_s = 0.4, direction = "to_plc" }\n')
        code, j = self.call("/api/validate", {"text": text})
        self.assertTrue(j["ok"], j)
        self.assertIn("2 % of the frames deleted at random, both directions", "\n".join(j["plan"]))
        code, j = self.call("/api/run", {"text": text, "network": "rigg"})
        self.assertEqual(code, 400)                                   # placement first
        self.assertIn("where the box is connected", j["error"])
        self.call("/api/placement", {"source": "heard"})
        code, j = self.call("/api/run", {"text": text, "network": "rigg"})
        self.assertEqual(code, 200, j)
        seen = []
        end = time.time() + 8
        while time.time() < end and self.ctl.state != "idle":
            self.call("/api/heartbeat", {})
            if self.ctl.dist.tc.active and dict(self.ctl.dist.tc.active) not in seen:
                seen.append(dict(self.ctl.dist.tc.active))
            time.sleep(0.03)
        self.assertEqual(self.ctl.last["result"], "completed", self.ctl.last)
        self.assertEqual(seen, [{"portA": ["loss", "2%"], "portB": ["loss", "2%"]}, {"portA": ["loss", "100%"]}])
        self.assertEqual(self.ctl.dist.tc.active, {})
        base = self.ctl.last["base"]
        with open(os.path.join(self.tmp.name, base + ".jsonl"), encoding="utf-8") as f:
            ev = [json.loads(x) for x in f]
        kinds = [e["event"] for e in ev]
        self.assertEqual(kinds.count("disturb_start"), 2)
        self.assertEqual(kinds.count("disturb_stop"), 2)
        self.assertIn("placement", kinds)
        self.assertGreaterEqual(kinds.count("break_on"), 2)
        self.assertEqual([e["step"] for e in ev if e["event"] == "disturb_start"], [1, 3])
        with open(os.path.join(self.tmp.name, base + ".facit.json"), encoding="utf-8") as f:
            fac = json.load(f)
        self.assertIn("2 % of the frames deleted at random", fac["kontroller"][0]["text"])
        # a wrong disturbance is refused when the file is read
        code, j = self.call("/api/validate", {"text": text.replace("level = 2 ", "level = 200 ")})
        self.assertFalse(j["ok"])
        self.assertIn("at most 100", j["errors"][0])

    def test_frame_gaps_and_shield_current(self):
        self.call("/api/placement", {"a": {"ip": "192.168.1.5"}, "b": {"ip": "192.168.1.10"}})
        # frames in a row, times per hour: the values the analyzer counts
        code, j = self.call("/api/disturb", {"fault": "gap", "level": 2, "per_hour": 3600, "time_s": 3})
        self.assertTrue(j.get("ok"), j)
        self.assertIn("2 frames in a row", j["text"])
        self.assertIn("3600 times per hour", j["text"])
        self.assertTrue(self.wait(lambda: self.ctl.dist.current.get("breaks", 0) >= 2))
        self.call("/api/stop", {})
        self.assertTrue(self.wait(lambda: not self.ctl.dist.running))
        code, j = self.call("/api/disturb", {"fault": "gap", "level": 2.5, "time_s": 3})
        self.assertIn("whole number", j["error"])
        code, j = self.call("/api/disturb", {"fault": "gap", "level": 11, "time_s": 3})
        self.assertIn("at most 10", j["error"])
        # the marks on the knobs come from the analyzer's limits
        d = self.call("/api/box")[1]["disturb"]
        self.assertEqual([m[0] for m in d["marks"]["gap"]["level"]], [1, 2, 3])
        self.assertEqual([m[0] for m in d["marks"]["shield"]["level"]], [30, 100])
        self.assertTrue(d["clamp"]["connected"])        # the simulated injector
        # shield current: the level is reached by a ramp and held, the relay opens at stop
        code, j = self.call("/api/disturb", {"fault": "shield", "level": 40, "time_s": 20})
        self.assertTrue(j.get("ok"), j)
        clamp = self.ctl.dist.clamp
        self.assertTrue(self.wait(lambda: self.ctl.beat() or abs(clamp.measured_ma - 40) < 4, 10), (clamp.status(), self.ctl.dist.last))
        self.assertTrue(clamp.backend.relay_closed)
        self.assertLessEqual(clamp.measured_ma, 40 * 1.3)
        self.call("/api/stop", {})
        self.assertTrue(self.wait(lambda: not self.ctl.dist.running))
        self.assertFalse(clamp.backend.relay_closed)
        self.assertEqual(clamp.backend.drive, 0.0)
        # open circuit: full drive without current ends with a hard stop and a plain reason
        clamp.backend.open_circuit = True
        self.call("/api/disturb", {"fault": "shield", "level": 40, "time_s": 60})
        self.assertTrue(self.wait(lambda: self.ctl.beat() or not self.ctl.dist.running, 30))
        self.assertEqual(self.ctl.dist.last["result"], "error")
        self.assertIn("no current", self.ctl.dist.last["reason"])
        self.assertFalse(clamp.backend.relay_closed)
        clamp.backend.open_circuit = False

    def test_clamp_strong_loop_and_dead_sensor(self):
        """The two fixes of 20 Dec: a strong clamp does not overshoot a low level, a dead sensor stops early."""
        from pnlast.clamp import Clamp, SimBackend, NO_SIGNAL_DRIVE
        for full in (60.0, 250.0, 1000.0, 3000.0):
            c = Clamp(backend=SimBackend(ma_at_full=full))
            c.start(30)
            self.assertTrue(self.wait(lambda: abs(c.measured_ma - 30) < 3, 10), (full, c.status()))
            time.sleep(1.0)
            self.assertEqual(c.problem, "", full)
            self.assertTrue(c.on, full)
            self.assertLessEqual(c.backend.max_ma, 30 * 1.3 + 5, full)
            c.off()
            self.assertFalse(c.backend.relay_closed)
        b = SimBackend(ma_at_full=1000.0)
        b.sensor_dead = True
        c = Clamp(backend=b)
        t0 = time.monotonic()
        c.start(30)
        self.assertTrue(self.wait(lambda: not c.on, 10), c.status())
        self.assertLess(time.monotonic() - t0, 6)
        self.assertIn("no current read", c.problem)
        self.assertFalse(b.relay_closed)
        self.assertLessEqual(b.max_ma, (NO_SIGNAL_DRIVE + 0.011) * 1000.0)

    def test_clamp_calibration_guided(self):
        """The guided calibration (Mattias 20 Dec): three levels, the factor stored only when all agree."""
        from pnlast.clamp import Clamp, SimBackend, CAL_DRIVES
        f = os.path.join(tempfile.mkdtemp(), "clamp-calibration.json")
        b = SimBackend(ma_per_raw=800.0)
        c = Clamp(backend=b, state_file=f, use_default=False)
        self.assertFalse(c.calibrated)
        with self.assertRaises(BoxError) as e:
            c.start(30)
        self.assertIn("not calibrated", str(e.exception))
        c.cal_begin()
        self.assertEqual(c.status()["cal"]["step"], "loop")
        self.assertFalse(b.relay_closed)                 # nothing is on while the loop is built
        c.cal_next()
        for i, drive in enumerate(CAL_DRIVES):
            self.assertTrue(b.relay_closed)
            self.assertEqual(b.drive, drive)
            self.assertTrue(self.wait(lambda: abs(c.cal.get("raw", 0) * 800 - drive * 250) < 0.5, 5), c.status())
            with self.assertRaises(BoxError):
                c.start(30)                               # not while calibrating
            with self.assertRaises(BoxError):
                c.cal_next("")                            # a value must be typed
            c.cal_next(round(b.true_ma, 1))
        st = c.status()
        self.assertEqual(st["cal"]["step"], "done")
        self.assertFalse(b.relay_closed)
        self.assertAlmostEqual(st["calibration"]["factor"], 800, delta=16)
        self.assertTrue(os.path.isfile(f))
        c2 = Clamp(backend=SimBackend(ma_per_raw=800.0), state_file=f, use_default=False)   # kept over a restart
        self.assertTrue(c2.calibrated)
        c2.start(30)
        self.assertTrue(self.wait(lambda: abs(c2.backend.true_ma - 30) < 3, 10), c2.status())
        c2.off()
        # values that do not agree: nothing stored, the old factor stays
        c2.cal_begin(); c2.cal_next()
        for k in (1.0, 1.0, 1.5):
            self.assertTrue(self.wait(lambda: c2.cal.get("raw", 0) > 0.001, 5))
            time.sleep(0.6)
            c2.cal_next(round(c2.backend.true_ma * k, 1))
        self.assertEqual(c2.status()["cal"]["step"], "failed")
        self.assertIn("differ", c2.status()["cal"]["problem"])
        self.assertAlmostEqual(c2.calibration["factor"], st["calibration"]["factor"])
        self.assertFalse(c2.backend.relay_closed)
        # a dead sensor is refused, and cancel switches off
        c2.cal_cancel(); c2.cal_begin(); c2.backend.sensor_dead = True; c2.cal_next()
        time.sleep(0.5)
        with self.assertRaises(BoxError) as e:
            c2.cal_next(10)
        self.assertIn("reads nothing", str(e.exception))
        c2.cal_cancel()
        self.assertFalse(c2.backend.relay_closed)
        self.assertEqual(c2.backend.drive, 0.0)

    def test_clamp_calibration_over_the_page(self):
        clamp = self.ctl.dist.clamp
        code, j = self.call("/api/clamp/calibrate", {"action": "begin"})
        self.assertTrue(j.get("ok"), j)
        code, j = self.call("/api/disturb", {"fault": "shield", "level": 40, "time_s": 5})
        self.assertIn("calibration", j["error"])
        code, j = self.call("/api/clamp/calibrate", {"action": "next"})
        self.assertEqual(j["clamp"]["cal"]["step"], "measure")
        self.assertTrue(clamp.backend.relay_closed)
        self.call("/api/stop", {})                         # the red button also ends a calibration
        self.assertFalse(clamp.backend.relay_closed)
        self.assertEqual(clamp.status()["cal"]["step"], "failed")
        # nobody at the page: the dead-man switches the injector off
        self.call("/api/clamp/calibrate", {"action": "begin"})
        self.call("/api/clamp/calibrate", {"action": "next"})
        self.assertTrue(clamp.backend.relay_closed)
        self.assertTrue(self.wait(lambda: not clamp.backend.relay_closed, 6))
        self.call("/api/clamp/calibrate", {"action": "cancel"})
        self.assertIsNone(clamp.status()["cal"])
        self.assertTrue(clamp.calibrated)

    def test_no_injector_on_a_real_box(self):
        from pnlast.clamp import Clamp
        c = Clamp(simulate=False)
        self.assertFalse(c.connected)
        with self.assertRaises(BoxError):
            c.start(30)
        self.assertIn("not connected", c.status()["problem"])

    def test_script_asks_to_move_the_box(self):
        """A step that needs the box in another link shows the two addresses and waits for "I moved it"."""
        self.call("/api/placement", {"source": "heard"})
        heard = {s: dict(n) for s, n in self.box.heard.items()}
        text = ('name = "flytt"\nnetwork = "rigg"\n'
                '[[step]]\nname = "one"\nhold_s = 1\nplace = { a = "%s", b = "%s" }\ndisturb = { fault = "gap", level = 1 }\n'
                '[[step]]\nname = "two"\nhold_s = 1\nplace = { a = "192.168.1.5", b = "192.168.1.10" }\n'
                'disturb = { fault = "gap", level = 2 }\n' % (heard["a"]["ip"], heard["b"]["ip"]))
        code, j = self.call("/api/validate", {"text": text})
        self.assertTrue(j["ok"], j)
        self.assertTrue(any("box between 192.168.1.5 and 192.168.1.10" in line for line in j["plan"]), j)
        code, j = self.call("/api/run", {"text": text, "network": "rigg"})
        self.assertTrue(j.get("ok"), j)
        base = j["base"]
        # step 1: the box is already there, no question. Step 2: the question, and the script waits
        self.assertTrue(self.wait(lambda: self.ctl.beat() or self.ctl.move, 8))
        mv = self.call("/api/status")[1]["box"]["move"]
        self.assertEqual(mv["text"], "Please move the box to be between 192.168.1.5 and 192.168.1.10")
        time.sleep(1.0)
        self.ctl.beat()
        self.assertEqual(self.ctl.state, "running")
        self.assertFalse(self.ctl.dist.running)          # nothing is disturbed while waiting
        # pressed without moving: the box still hears the old neighbours and says so
        self.ctl.MOVE_LISTEN_S = 1.0
        self.assertTrue(self.call("/api/moved", {})[1]["ok"])
        self.assertTrue(self.wait(lambda: self.ctl.beat() or (self.ctl.move and self.ctl.move["problem"]), 6))
        self.assertIn("the script wants 192.168.1.5", self.ctl.move["problem"])
        # moved for real: the new neighbours are heard, the script goes on and the placement is stored
        self.box.heard["a"].update(ip="192.168.1.5", name="et200s", mac="02:00:00:00:00:05")
        self.box.heard["b"].update(ip="192.168.1.10", name="et200sp", mac="02:00:00:00:00:10")
        self.call("/api/moved", {})
        self.assertTrue(self.wait(lambda: self.ctl.beat() or self.ctl.state == "idle", 10))
        self.assertEqual(self.ctl.last["result"], "completed")
        self.assertIsNone(self.ctl.move)
        self.assertEqual(self.box.placement["source"], "script")
        self.assertTrue(self.box.placement["verified"])
        self.assertEqual(self.box.placement["b"]["ip"], "192.168.1.10")
        with open(os.path.join(self.tmp.name, base + ".jsonl"), encoding="utf-8") as f:
            kinds = [json.loads(line)["event"] for line in f]
        for k in ("move_box_asked", "move_box_refused", "move_box_done"):
            self.assertEqual(kinds.count(k), 1, kinds)
        self.assertEqual(kinds.count("disturb_start"), 2)
        self.assertLess(kinds.index("move_box_done"), len(kinds) - 1 - kinds[::-1].index("disturb_start"))
        self.box.heard.update(heard)
        self.assertEqual(self.call("/api/moved", {})[0], 400)

    def test_stop_while_waiting_for_the_move(self):
        self.call("/api/placement", {"source": "heard"})
        text = ('name = "flytt"\nnetwork = "rigg"\n[[step]]\nname = "one"\nhold_s = 1\n'
                'place = { a = "192.168.1.77", b = "192.168.1.78" }\ndisturb = { fault = "gap", level = 1 }\n')
        self.assertTrue(self.call("/api/run", {"text": text, "network": "rigg"})[1].get("ok"))
        self.assertTrue(self.wait(lambda: self.ctl.beat() or self.ctl.move, 8))
        self.call("/api/stop", {})
        self.assertTrue(self.wait(lambda: self.ctl.state == "idle", 6))
        self.assertEqual(self.ctl.last["result"], "stopped")
        self.assertIsNone(self.ctl.move)

    def test_first_day_tests(self):
        code, j = self.call("/api/firsttest", {"test": "drop"})
        self.assertIn("bench loop", j["error"])
        for t in ("bridge", "transparent", "lldp", "netem", "drop", "break", "jitter", "gapfilter", "gap"):
            code, j = self.call("/api/firsttest", {"test": t, "bench_confirmed": True})
            self.assertEqual(code, 200, j)
            self.assertTrue(self.wait(lambda: not self.ctl.tests.running))
        res = {t["id"]: t["ok"] for t in self.call("/api/box")[1]["first_tests"]["tests"]}
        self.assertTrue(all(res.values()), res)
        self.assertEqual(self.ctl.dist.tc.active, {})


def sh(*cmd):
    subprocess.run(cmd, check=True, capture_output=True)


@unittest.skipUnless(ON_LINUX_ROOT, "needs Linux and root")
class RealBridge(unittest.TestCase):
    """cbtA0 --cable-- cbtA1 [bridge] cbtB1 --cable-- cbtB0. A0 plays the PLC side, B0 the device side."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        for a in ("cbtA0", "cbtB0"):
            subprocess.run(["ip", "link", "del", a], capture_output=True)
        subprocess.run(["ip", "link", "del", B.BRIDGE], capture_output=True)
        for s in ("A", "B"):
            sh("ip", "link", "add", f"cbt{s}0", "type", "veth", "peer", "name", f"cbt{s}1")
            sh("ip", "link", "set", f"cbt{s}0", "up")
            for d in (f"cbt{s}0", f"cbt{s}1"):
                B._write(f"/proc/sys/net/ipv6/conf/{d}/disable_ipv6", "1")
        cls.box = Box("cbtA1", "cbtB1", cls.tmp.name, test_ports=("cbtA0", "cbtB0"))
        cls.box.bridge_up()
        cls.box.bridge_up()      # calling it again changes nothing
        cls.box.start_listening()
        cls.dist = Disturber(cls.box, cls.tmp.name)
        cls.tests = FirstTests(cls.box, cls.dist)
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        cls.box.close()
        cls.dist.clear_all(final=True)
        cls.box.bridge_down()
        for a in ("cbtA0", "cbtB0"):
            subprocess.run(["ip", "link", "del", a], capture_output=True)
        cls.tmp.cleanup()

    def send(self, ifname, frame):
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
        s.bind((ifname, 0))
        s.send(frame)
        s.close()

    def run_test(self, name):
        self.tests.start(name, True)
        self.tests.thread.join(40)
        return self.tests.results[name]

    def test_1_bridge_is_healthy(self):
        st = self.box.status()
        self.assertEqual(st["problems"], [], st)
        self.assertFalse(st["bridge"]["has_address"])
        self.assertTrue(st["bridge"]["lldp_passes"])

    def test_2_transparent_and_lldp(self):
        r = self.run_test("transparent")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["detail"]["received"], 2000)
        r = self.run_test("lldp")
        self.assertTrue(r["ok"], r)

    def test_3_neighbours_and_placement(self):
        self.send("cbtA0", B.lldp_frame(bytes.fromhex("286336000003"), "plc-1", "port-002", "192.168.1.5"))
        self.send("cbtB0", B.lldp_frame(bytes.fromhex("286336000010"), "et200sp", "port-001", "192.168.1.10"))
        deadline = time.time() + 3
        while time.time() < deadline and len(self.box.heard_now()) < 2:
            time.sleep(0.05)
        heard = self.box.heard_now()
        # each side learns only its own neighbour, although both frames pass through both ports
        self.assertEqual((heard["a"]["name"], heard["b"]["name"]), ("plc-1", "et200sp"))
        v = self.box.confirm_placement({"source": "heard"})
        self.assertEqual(v["text"], "between 192.168.1.5 (plc-1, port-002) and 192.168.1.10 (et200sp, port-001)")
        self.box.check_placement()
        self.send("cbtB0", B.lldp_frame(bytes.fromhex("286336000011"), "et200s", "port-001", "192.168.1.11"))
        deadline = time.time() + 3
        while time.time() < deadline and self.box.heard_now()["b"]["name"] != "et200s":
            time.sleep(0.05)
        with self.assertRaises(BoxError):
            self.box.check_placement()

    def test_4_disturbances(self):
        if not self.dist.netem_ok:
            self.skipTest("netem is not available here: " + self.dist.netem_problem)
        for name in ("drop", "break", "jitter"):
            r = self.run_test(name)
            self.assertTrue(r["ok"], (name, r))
        # afterwards the link is clean again
        r = self.run_test("transparent")
        self.assertTrue(r["ok"], r)

    def test_5_exact_frame_gaps(self):
        if not self.dist.gap_ok:
            self.skipTest("the frame gap filter cannot be loaded here: " + self.dist.gap_problem)
        r = self.run_test("gap")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["detail"]["gap_lengths"], [3])
        r = self.run_test("transparent")
        self.assertTrue(r["ok"], r)

    def test_5b_filter_stays_and_direction(self):
        """The filter is on both ports the whole time. A gap disturbance changes nothing on the ports,
        works again at once, and one for the other direction deletes nothing in this one."""
        if not self.dist.gap_ok:
            self.skipTest("the frame gap filter cannot be loaded here: " + self.dist.gap_problem)

        def filters():
            return [subprocess.run(["tc", "filter", "show", "dev", d, "egress"], capture_output=True, text=True).stdout
                    for d in ("cbtA1", "cbtB1")]
        before = filters()
        self.assertTrue(all("gap.o" in f or "bpf" in f for f in before), before)
        for _ in range(3):           # three runs straight after each other
            r = self.run_test("gap")
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["detail"]["lost"], r["detail"]["filter_deleted"], r)
        self.assertEqual(filters(), before)       # the same filter is still there, nothing was reloaded
        # the probe goes from the PLC side to the device side: an event towards the PLC must not touch it
        self.dist.start({"fault": "gap", "level": 3, "every_s": 1, "time_s": 20, "direction": "to_plc"}, check_placement=False)
        try:
            time.sleep(0.3)
            r = B.probe("cbtA0", "cbtB0", 1500, 0.001)
        finally:
            self.dist.request_stop("test")
            self.dist.join(3)
        self.assertEqual(r["lost"], 0, r)
        self.dist.start({"fault": "gap", "level": 3, "every_s": 1, "time_s": 20, "direction": "to_devices"}, check_placement=False)
        try:
            time.sleep(0.3)
            r = B.probe("cbtA0", "cbtB0", 1500, 0.001)
        finally:
            self.dist.request_stop("test")
            self.dist.join(3)
        self.assertEqual(r["gap_lengths"], [3], r)
        r = self.run_test("transparent")          # switched off again: nothing is deleted
        self.assertTrue(r["ok"], r)

    def test_6_gaps_only_in_cyclic_profinet_frames(self):
        """2 in a row: each cyclic flow loses exactly 2 frames, alarms and other traffic lose none."""
        if not self.dist.gap_ok:
            self.skipTest("the frame gap filter cannot be loaded here: " + self.dist.gap_problem)
        rx = B.filtered_socket("cbtB0", 0x8892)
        rx.settimeout(0.3)
        rx2 = B.filtered_socket("cbtB0", 0x0806)
        rx2.settimeout(0.3)
        tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
        tx.bind(("cbtA0", 0))
        mac = bytes.fromhex("020000000001")
        head = bytes.fromhex("020000000002") + mac

        def pn(fid, i, vlan=False):
            tag = bytes.fromhex("8100c000") if vlan else b""
            return (head + tag + b"\x88\x92" + struct.pack("!HH", fid, i)).ljust(64, b"\x00")
        self.dist.start({"fault": "gap", "level": 2, "every_s": 0, "time_s": 20}, check_placement=False)
        try:
            time.sleep(0.5)
            for i in range(10):
                tx.send(pn(0x8001, i))                 # cyclic data, flow 1
                tx.send(pn(0x8002, i, vlan=True))      # cyclic data with VLAN tag, flow 2
                tx.send(pn(0xFE01, i))                 # alarm: never touched
                tx.send((b"\xff" * 6 + mac + b"\x08\x06").ljust(60, b"\x00"))   # ARP: never touched
                time.sleep(0.005)
            got: dict[int, list[int]] = {}
            arps = 0
            for sock in (rx, rx2):
                while True:
                    try:
                        data, addr = sock.recvfrom(2048)
                    except socket.timeout:
                        break
                    if addr[2] == B.PACKET_OUTGOING or data[6:12] != mac:
                        continue
                    if sock is rx2:
                        arps += 1
                        continue
                    off = 18 if data[12:14] == b"\x81\x00" else 14
                    fid, i = struct.unpack("!HH", data[off:off + 4])
                    got.setdefault(fid, []).append(i)
        finally:
            self.dist.request_stop("test ended")
            self.dist.join(5)
            for x in (rx, rx2, tx):
                x.close()
        self.assertEqual(got.get(0x8001), list(range(2, 10)), got)
        self.assertEqual(got.get(0x8002), list(range(2, 10)), got)
        self.assertEqual(got.get(0xFE01), list(range(10)), got)
        self.assertEqual(arps, 10)
        self.assertEqual(self.dist.last["result"], "stopped")


if __name__ == "__main__":
    unittest.main()
