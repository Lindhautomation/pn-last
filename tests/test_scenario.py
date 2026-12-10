import unittest

from pnlast.modules import ScenarioError
from pnlast.scenario import DEFAULT_LIMITS, check_limits, parse

BASE = {"name": "t", "network": "rigg"}


def sc(*steps, **top):
    return parse({**BASE, **top, "step": list(steps)})


UDP = {"module": "udp", "dst_mac": "00:1b:1b:11:22:33", "dst_ip": "192.168.1.10"}


class Scenario(unittest.TestCase):
    def test_rates_convert(self):
        s = sc({**UDP, "rate_pct": 10, "hold_s": 5})
        st = s.steps[0].streams[0]
        self.assertAlmostEqual(st.mbit(), 10.0, places=6)
        self.assertAlmostEqual(st.fps, 10e6 / (1518 * 8), places=3)

    def test_needs_network_and_name(self):
        with self.assertRaises(ScenarioError):
            parse({"name": "x", "step": [{"module": "pause", "hold_s": 1}]})

    def test_exactly_one_rate(self):
        with self.assertRaises(ScenarioError):
            sc({**UDP, "rate_pct": 1, "rate_fps": 2, "hold_s": 1})
        with self.assertRaises(ScenarioError):
            sc({**UDP, "hold_s": 1})

    def test_unknown_setting_rejected(self):
        with self.assertRaises(ScenarioError):
            sc({**UDP, "rate_pct": 1, "hold_s": 1, "rate_procent": 3})

    def test_unknown_module(self):
        with self.assertRaises(ScenarioError):
            sc({"module": "dcp_set", "rate_fps": 1, "hold_s": 1})

    def test_load_cap(self):
        s = sc({**UDP, "rate_pct": 31, "hold_s": 5})
        self.assertTrue(any("cap 30" in e for e in check_limits(s)))
        self.assertEqual(check_limits(s, allow_high=True), [])
        self.assertEqual(check_limits(sc({**UDP, "rate_pct": 30, "hold_s": 5})), [])

    def test_streams_add_up(self):
        s = sc({"hold_s": 5, "streams": [{**UDP, "rate_pct": 20}, {"module": "multicast", "rate_pct": 15}]})
        self.assertTrue(any("35.0 %" in e for e in check_limits(s)))

    def test_over_link_never_allowed(self):
        s = sc({**UDP, "rate_pct": 120, "hold_s": 5})
        self.assertTrue(any("more than the link" in e for e in check_limits(s, allow_high=True, allow_disruptive=True)))

    def test_peaks_above_cap_need_disruptive(self):
        s = sc({"module": "multicast", "rate_pct": 80, "peak": {"burst_ms": 5, "every_s": 1}, "hold_s": 10})
        self.assertTrue(any("--allow-disruptive" in e for e in check_limits(s)))
        self.assertEqual(check_limits(s, allow_disruptive=True), [])

    def test_dcp_and_arp_caps(self):
        self.assertTrue(check_limits(sc({"module": "dcp_identify", "rate_fps": 201, "hold_s": 5})))
        self.assertEqual(check_limits(sc({"module": "dcp_identify", "rate_fps": 200, "hold_s": 5})), [])
        self.assertTrue(check_limits(sc({"module": "arp", "rate_fps": 1001, "hold_s": 5})))

    def test_time_limits(self):
        self.assertTrue(check_limits(sc({**UDP, "rate_pct": 1, "hold_s": 61})))
        self.assertEqual(check_limits(sc({"module": "pause", "hold_s": 300})), [])
        long = [{**UDP, "rate_pct": 1, "hold_s": 60}] * 16
        self.assertTrue(any("scenario lasts" in e for e in check_limits(sc(*long))))

    def test_disruptive_modules(self):
        s = sc({"module": "arp", "random_source": True, "rate_fps": 10, "hold_s": 5})
        self.assertTrue(check_limits(s))
        self.assertEqual(check_limits(s, allow_disruptive=True), [])
        s = sc({"module": "duplicate_ip", "claimed_ip": "192.168.1.10", "rate_fps": 1, "hold_s": 5})
        self.assertTrue(check_limits(s))

    def test_reference_link(self):
        with self.assertRaises(ScenarioError):
            sc({"module": "pause", "hold_s": 1}, reference_link_mbit=50)
        s = sc({**UDP, "rate_pct": 10, "hold_s": 5}, reference_link_mbit=1000)
        self.assertAlmostEqual(s.steps[0].streams[0].mbit(), 100.0, places=6)

    def test_defaults_are_the_proposed_ones(self):
        d = DEFAULT_LIMITS
        self.assertEqual((d.max_pct, d.dcp_fps, d.arp_fps, d.step_s, d.run_s, d.deadman_s),
                         (30, 200, 1000, 60, 900, 5))


if __name__ == "__main__":
    unittest.main()
