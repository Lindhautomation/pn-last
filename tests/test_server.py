"""REST API and dead-man (simulate mode: real timing, nothing sent)."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from pnlast.server import Controller, make_server

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "t0k3n"


class Api(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctl = Controller(None, os.path.join(HERE, "scenarios"), self.tmp.name, [], simulate=True, deadman_s=2,
                              own_dir=os.path.join(self.tmp.name, "scripts"))
        self.srv = make_server(self.ctl, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.ctl.request_stop("test end")
        if self.ctl.thread:
            self.ctl.thread.join(5)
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

    def test_own_scripts(self):
        """Scripts saved from the page: checked, kept outside the program, listed, read, replaced, deleted."""
        text = 'name = "Mitt test"\nnetwork = "rigg"\n[[step]]\nname = "paus"\nmodule = "pause"\nhold_s = 5\n'
        st, j = self.call("/api/scenarios/save", {"name": "20-my-test", "text": text})
        self.assertEqual((st, j["ok"], j["name"], j["new"], j["limits"]), (200, True, "20-my-test.toml", True, []))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "scripts", "20-my-test.toml")))
        st, j = self.call("/api/scenarios")
        own = [x for x in j["scenarios"] if x["own"]]
        self.assertEqual([(x["name"], x["title"], x["ok"]) for x in own], [("20-my-test.toml", "Mitt test", True)])
        self.assertTrue(any(x["name"].startswith("10-") and not x["own"] for x in j["scenarios"]))
        self.assertEqual(self.call("/api/scenarios/20-my-test.toml")[1]["text"], text)
        st, j = self.call("/api/scenarios/save", {"name": "20-my-test.toml", "text": text.replace("Mitt", "Vårt")})
        self.assertEqual((j["ok"], j["new"]), (True, False))                           # saved again under the same name
        self.assertEqual(self.call("/api/run", {"name": "20-my-test.toml", "network": "rigg"})[0], 200)   # and it runs
        self.ctl.request_stop("test")
        self.ctl.thread.join(5)
        for body, why in (({"name": "../x", "text": text}, "a-z"), ({"name": "UPPER", "text": text}, "a-z"),
                          ({"name": "ok-name", "text": "this is [not toml"}, "cannot be read"),
                          ({"name": "ok-name", "text": 'name = "x"\n[[step]]\nmodule = "nosuch"\nhold_s = 1\n'}, "cannot be read"),
                          ({"name": "ok-name", "text": ""}, "empty"), ({"name": "ok-name", "text": "#" * 70000}, "larger"),
                          ({"name": "13-storm-upp-och-ner", "text": text}, "comes with the program")):
            st, j = self.call("/api/scenarios/save", body)
            self.assertEqual(st, 400, body["name"])
            self.assertIn(why, j["error"])
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "scripts")), ["20-my-test.toml"])
        self.assertEqual(self.call("/api/scenarios/save", {"name": "x", "text": text}, token="wrong")[0], 401)
        self.assertEqual(self.call("/api/scenarios/delete", {"name": "13-storm-upp-och-ner.toml"})[0], 400)   # not one of ours
        self.assertEqual(self.call("/api/scenarios/delete", {"name": "20-my-test.toml"})[1]["ok"], True)
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "scripts")), [])

    def wait_state(self, state, timeout=8):
        t = time.time()
        while time.time() - t < timeout:
            if self.call("/api/status")[1]["state"] == state:
                return True
            self.call("/api/heartbeat", {})
            time.sleep(0.1)
        return False

    QUICK = {"quick": {"module": "dcp_identify", "rate_fps": 50, "hold_s": 2.5}}

    def test_page_served_without_token(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            self.assertIn(b"Chaos Box", r.read())

    def test_token_required(self):
        self.assertEqual(self.call("/api/status", token="wrong")[0], 401)
        self.assertEqual(self.call("/api/run", {**self.QUICK, "network": "rigg"}, token=None)[0], 401)
        self.assertEqual(self.call("/api/status")[0], 200)

    def test_stop_never_needs_token(self):
        self.assertEqual(self.call("/api/stop", {}, token=None)[0], 200)

    def test_scenarios_and_modules(self):
        code, j = self.call("/api/scenarios")
        self.assertEqual(code, 200)
        names = [s["name"] for s in j["scenarios"]]
        self.assertIn("02-dcp-olosta-namn.toml", names)
        arp = [s for s in j["scenarios"] if s["name"] == "03-broadcast-arp.toml"][0]
        self.assertTrue(arp["ok_with_high"])
        self.assertFalse(arp["ok"])
        pk = [s for s in j["scenarios"] if s["name"] == "06-korta-lasttoppar.toml"][0]
        self.assertTrue(pk["ok_with_disruptive"])
        self.assertIn("dcp_identify", j["modules"])
        code, t = self.call("/api/scenarios/02-dcp-olosta-namn.toml")
        self.assertIn("dcp_identify", t["text"])
        self.assertEqual(self.call("/api/scenarios/..%2Fpnlast%2Fcli.py")[0], 404)

    def test_validate(self):
        code, j = self.call("/api/validate", {"quick": {"module": "udp", "dst_mac": "00:1b:1b:11:22:33",
                                                         "dst_ip": "192.168.1.10", "rate_pct": 80, "hold_s": 5}})
        self.assertFalse(j["ok"])
        self.assertTrue(any("cap 70" in e for e in j["errors"]))
        code, j = self.call("/api/validate", {"name": "02-dcp-olosta-namn.toml"})
        self.assertTrue(j["ok"])
        self.assertEqual(j["network"], "rigg")
        code, j = self.call("/api/validate", {"text": "name = 'x'\nnetwork = 'rigg'\n[[step]]\nmodule = 'nope'\nhold_s = 1\n"})
        self.assertFalse(j["ok"])

    def test_run_needs_network_name(self):
        code, j = self.call("/api/run", {**self.QUICK, "network": "wrong"})
        self.assertEqual(code, 400)
        self.assertIn("network name", j["error"])

    def test_run_refuses_over_limits(self):
        code, j = self.call("/api/run", {"quick": {"module": "arp", "rate_fps": 1500, "hold_s": 2}, "network": "rigg"})
        self.assertEqual(code, 400)
        code, j = self.call("/api/run", {"quick": {"module": "arp", "rate_fps": 1500, "hold_s": 2}, "network": "rigg",
                                         "allow_high": True})
        self.assertEqual(code, 200)

    def test_run_complete_with_live_rates_and_logs(self):
        code, j = self.call("/api/run", {**self.QUICK, "network": "rigg"})
        self.assertEqual(code, 200, j)
        self.assertEqual(self.call("/api/run", {**self.QUICK, "network": "rigg"})[0], 409)  # one at a time
        time.sleep(1.4)
        st = self.call("/api/status")[1]
        self.assertEqual(st["state"], "running")
        self.assertEqual(st["current"]["step"], 1)
        self.assertGreaterEqual(len(st["rates"]), 1)
        self.assertAlmostEqual(st["rates"][0]["fps"]["dcp_identify"], 50, delta=2)
        self.assertTrue(self.wait_state("idle"))
        last = self.call("/api/status")[1]["last"]
        self.assertEqual(last["result"], "completed")
        logs = self.call("/api/logs")[1]["logs"]
        self.assertEqual(len(logs), 2)
        with urllib.request.urlopen(f"{self.base}/api/logs/{logs[0]['name']}?token={TOKEN}", timeout=5) as r:
            self.assertGreater(len(r.read()), 10)

    def test_stop_button(self):
        self.call("/api/run", {"quick": {"module": "udp", "dst_mac": "00:1b:1b:11:22:33", "dst_ip": "192.168.1.10",
                                         "rate_pct": 5, "hold_s": 30}, "network": "rigg"})
        time.sleep(0.5)
        t0 = time.time()
        code, j = self.call("/api/stop", {}, token=None)
        self.assertTrue(j["stopped"])
        self.assertTrue(self.wait_state("idle", 3))
        self.assertLess(time.time() - t0, 2)
        last = self.call("/api/status")[1]["last"]
        self.assertEqual(last["result"], "stopped")
        self.assertIn("Stop from", last["reason"])

    def test_deadman_stops_without_heartbeat(self):
        self.call("/api/run", {"quick": {"module": "dcp_identify", "rate_fps": 10, "hold_s": 30}, "network": "rigg"})
        t0 = time.time()
        while time.time() - t0 < 6 and self.ctl.state != "idle":
            time.sleep(0.1)   # no heartbeat sent
        self.assertEqual(self.ctl.state, "idle")
        self.assertIn("dead-man", self.ctl.last["reason"])
        self.assertLess(time.time() - t0, 4)

    def test_heartbeat_keeps_it_running(self):
        self.call("/api/run", {"quick": {"module": "dcp_identify", "rate_fps": 10, "hold_s": 4}, "network": "rigg"})
        self.assertTrue(self.wait_state("idle", 8))   # wait_state sends heartbeats
        self.assertEqual(self.ctl.last["result"], "completed")


if __name__ == "__main__":
    unittest.main()
