"""The installation, proven on a real Ubuntu 22.04 with systemd (the same system as the box).

Run as root on a machine that may be changed (the CI runner): it makes four virtual ports named
like the ones of the box, cabled as the bench loop, runs install.sh and then does over the web
page's own API what the operator does on the first day:
    first-day tests, restart, change of the port roles, a new version by zip, a broken version
    that the box takes back by itself, going back by hand, diagnostics, stop without leftovers.
It proves install.sh, the service and start.sh. It cannot prove the Intel ports, real PROFINET
traffic or the USB service port. Not part of the unit tests: `sudo python3 tests/install_check.py`.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from pnlast import VERSION  # noqa: E402

fails = 0


def trace(text):
    """Fault finding on a test machine that stops answering: the last step reached is left on GitHub
    as a commit status, since the log of a dead machine never arrives."""
    url, tok = os.environ.get("PROGRESS_URL"), os.environ.get("PROGRESS_TOKEN")
    if not url or not tok:
        return
    import urllib.request
    body = json.dumps({"state": "pending", "context": os.environ.get("PROGRESS_NAME", "install-progress"),
                       "description": (time.strftime("%H:%M:%S ") + text)[:139]}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    def send():
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:      # never let the trace itself fail the check
            print("trace failed:", e, flush=True)

    mode = os.environ.get("TRACE_MODE", "sync")
    if mode == "async":             # does not slow the check down
        import threading
        threading.Thread(target=send, daemon=True).start()
    elif mode == "sync":
        send()


def ok(cond, text):
    trace(("OK " if cond else "FAIL ") + text)
    sys.stdout.flush()
    global fails
    print(("OK   " if cond else "FAIL ") + text, flush=True)
    if not cond:
        fails += 1
    return cond


def sh(cmd: str, check: bool = True) -> str:
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode:
        print(r.stdout + r.stderr)
        raise SystemExit(f"command failed: {cmd}")
    return r.stdout


def conf() -> dict:
    out = {}
    for line in open("/etc/chaosbox.conf", encoding="utf-8"):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            out[k] = v
    return out


class Page:
    def __init__(self):
        c = conf()
        self.base, self.token = f"http://127.0.0.1:{c['PORT']}", c["TOKEN"]

    def call(self, path, body=None, raw=None, timeout=15):
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET",
                                     headers={"X-PNLast-Token": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
                return json.loads(b) if r.headers.get("Content-Type", "").startswith("application/json") else b
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    def up(self, timeout=60.0, version=None, since_pid=None):
        """Wait until the page answers (with this version, from another process than `since_pid`)."""
        t = time.time()
        while time.time() - t < timeout:
            try:
                st = self.call("/api/status", timeout=3)
                pid = sh("systemctl show -p MainPID --value chaosbox", check=False).strip()
                if (version is None or st.get("version") == version) and (since_pid is None or pid != since_pid):
                    return st
            except (OSError, ValueError, http.client.HTTPException):
                pass                # also an answer cut off while the program restarts
            time.sleep(0.5)
        return None


def pid() -> str:
    return sh("systemctl show -p MainPID --value chaosbox").strip()


def version_zip(version: str, broken: bool = False) -> bytes:
    """The program as it is in this folder, as a version zip with another version number."""
    buf = io.BytesIO()
    files = sh(f"git -C {HERE} ls-files pnlast scenarios pyproject.toml README.md").split()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            data = open(os.path.join(HERE, f), "rb").read()
            if f == "pnlast/__init__.py":
                data = data.replace(f'VERSION = "{VERSION}"'.encode(), f'VERSION = "{version}"'.encode())
            if f == "pnlast/__main__.py" and broken:
                data = b'raise SystemExit("this version is broken on purpose")\n'
            z.writestr(f"chaos-box-{version}/{f}", data)
    return buf.getvalue()


def kernel_says(when: str) -> None:
    """Fail on anything the kernel itself complains about (a fault in the filter would show here first)."""
    text = sh("dmesg --level=emerg,alert,crit,err,warn 2>/dev/null | tail -40", check=False)
    bad = [l for l in text.splitlines() if any(w in l for w in ("BUG:", "WARNING:", "lockup", "rcu_", "Call Trace", "Oops", "general protection"))
           and "Speculative Return Stack Overflow" not in l]
    ok(not bad, f"the kernel has no complaint {when}" + ("" if not bad else ": " + " | ".join(bad)[:600]))


def main() -> int:
    if os.geteuid() != 0:
        raise SystemExit("run as root")
    # four ports named as on the box, cabled as the bench loop: port 3 -> port 1, port 2 -> port 4
    for a, b in (("enp3s0", "enp1s0"), ("enp2s0", "enp4s0")):
        sh(f"ip link add {a} type veth peer name {b}")
    for p in ("enp1s0", "enp2s0", "enp3s0", "enp4s0"):
        sh(f"ip link set {p} up")

    # WITH_NM=1: the machine runs NetworkManager, as the desktop version of Ubuntu does, and NetworkManager is told
    # to manage the four test ports (it leaves virtual ports alone otherwise). The machine's own port is kept out of it.
    nm_managed = False
    if os.environ.get("WITH_NM"):
        os.makedirs("/etc/NetworkManager/conf.d", exist_ok=True)
        with open("/etc/NetworkManager/conf.d/00-test-machine.conf", "w") as f:
            f.write("[keyfile]\nunmanaged-devices=interface-name:eth0;interface-name:docker0\n\n"
                    "[device-test-ports]\nmatch-device=interface-name:enp?s0\nmanaged=1\n")
        trace("installing NetworkManager")
        sh("DEBIAN_FRONTEND=noninteractive apt-get install -y -q network-manager >/dev/null 2>&1", check=False)
        sh("systemctl start NetworkManager", check=False)
        time.sleep(8)
        before = sh("nmcli -t -f DEVICE,STATE device", check=False)
        print("NetworkManager before the installation:\n" + before)
        ok(sh("systemctl is-active NetworkManager", check=False).strip() == "active", "NetworkManager runs on the test machine")
        nm_managed = any(l.startswith("enp1s0:") and "unmanaged" not in l for l in before.splitlines())
        print("NetworkManager manages the test ports before the installation:", nm_managed)
    else:
        os.makedirs("/etc/NetworkManager/conf.d", exist_ok=True)      # only the folder: the start script then writes its file

    # the look-only check first: it answers and changes nothing
    rep = os.path.join(HERE, "chaosbox-report.txt")
    r = subprocess.run(["sh", os.path.join(HERE, "install.sh"), "check"], capture_output=True, text=True)
    print(r.stdout[-3000:], r.stderr[-1000:])
    env = dict(os.environ)
    import re
    m = re.search(r"wired ports found[:( ]+([^)\n]*)", r.stdout)
    found = m.group(1).split() if m else []
    ok(r.returncode == 0 and len(found) >= 4, "the check lists the wired ports: " + " ".join(found))
    if len(found) > 4:
        ok("ATTENTION" in r.stdout.split("wired ports found")[0].splitlines()[-1], "it warns when there are more than four (the test machine has its own)")
    if found[:4] == ["enp1s0", "enp2s0", "enp3s0", "enp4s0"]:
        ok(True, "the first four are the test ports, so the installer picks by itself")
    else:
        # Some test machines have a port of their own that sorts between the test ports. The installer would
        # take it as a box port and cut the machine off (seen on Ubuntu 24.04, 24 Dec 2026): name the four.
        env["CHAOSBOX_PORTS"] = "enp1s0 enp2s0 enp3s0 enp4s0"
        r = subprocess.run(["sh", os.path.join(HERE, "install.sh"), "check"], capture_output=True, text=True, env=env)
        ok("four wired ports found: enp1s0 enp2s0 enp3s0 enp4s0" in r.stdout, "with the four ports named, the check takes those")
    ok("Nothing was changed" in r.stdout and not os.path.exists("/etc/chaosbox.conf")
       and not os.path.exists("/etc/systemd/system/chaosbox.service"), "the check changes nothing")
    ok(os.path.isfile(rep) and "Network ports" in open(rep).read(), "the check saves its report beside the script")
    r = subprocess.run(["sh", os.path.join(HERE, "install.sh"), "something"], capture_output=True, text=True)
    ok(r.returncode != 0 and not os.path.exists("/etc/chaosbox.conf"), "an unknown word installs nothing")

    r = subprocess.run(["sh", os.path.join(HERE, "install.sh")], capture_output=True, text=True, env=env)
    print(r.stdout[-3000:], r.stderr[-3000:])
    if not ok(r.returncode == 0 and "STOPPED" not in r.stdout, "install.sh ran to its end and does not say that it stopped"):
        print(sh("journalctl -u chaosbox -n 60 --no-pager", check=False))
        return 1
    ok("READY" in r.stdout and "192.168.77.1" in r.stdout, "it prints the addresses of the page, the service port too")
    ok(sh("systemctl is-active chaosbox", check=False).strip() == "active", "the service runs")
    ok(sh("systemctl is-enabled chaosbox", check=False).strip() == "enabled", "the service starts with the computer")
    ok(os.path.isfile("/etc/systemd/network/10-chaosbox-service.network"), "the service port file is written")
    ok(oct(os.stat("/etc/chaosbox.conf").st_mode & 0o777) == "0o600", "the settings file is readable by root only")
    c = conf()
    text = open(rep).read()
    ok("Step reached: ready" in text and "service: active" in text, "the installation saves its report too")
    ok(c["TOKEN"] not in text, "the access code is not in the report")
    ok([c[k] for k in ("PORT_PLC", "PORT_DEVICES", "PORT_LOAD", "PORT_TEST_RECV")] == ["enp1s0", "enp2s0", "enp3s0", "enp4s0"],
       "the four ports got their roles in order, the test machine's own port was left alone")

    with open("/etc/systemd/network/05-chaosbox-ports.network") as f:
        ok("Name=enp1s0 enp2s0 enp3s0 enp4s0" in f.read(), "the system is told to leave the four ports alone")
    with open("/etc/NetworkManager/conf.d/10-chaosbox.conf") as f:
        t = f.read()
    ok(all(f"interface-name:{p};" in t for p in ("enp1s0", "enp2s0", "enp3s0", "enp4s0", "cbbr0")) and "interface-name:enx*" in t,
       "NetworkManager is told the same, and to leave the bridge and the service port alone")
    ok(sh("systemctl is-enabled sleep.target", check=False).strip() == "masked"
       and sh("systemctl is-enabled suspend.target", check=False).strip() == "masked", "the computer can no longer go to sleep")
    if os.environ.get("WITH_NM"):
        ok("NOTE       this Ubuntu runs its network with NetworkManager" in text, "the report says that NetworkManager runs the network")
        ok(sh("systemctl is-enabled systemd-networkd-wait-online.service", check=False).strip() == "masked",
           "the start of the computer does not wait for a network of systemd-networkd")
        time.sleep(3)
        after = sh("nmcli -t -f DEVICE,STATE device", check=False)
        print("NetworkManager after the installation:\n" + after)
        st = {l.split(":")[0]: l.split(":")[1] for l in after.splitlines() if ":" in l}
        if nm_managed:
            ok(all(st.get(p) == "unmanaged" for p in ("enp1s0", "enp2s0", "enp3s0", "enp4s0", "cbbr0")),
               "NetworkManager managed the four ports before and leaves them and the bridge alone now")
        else:
            print("NOT PROVEN: NetworkManager did not manage the virtual test ports before the installation either")
        ok(not any(has for has in [sh(f"ip -4 -o addr show dev {p}", check=False).strip() for p in ("enp1s0", "enp2s0", "enp3s0", "enp4s0", "cbbr0")]),
           "none of the ports and not the bridge has an address")
    time.sleep(2)
    lst = sh("networkctl list --no-pager", check=False)
    print(lst)
    ok(all(any(p in line and "unmanaged" in line for line in lst.splitlines()) for p in ("enp1s0", "enp2s0", "enp3s0", "enp4s0")),
       "and it does: the four ports are unmanaged, so nothing but the program speaks on them")
    ok(not os.path.exists("/etc/netplan/60-chaosbox-wifi.yaml"), "no WiFi was asked for, none was set up")

    page = Page()
    st = page.up()
    if not ok(bool(st) and st["version"] == VERSION, f"the page answers with version {VERSION}"):
        print(sh("journalctl -u chaosbox -n 60 --no-pager", check=False))
        return 1
    box = page.call("/api/box")
    ok(box["bridge"]["up"] and box["bridge"]["lldp_passes"] and not box["bridge"]["has_address"],
       "bridge up, LLDP passes, no address on it")
    ok(box["disturb"]["netem_ok"], "disturbance function of Linux present: " + str(box["disturb"].get("netem_problem", "")))
    ok(box["disturb"]["gap_ok"], "frame gap filter loads: " + str(box["disturb"].get("gap_problem", "")))
    system = page.call("/api/system")
    ok(system["managed"] and system["update"]["available"] and system["update"]["current"] == f"{VERSION}-installed",
       "the page knows it is the installed service and which version runs")
    ok([p["name"] for p in system["ports"]["ports"] if p["role"]] == ["enp1s0", "enp2s0", "enp3s0", "enp4s0"],
       "Ports shows the four sockets")

    # first-day tests on the bench loop, through the page
    for test in ("bridge", "transparent", "lldp", "netem", "drop", "break", "jitter", "gapfilter", "gap"):
        r = page.call("/api/firsttest", {"test": test, "bench_confirmed": True})
        if not r.get("ok", True) and r.get("error"):
            ok(False, f"first-day test {test} did not start: {r['error']}")
            continue
        t, res = time.time(), None
        while time.time() - t < 90:
            v = page.call("/api/box")["first_tests"]
            res = next(x for x in v["tests"] if x["id"] == test)
            if not v["running"] and res.get("utc"):
                break
            time.sleep(0.5)
        ok(bool(res and res.get("ok")), f"first-day test {test}: {json.dumps(res.get('detail') if res else None)[:300]}")

    # the frame gap test ten more times: every gap that lies wholly inside the run is exactly 3 frames,
    # and nothing is lost that the filter did not delete
    for n in range(int(os.environ.get("CHAOSBOX_GAP_ROUNDS", "10"))):
        time.sleep(float(os.environ.get("ROUND_PAUSE", "0")))
        kernel_says(f"before frame gap round {n + 2}")
        trace(f"round {n + 2}: asking for the gap test")
        page.call("/api/firsttest", {"test": "gap", "bench_confirmed": True})
        trace(f"round {n + 2}: asked, now waiting")
        t, res = time.time(), None
        while time.time() - t < 90:
            v = page.call("/api/box")["first_tests"]
            res = next(x for x in v["tests"] if x["id"] == "gap")
            if not v["running"] and res.get("utc") and res.get("utc") != locals().get("last_utc"):
                break
            trace(f"round {n + 2}: running={v['running']} after {time.time() - t:.1f} s, disturbance={json.dumps(page.call('/api/status').get('disturbance', {}))[:60]}")
            time.sleep(0.5)
        last_utc = res.get("utc")
        d = res.get("detail") or {}
        ok(bool(res.get("ok")) and d.get("filter_deleted") == d.get("lost") and d.get("cut_by_end") == 0 and d.get("gap_lengths") == [3],
           f"frame gaps, round {n + 2}: gaps at {d.get('gap_at')}, lost {d.get('lost')}, filter deleted {d.get('filter_deleted')}, cut by end {d.get('cut_by_end')}")

    kernel_says("after the frame gap rounds")

    # restart from the page
    p0 = pid()
    ok(page.call("/api/system/power", {"action": "restart"}).get("ok"), "restart asked from the page")
    ok(bool(page.up(since_pid=p0)), "the program came back after the restart")

    # the port roles from the page
    p0 = pid()
    r = page.call("/api/system/ports", {"PORT_PLC": "enp2s0", "PORT_DEVICES": "enp1s0", "PORT_LOAD": "enp3s0", "PORT_TEST_RECV": "enp4s0"})
    ok(r.get("changed"), "port roles changed from the page: " + json.dumps(r))
    ok(bool(page.up(since_pid=p0)), "the program came back with the new roles")
    ok(page.call("/api/box")["ports"]["a"]["name"] == "enp2s0", "port A is now the other socket")
    p0 = pid()
    page.call("/api/system/ports", {"PORT_PLC": "enp1s0", "PORT_DEVICES": "enp2s0", "PORT_LOAD": "enp3s0", "PORT_TEST_RECV": "enp4s0"})
    page.up(since_pid=p0)
    ok(page.call("/api/box")["ports"]["a"]["name"] == "enp1s0", "and back again")

    # a new version by zip
    info = page.call("/api/update/upload", raw=version_zip("9.9.9"))
    ok(info.get("ok") and info["staged"]["version"] == "9.9.9", "new version uploaded and checked: " + json.dumps(info)[:200])
    r = page.call("/api/update/install", {})
    ok(r.get("ok"), "install asked: " + json.dumps(r))
    ok(bool(page.up(version="9.9.9")), "version 9.9.9 runs")
    time.sleep(30)        # after 20 s up, the new version counts as started
    u = page.call("/api/system")["update"]
    ok(not u["pending"] and u["previous"] == f"{VERSION}-installed", "it counts as started, the one before is kept: " + json.dumps(u))

    # a broken version: the box takes it back by itself
    info = page.call("/api/update/upload", raw=version_zip("9.9.10", broken=True))
    ok(info.get("ok"), "broken version uploaded (its files are in order, it just cannot start)")
    page.call("/api/update/install", {})
    time.sleep(3)
    st = page.up(timeout=90, version="9.9.9")
    ok(bool(st), "after two failed starts the box is back on 9.9.9 by itself")
    u = page.call("/api/system")["update"]
    ok(u["failed"].startswith("9.9.10-"), "and the page says which version did not start: " + json.dumps(u))

    # back to the installed version by hand
    r = page.call("/api/update/rollback", {})
    ok(not r.get("ok"), "nothing to go back to after the automatic fallback (the one before was used up): " + json.dumps(r))
    info = page.call("/api/update/upload", raw=version_zip("9.9.11"))
    page.call("/api/update/install", {})
    ok(bool(page.up(version="9.9.11")), "version 9.9.11 runs")
    p0 = pid()
    ok(page.call("/api/update/rollback", {}).get("ok"), "going back asked")
    ok(bool(page.up(version="9.9.9", since_pid=p0)), "back on 9.9.9")

    # clock, diagnostics
    r = page.call("/api/system/clock", {"server": "127.0.0.1"})
    ok(r.get("ok") and r["clock"]["state"] in ("ok", "warn", "error"), "clock check answers: " + json.dumps(r)[:200])
    z = zipfile.ZipFile(io.BytesIO(page.call("/api/system/diagnostics")))
    log = z.read("program-log.txt").decode("utf-8", "replace")
    ok("pnlast" in log or "Chaos Box" in log or "python" in log, "diagnostics holds the program's own log")
    ok(all(page.token.encode() not in z.read(n) for n in z.namelist()), "the access code is nowhere in the diagnostics")

    # a disturbance left running when the program is stopped must not stay on the link
    r = page.call("/api/placement", {"source": "manual", "a": {"ip": "192.168.1.1"}, "b": {"ip": "192.168.1.5"}})
    ok(r.get("ok"), "placement typed by hand: " + json.dumps(r)[:200])
    r = page.call("/api/disturb", {"fault": "drop", "level": 50, "time_s": 300})
    ok(r.get("ok"), "a disturbance started: " + json.dumps(r)[:200])
    ok("netem" in sh("tc qdisc show dev enp1s0") + sh("tc qdisc show dev enp2s0"), "it is on the ports")
    sh("systemctl kill -s KILL chaosbox")       # the hardest way to die
    time.sleep(1)
    ok(bool(page.up()), "the program is started again by the system")
    q = sh("tc qdisc show dev enp1s0") + sh("tc qdisc show dev enp2s0")
    ok("netem" not in q, "nothing of the disturbance is left on the ports")
    ok(q.count("clsact") == 2, "the frame gap filter is back on both ports (it stays there, switched off)")

    def first_test(name):
        page.call("/api/firsttest", {"test": name, "bench_confirmed": True})
        t = time.time()
        while time.time() - t < 60:
            v = page.call("/api/box")["first_tests"]
            if not v["running"]:
                return next(x for x in v["tests"] if x["id"] == name)
            time.sleep(0.5)
        return {}

    # the same with frame gaps: killed in the middle, the new program must not go on deleting frames
    r = page.call("/api/disturb", {"fault": "gap", "level": 3, "every_s": 1, "time_s": 300})
    ok(r.get("ok"), "a frame gap disturbance started: " + json.dumps(r)[:200])
    time.sleep(1.5)
    sh("systemctl kill -s KILL chaosbox")
    time.sleep(1)
    ok(bool(page.up()), "the program is started again by the system")
    res = first_test("transparent")
    ok(bool(res.get("ok")), "after that nothing is deleted: " + json.dumps(res.get("detail"))[:200])
    res = first_test("gap")
    ok(bool(res.get("ok")), "and frame gaps still work: " + json.dumps((res.get("detail") or {}).get("gap_at")))
    sh("systemctl stop chaosbox")
    ok("cbbr0" in sh("ip -br link show master cbbr0", check=False) or "enp1s0" in sh("ip -br link show master cbbr0", check=False),
       "with the program stopped the bridge stays up, so traffic keeps passing")
    q = sh("tc qdisc show dev enp1s0") + sh("tc qdisc show dev enp2s0")
    ok("netem" not in q and "clsact" not in q, "and the ports are clean")

    # the installer can be run again at any time (to set up the WiFi later): same settings, page back
    r = subprocess.run(["sh", os.path.join(HERE, "install.sh")], capture_output=True, text=True, env=env)
    ok(r.returncode == 0 and "READY" in r.stdout and "STOPPED" not in r.stdout, "install.sh can be run a second time: " + r.stdout[-300:])
    ok(conf()["TOKEN"] == c["TOKEN"], "the access code and the settings are kept")
    ok(bool(page.up()), "and the page answers again")
    q = sh("tc qdisc show dev enp1s0") + sh("tc qdisc show dev enp2s0")
    ok("netem" not in q, "with clean ports")
    # signed versions (0.3.11): with our key in the box, only a zip with the right signature is taken
    import base64
    work = tempfile.mkdtemp()
    def signed_upload(data, key=None):
        h = {"X-PNLast-Token": page.token, "Content-Type": "application/zip"}
        if key:
            zf = os.path.join(work, "v.zip")
            with open(zf, "wb") as f:
                f.write(data)
            sh(f"rm -f {zf}.sig; ssh-keygen -Y sign -f {key} -n chaosbox-release {zf} 2>/dev/null")
            h["X-Chaosbox-Signature"] = base64.b64encode(open(zf + ".sig", "rb").read()).decode()
        try:
            with urllib.request.urlopen(urllib.request.Request(page.base + "/api/update/upload", data=data, method="POST", headers=h), timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())
    for k in ("ours", "theirs"):
        sh(f"ssh-keygen -q -t ed25519 -N '' -C test -f {work}/{k}")
    z = version_zip("9.9.30")
    r = page.call("/api/update/key", {"key": open(f"{work}/ours.pub").read().strip()})
    ok(bool(r.get("ok")) and r["signing"]["key_set"] and r["signing"]["tool"], "signing: our key is put in from the page, and the box can check signatures")
    r = signed_upload(z)
    ok(not r.get("ok") and "only takes signed" in r.get("error", ""), "signing: a zip without a signature is refused")
    r = signed_upload(z, f"{work}/theirs")
    ok(not r.get("ok") and "does NOT fit" in r.get("error", ""), "signing: a zip signed with another key is refused")
    r = signed_upload(z, f"{work}/ours")
    ok(bool(r.get("ok")) and r["staged"]["signed"] is True, "signing: the zip signed with our key is taken: " + json.dumps(r)[:160])
    page.call("/api/update/discard", {})
    r = page.call("/api/update/key", {"key": open(f"{work}/theirs.pub").read().strip()})
    ok(not r.get("ok") and "service port" in r.get("error", ""), "signing: the key cannot be swapped from the page, only on the service port")

    # an access code that begins with "-" (0.3.8 and older made one in about 1 install of 64, and the
    # program then never started: "argument --token: expected one argument")
    sh("sed -i 's/^TOKEN=.*/TOKEN=-Ab_cd-Ef12/' /etc/chaosbox.conf && systemctl restart chaosbox")
    page.token = "-Ab_cd-Ef12"
    ok(bool(page.up()), 'the program starts with an access code that begins with "-"')
    r = subprocess.run(["sh", os.path.join(HERE, "install.sh")], capture_output=True, text=True, env=env)
    ok(r.returncode == 0 and "STOPPED" not in r.stdout and bool(page.up()), "and the installer runs with it too")
    print("ALL OK" if not fails else f"{fails} FAILED")
    if fails:
        print(sh("journalctl -u chaosbox -n 120 --no-pager", check=False))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
