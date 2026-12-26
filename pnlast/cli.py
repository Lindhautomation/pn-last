"""Command line: pnlast adapters | validate | run | stop"""
from __future__ import annotations

import argparse
import os
import platform
import re
import sys
import time
from datetime import datetime

from . import VERSION, adapters as A, facit, guards, ntp
from . import frames as F
from .engine import Engine, Stop, StepLog
from .modules import ScenarioError
from .scenario import DEFAULT_LIMITS, check_limits, describe, load
from .senders import PcapFileSender, open_sender


def cmd_adapters(args) -> int:
    rows = A.list_adapters()
    if not rows:
        print("No adapters found.")
        return 1
    for a in rows:
        ipv4 = ", ".join(a.ipv4) or "no IPv4"
        speed = f"{a.speed_mbit} Mbit/s" if a.speed_mbit else "speed ?"
        state = "up" if a.up else "no link"
        print(f"{a.mac}  {a.name:<22} {state:<8} {speed:<12} {ipv4:<28} {a.description}")
    print("\nUse the MAC address as 'adapter' in the scenario or with --adapter.")
    print("The load adapter should have no IPv4 address.")
    return 0


def _load(args, src_mac=F.DEFAULT_SRC_MAC):
    try:
        sc = load(args.scenario, src_mac)
    except (ScenarioError, ValueError, OSError) as e:
        print(f"Scenario error: {e}", file=sys.stderr)
        return None
    return sc


def cmd_validate(args) -> int:
    sc = _load(args)
    if not sc:
        return 2
    print("\n".join(describe(sc)))
    errs = check_limits(sc, DEFAULT_LIMITS, args.allow_high, args.allow_disruptive)
    if errs:
        print("\nBREAKS SAFETY LIMITS, will not run:")
        for e in errs:
            print("  - " + e)
        return 2
    print("\nOK: within the safety limits.")
    return 0


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "scenario"


def cmd_run(args) -> int:
    dry = args.dry_run is not None
    adapter = None
    if not dry:
        mac = args.adapter
        if not mac:
            sc0 = _load(args)
            if not sc0:
                return 2
            mac = sc0.adapter
        if not mac:
            print("No adapter. Name the load adapter by MAC in the scenario ('adapter = ...') or with --adapter. "
                  "There is no default adapter.", file=sys.stderr)
            return 2
        try:
            adapter = A.find_adapter(mac)
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
    sc = _load(args, F.mac(adapter.mac) if adapter else F.DEFAULT_SRC_MAC)
    if not sc:
        return 2
    print("\n".join(describe(sc)))
    errs = check_limits(sc, DEFAULT_LIMITS, args.allow_high, args.allow_disruptive)
    if errs:
        print("\nBREAKS SAFETY LIMITS, will not run:")
        for e in errs:
            print("  - " + e)
        return 2
    if adapter:
        protect = list(args.protect or [])
        a_errs, a_warns = A.check_adapter(adapter, protect, args.allow_ipv4)
        for w in a_warns:
            print("Warning: " + w)
        if a_errs:
            print("\nADAPTER CHECK FAILED, will not run:")
            for e in a_errs:
                print("  - " + e)
            return 2
        print(f"\nLoad adapter: {adapter.name} ({adapter.mac})")
        if args.network is not None:
            if args.network != sc.network:
                print(f"--network '{args.network}' does not match the scenario's network '{sc.network}'.",
                      file=sys.stderr)
                return 2
        else:
            typed = input(f"Type the network name '{sc.network}' to start (anything else cancels): ").strip()
            if typed != sc.network:
                print("Cancelled.")
                return 1

    os.makedirs(args.log_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.join(args.log_dir, f"pnlast-{stamp}-{_slug(sc.name)}")
    log = StepLog(base + ".jsonl")
    log.write("tool", version=VERSION, platform=sys.platform, host=platform.node(),
              adapter=(adapter.__dict__ if adapter else None), dry_run=args.dry_run,
              allow_high=args.allow_high, allow_disruptive=args.allow_disruptive,
              limits=DEFAULT_LIMITS.effective(args.allow_high).__dict__, watchdog=args.watchdog)
    if args.ntp:
        log.write("clock_check", when="start", **ntp.offset(args.ntp))
    stop = Stop()
    guards.install_ctrl_c(stop)
    guards.start(stop, log, None if dry else args.watchdog, DEFAULT_LIMITS.watchdog_misses,
                 keys=not args.no_keys and not dry)
    sender = PcapFileSender(args.dry_run) if dry else open_sender(adapter)
    if not dry:
        print(f"Sending. Stop: Esc, q or Ctrl+C here, or 'pnlast stop' in another window.")
    t0 = time.time()
    try:
        with sender:
            result = Engine(sc, sender, log, stop, DEFAULT_LIMITS.effective(args.allow_high).max_pct).run()
    except Exception as e:  # always log why sending ended
        stop.set(f"error: {e}")
        log.write("error", message=str(e))
        result = "error"
    finally:
        if args.ntp:
            log.write("clock_check", when="end", **ntp.offset(args.ntp))
        reason = stop.reason
        stop.set("finished")
        log.close()
    fac = facit.write(base + ".facit.json", log.records, sc.name)
    print(f"\nResult: {result}" + (f" ({reason})" if reason else "") + f" after {time.time() - t0:.1f} s")
    print(f"Step log: {base}.jsonl")
    print(f"Facit:    {base}.facit.json ({len(fac['kontroller'])} checks)")
    if dry:
        print(f"Frames:   {args.dry_run}")
    return 0 if result == "completed" else 3


def cmd_serve(args) -> int:
    import secrets as _secrets
    import socket as _socket

    from .server import Controller, make_server
    adapter = None
    if not args.simulate:
        if not args.adapter and not args.bridge:
            print("Give the load adapter with --adapter (or --bridge for the inline part, or --simulate).",
                  file=sys.stderr)
            return 2
    if not args.simulate and args.adapter:
        try:
            by_name = [a for a in A.list_adapters() if a.name == args.adapter]
            adapter = by_name[0] if by_name else A.find_adapter(args.adapter)
        except (LookupError, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 2
        errs, warns = A.check_adapter(adapter, list(args.protect or []), args.allow_ipv4)
        for w in warns:
            print("Warning: " + w)
        if errs and args.bridge:
            # on the box the web page must come up also when the load port has no cable yet;
            # the same check is made again every time a load scenario is started
            print("Warning, net load cannot start yet:\n  - " + "\n  - ".join(errs))
        elif errs:
            print("ADAPTER CHECK FAILED:\n  - " + "\n  - ".join(errs), file=sys.stderr)
            return 2
        if args.host not in ("0.0.0.0", "::") and args.host in adapter.ipv4:
            print("Refusing to serve on the load adapter's own address.", file=sys.stderr)
            return 2
    token = None if args.no_token else (args.token or _secrets.token_urlsafe(9))
    box = None
    if args.bridge:
        from .box import Box, BoxError
        ports = [x.strip() for x in args.bridge.split(",")]
        test = tuple(x.strip() for x in args.test_ports.split(",")) if args.test_ports else None
        if len(ports) != 2 or (test and len(test) != 2):
            print("--bridge and --test-ports each take two port names: PORT_A,PORT_B", file=sys.stderr)
            return 2
        if adapter and adapter.name in ports:
            print("The load adapter cannot be one of the bridge ports.", file=sys.stderr)
            return 2
        box = Box(ports[0], ports[1], args.state_dir, test, simulate=args.simulate)
        box.sim_follows_move = args.simulate
        try:
            box.bridge_up()
        except (BoxError, OSError) as e:
            print(f"BRIDGE FAILED: {e}", file=sys.stderr)
            return 2
        box.start_listening()
    system = None
    if box:
        from .system import System
        system = System(args.state_dir, args.simulate, args.conf, args.install_dir, service_addr=args.service_addr or "",
                        web_port=args.port,
                        sim_ports=[ports[0], ports[1], "portC", "portD"])
    ctl = Controller(adapter, args.scenarios, args.log_dir, list(args.protect or []), args.simulate,
                     args.allow_ipv4, args.ntp, box=box, system=system,
                     own_dir=os.path.join(args.state_dir, "scripts") if box else None)
    srv = make_server(ctl, args.host, args.port, token, args.service_addr or None)
    host = _socket.gethostname()
    print(f"PN-Last {VERSION} web page:  http://{host}.local:{args.port}/" + (f"?token={token}" if token else ""))
    print(f"                  or:        http://<this computer's WiFi address>:{args.port}/"
          + (f"?token={token}" if token else ""))
    print("Load adapter: " + (f"{adapter.name} ({adapter.mac})" if adapter else "none, --simulate (nothing is sent)"))
    if box:
        print(f"Bridge: {box.port_a} (towards the PLC) and {box.port_b} (towards the devices)"
              + (", simulated" if box.simulate else ""))
    print("Ctrl+C stops the server (and any running scenario).", flush=True)
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        ctl.stop_all("server shut down")
        if ctl.thread:
            ctl.thread.join(5)
        if ctl.dist:     # the bridge itself stays up, so traffic keeps passing when the program is not running
            ctl.dist.join(5)
            ctl.dist.clear_all(final=True)
            box.close()
        srv.server_close()
    return 0


def cmd_stop(args) -> int:
    print("Stop requested: " + guards.request_stop())
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="pnlast", description=f"PN-Last {VERSION}: PROFINET net load generator")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("adapters", help="list network adapters").set_defaults(fn=cmd_adapters)
    for name, fn, hlp in (("validate", cmd_validate, "check a scenario against the safety limits"),
                          ("run", cmd_run, "run a scenario")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("scenario")
        s.add_argument("--allow-high", action="store_true", help="raise the caps to the hard ceilings")
        s.add_argument("--allow-disruptive", action="store_true",
                       help="allow peaks above the cap, random-source ARP and duplicate IP")
        s.set_defaults(fn=fn)
        if name == "run":
            s.add_argument("--adapter", help="load adapter MAC (overrides the scenario)")
            s.add_argument("--dry-run", metavar="FILE.pcap", help="write frames to a pcap file, send nothing")
            s.add_argument("--network", help="network name, instead of typing it at start")
            s.add_argument("--protect", action="append", metavar="IP",
                           help="INspektor/analyzer IP whose route must not use the load adapter (repeatable)")
            s.add_argument("--allow-ipv4", action="store_true", help="allow a load adapter that has IPv4")
            s.add_argument("--watchdog", metavar="IP", help="stop if this device misses 3 pings in a row")
            s.add_argument("--ntp", metavar="HOST", help="log clock offset against this NTP server")
            s.add_argument("--log-dir", default="pnlast-logs")
            s.add_argument("--no-keys", action="store_true", help="don't read the keyboard (scripts)")
    sub.add_parser("stop", help="stop a running scenario").set_defaults(fn=cmd_stop)
    s = sub.add_parser("serve", help="web page and REST API for remote control")
    s.add_argument("--adapter", help="load adapter MAC")
    s.add_argument("--simulate", action="store_true", help="real timing, but send nothing (no adapter needed)")
    s.add_argument("--host", default="0.0.0.0", help="address to listen on (default all; the load port has none)")
    s.add_argument("--port", type=int, default=8470)
    s.add_argument("--token", help="access token (default: a new random one, printed in the address)")
    s.add_argument("--no-token", action="store_true", help="no token (only on a closed network)")
    s.add_argument("--protect", action="append", metavar="IP")
    s.add_argument("--allow-ipv4", action="store_true")
    s.add_argument("--ntp", metavar="HOST")
    s.add_argument("--scenarios", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                       "scenarios"))
    s.add_argument("--log-dir", default="pnlast-logs")
    s.add_argument("--bridge", metavar="PORT_A,PORT_B",
                   help="inline bridge: port towards the PLC, port towards the devices (e.g. enp1s0,enp2s0)")
    s.add_argument("--test-ports", metavar="SEND,RECV",
                   help="two spare ports for the bench loop of the first-day tests (e.g. enp3s0,enp4s0)")
    s.add_argument("--state-dir", default="chaosbox-state", help="where the placement and test results are kept")
    s.add_argument("--service-addr", metavar="IP", help="fixed address of the service port (USB network adapter): "
                   "the page opens there without the access code")
    s.add_argument("--conf", help="settings file of the installed service (the page changes the port roles in it)")
    s.add_argument("--install-dir", help="folder of the installed versions (the page puts new versions there)")
    s.set_defaults(fn=cmd_serve)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
