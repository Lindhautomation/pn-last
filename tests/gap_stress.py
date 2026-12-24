"""Fault finding: which way of loading the frame gap filter stops an Ubuntu 24.04 machine?

Run as root with one mode. Builds the bench loop on virtual ports (t0 -> a0 | bridge | b0 -> t1) and
uses the box's own code for the filter. Every step is printed before it is done.
"""
import subprocess
import sys
import threading
import time

from pnlast.box import probe
from pnlast.disturb import Tc


def sh(cmd, check=True):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit(f"{cmd}: {r.stderr}")
    return r.stdout


def say(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


def main(mode: str) -> int:
    say(f"mode {mode}, kernel {sh('uname -r').strip()}, {sh('tc -V').strip()}")
    for a, b in (("t0", "a0"), ("b0", "t1")):
        sh(f"ip link del {a}", check=False)
        sh(f"ip link add {a} type veth peer name {b}")
    sh("ip link add gsbr type bridge")
    for p in ("a0", "b0"):
        sh(f"ip link set {p} master gsbr")
    for p in ("t0", "a0", "b0", "t1", "gsbr"):
        sh(f"ip link set {p} up")
    tc = Tc()
    ports = ["b0"] if mode == "oneport" else ["a0", "b0"]
    traffic = mode not in ("idle",)
    results = []

    def run_probe(n):
        results.append(probe("t0", "t1", n, 0.001))

    if mode == "keep":          # loaded once, many events, two probe runs, removed at the end
        for p in ports:
            say(f"load on {p}"); tc.gap_load(p)
        gen = 100
        for rnd in range(2):
            th = threading.Thread(target=run_probe, args=(4000,)); th.start()
            for _ in range(4):
                gen += 1; say(f"event {gen}"); tc.gap_set(gen, 3); time.sleep(1)
            th.join(); say(f"probe {rnd}: {results[-1]['gap_at']}")
        for p in ports:
            say(f"clear {p}"); tc.clear(p)
        say("unpin"); tc.gap_unload()
    else:
        for rnd in range(5):
            th = None
            if traffic:
                th = threading.Thread(target=run_probe, args=(3000,)); th.start()
            if mode != "nounpin":
                say(f"round {rnd}: unpin"); tc.gap_unload()
            for p in ports:
                say(f"round {rnd}: load on {p}"); tc.gap_load(p)
            say(f"round {rnd}: event"); tc.gap_set(1000 + rnd, 0); tc.gap_set(2000 + rnd, 3)
            time.sleep(1.5)
            say(f"round {rnd}: stats {tc.gap_stats()}")
            if th:
                th.join(); say(f"round {rnd}: probe gaps {results[-1]['gap_at']}")
            for p in ports:
                say(f"round {rnd}: clear {p}"); tc.clear(p)
            if mode != "nounpin":
                say(f"round {rnd}: unpin"); tc.gap_unload()
            if mode == "pause":
                time.sleep(3)
    say("kernel complaints: " + sh("dmesg --level=emerg,alert,crit,err | tail -5", check=False).strip())
    say("DONE, the machine is alive")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
