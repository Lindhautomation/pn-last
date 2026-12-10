import struct
import unittest

from pnlast import frames as F


class Frames(unittest.TestCase):
    def test_min_size_and_padding(self):
        f = F.arp_request(F.DEFAULT_SRC_MAC, "192.168.1.250", "192.168.1.1")
        self.assertEqual(len(f), 60)
        self.assertEqual(f[:6], F.BROADCAST)
        self.assertEqual(struct.unpack("!H", f[12:14])[0], 0x0806)

    def test_udp_exact_size_and_ip_checksum(self):
        for size in (60, 64, 512, 1514):
            f = F.udp_frame(F.mac("00:1b:1b:11:22:33"), F.DEFAULT_SRC_MAC, "192.168.1.250", "192.168.1.10", size)
            self.assertEqual(len(f), size)
            self.assertEqual(F.checksum(f[14:34]), 0, "IPv4 header checksum must verify")

    def test_udp_too_big_is_clamped(self):
        f = F.udp_frame(F.BROADCAST, F.DEFAULT_SRC_MAC, "1.1.1.1", "2.2.2.2", 9000)
        self.assertEqual(len(f), 1514)

    def test_dcp_identify_name(self):
        f = F.dcp_identify(F.DEFAULT_SRC_MAC, 0x11223344, "pnlast-missing-0001")
        self.assertEqual(f[:6], F.DCP_MULTICAST)
        self.assertEqual(struct.unpack("!H", f[12:14])[0], 0x8892)
        frame_id, sid, stype, xid, delay, dlen = struct.unpack("!HBBIHH", f[14:26])
        self.assertEqual((frame_id, sid, stype, xid, delay), (0xFEFE, 5, 0, 0x11223344, 1))
        opt, sub, blen = struct.unpack("!BBH", f[26:30])
        self.assertEqual((opt, sub, blen), (2, 2, 19))
        self.assertEqual(f[30:49], b"pnlast-missing-0001")
        self.assertEqual(dlen, 4 + 19 + 1)  # padded to even

    def test_dcp_identify_all(self):
        f = F.dcp_identify(F.DEFAULT_SRC_MAC, 1, None)
        self.assertEqual(f[26:30], bytes([0xFF, 0xFF, 0, 0]))

    def test_dcp_decodes_with_scapy(self):
        try:
            from scapy.contrib.pnio import ProfinetIO
            from scapy.contrib.pnio_dcp import ProfinetDCP  # noqa: F401
            from scapy.layers.l2 import Ether
        except ImportError:
            self.skipTest("scapy not installed")
        p = Ether(F.dcp_identify(F.DEFAULT_SRC_MAC, 7, "abc"))
        dcp = ProfinetIO(bytes(p.payload))
        self.assertEqual(dcp.frameID, 0xFEFE)
        self.assertIn(b"abc", bytes(dcp))

    def test_multicast_mac(self):
        self.assertEqual(F.multicast_mac("239.255.80.1"), bytes.fromhex("01005e7f5001"))
        with self.assertRaises(ValueError):
            F.multicast_mac("192.168.1.1")

    def test_gratuitous_arp(self):
        f = F.gratuitous_arp(F.DEFAULT_SRC_MAC, "192.168.1.10")
        self.assertEqual(f[20:22], b"\x00\x02")  # reply
        self.assertEqual(f[28:32], F.ip("192.168.1.10"))
        self.assertEqual(f[38:42], F.ip("192.168.1.10"))


if __name__ == "__main__":
    unittest.main()
