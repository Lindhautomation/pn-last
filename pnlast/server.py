"""Remote control: REST API and web page (phase 2).

`pnlast serve` runs on the box (or the laptop). The laptop's browser connects over the
control link (WiFi). One scenario runs at a time. While a run is active the controlling
page or script must send a heartbeat; if it stops for `deadman_s` seconds (laptop asleep,
WiFi gone), sending stops by itself.
"""
from __future__ import annotations

import base64
import glob
import json
import os
import platform
import re
import secrets
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import VERSION, adapters as A, facit, guards, ntp
from . import frames as F
from .box import Box, BoxError
from .disturb import Disturber
from .faults import describe as describe_fault
from .engine import Engine, Stop, StepLog
from .modules import KNOWN_PARAMS, MODULES, ScenarioError
from .scenario import DEFAULT_LIMITS, check_limits, describe, parse, tomllib
from .senders import NullSender, open_sender

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.toml$")
OWN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,59}\.toml$")     # scripts saved from the page
OWN_MAX_BYTES, OWN_MAX_FILES = 64_000, 200
LOG_RE = re.compile(r"^pnlast-[A-Za-z0-9_.\-]+\.(jsonl|facit\.json)$")
RATE_HISTORY = 600  # seconds of rate records kept for the live view


class Busy(Exception):
    pass


class Controller:
    """Owns the load adapter and at most one running scenario."""

    def __init__(self, adapter, scenarios_dir: str, log_dir: str, protect: list[str],
                 simulate: bool = False, allow_ipv4: bool = False, ntp_server: str | None = None,
                 deadman_s: float = DEFAULT_LIMITS.deadman_s, box: Box | None = None, system=None,
                 own_dir: str | None = None):
        self.adapter = adapter
        self.scenarios_dir = scenarios_dir
        self.own_dir = own_dir          # scripts saved from the page: kept outside the program, so they survive a new version
        self.log_dir = log_dir
        self.protect = protect
        self.simulate = simulate
        self.allow_ipv4 = allow_ipv4
        self.ntp_server = ntp_server
        self.deadman_s = deadman_s
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.stop: Stop | None = None
        self.log: StepLog | None = None
        self.state = "idle"          # idle | running | stopping
        self.last: dict = {}         # summary of the last finished run
        self.current: dict = {}
        self.rates: list[dict] = []
        self.heartbeat = time.monotonic()
        self.system = system         # ports, clock, restart, update (see system.py); None on a pure load tool
        if system and system.time_server and not ntp_server:
            self.ntp_server = system.time_server
        self.box = box               # the inline part (bridge, placement); None on a pure load tool
        self.dist = Disturber(box, log_dir) if box else None
        self.tests = None
        self.move: dict | None = None            # set while a script waits for the operator to move the box
        self.move_pressed = threading.Event()
        if box:
            from .firsttest import FirstTests
            self.tests = FirstTests(box, self.dist)
        threading.Thread(target=self._deadman_loop, daemon=True).start()

    # ------------------------------------------------------------ scenarios
    def src_mac(self) -> bytes:
        return F.mac(self.adapter.mac) if self.adapter else F.DEFAULT_SRC_MAC

    def _script_files(self) -> list[tuple[str, str, bool]]:
        """(name, path, own) of every script: the ones that come with the program, then the saved ones."""
        out = [(os.path.basename(p), p, False) for p in sorted(glob.glob(os.path.join(self.scenarios_dir, "*.toml")))]
        if self.own_dir:
            out += [(os.path.basename(p), p, True) for p in sorted(glob.glob(os.path.join(self.own_dir, "*.toml")))]
        return out

    def list_scenarios(self) -> list[dict]:
        out = []
        for name, path, own in self._script_files():
            item = {"name": name, "own": own}
            try:
                text = self.scenario_text(name)
                sc = parse(tomllib.loads(text), self.src_mac(), name)
                item.update(title=sc.name, network=sc.network, steps=len(sc.steps), duration_s=sc.duration_s,
                            ok=not check_limits(sc),
                            ok_with_high=not check_limits(sc, allow_high=True),
                            ok_with_disruptive=not check_limits(sc, allow_disruptive=True),
                            ok_with_both=not check_limits(sc, allow_high=True, allow_disruptive=True))
            except (ScenarioError, ValueError, tomllib.TOMLDecodeError) as e:
                item.update(error=str(e))
            out.append(item)
        return out

    def scenario_text(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise ScenarioError("bad scenario name")
        for n, path, _own in self._script_files():
            if n == name:
                with open(path, encoding="utf-8") as f:
                    return f.read()
        raise ScenarioError(f"there is no script named {name}")

    def save_script(self, body: dict) -> dict:
        """Save a script written or uploaded on the page. It is checked like any script before it is kept:
        one that cannot be read is refused. Limits are checked again at every start, as for all scripts."""
        if not self.own_dir:
            raise ScenarioError("this server keeps no scripts of its own (no state folder)")
        name, text = str(body.get("name") or "").strip(), body.get("text")
        if name and not name.endswith(".toml"):
            name += ".toml"
        if not OWN_NAME_RE.match(name):
            raise ScenarioError("the name may hold a-z, 0-9 and - only, at most 60 characters (for example 20-my-test)")
        if not isinstance(text, str) or not text.strip():
            raise ScenarioError("the script is empty")
        if len(text.encode("utf-8")) > OWN_MAX_BYTES:
            raise ScenarioError(f"the script is larger than {OWN_MAX_BYTES // 1000} kB")
        if os.path.exists(os.path.join(self.scenarios_dir, name)):
            raise ScenarioError(f"{name} is a script that comes with the program: save yours under another name")
        try:
            sc = parse(tomllib.loads(text), self.src_mac(), name)
        except (ValueError, tomllib.TOMLDecodeError) as e:
            raise ScenarioError(f"the script cannot be read, so it is not saved: {e}")
        os.makedirs(self.own_dir, exist_ok=True)
        path = os.path.join(self.own_dir, name)
        new = not os.path.exists(path)
        if new and len(glob.glob(os.path.join(self.own_dir, "*.toml"))) >= OWN_MAX_FILES:
            raise ScenarioError(f"the box already keeps {OWN_MAX_FILES} scripts of your own: delete one first")
        with open(path + ".new", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".new", path)
        return {"ok": True, "name": name, "new": new, "title": sc.name, "limits": check_limits(sc)}

    def delete_script(self, body: dict) -> dict:
        name = str(body.get("name") or "")
        if not self.own_dir or not OWN_NAME_RE.match(name) or not os.path.isfile(os.path.join(self.own_dir, name)):
            raise ScenarioError("only a script that was saved from the page can be deleted")
        os.remove(os.path.join(self.own_dir, name))
        return {"ok": True, "name": name}

    def build(self, body: dict):
        """Scenario from {"name"}, {"text"} or {"quick": {...}} in a request."""
        if "quick" in body:
            q = dict(body["quick"])
            hold = float(q.pop("hold_s", 30))
            step = {"name": f"snabbtest {q.get('module')}", "hold_s": hold, **q}
            data = {"name": "Snabbtest", "network": body.get("scenario_network") or "rigg", "step": [step]}
            return parse(data, self.src_mac(), "(quick)")
        if "text" in body:
            return parse(tomllib.loads(body["text"]), self.src_mac(), "(edited)")
        if "name" in body:
            return parse(tomllib.loads(self.scenario_text(body["name"])), self.src_mac(), body["name"])
        raise ScenarioError("give name, text or quick")

    def validate(self, body: dict) -> dict:
        try:
            sc = self.build(body)
        except (ScenarioError, ValueError, tomllib.TOMLDecodeError, OSError) as e:
            return {"ok": False, "errors": [str(e)], "plan": []}
        errs = check_limits(sc, DEFAULT_LIMITS, bool(body.get("allow_high")), bool(body.get("allow_disruptive")))
        return {"ok": not errs, "errors": errs, "plan": describe(sc), "network": sc.network,
                "duration_s": sc.duration_s, "title": sc.name}

    # ------------------------------------------------------------ run
    def start(self, body: dict) -> dict:
        with self.lock:
            if self.state != "idle":
                raise Busy("a scenario is already running")
            sc = self.build(body)
            ah, ad = bool(body.get("allow_high")), bool(body.get("allow_disruptive"))
            errs = check_limits(sc, DEFAULT_LIMITS, ah, ad)
            if errs:
                raise ScenarioError("; ".join(errs))
            if (body.get("network") or "").strip() != sc.network:
                raise ScenarioError(f"type the network name '{sc.network}' to start")
            has_load = any(s.streams for s in sc.steps)
            has_dist = any(s.disturb for s in sc.steps)
            if has_dist:
                if not self.dist:
                    raise ScenarioError("this scenario has disturbance steps and this server has no bridge")
                if not self.dist.netem_ok:
                    raise ScenarioError("this box cannot disturb yet: " + self.dist.netem_problem)
                if self.dist.running or self.tests.running:
                    raise ScenarioError("a disturbance or a first-day test is running: stop it first")
                if not all(s.place for s in sc.steps if s.disturb) and not sc.steps[0].place:
                    self.box.check_placement()
            if any(s.place for s in sc.steps) and not self.box:
                raise ScenarioError("this scenario says where the box must sit and this server has no bridge")
            if not self.simulate and has_load:
                if not self.adapter:
                    raise ScenarioError("no load adapter: start the server with --adapter")
                a = A.find_adapter(self.adapter.mac)
                a_errs, _ = A.check_adapter(a, self.protect, self.allow_ipv4)
                if a_errs:
                    raise ScenarioError("adapter check failed: " + "; ".join(a_errs))
            os.makedirs(self.log_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            slug = re.sub(r"[^a-z0-9]+", "-", sc.name.lower()).strip("-")[:40] or "scenario"
            base = os.path.join(self.log_dir, f"pnlast-{stamp}-{slug}")
            log = StepLog(base + ".jsonl")
            stop = Stop()
            self.rates = []
            self.current = {"title": sc.name, "file": sc.path, "network": sc.network, "base": os.path.basename(base),
                            "planned_s": sc.duration_s, "started": time.time(), "step": None,
                            "steps": [{"index": s.index, "name": s.name, "hold_s": s.hold_s,
                                       "pct": round(sum(sc.pct(x.mbit(x.avg_fps)) for x in s.streams), 3),
                                       "modules": [x.source.module for x in s.streams],
                                       "disturb": describe_fault(s.disturb).rsplit(", for ", 1)[0] if s.disturb else ""}
                                      for s in sc.steps],
                            "allow_high": ah, "allow_disruptive": ad, "simulate": self.simulate}
            log.listeners.append(self._on_record)
            log.write("tool", version=VERSION, platform=sys.platform, host=platform.node(), mode="serve",
                      simulate=self.simulate, adapter=(self.adapter.__dict__ if self.adapter else None),
                      allow_high=ah, allow_disruptive=ad, limits=DEFAULT_LIMITS.effective(ah).__dict__,
                      client=body.get("_client"), watchdog=body.get("watchdog") or None)
            if self.box:
                log.write("placement", **(self.box.placement or {"kind": "not confirmed"}))
            if self.ntp_server:
                log.write("clock_check", when="start", **ntp.offset(self.ntp_server))
            if body.get("watchdog"):
                guards.start(stop, log, body["watchdog"], DEFAULT_LIMITS.watchdog_misses, keys=False)
            self.stop, self.log, self.state = stop, log, "running"
            self.heartbeat = time.monotonic()
            self.thread = threading.Thread(target=self._run, args=(sc, base, ah, has_load), daemon=True)
            self.thread.start()
            return {"ok": True, "base": os.path.basename(base)}

    def _run(self, sc, base, allow_high, has_load=True):
        stop, log = self.stop, self.log
        result = "error"
        try:
            sender = NullSender() if self.simulate or not has_load else open_sender(self.adapter)
            with sender:
                engine = Engine(sc, sender, log, stop, DEFAULT_LIMITS.effective(allow_high).max_pct)
                engine.disturber = self.dist
                engine.mover = self._move_box if self.box else None
                result = engine.run()
        except Exception as e:
            stop.set(f"error: {e}")
            log.write("error", message=str(e))
        finally:
            if self.ntp_server:
                log.write("clock_check", when="end", **ntp.offset(self.ntp_server))
            reason = stop.reason
            stop.set("finished")
            log.close()
            fac = facit.write(base + ".facit.json", log.records, sc.name)
            with self.lock:
                self.last = {**self.current, "result": result, "reason": reason, "ended": time.time(),
                             "checks": len(fac["kontroller"])}
                self.state = "idle"

    # ------------------------------------------------------------ the box moved between script steps
    MOVE_LISTEN_S = 45.0     # after "I moved it": how long the box listens for the new neighbours (LLDP)

    def _move_box(self, st, log, stop) -> bool:
        """A script step needs the box in another link (Mattias 20 Dec 2026). Show "please move the
        box to be between A and B", wait for the button "I moved it", then check the neighbours the
        box hears. Returns False when the run was stopped while waiting."""
        want = st.place
        state = self.box.place_state(want)
        if state["ok"]:                      # already there: no question, the placement is stored
            log.write("placement", **self.box.placed_by_script(want, state), step=st.index)
            return True
        text = f"Please move the box to be between {want['a']} and {want['b']}"
        self.move = {"step": st.index, "a": want["a"], "b": want["b"], "text": text, "problem": "",
                     "checking": False, "asked": time.time()}
        self.move_pressed.clear()
        log.write("move_box_asked", step=st.index, **want)
        try:
            while True:
                while not self.move_pressed.wait(0.25):
                    if stop.is_set():
                        return False
                self.move_pressed.clear()
                self.move.update(checking=True, problem="")
                self.box.sim_move(want)
                t_end = time.monotonic() + self.MOVE_LISTEN_S
                while True:
                    state = self.box.place_state(want)
                    if state["ok"] or time.monotonic() >= t_end or stop.is_set():
                        break
                    stop.wait(0.5)
                if stop.is_set():
                    return False
                if state["differs"]:
                    names = {"a": "port A (towards the PLC)", "b": "port B (towards the devices)"}
                    self.move.update(checking=False, problem="; ".join(
                        f"{names[s]} hears {state['heard'][s].get('ip') or state['heard'][s].get('name') or state['heard'][s].get('mac')}, "
                        f"the script wants {want[s]}" for s in state["differs"])
                        + ". Check the cables and press the button again.")
                    log.write("move_box_refused", step=st.index, heard=state["heard"], **want)
                    continue
                placement = self.box.placed_by_script(want, state)
                log.write("move_box_done", step=st.index, verified=state["ok"], sides=state["sides"])
                log.write("placement", **placement, step=st.index)
                return True
        finally:
            self.move = None

    def box_moved(self) -> dict:
        if not self.move:
            raise BoxError("no script is waiting for the box to be moved")
        self.heartbeat = time.monotonic()
        self.move_pressed.set()
        return {"ok": True}

    def request_stop(self, reason: str) -> bool:
        with self.lock:
            if self.state == "running" and self.stop:
                self.stop.set(reason)
                self.state = "stopping"
                return True
        return False

    def stop_all(self, reason: str) -> dict:
        """The red button: stops the load, the disturbance and a running first-day test."""
        out = {"load": self.request_stop(reason), "disturbance": False, "test": False}
        if self.dist:
            out["test"] = self.tests.request_stop()
            out["disturbance"] = self.dist.request_stop(reason)
            if self.dist.clamp.calibrating:
                self.dist.clamp.off()
                out["calibration"] = True
        return out

    def start_disturbance(self, body: dict) -> dict:
        if not self.dist:
            raise BoxError("this server has no bridge: start it with --bridge")
        if self.tests.running:
            raise BoxError("a first-day test is running")
        self.heartbeat = time.monotonic()
        return self.dist.start(body)

    # ------------------------------------------------------------ the box itself (system.py)
    def _sys(self):
        if not self.system:
            raise BoxError("this server has no system functions")
        return self.system

    def _idle_or_refuse(self, what: str) -> None:
        if self.state != "idle" or (self.dist and (self.dist.running or self.dist.clamp.calibrating)) \
                or (self.tests and self.tests.running):
            raise BoxError(f"something is running: stop it before {what}")

    def system_call(self, path: str, body: dict) -> dict:
        s = self._sys()
        if path == "/api/system/clock":
            r = s.clock_check() if body.get("action") == "check" else s.set_time_server(body.get("server"))
            self.ntp_server = s.time_server or None     # the step logs then carry the same clock check
            return {"ok": True, "clock": r}
        if path == "/api/system/ports":
            self._idle_or_refuse("the ports are changed")
            return s.set_ports(body)
        if path == "/api/system/power":
            if body.get("action") not in ("restart", "shutdown"):
                raise BoxError("unknown action")
            self.stop_all("restart or shut down from the page")     # the link is left clean first
            if self.dist:
                self.dist.join(5)
                self.dist.clear_all()
            return s.power(body["action"])
        if path == "/api/update/install":
            self._idle_or_refuse("a new version is installed")
            return s.update_install()
        if path == "/api/update/rollback":
            self._idle_or_refuse("the earlier version is taken back")
            return s.update_rollback()
        if path == "/api/update/discard":
            return s.update_discard()
        raise LookupError("not found")

    def diagnostics(self, token: str | None = None) -> tuple[str, bytes]:
        return self._sys().diagnostics({"status": self.status(), "box": self.box_view(), "logs": self.list_logs()},
                                       secrets=(token,) if token else ())

    def calibrate(self, body: dict) -> dict:
        """The guided calibration of the injector's current sensor: begin, next (with the measured mA), cancel."""
        if not self.dist:
            raise BoxError("this server has no bridge: start it with --bridge")
        c, action = self.dist.clamp, str(body.get("action"))
        if action == "cancel":
            return {"ok": True, "clamp": c.cal_cancel()}
        if self.dist.running or self.tests.running or self.state != "idle":
            raise BoxError("something is running: stop it before the calibration")
        self.heartbeat = time.monotonic()
        if action == "begin":
            return {"ok": True, "clamp": c.cal_begin()}
        if action == "next":
            return {"ok": True, "clamp": c.cal_next(body.get("ref_ma"))}
        raise BoxError("unknown action")

    def box_view(self) -> dict:
        if not self.box:
            return {"present": False}
        return {"present": True, **self.box.status(), "disturb": self.dist.status(), "first_tests": self.tests.view()}

    def beat(self):
        self.heartbeat = time.monotonic()

    def _deadman_loop(self):
        while True:
            time.sleep(0.25)
            if time.monotonic() - self.heartbeat <= self.deadman_s:
                continue
            why = f"dead-man: no heartbeat from the controlling page for {self.deadman_s:g} s"
            if self.state == "running":
                self.request_stop(why)
            if self.dist and self.dist.running and not self.tests.running:
                self.dist.request_stop(why)
            if self.dist and self.dist.clamp.calibrating and self.dist.clamp.cal.get("step") == "measure":
                self.dist.clamp.off()      # nobody at the page: the injector does not stay on

    def _on_record(self, rec: dict):
        ev = rec["event"]
        if ev == "rate":
            self.rates.append({"t": rec["t_utc"], "step": rec["step"], "total_pct": rec["total_pct"],
                               "modules": {k: v["pct"] for k, v in rec["modules"].items()},
                               "fps": {k: v["fps"] for k, v in rec["modules"].items()}})
            del self.rates[:-RATE_HISTORY]
        elif ev == "step_start":
            self.current["step"] = rec["step"]
            self.current["step_started"] = time.time()
        elif ev == "watchdog_miss":
            self.current["watchdog_missed"] = rec["missed"]

    def status(self, since: int = 0) -> dict:
        cur = dict(self.current) if self.state != "idle" else {}
        rates = self.rates
        box = None
        if self.box:
            d = self.dist.status()
            pv = self.box.placement_view()
            box = {"disturbing": d["running"], "disturbance": d["current"], "last_disturbance": d["last"],
                   "test_running": self.tests.running, "placement_ok": pv["ok"], "placement_text": pv["text"],
                   "placement_differs": pv["differs"], "placement_stored": bool(pv["stored"]),
                   "move": self.move, "clamp": d["clamp"], "gap_ok": d["gap_ok"], "marks": d["marks"], "analyzer": d["analyzer"]}
        return {"version": VERSION, "state": self.state, "simulate": self.simulate, "now": time.time(), "box": box,
                "adapter": ({"name": self.adapter.name, "mac": self.adapter.mac, "ipv4": self.adapter.ipv4,
                             "speed_mbit": self.adapter.speed_mbit} if self.adapter else None),
                "limits": DEFAULT_LIMITS.__dict__, "deadman_s": self.deadman_s,
                "current": cur, "last": self.last, "rate_count": len(rates),
                "rates": rates[since:] if since < len(rates) else rates[-RATE_HISTORY:] if since == 0 else []}

    def list_logs(self) -> list[dict]:
        out = []
        for p in sorted(glob.glob(os.path.join(self.log_dir, "pnlast-*")), reverse=True):
            n = os.path.basename(p)
            if LOG_RE.match(n):
                out.append({"name": n, "bytes": os.path.getsize(p), "mtime": os.path.getmtime(p)})
        return out[:200]


def modules_info() -> dict:
    return {name: {"params": sorted(KNOWN_PARAMS[name]), "rules": list(rules), "disruptive": dis}
            for name, (_, rules, dis) in MODULES.items()}


class Handler(BaseHTTPRequestHandler):
    server_version = f"PN-Last/{VERSION}"
    ctl: Controller = None
    token: str | None = None

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # --------------------------------------------------------------
    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False).encode() if ctype == "application/json" else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _on_service_port(self) -> bool:
        try:
            return bool(self.service_addr) and self.connection.getsockname()[0] == self.service_addr
        except OSError:
            return False

    def _authorized(self, q) -> bool:
        if not self.token:
            return True
        got = self.headers.get("X-PNLast-Token") or (q.get("token") or [""])[0]
        return secrets.compare_digest(got, self.token)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 256 * 1024:
            raise ScenarioError("request too large")
        raw = self.rfile.read(n) if n else b"{}"
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ScenarioError("JSON object expected")
        data["_client"] = self.client_address[0]
        return data

    # --------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path in ("/", "/index.html"):
            # The service port (USB network adapter with a fixed address, Mattias 22 Dec 2026): a laptop
            # on a cable there always gets the page with its access code, so a lost address is no problem.
            # Whoever can plug a cable into the box is trusted with it.
            if self.token and not self._authorized(q) and self._on_service_port():
                self.send_response(302)
                self.send_header("Location", f"/?token={self.token}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html")
        if not self._authorized(q):
            return self._send(401, {"error": "token missing or wrong: open the address printed by pnlast serve"})
        ctl = self.ctl
        try:
            if path == "/api/status":
                return self._send(200, ctl.status(int((q.get("since") or ["0"])[0])))
            if path == "/api/scenarios":
                return self._send(200, {"scenarios": ctl.list_scenarios(), "modules": modules_info()})
            if path.startswith("/api/scenarios/"):
                return self._send(200, {"name": path[15:], "text": ctl.scenario_text(path[15:])})
            if path == "/api/box":
                return self._send(200, ctl.box_view())
            if path == "/api/system":
                return self._send(200, {"present": bool(ctl.system), **(ctl.system.view() if ctl.system else {})})
            if path == "/api/system/diagnostics":
                name, data = ctl.diagnostics(self.token)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/logs":
                return self._send(200, {"logs": ctl.list_logs()})
            if path.startswith("/api/logs/"):
                name = path[10:]
                if not LOG_RE.match(name):
                    return self._send(404, {"error": "no such log"})
                p = os.path.join(ctl.log_dir, name)
                if not os.path.isfile(p):
                    return self._send(404, {"error": "no such log"})
                with open(p, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        except (ScenarioError, BoxError, OSError) as e:
            return self._send(404, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        ctl = self.ctl
        if path == "/api/stop":   # stop never needs the token: anyone at the page can always stop
            # Read what was sent first. A connection closed with unread data is reset on Windows,
            # and the answer is then lost on the way (seen in the Windows tests, 20 Dec 2026).
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 256 * 1024)
                if n > 0:
                    self.rfile.read(n)
            except (ValueError, OSError):
                pass
            ctl.beat()
            what = ctl.stop_all(f"Stop from {self.client_address[0]}")
            return self._send(200, {"ok": True, "stopped": any(what.values()), "what": what, "state": ctl.state})
        if not self._authorized(q):
            return self._send(401, {"error": "token missing or wrong"})
        try:
            if path == "/api/update/upload":      # the zip file itself, not JSON
                from .system import UPDATE_MAX_BYTES
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > UPDATE_MAX_BYTES:
                    if n > 0:
                        self.close_connection = True
                    raise BoxError("choose the zip file of a Chaos Box version")
                data = self.rfile.read(n)
                sig = self.headers.get("X-Chaosbox-Signature") or ""        # the .sig file, base64
                try:
                    sig = base64.b64decode(sig, validate=True) if sig else None
                except ValueError:
                    raise BoxError("the signature file could not be read")
                return self._send(200, {"ok": True, "staged": ctl._sys().update_upload(data, sig)})
            body = self._body()
            if path == "/api/update/key":
                return self._send(200, ctl._sys().signing_set_key(str(body.get("key") or ""), self._on_service_port()))
            if path.startswith(("/api/system/", "/api/update/")):
                return self._send(200, ctl.system_call(path, body))
            if path == "/api/heartbeat":
                ctl.beat()
                return self._send(200, {"ok": True, "state": ctl.state})
            if path == "/api/validate":
                return self._send(200, ctl.validate(body))
            if path == "/api/scenarios/save":
                return self._send(200, ctl.save_script(body))
            if path == "/api/scenarios/delete":
                return self._send(200, ctl.delete_script(body))
            if path == "/api/run":
                return self._send(200, ctl.start(body))
            if path == "/api/moved":
                return self._send(200, ctl.box_moved())
            if path == "/api/disturb":
                return self._send(200, ctl.start_disturbance(body))
            if path == "/api/clamp/calibrate":
                return self._send(200, ctl.calibrate(body))
            if path in ("/api/placement", "/api/firsttest") and not ctl.box:
                raise BoxError("this server has no bridge: start it with --bridge")
            if path == "/api/placement":
                if body.get("action") == "clear":
                    return self._send(200, {"ok": True, "placement": ctl.box.clear_placement()})
                return self._send(200, {"ok": True, "placement": ctl.box.confirm_placement(body)})
            if path == "/api/firsttest":
                return self._send(200, ctl.tests.start(str(body.get("test")), bool(body.get("bench_confirmed"))))
        except Busy as e:
            return self._send(409, {"ok": False, "error": str(e)})
        except (ScenarioError, BoxError, ValueError, LookupError, tomllib.TOMLDecodeError, OSError) as e:
            return self._send(400, {"ok": False, "error": str(e)})
        return self._send(404, {"error": "not found"})


def make_server(ctl: Controller, host: str, port: int, token: str | None,
                service_addr: str | None = None) -> ThreadingHTTPServer:
    handler = type("PnHandler", (Handler,), {"ctl": ctl, "token": token, "service_addr": service_addr})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv
