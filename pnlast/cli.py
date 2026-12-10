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
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
