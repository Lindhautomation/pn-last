"""The box itself from the page: ports, clock, restart, diagnostics and a new version by zip."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

from pnlast import VERSION
from pnlast.box import Box, BoxError
from pnlast.server import Controller, make_server
from pnlast.system import System

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "t"


def version_zip(version: str, prefix: str = "chaos-box/", extra: dict | None = None, drop: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        files = {"pnlast/__init__.py": f'"""x"""\nVERSION = "{version}"\n', "pnlast/__main__.py": "print('hi')\n",
                 "pnlast/server.py": "x = 1\n", "pnlast/web/index.html": "<html></html>", "scenarios/a.toml": "name='a'\n"}
        files.update(extra or {})
        for n, t in files.items():
            if n != drop:
                z.writestr(prefix + n, t)
    return buf.getvalue()


class Sys(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "opt")
        os.makedirs(os.path.join(self.root, "versions", "0.0.1-installed", "pnlast"))
        with open(os.path.join(self.root, "current"), "w") as f:
            f.write("0.0.1-installed\n")
        self.sys = System(os.path.join(self.tmp.name, "state"), simulate=True, install_dir=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, name):
        with open(os.path.join(self.root, name)) as f:
            return f.read().strip()

    def test_ports(self):
        v = self.sys.ports_view()
        self.assertEqual([r["port"] for r in v["roles"]], ["portA", "portB", "portC", "portD"])
        self.assertEqual([p["role"] for p in v["ports"]], ["PORT_PLC", "PORT_DEVICES", "PORT_LOAD", "PORT_TEST_RECV"])
        same = {"PORT_PLC": "portA", "PORT_DEVICES": "portB", "PORT_LOAD": "portC", "PORT_TEST_RECV": "portD"}
        self.assertFalse(self.sys.set_ports(same)["changed"])
        self.assertEqual(self.sys.actions, [])
        for bad in ({**same, "PORT_LOAD": "portA"}, {**same, "PORT_LOAD": "nope"}, {"PORT_PLC": "portA"}):
            with self.assertRaises(BoxError):
                self.sys.set_ports(bad)
        r = self.sys.set_ports({**same, "PORT_PLC": "portB", "PORT_DEVICES": "portA"})
        self.assertTrue(r["changed"])
        self.assertEqual(self.sys.actions, ["restart"])
        conf = open(self.sys.conf_path).read()
        self.assertIn("PORT_PLC=portB\n", conf)
        self.assertIn("PORT_DEVICES=portA\n", conf)
        self.assertIn("TOKEN=simulated\n", conf)          # the other lines are kept

    def test_ports_of_a_real_box_and_which_one_changed(self):
        net = os.path.join(self.tmp.name, "net")
        for n, wifi in (("enp1s0", False), ("enp2s0", False), ("wlp5s0", True), ("lo", False), ("cbbr0", False)):
            os.makedirs(os.path.join(net, n, "device" if n.startswith(("en", "wl")) else "x"))
            if wifi:
                os.makedirs(os.path.join(net, n, "wireless"))
            for f, t in (("carrier", "0"), ("address", "aa:bb:cc:00:00:01"), ("speed", "-1")):
                with open(os.path.join(net, n, f), "w") as fh:
                    fh.write(t + "\n")
        conf = os.path.join(self.tmp.name, "c.conf")
        with open(conf, "w") as f:
            f.write("PORT_PLC=enp1s0\nTOKEN=abc\n")
        s = System(os.path.join(self.tmp.name, "s2"), conf_path=conf, sys_net=net)
        v = s.ports_view()
        self.assertEqual([p["name"] for p in v["ports"]], ["enp1s0", "enp2s0"])       # no WiFi, no bridge, no lo
        self.assertEqual([p["changed_s"] for p in v["ports"]], [None, None])
        for f, t in (("carrier", "1"), ("speed", "100")):
            with open(os.path.join(net, "enp2s0", f), "w") as fh:
                fh.write(t + "\n")
        p = s.ports_view()["ports"][1]
        self.assertTrue(p["link"])
        self.assertEqual(p["speed_mbit"], 100)
        self.assertIsNotNone(p["changed_s"])                                          # this is the socket just plugged
        self.assertIsNone(s.ports_view()["ports"][0]["changed_s"])
        with self.assertRaises(BoxError):                                             # started by hand: no restart
            s.power("restart")
        # a USB network adapter is the service port: shown, but never given a PROFINET role
        os.makedirs(os.path.join(net, "enx0011", "device"))
        for f, t in (("carrier", "1"), ("address", "00:11:22:33:44:55"), ("speed", "1000"), ("device/modalias", "usb:v0BDAp8153")):
            with open(os.path.join(net, "enx0011", *f.split("/")), "w") as fh:
                fh.write(t + "\n")
        s2 = System(os.path.join(self.tmp.name, "s4"), conf_path=conf, sys_net=net, service_addr="192.168.77.1")
        self.assertEqual([(p["name"], p["usb"]) for p in s2.ports_view()["ports"]],
                         [("enp1s0", False), ("enp2s0", False), ("enx0011", True)])
        sv = s2.service_view()
        self.assertEqual((sv["url"], sv["adapters"]), ("http://192.168.77.1:8470/", [{"name": "enx0011", "link": True}]))
        with self.assertRaises(BoxError):
            s2.set_ports({"PORT_PLC": "enx0011", "PORT_DEVICES": "enp1s0", "PORT_LOAD": "enp2s0", "PORT_TEST_RECV": "x"})
        self.assertFalse(s.service_view()["configured"])                              # no service address given

    def test_clock(self):
        self.assertEqual(self.sys.clock_view()["state"], "none")
        with self.assertRaises(BoxError):
            self.sys.clock_check()
        for bad in ("a b", "x;rm", "-x", "a" * 300):
            with self.assertRaises(BoxError):
                self.sys.set_time_server(bad)
        asked = []
        self.sys.query = lambda srv: asked.append(srv) or {"server": srv, "offset_s": -0.2, "delay_s": 0.01}
        self.assertEqual(self.sys.set_time_server("192.168.1.1")["state"], "ok")
        self.assertEqual(asked, ["192.168.1.1"])
        self.sys.query = lambda srv: {"server": srv, "offset_s": 2.5, "delay_s": 0.01}
        self.assertEqual(self.sys.clock_check()["state"], "warn")
        self.sys.query = lambda srv: {"server": srv, "error": "timed out"}
        self.assertEqual(self.sys.clock_check()["state"], "error")
        again = System(self.sys.state_dir, simulate=True)                              # kept over a restart
        self.assertEqual(again.time_server, "192.168.1.1")
        self.assertEqual(self.sys.set_time_server("")["state"], "none")

    def test_update(self):
        self.assertTrue(self.sys.update_view()["available"])
        for bad, why in ((b"not a zip", "not a zip"), (version_zip("9.9.9", drop="pnlast/server.py"), "missing"),
                         (version_zip("9.9.9", extra={"../evil.py": "x"}), "not allowed"),
                         (version_zip("9.9.9", extra={"pnlast/bad.py": "def (:\n"}), "damaged"),
                         (version_zip("nine"), "which version")):
            with self.assertRaises(BoxError) as e:
                self.sys.update_upload(bad)
            self.assertIn(why, str(e.exception))
        self.assertIsNone(self.sys.update_view()["staged"])
        with self.assertRaises(BoxError):
            self.sys.update_install()
        data = version_zip("9.9.9")
        info = self.sys.update_upload(data)
        self.assertEqual(info["version"], "9.9.9")
        self.assertEqual(len(info["sha256"]), 64)
        self.assertEqual(self.read("current"), "0.0.1-installed")                      # nothing switched yet
        self.assertEqual(self.sys.actions, [])
        r = self.sys.update_install()
        self.assertEqual(self.read("current"), info["name"])
        self.assertEqual(self.read("previous"), "0.0.1-installed")
        self.assertEqual(self.read("pending"), "0")
        self.assertTrue(os.path.isfile(os.path.join(self.root, "versions", info["name"], "pnlast", "server.py")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "versions", info["name"], "scenarios", "a.toml")))
        self.assertEqual(self.sys.actions, ["restart"])
        self.assertIsNone(self.sys.update_view()["staged"])
        self.sys.update_started_ok()                                                   # the new one stayed up
        self.assertFalse(os.path.exists(os.path.join(self.root, "pending")))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "versions", "0.0.1-installed")))   # the old one is kept
        self.sys.update_rollback()
        self.assertEqual(self.read("current"), "0.0.1-installed")
        self.assertEqual(self.read("previous"), info["name"])
        self.assertEqual(self.sys.actions, ["restart", "restart"])
        # a zip without a top folder works too, and a third version removes the oldest once it has started
        same = version_zip("9.9.10", prefix="")     # the very same file twice (a zip made again later differs in its times)
        info2 = self.sys.update_upload(same)
        self.sys.update_install()
        self.sys.update_started_ok()
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "versions"))), sorted(["0.0.1-installed", info2["name"]]))
        self.sys.update_upload(same)
        with self.assertRaises(BoxError):                                              # the one that already runs
            self.sys.update_install()
        self.sys.update_discard()
        self.assertFalse(os.path.exists(os.path.join(self.root, "staged")))
        # a program started by hand has no versions folder
        self.assertFalse(System(os.path.join(self.tmp.name, "s3"), simulate=True).update_view()["available"])

    @unittest.skipUnless(sys.platform.startswith("linux") and os.path.exists("/usr/bin/python3"), "start.sh is for the box")
    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is not on this machine")
    def test_signed_versions(self):
        """With a key in the box only a zip with a right signature is taken (Mattias 26 Dec 2026)."""
        d = self.tmp.name
        def keypair(name):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", os.path.join(d, name)], check=True)
            return open(os.path.join(d, name + ".pub")).read().strip()
        def sign(name, data):
            f = os.path.join(d, "v.zip")
            with open(f, "wb") as fh:
                fh.write(data)
            if os.path.exists(f + ".sig"):
                os.remove(f + ".sig")
            subprocess.run(["ssh-keygen", "-Y", "sign", "-f", os.path.join(d, name), "-n", "chaosbox-release", f], check=True, capture_output=True)
            return open(f + ".sig", "rb").read()
        pub, other = keypair("ours"), keypair("theirs")
        z = version_zip("9.9.20")
        self.assertFalse(self.sys.update_view()["signing"]["key_set"])
        self.assertFalse(self.sys.update_upload(z)["signed"])                          # no key: taken as before, said to be unsigned
        self.sys.update_discard()
        for bad in ("hello", "ssh-ed25519 short", pub + "\n" + other):
            with self.assertRaises(BoxError):
                self.sys.signing_set_key(bad)
        v = self.sys.signing_set_key(pub)["signing"]
        self.assertTrue(v["key_set"] and v["fingerprint"].startswith("SHA256:") and v["type"] == "ssh-ed25519")
        fp = subprocess.run(["ssh-keygen", "-lf", os.path.join(d, "ours.pub")], capture_output=True, text=True).stdout.split()[1]
        self.assertEqual(v["fingerprint"], fp)                                         # the same fingerprint ssh-keygen shows
        for sig, why in ((None, "only takes signed"), (b"not a signature", "not a signature"),
                         (sign("theirs", z), "does NOT fit"), (sign("ours", z + b"x"), "does NOT fit")):
            with self.assertRaises(BoxError) as e:
                self.sys.update_upload(z, sig)
            self.assertIn(why, str(e.exception))
            self.assertIsNone(self.sys.update_view()["staged"])
        self.assertTrue(self.sys.update_upload(z, sign("ours", z))["signed"])           # the right one
        self.sys.update_discard()
        with self.assertRaises(BoxError):                                              # the key is not swapped from the page
            self.sys.signing_set_key(other)
        with self.assertRaises(BoxError):
            self.sys.signing_set_key("")
        self.sys.signing_set_key(other, on_service_port=True)                          # only with a cable in the box itself
        with self.assertRaises(BoxError):
            self.sys.update_upload(z, sign("ours", z))
        self.sys.signing_set_key("", on_service_port=True)
        self.assertFalse(self.sys.update_view()["signing"]["key_set"])

    def test_start_script_takes_a_bad_version_back(self):
        """start.sh from install.sh: a new version that fails to start twice gives way to the one before."""
        text = open(os.path.join(HERE, "install.sh"), encoding="utf-8").read()
        body = text.split("<<'STARTEOF'\n", 1)[1].split("\nSTARTEOF", 1)[0]
        root = os.path.join(self.tmp.name, "r")
        for name, code in (("good", "import sys; print('GOOD', ' '.join(sys.argv[1:]))"), ("bad", "raise SystemExit(3)")):
            os.makedirs(os.path.join(root, "versions", name, "pnlast"))
            open(os.path.join(root, "versions", name, "pnlast", "__init__.py"), "w").close()
            with open(os.path.join(root, "versions", name, "pnlast", "__main__.py"), "w") as f:
                f.write(code + "\n")
        script = os.path.join(root, "start.sh")
        with open(script, "w") as f:
            f.write(body + "\n")
        for n, t in (("current", "bad"), ("previous", "good"), ("pending", "0")):
            with open(os.path.join(root, n), "w") as f:
                f.write(t + "\n")
        netdir = os.path.join(self.tmp.name, "netdir")
        os.makedirs(netdir)
        nmdir = os.path.join(self.tmp.name, "nmdir")
        os.makedirs(nmdir)
        env = {**os.environ, "CHAOSBOX_ROOT": root, "CHAOSBOX_NETDIR": netdir, "CHAOSBOX_NMDIR": nmdir, "PORT_PLC": "p1", "PORT_DEVICES": "p2", "PORT_LOAD": "p3",
               "PORT_TEST_RECV": "p4", "TOKEN": "tok", "PORT": "8470"}
        run = lambda: subprocess.run(["/bin/sh", script], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(run().returncode, 3)
        self.assertEqual(run().returncode, 3)
        r = run()                                                                      # third start: back to good
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("GOOD serve --bridge p1,p2 --adapter p3 --test-ports p3,p4 --token=tok", r.stdout)
        self.assertIn(f"--install-dir {root}", r.stdout)
        self.assertEqual(open(os.path.join(root, "current")).read().strip(), "good")
        self.assertEqual(open(os.path.join(root, "failed")).read().strip(), "bad")
        self.assertFalse(os.path.exists(os.path.join(root, "pending")))
        self.assertIn("GOOD", run().stdout)
        # the system is told to keep its hands off the four PROFINET ports
        with open(os.path.join(netdir, "05-chaosbox-ports.network")) as f:
            self.assertEqual(f.read(), "[Match]\nName=p1 p2 p3 p4\n\n[Link]\nUnmanaged=yes\n")
        with open(os.path.join(nmdir, "10-chaosbox.conf")) as f:                       # NetworkManager too (desktop Ubuntu)
            self.assertIn("unmanaged-devices=interface-name:p1;interface-name:p2;interface-name:p3;interface-name:p4;"
                          "interface-name:cbbr0;interface-name:enx*;interface-name:en*u*\n", f.read())


class OverThePage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.join(self.tmp.name, "opt")
        os.makedirs(os.path.join(root, "versions", "0.0.1-installed"))
        with open(os.path.join(root, "current"), "w") as f:
            f.write("0.0.1-installed")
        state = os.path.join(self.tmp.name, "state")
        self.box = Box("portA", "portB", state, simulate=True)
        self.system = System(state, simulate=True, install_dir=root)
        self.ctl = Controller(None, os.path.join(HERE, "scenarios"), self.tmp.name, [], simulate=True, deadman_s=1.5,
                              box=self.box, system=self.system)
        self.srv = make_server(self.ctl, "127.0.0.1", 0, TOKEN)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.ctl.stop_all("test end")
        self.ctl.dist.join(5)
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None, raw=None, token=TOKEN):
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, method="POST" if data is not None else "GET", data=data,
                                     headers={"Content-Type": "application/json", "X-PNLast-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                b = r.read()
                return r.status, (json.loads(b) if r.headers.get("Content-Type", "").startswith("application/json") else b)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_service_port_gives_the_page_with_its_access_code(self):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        # this server has no service port: the page comes without the code, and the API stays closed
        with opener.open(self.base + "/", timeout=5) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.call("/api/status", token="")[0], 401)
        # a server whose service address is the one the laptop is connected to
        srv = make_server(self.ctl, "127.0.0.1", 0, TOKEN, service_addr="127.0.0.1")
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                opener.open(base + "/", timeout=5)
            self.assertEqual(e.exception.code, 302)
            self.assertEqual(e.exception.headers["Location"], f"/?token={TOKEN}")
            e.exception.close()
            with opener.open(base + f"/?token={TOKEN}", timeout=5) as r:      # with the code: the page, no loop
                self.assertEqual(r.status, 200)
            req = urllib.request.Request(base + "/api/status")                  # the API itself still needs the code
            with self.assertRaises(urllib.error.HTTPError) as e:
                opener.open(req, timeout=5)
            self.assertEqual(e.exception.code, 401)
            e.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_all_of_it(self):
        code, j = self.call("/api/system")
        self.assertTrue(j["present"] and j["managed"])
        self.assertEqual(self.call("/api/system", token="wrong")[0], 401)
        self.assertEqual(self.call("/api/update/upload", raw=version_zip("9.9.9"), token="wrong")[0], 401)
        # clock
        code, j = self.call("/api/system/clock", {"server": "time.example"})
        self.assertEqual(j["clock"]["state"], "ok")
        self.assertEqual(self.ctl.ntp_server, "time.example")            # the step logs carry the same check
        code, j = self.call("/api/system/clock", {"server": "bad name"})
        self.assertEqual(code, 400)
        # nothing is changed while something runs
        self.call("/api/placement", {"a": {"ip": "192.168.1.5"}, "b": {"ip": "192.168.1.10"}})
        code, j = self.call("/api/disturb", {"fault": "drop", "level": 1, "time_s": 30})
        self.assertTrue(j.get("ok"), j)
        same = {"PORT_PLC": "portB", "PORT_DEVICES": "portA", "PORT_LOAD": "portC", "PORT_TEST_RECV": "portD"}
        code, j = self.call("/api/system/ports", same)
        self.assertEqual(code, 400)
        self.assertIn("something is running", j["error"])
        code, j = self.call("/api/update/upload", raw=version_zip("9.9.9"))
        self.assertTrue(j["ok"], j)
        self.assertIn("something is running", self.call("/api/update/install", {})[1]["error"])
        # restart stops what runs first
        code, j = self.call("/api/system/power", {"action": "restart"})
        self.assertTrue(j["ok"], j)
        self.assertFalse(self.ctl.dist.running)
        self.assertEqual(self.system.actions, ["restart"])
        self.assertEqual(self.call("/api/system/power", {"action": "format"})[0], 400)
        code, j = self.call("/api/update/install", {})
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["previous"], "0.0.1-installed")
        code, j = self.call("/api/system/ports", same)
        self.assertTrue(j["changed"])
        self.assertEqual(self.system.actions, ["restart", "restart", "restart"])
        # diagnostics: a zip, and the access code is not in it
        code, data = self.call("/api/system/diagnostics")
        z = zipfile.ZipFile(io.BytesIO(data))
        names = z.namelist()
        for n in ("read-me.txt", "status.json", "box.json", "system.json", "settings-file.txt", "state/placement.json"):
            self.assertIn(n, names)
        self.assertIn("TOKEN=(removed)", z.read("settings-file.txt").decode())
        self.assertNotIn("TOKEN=simulated", z.read("settings-file.txt").decode())
        self.assertIn(VERSION, z.read("read-me.txt").decode())
        # the access code is blanked wherever it stands, also the one the server itself was started with
        with open(os.path.join(self.system.state_dir, "note.json"), "w") as f:
            f.write('{"seen": "http://box:8470/?token=simulated and --token %s"}' % "secret-code-1")
        name, data = self.system.diagnostics({"x": {"url": "?token=secret-code-1"}}, secrets=("secret-code-1",))
        z = zipfile.ZipFile(io.BytesIO(data))
        for n in z.namelist():
            self.assertNotIn(b"secret-code-1", z.read(n), n)
            self.assertNotIn(b"token=simulated", z.read(n), n)


if __name__ == "__main__":
    unittest.main()
