"""Frame builders. Every frame is built by hand as bytes, without Scapy.

Only frames that ask or listen are built here. Nothing in this module writes to a
device: no DCP Set, no factory reset, no PROFINET cyclic frames.
"""
from __future__ import annotations

import ipaddress
import random
import struct

BROADCAST = b"\xff" * 6
DCP_MULTICAST = bytes.fromhex("010ecf000000")  # DCP Identify multicast (PROFINET)
ETH_IPV4 = 0x0800
ETH_ARP = 0x0806
ETH_PROFINET = 0x8892

MIN_FRAME = 60  # without FCS
MAX_FRAME = 1514  # without FCS

# Our own locally administered MAC range: 02:50:4E:4C = "PNL"
PNL_PREFIX = bytes.fromhex("02504e4c")
DEFAULT_SRC_MAC = PNL_PREFIX + b"\x00\x00"
DEFAULT_UNKNOWN_MAC = PNL_PREFIX + b"\xff\x01"


def mac(text: str | bytes) -> bytes:
    if isinstance(text, bytes):
        if len(text) != 6:
            raise ValueError("MAC must be 6 bytes")
        return text
    clean = text.replace(":", "").replace("-", "").replace(".", "").strip()
    if len(clean) != 12:
        raise ValueError(f"not a MAC address: {text!r}")
    return bytes.fromhex(clean)


def mac_str(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def ip(text: str) -> bytes:
    return ipaddress.IPv4Address(text).packed


def ethernet(dst: bytes, src: bytes, ethertype: int, payload: bytes) -> bytes:
    frame = dst + src + struct.pack("!H", ethertype) + payload
    if len(frame) < MIN_FRAME:
        frame += b"\x00" * (MIN_FRAME - len(frame))
    if len(frame) > MAX_FRAME:
        raise ValueError(f"frame too large: {len(frame)} bytes (max {MAX_FRAME})")
    return frame


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def ipv4_udp(src_ip: str, dst_ip: str, src_port: int, dst_port: int, payload: bytes,
             ttl: int = 64, ident: int = 0) -> bytes:
    udp_len = 8 + len(payload)
    udp = struct.pack("!HHHH", src_port, dst_port, udp_len, 0) + payload  # UDP checksum 0 = none
    total = 20 + udp_len
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, ident & 0xFFFF, 0x4000, ttl, 17, 0,
                      ip(src_ip), ip(dst_ip))
    hdr = hdr[:10] + struct.pack("!H", checksum(hdr)) + hdr[12:]
    return hdr + udp


def multicast_mac(group: str) -> bytes:
    g = ipaddress.IPv4Address(group)
    if not g.is_multicast:
        raise ValueError(f"{group} is not a multicast address")
    p = g.packed
    return bytes([0x01, 0x00, 0x5E, p[1] & 0x7F, p[2], p[3]])


def udp_frame(dst_mac: bytes, src_mac: bytes, src_ip: str, dst_ip: str, frame_size: int,
              src_port: int = 50000, dst_port: int = 50000, seq: int = 0) -> bytes:
    """UDP/IPv4 frame of exactly frame_size bytes (without FCS)."""
    frame_size = max(MIN_FRAME, min(MAX_FRAME, int(frame_size)))
    payload_len = max(0, frame_size - 14 - 20 - 8)
    marker = b"PNLAST" + struct.pack("!I", seq & 0xFFFFFFFF)
    payload = (marker + b"\x00" * payload_len)[:payload_len]
    return ethernet(dst_mac, src_mac, ETH_IPV4,
                    ipv4_udp(src_ip, dst_ip, src_port, dst_port, payload, ident=seq))


def arp_request(src_mac: bytes, sender_ip: str, target_ip: str, eth_src: bytes | None = None) -> bytes:
    """ARP who-has target_ip tell sender_ip, sent to broadcast."""
    body = struct.pack("!HHBBH6s4s6s4s", 1, ETH_IPV4, 6, 4, 1, src_mac, ip(sender_ip),
                       b"\x00" * 6, ip(target_ip))
    return ethernet(BROADCAST, eth_src or src_mac, ETH_ARP, body)


def gratuitous_arp(src_mac: bytes, claimed_ip: str) -> bytes:
    """Gratuitous ARP announcing claimed_ip (duplicate-IP test, disruptive)."""
    body = struct.pack("!HHBBH6s4s6s4s", 1, ETH_IPV4, 6, 4, 2, src_mac, ip(claimed_ip),
                       BROADCAST, ip(claimed_ip))
    return ethernet(BROADCAST, src_mac, ETH_ARP, body)


def dcp_identify(src_mac: bytes, xid: int, name: str | None = None, response_delay: int = 1) -> bytes:
    """DCP Identify request (FrameID 0xFEFE, multicast 01:0E:CF:00:00:00).

    name=None gives Identify All (every PROFINET device answers).
    A name gives Identify by NameOfStation; only a device with that name answers,
    so a name nobody has is an unresolved-name search, the case PI counts.
    """
    if name is None:
        block = struct.pack("!BBH", 0xFF, 0xFF, 0)  # option All, suboption All
    else:
        n = name.encode("ascii")
        if not 1 <= len(n) <= 240:
            raise ValueError("NameOfStation must be 1-240 characters")
        block = struct.pack("!BBH", 0x02, 0x02, len(n)) + n
        if len(n) % 2:
            block += b"\x00"
    pdu = struct.pack("!HBBIHH", 0xFEFE, 0x05, 0x00, xid & 0xFFFFFFFF,
                      max(1, min(0x1900, response_delay)), len(block)) + block
    return ethernet(DCP_MULTICAST, src_mac, ETH_PROFINET, pdu)


def random_local_mac(rng: random.Random) -> bytes:
    b = bytearray(rng.getrandbits(8) for _ in range(6))
    b[0] = (b[0] & 0xFC) | 0x02  # locally administered unicast
    return bytes(b)


def random_ip_in(subnet: str, rng: random.Random) -> str:
    net = ipaddress.IPv4Network(subnet, strict=False)
    if net.num_addresses <= 2:
        return str(net.network_address)
    return str(net.network_address + rng.randint(1, net.num_addresses - 2))
