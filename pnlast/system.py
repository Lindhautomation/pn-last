"""What the operator otherwise needs a command prompt for (Mattias 20 Dec 2026: everything in the app).

- which wired port has which role (written to the settings file of the service)
- restart and shut down of the box, and one file with everything needed for fault finding
- the clock of the box against a time server chosen on the page (measured, never set)
- a new version by uploading its zip; the version before it is kept and can be taken back

Nothing here sends anything on the PROFINET ports. The time question goes to the server the
operator typed, over the control link.

Layout of an installed box (made by install.sh):
    <install_dir>/versions/<name>/   one folder per version (the program runs from the current one)
    <install_dir>/current            text file: name of the version that runs
    <install_dir>/previous           text file: the version before it
    <install_dir>/pending            text file: start attempts of a new version (start.sh counts, we remove it)
    <install_dir>/failed             text file: a version that did not start and was taken back by start.sh
Text files and no links, so the same code and tests run on Windows.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from datetime import datetime, timezone

from . import VERSION, ntp
from .box import BoxError

ROLES = (("PORT_PLC", "Port A of the bridge, towards the PLC"),
         ("PORT_DEVICES", "Port B of the bridge, towards the devices"),
         ("PORT_LOAD", "Net load and sender of the bench loop"),
         ("PORT_TEST_RECV", "Receiver of the bench loop"))
CLOCK_WARN_S = 0.5            # offset above this gets a warning (proposal; logs are matched by time)
CLOCK_EVERY_S = 3600.0        # one question an hour, like the analyzer
UPDATE_MAX_BYTES = 20 * 1024 * 1024
UPDATE_MAX_UNPACKED = 60 * 1024 * 1024
UPDATE_MAX_FILES = 2000
UPDATE_NEEDS = ("pnlast/__init__.py", "pnlast/__main__.py", "pnlast/server.py", "pnlast/web/index.html")
STARTED_OK_S = 20.0           # a new version that has run this long is taken as started
SERVER_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?$")
VERSION_RE = re.compile(r'^VERSION\s*=\s*"(\d+\.\d+\.\d+)"', re.M)
SECRET_RE = re.compile(r"^(TOKEN\s*=).*$", re.M)


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


class System:
    def __init__(self, state_dir: str, simulate: bool = False, conf_path: str | None = None,
                 install_dir: str | None = None, sim_ports: list[str] | None = None,
                 sys_net: str = "/sys/class/net", service: str = "chaosbox", service_addr: str = "",
                 web_port: int = 8470):
        self.service_addr, self.web_port = service_addr, web_port
        self.state_dir, self.simulate = state_dir, simulate
        os.makedirs(state_dir, exist_ok=True)
        self.conf_path = conf_path or (os.path.join(state_dir, "chaosbox.conf") if simulate else None)
        self.install_dir = install_dir
        self.sim_ports = sim_ports or ["portA", "portB", "portC", "portD"]
        self.sys_net = sys_net
        self.service = service
        # the installed service says so itself; a program started by hand has no service to restart
        self.managed = simulate or bool(os.environ.get("CHAOSBOX_MANAGED"))
        self.actions: list[str] = []             # what a simulated box would have done
        self.query = self._sim_query if simulate else ntp.offset
        self.settings: dict = {}
        try:
            with open(os.path.join(state_dir, "settings.json"), encoding="utf-8") as f:
                self.settings = json.load(f)
        except (OSError, ValueError):
            pass
        self.clock: dict = {}
        self._link: dict[str, tuple[bool, float]] = {}
        self._started = time.monotonic()
        self._lock = threading.Lock()
        if simulate and not os.path.isfile(self.conf_path):
            _write(self.conf_path, "".join(f"{k}={p}\n" for (k, _), p in zip(ROLES, self.sim_ports)) + "TOKEN=simulated\nPORT=8470\n")
        threading.Thread(target=self._background, daemon=True).start()

    # ------------------------------------------------------------ background
    def _background(self) -> None:
        t_clock = None
        while True:
            if self.time_server and (t_clock is None or time.monotonic() - t_clock >= CLOCK_EVERY_S):
                t_clock = time.monotonic()
                self.clock_check()
            if self.install_dir and time.monotonic() - self._started >= STARTED_OK_S:
                self.update_started_ok()
            time.sleep(5)

    # ------------------------------------------------------------ ports
    def _conf(self) -> dict:
        out = {}
        for line in _read(self.conf_path).splitlines() if self.conf_path else []:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _wired(self) -> list[dict]:
        if self.simulate:
            return [{"name": p, "mac": f"02:00:00:00:00:{i + 1:02x}", "link": i < 2, "speed_mbit": 100 if i < 2 else None,
                     "usb": False} for i, p in enumerate(self.sim_ports)] + (
                [{"name": "usb-service", "mac": "02:00:00:00:00:05", "link": True, "speed_mbit": 1000, "usb": True}]
                if self.service_addr else [])
        out, conf = [], self._conf()
        roles = {conf.get(k) for k, _ in ROLES}
        try:
            names = sorted(os.listdir(self.sys_net))
        except OSError:
            return out
        for n in names:
            base = os.path.join(self.sys_net, n)
            # physical and wired: has a device behind it and is not a WiFi card
            # (a port that already has a role is shown whatever it is, so it can always be changed)
            if n not in roles and (not os.path.exists(os.path.join(base, "device"))
                                   or os.path.exists(os.path.join(base, "wireless"))
                                   or os.path.exists(os.path.join(base, "phy80211"))):
                continue
            speed = _read(os.path.join(base, "speed"))
            out.append({"name": n, "mac": _read(os.path.join(base, "address")),
                        # a USB network adapter is the service port and never a PROFINET port
                        "usb": _read(os.path.join(base, "device", "modalias")).startswith("usb:"),
                        "link": _read(os.path.join(base, "carrier")) == "1",
                        "speed_mbit": int(speed) if speed.isdigit() and int(speed) > 0 else None})
        return out

    def ports_view(self) -> dict:
        conf, now = self._conf(), time.monotonic()
        ports = self._wired()
        for p in ports:
            was = self._link.get(p["name"])
            if was is None or was[0] != p["link"]:
                self._link[p["name"]] = (p["link"], now if was is not None else 0.0)
            t = self._link[p["name"]][1]
            p["changed_s"] = round(now - t, 1) if t else None      # seconds since the link came or went
            p["role"] = next((k for k, _ in ROLES if conf.get(k) == p["name"]), "")
        return {"available": bool(self.conf_path and (self.simulate or os.path.isfile(self.conf_path))),
                "roles": [{"key": k, "title": t, "port": conf.get(k, "")} for k, t in ROLES], "ports": ports}

    def set_ports(self, body: dict) -> dict:
        if not self.ports_view()["available"]:
            raise BoxError("the port settings cannot be changed here: this program was not installed as the service")
        names = {p["name"] for p in self._wired() if not p["usb"]}
        want = {k: str(body.get(k) or "").strip() for k, _ in ROLES}
        for (k, title), v in zip(ROLES, want.values()):
            if v not in names:
                raise BoxError(f"choose a port for: {title}")
        if len(set(want.values())) != len(ROLES):
            raise BoxError("each port can have only one role")
        if all(self._conf().get(k) == v for k, v in want.items()):
            return {"ok": True, "changed": False}
        lines, seen = [], set()
        for line in _read(self.conf_path).splitlines():
            k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
            if k in want:
                lines.append(f"{k}={want[k]}")
                seen.add(k)
            else:
                lines.append(line)
        lines += [f"{k}={v}" for k, v in want.items() if k not in seen]
        _write(self.conf_path, "\n".join(lines) + "\n")
        if not self.simulate:
            os.chmod(self.conf_path, 0o600)
        self.power("restart")
        return {"ok": True, "changed": True, "restarting": True}

    # ------------------------------------------------------------ service port
    def service_view(self) -> dict:
        """The USB network adapter with the fixed address, where a laptop on a cable always reaches the page."""
        adapters = [p for p in self._wired() if p["usb"]]
        return {"configured": bool(self.service_addr), "address": self.service_addr,
                "url": f"http://{self.service_addr}:{self.web_port}/" if self.service_addr else "",
                "adapters": [{"name": p["name"], "link": p["link"]} for p in adapters]}

    # ------------------------------------------------------------ restart, shut down
    def power(self, action: str) -> dict:
        cmd = {"restart": ["systemctl", "restart", self.service], "shutdown": ["systemctl", "poweroff"]}.get(action)
        if not cmd:
            raise BoxError("unknown action")
        if not self.managed:
            raise BoxError("not possible here: this program was started by hand and not as the installed service")
        self.actions.append(action)
        if not self.simulate:
            # answer the page first, then act
            threading.Timer(1.0, lambda: subprocess.run(cmd, capture_output=True)).start()
        return {"ok": True, "action": action}

    # ------------------------------------------------------------ clock
    @property
    def time_server(self) -> str:
        return str(self.settings.get("time_server") or "")

    def _sim_query(self, server: str) -> dict:
        return {"server": server, "offset_s": 0.12, "delay_s": 0.004, "simulated": True}

    def set_time_server(self, server: str) -> dict:
        server = str(server or "").strip()
        if server and not SERVER_RE.match(server):
            raise BoxError("type the name or the address of the time server, for example 192.168.1.1 or pool.ntp.org")
        self.settings["time_server"] = server
        _write(os.path.join(self.state_dir, "settings.json"), json.dumps(self.settings, indent=1))
        self.clock = {}
        return self.clock_check() if server else self.clock_view()

    def clock_check(self) -> dict:
        if not self.time_server:
            raise BoxError("no time server is chosen")
        r = self.query(self.time_server)
        self.clock = {**r, "utc": _utc()}
        return self.clock_view()

    def clock_view(self) -> dict:
        c = dict(self.clock)
        off = c.get("offset_s")
        return {"server": self.time_server, "last": c or None, "warn_s": CLOCK_WARN_S, "now": time.time(),
                "state": "none" if not self.time_server else "unknown" if not c else "error" if "error" in c
                else "warn" if abs(off) > CLOCK_WARN_S else "ok"}

    # ------------------------------------------------------------ diagnostics
    def diagnostics(self, parts: dict, secrets: tuple = ()) -> tuple[str, bytes]:
        """One zip for fault finding. `parts` = what the server knows (status, box). No access code in it:
        every place where the code stands is blanked, in every file (the program's own log names it at start)."""
        hide = [x for x in {*secrets, self._conf().get("TOKEN", "")} if x and len(x) >= 4]

        def clean(text: str) -> str:
            for x in hide:
                text = text.replace(x, "(removed)")
            return SECRET_RE.sub(r"\1(removed)", text)

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("read-me.txt", f"Chaos Box diagnostics, version {VERSION}, made {_utc()} UTC.\n"
                       "The access code of the web page is removed. The addresses of the neighbours in the rig are in here.\n")
            for name, data in parts.items():
                z.writestr(f"{name}.json", clean(json.dumps(data, indent=1, default=str)))
            z.writestr("system.json", clean(json.dumps(self.view(), indent=1, default=str)))
            if self.conf_path:
                z.writestr("settings-file.txt", clean(_read(self.conf_path)))
            for f in sorted(os.listdir(self.state_dir)):
                if f.endswith(".json"):
                    z.writestr("state/" + f, clean(_read(os.path.join(self.state_dir, f))))
            if not self.simulate:
                for name, cmd in (("program-log.txt", ["journalctl", "-u", self.service, "-n", "3000", "--no-pager"]),
                                  ("ports.txt", ["ip", "-s", "-d", "link"]), ("addresses.txt", ["ip", "-br", "addr"]),
                                  ("disturbances.txt", ["tc", "-s", "qdisc", "show"]), ("system.txt", ["uname", "-a"]),
                                  ("time.txt", ["timedatectl"])):
                    try:
                        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                        z.writestr(name, clean(r.stdout + r.stderr))
                    except (OSError, subprocess.SubprocessError) as e:
                        z.writestr(name, f"could not be read: {e}\n")
        return f"chaosbox-diagnostics-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.zip", buf.getvalue()

    # ------------------------------------------------------------ update
    def _p(self, *a: str) -> str:
        return os.path.join(self.install_dir, *a)

    def update_view(self) -> dict:
        if not self.install_dir or not _read(self._p("current")):
            return {"available": False, "version": VERSION,
                    "why": "this program was not installed as the service, so a new version cannot be put in from the page"}
        staged = None
        try:
            with open(self._p("staged.json"), encoding="utf-8") as f:
                staged = json.load(f)
        except (OSError, ValueError):
            pass
        return {"available": True, "version": VERSION, "current": _read(self._p("current")),
                "previous": _read(self._p("previous")), "staged": staged, "failed": _read(self._p("failed")),
                "pending": os.path.isfile(self._p("pending"))}

    def update_upload(self, data: bytes) -> dict:
        """Check an uploaded zip and unpack it beside the running version. Nothing is switched yet."""
        if not self.update_view()["available"]:
            raise BoxError(self.update_view()["why"])
        if len(data) > UPDATE_MAX_BYTES:
            raise BoxError("the file is too large to be a Chaos Box version")
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            infos = z.infolist()
        except zipfile.BadZipFile:
            raise BoxError("this is not a zip file")
        files = [i for i in infos if not i.is_dir()]
        if len(infos) > UPDATE_MAX_FILES or sum(i.file_size for i in files) > UPDATE_MAX_UNPACKED:
            raise BoxError("the zip file holds too much to be a Chaos Box version")
        tops = {i.filename.split("/", 1)[0] for i in infos}
        prefix = tops.pop() + "/" if len(tops) == 1 and all("/" in i.filename for i in files) else ""
        for i in infos:
            n = i.filename
            if n.startswith(("/", "\\")) or ".." in n.replace("\\", "/").split("/") or ":" in n \
                    or (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise BoxError(f"the zip file holds a path that is not allowed: {n}")
        names = {i.filename[len(prefix):] for i in files}
        missing = [n for n in UPDATE_NEEDS if n not in names]
        if missing:
            raise BoxError("this zip file is not a Chaos Box version: " + ", ".join(missing) + " is missing")
        m = VERSION_RE.search(z.read(prefix + "pnlast/__init__.py").decode("utf-8", "replace"))
        if not m:
            raise BoxError("the zip file does not say which version it is")
        version, sha = m.group(1), hashlib.sha256(data).hexdigest()
        for i in files:      # a file that cannot even be read as Python never gets installed
            if i.filename.endswith(".py"):
                try:
                    compile(z.read(i), i.filename, "exec")
                except (SyntaxError, ValueError) as e:
                    raise BoxError(f"the version in the zip file is damaged: {i.filename}: {e}")
        with self._lock:
            self.update_discard()
            name = f"{version}-{sha[:8]}"
            dest = self._p("staged", name)
            for i in files:
                out = os.path.join(dest, *i.filename[len(prefix):].split("/"))
                os.makedirs(os.path.dirname(out), exist_ok=True)
                with open(out, "wb") as f:
                    f.write(z.read(i))
            info = {"name": name, "version": version, "sha256": sha, "size": len(data), "files": len(files),
                    "uploaded_utc": _utc(), "same_as_running": name == _read(self._p("current"))}
            _write(self._p("staged.json"), json.dumps(info, indent=1))
        return info

    def update_discard(self) -> dict:
        shutil.rmtree(self._p("staged"), ignore_errors=True)
        try:
            os.remove(self._p("staged.json"))
        except OSError:
            pass
        return {"ok": True}

    def update_install(self) -> dict:
        st = self.update_view().get("staged")
        if not st:
            raise BoxError("no uploaded version waits to be installed")
        if st["same_as_running"]:
            raise BoxError("this is the version that already runs")
        with self._lock:
            cur, dest = _read(self._p("current")), self._p("versions", st["name"])
            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(self._p("versions"), exist_ok=True)
            shutil.move(self._p("staged", st["name"]), dest)
            _write(self._p("previous"), cur)
            _write(self._p("pending"), "0")
            _write(self._p("current"), st["name"])
            for f in ("failed", "staged.json"):
                try:
                    os.remove(self._p(f))
                except OSError:
                    pass
        self.power("restart")
        return {"ok": True, "installed": st["name"], "previous": cur, "restarting": True}

    def update_rollback(self) -> dict:
        prev, cur = _read(self._p("previous")) if self.install_dir else "", _read(self._p("current")) if self.install_dir else ""
        if not prev or not os.path.isdir(self._p("versions", prev)):
            raise BoxError("no earlier version is kept on this box")
        with self._lock:
            _write(self._p("current"), prev)
            _write(self._p("previous"), cur)
            try:
                os.remove(self._p("pending"))
            except OSError:
                pass
        self.power("restart")
        return {"ok": True, "installed": prev, "previous": cur, "restarting": True}

    def update_started_ok(self) -> None:
        """The running version has stayed up: stop counting its starts and keep only it and the one before."""
        if not os.path.isfile(self._p("pending")):
            return
        try:
            os.remove(self._p("pending"))
        except OSError:
            return
        keep = {_read(self._p("current")), _read(self._p("previous"))}
        try:
            for d in os.listdir(self._p("versions")):
                if d not in keep:
                    shutil.rmtree(self._p("versions", d), ignore_errors=True)
        except OSError:
            pass

    # ------------------------------------------------------------
    def view(self) -> dict:
        return {"managed": self.managed, "simulate": self.simulate, "ports": self.ports_view(),
                "clock": self.clock_view(), "update": self.update_view(), "service": self.service_view(), "sim_actions": self.actions[-5:]}
