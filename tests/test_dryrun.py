import json
import os
import struct
import tempfile
import unittest

from pnlast import cli, facit
from pnlast.engine import Engine, Stop, StepLog
from pnlast.scenario import parse
from pnlast.senders import MemorySender

UDP = {"module": "udp", "dst_mac": "00:1b:1b:11:22:33", "dst_ip": "192.168.1.10"}


def run(steps, **top):
    sc = parse({"name": "t", "network": "rigg", **top, "step": steps})
    snd = MemorySender()
    log = StepLog(None)
    res = Engine(sc, snd, log, Stop(), 30).run()
    return res, snd.frames, log.records


class DryRun(unittest.TestCase):
    def test_frame_count_and_spacing(self):
        res, fr, _ = run([{**UDP, "rate_fps": 1000, "hold_s": 3}])
        self.assertEqual(res, "completed")
        self.assertEqual(len(fr), 3000)
        gaps = {round(fr[i + 1][0] - fr[i][0], 6) for i in range(len(fr) - 1)}
        self.assertEqual(gaps, {0.001})

    def test_peaks(self):
        _, fr, _ = run([{"module": "multicast", "rate_fps": 10000, "frame_size": 64,
                         "peak": {"burst_ms": 5, "every_s": 1}, "hold_s": 3}])
        self.assertEqual(len(fr), 3 * 50)
        t0 = fr[0][0]
        bursts = sorted({int(t - t0) for t, _ in fr})
        self.assertEqual(bursts, [0, 1, 2])
        for b in bursts:
            ts = [t - t0 - b for t, _ in fr if int(t - t0) == b]
            self.assertLess(max(ts), 0.005)

    def test_parallel_streams_and_pause(self):
        res, fr, recs = run([{"hold_s": 2, "streams": [{**UDP, "rate_fps": 100},
                                                        {"module": "dcp_identify", "rate_fps": 10}]},
                             {"module": "pause", "hold_s": 5}])
        self.assertEqual(len(fr), 220)
        ends = [r for r in recs if r["event"] == "step_end"]
        self.assertEqual([e["frames"] for e in ends], [220, 0])
        self.assertEqual(recs[-1]["event"], "run_end")

    def test_rate_records_match_plan(self):
        _, _, recs = run([{**UDP, "rate_pct": 10, "hold_s": 4}])
        rates = [r for r in recs if r["event"] == "rate"]
        self.assertEqual(len(rates), 4)
        for r in rates:
            self.assertAlmostEqual(r["total_pct"], 10.0, delta=0.15)

    def test_dcp_unresolved_names_cycle(self):
        _, fr, _ = run([{"module": "dcp_identify", "names": "unresolved", "name_count": 3, "rate_fps": 6,
                         "hold_s": 1}])
        names = [f[30:30 + struct.unpack("!H", f[28:30])[0]].decode() for _, f in fr]
        self.assertEqual(names, ["pnlast-missing-0001", "pnlast-missing-0002", "pnlast-missing-0003"] * 2)

    def test_arp_random_source_changes_mac(self):
        _, fr, _ = run([{"module": "arp", "random_source": True, "rate_fps": 20, "hold_s": 1}])
        self.assertEqual(len({f[6:12] for _, f in fr}), 20)
        self.assertTrue(all(f[6] & 0x02 for _, f in fr), "locally administered MACs only")

    def test_stop_ends_run(self):
        sc = parse({"name": "t", "network": "rigg", "step": [{**UDP, "rate_fps": 10, "hold_s": 1}] * 3})
        stop = Stop()
        stop.set("test")
        log = StepLog(None)
        self.assertEqual(Engine(sc, MemorySender(), log, stop, 30).run(), "stopped")
        self.assertTrue(any(r["event"] == "stop" and r["reason"] == "test" for r in log.records))

    def test_facit(self):
        _, _, recs = run([{"module": "pause", "hold_s": 30},
                          {**UDP, "rate_pct": 5, "hold_s": 60,
                           "expect": [{"rule": "last", "severity": "varning", "link": "PROmesh P2"}]},
                          {"module": "dcp_identify", "rate_fps": 5, "hold_s": 30, "expect_not": ["dcp"]}])
        fac = facit.build(recs, "t")
        k = fac["kontroller"]
        self.assertEqual(len(k), 2)
        self.assertEqual(k[0]["ska"], [{"rule": "last", "sev": 1, "lank": "PROmesh P2", "aktiv": True}])
        self.assertEqual(k[1]["inte"], [{"rule": ["dcp"]}])
        from datetime import datetime, timedelta
        end1 = [r for r in recs if r["event"] == "step_end" and r["step"] == 2][0]
        want = (datetime.fromisoformat(end1["t_local"]) - timedelta(seconds=10)).strftime("%H:%M:%S")
        self.assertEqual(k[0]["vid"], want)

class Cli(unittest.TestCase):
    def test_dry_run_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            scen = os.path.join(d, "s.toml")
            with open(scen, "w") as f:
                f.write('name = "Demo"\nnetwork = "rigg"\n[[step]]\nmodule = "dcp_identify"\n'
                        'rate_fps = 10\nhold_s = 2\nexpect = [{ rule = "dcp", severity = "varning" }]\n')
            pcap = os.path.join(d, "o.pcap")
            rc = cli.main(["run", scen, "--dry-run", pcap, "--log-dir", d])
            self.assertEqual(rc, 0)
            with open(pcap, "rb") as f:
                data = f.read()
            self.assertEqual(struct.unpack("<I", data[:4])[0], 0xA1B23C4D)
            n, off = 0, 24
            while off < len(data):
                _, _, incl, _ = struct.unpack("<IIII", data[off:off + 16])
                off += 16 + incl
                n += 1
            self.assertEqual(n, 20)
            logs = [x for x in os.listdir(d) if x.endswith(".jsonl")]
            facits = [x for x in os.listdir(d) if x.endswith(".facit.json")]
            self.assertEqual((len(logs), len(facits)), (1, 1))
            with open(os.path.join(d, facits[0])) as f:
                self.assertEqual(json.load(f)["kontroller"][0]["ska"][0]["rule"], "dcp")

    def test_validate_refuses_over_cap(self):
        with tempfile.TemporaryDirectory() as d:
            scen = os.path.join(d, "s.toml")
            with open(scen, "w") as f:
                f.write('name = "x"\nnetwork = "rigg"\n[[step]]\nmodule = "multicast"\nrate_pct = 50\nhold_s = 5\n')
            self.assertEqual(cli.main(["validate", scen]), 2)
            self.assertEqual(cli.main(["validate", scen, "--allow-high"]), 0)
            self.assertEqual(cli.main(["run", scen, "--dry-run", os.path.join(d, "o.pcap"), "--log-dir", d]), 2)

    def test_run_needs_adapter(self):
        with tempfile.TemporaryDirectory() as d:
            scen = os.path.join(d, "s.toml")
            with open(scen, "w") as f:
                f.write('name = "x"\nnetwork = "rigg"\n[[step]]\nmodule = "pause"\nhold_s = 1\n')
            self.assertEqual(cli.main(["run", scen, "--log-dir", d]), 2)


if __name__ == "__main__":
    unittest.main()
