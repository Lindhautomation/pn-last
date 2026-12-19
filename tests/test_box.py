"""The inline part: LLDP, placement, disturbances and first-day tests.

The first classes need no hardware (simulated box). The last one builds a real bridge on
virtual cables and needs Linux and root (CI uses sudo); the disturbance cases in it also
need the netem function and are skipped where it is missing."""
import json
import os
import socket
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

    def test_direction_and_order(self):
        self.call("/api/placement", {"source": "heard"})
        self.call("/api/disturb", {"fault": "jitter", "level": 500, "time_s": 30, "direction": "to_devices"})
        self.assertEqual(self.ctl.dist.tc.active, {"portB": ["delay", "250us", "250us"]})
        self.assertIn(["qdisc", "replace", "dev", "portB", "parent", "1:1", "pfifo", "limit", "1000"],
                      self.ctl.dist.tc.calls)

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

    def test_first_day_tests(self):
        code, j = self.call("/api/firsttest", {"test": "drop"})
        self.assertIn("bench loop", j["error"])
        for t in ("bridge", "transparent", "lldp", "netem", "drop", "break", "jitter"):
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
        cls.dist.clear_all()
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


if __name__ == "__main__":
    unittest.main()
