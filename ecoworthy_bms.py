#!/usr/bin/env python3
"""Decoder for Eco-Worthy 48V LiFePO4 WiFi BMS modules (JBD BMS + BW03 WiFi).

These batteries normally publish to the vendor's cloud MQTT broker. Redirect
that hostname to a local broker and the same packets land somewhere you
control, with no credentials required.

Topics -- note the LEADING SLASH on the root; `bms_wifi/#` matches nothing:

    /bms_wifi/<DEVICE_ID>/device/login          protocol 0x01
    /bms_wifi/<DEVICE_ID>/device/passthrough    protocol 0x9C

Payloads are ASCII hex STRINGS, not raw bytes. `coerce_payload` accepts either.

See PROTOCOL.md for the full field map and how each field was verified.
Run this file directly to self-test against known-good packets.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field, asdict


# --------------------------------------------------------------------------
# Framing: GT06/Concox, the Chinese GPS-tracker protocol reused as a generic
# IoT envelope.
#
#   7878 | LL   | PP | ...body... | SSSS | CCCC | 0D0A   short, 1-byte length
#   7979 | LLLL | PP | ...body... | SSSS | CCCC | 0D0A   long,  2-byte length
#
#   LL/LLLL  byte count after the length field, EXCLUDING the 0D0A terminator
#   PP       protocol number: 0x01 = login, 0x9C = passthrough
#   SSSS     packet serial, u16 BE (shared counter across both packet types)
#   CCCC     CRC-ITU over bytes[2:-4]
# --------------------------------------------------------------------------
def crc_itu(data: bytes) -> int:
    """CRC-16/X.25: reflected poly 0x8408, init 0xFFFF, xorout 0xFFFF."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def coerce_payload(payload) -> bytes:
    """Accept raw bytes or an ASCII hex string; return raw bytes.

    The modules send ASCII hex text. MQTT tooling renders binary as hex, so
    the two are indistinguishable in a UI -- handle both.
    """
    if isinstance(payload, str):
        payload = payload.encode()
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("payload must be bytes or str, got %r" % type(payload))
    payload = bytes(payload)
    if payload[:2] in (b"\x78\x78", b"\x79\x79"):
        return payload
    try:
        decoded = bytes.fromhex(b"".join(payload.split()).decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return payload
    return decoded if decoded[:2] in (b"\x78\x78", b"\x79\x79") else payload


class FrameError(ValueError):
    """Packet is not a well-formed, CRC-valid GT06 frame."""


@dataclass
class Frame:
    protocol: int
    body: bytes
    serial: int
    crc: int
    long_form: bool


def parse_frame(payload) -> Frame:
    """Validate framing and CRC. Raises FrameError on any mismatch.

    Always let this reject a packet rather than decoding around it -- a single
    flipped nibble fails the CRC, and stale garbage in Home Assistant is worse
    than a gap.
    """
    buf = coerce_payload(payload)

    if len(buf) < 10:
        raise FrameError("too short: %d bytes" % len(buf))
    if not buf.endswith(b"\x0d\x0a"):
        raise FrameError("missing 0D0A terminator")

    if buf[:2] == b"\x78\x78":
        declared, off, long_form = buf[2], 3, False
    elif buf[:2] == b"\x79\x79":
        declared, off, long_form = struct.unpack("!H", buf[2:4])[0], 4, True
    else:
        raise FrameError("bad start bytes %s" % buf[:2].hex())

    actual = len(buf) - off - 2
    if declared != actual:
        raise FrameError("length mismatch: declared %d, actual %d" % (declared, actual))

    embedded = struct.unpack("!H", buf[-4:-2])[0]
    computed = crc_itu(buf[2:-4])
    if embedded != computed:
        raise FrameError("CRC mismatch: embedded %04X, computed %04X" % (embedded, computed))

    return Frame(
        protocol=buf[off],
        body=buf[off + 1 : -6],
        serial=struct.unpack("!H", buf[-6:-4])[0],
        crc=embedded,
        long_form=long_form,
    )


def build_frame(protocol: int, body: bytes, serial: int, long_form: bool = False) -> bytes:
    """Build a valid frame. Used to generate test vectors; also what you would
    need to ACK a login (see PROTOCOL.md, "Login acknowledgement")."""
    head = b"\x79\x79" if long_form else b"\x78\x78"
    inner = bytes([protocol]) + body + struct.pack("!H", serial)
    length = len(inner) + 2
    length_field = struct.pack("!H", length) if long_form else bytes([length])
    return head + length_field + inner + struct.pack("!H", crc_itu(length_field + inner)) + b"\x0d\x0a"


# --------------------------------------------------------------------------
# Passthrough (0x9C) -- telemetry
# --------------------------------------------------------------------------
KELVIN_OFFSET = 2731  # raw temperatures are 0.1 Kelvin


def _temp_c(raw: int) -> float:
    return round((raw - KELVIN_OFFSET) / 10.0, 1)


@dataclass
class Telemetry:
    pack_index: int
    voltage: float             # V
    current: float             # A, + charging / - discharging
    power: float               # W
    soc: int                   # %
    soh: int                   # %
    temp_1: float              # °C  (runs warmest; likely the MOSFET sensor)
    temp_2: float              # °C
    temp_3: float              # °C
    temp_count: int
    cell_max: int              # mV
    cell_min: int              # mV
    cell_delta: int            # mV
    capacity_remaining: float  # Ah
    capacity_full: float       # Ah
    pack_count: int            # packs represented: 1, or N on the master
    pack_bitmask: int          # bit (index-1) set per pack present
    cycles: int                # charge cycles; bank MEAN on the master
    balancer: int              # u32 bitmask, 0 = no cell balancing
    errors: int                # u32 bitmask, 0 = no protection faults
    max_cell_pack: int         # which pack holds the max cell
    max_cell_index: int        # 1-based cell number
    min_cell_pack: int
    min_cell_index: int
    max_temp_pack: int
    max_temp_sensor: int       # 1-based sensor number
    min_temp_pack: int
    min_temp_sensor: int
    serial: int
    trailer: int               # unidentified 2-byte value; safe to ignore
    unknown: dict = field(default_factory=dict)

    @property
    def is_master(self) -> bool:
        """The master substitutes bank totals for its own capacity and
        current, so never sum it together with the individual packs."""
        return self.pack_count > 1


def decode_passthrough(payload) -> Telemetry:
    frame = parse_frame(payload)
    if frame.protocol != 0x9C:
        raise FrameError("not a passthrough frame (protocol 0x%02X)" % frame.protocol)

    body = frame.body
    if len(body) < 11:
        raise FrameError("passthrough body too short")
    if body[0] != 0x03 or body[2] != 0x51:
        raise FrameError("unexpected passthrough header %s" % body[:3].hex())
    if body[3:7] != b"\x00\x00\xff\xff":
        raise FrameError("unexpected constant %s" % body[3:7].hex())

    (dlen,) = struct.unpack("!H", body[7:9])
    data = body[9 : 9 + dlen]
    if len(data) != dlen:
        raise FrameError("data truncated: want %d, got %d" % (dlen, len(data)))
    if dlen < 46:
        raise FrameError("data block too short: %d" % dlen)
    (trailer,) = struct.unpack("!H", body[9 + dlen : 11 + dlen])

    u = lambda o: struct.unpack_from("!H", data, o)[0]
    voltage = u(0) / 100.0
    current = struct.unpack_from("!h", data, 2)[0] / 100.0
    cell_max, cell_min = u(10), u(12)

    return Telemetry(
        pack_index=body[1],
        voltage=round(voltage, 2),
        current=round(current, 2),
        power=round(voltage * current, 1),
        soc=u(4),
        soh=u(6),
        temp_1=_temp_c(u(8)),
        temp_2=_temp_c(u(14)),
        temp_3=_temp_c(u(16)),
        temp_count=u(18),
        cell_max=cell_max,
        cell_min=cell_min,
        cell_delta=cell_max - cell_min,
        # 0.1 Ah/LSB -- NOT the 0.01 Ah that native JBD uses. Pinned by the
        # model string in the login packet (…48100 = 100 Ah) against a raw
        # 0x03E8 = 1000, and confirmed against an independent BMS readout.
        capacity_remaining=round(u(20) / 10.0, 1),
        capacity_full=round(u(22) / 10.0, 1),
        pack_count=u(24),
        pack_bitmask=u(26),
        cycles=u(28),
        balancer=struct.unpack_from("!I", data, 30)[0],
        # Four (pack_id, index) pairs naming which pack, cell and sensor holds
        # each extreme. On a single battery all four pack_ids are its own; on
        # the master they differ, because each extreme comes from a different
        # battery in the bank.
        max_cell_pack=data[34],
        max_cell_index=data[35],
        min_cell_pack=data[36],
        min_cell_index=data[37],
        max_temp_pack=data[38],
        max_temp_sensor=data[39],
        min_temp_pack=data[40],
        min_temp_sensor=data[41],
        errors=struct.unpack_from("!I", data, 42)[0],
        serial=frame.serial,
        trailer=trailer,
    )


# --------------------------------------------------------------------------
# Login (0x01)
# --------------------------------------------------------------------------
def _scan_strings(buf: bytes, minlen: int = 3):
    """Pull length-prefixed printable ASCII runs out of a login body."""
    out, i = [], 0
    while i < len(buf):
        n = buf[i]
        chunk = buf[i + 1 : i + 1 + n]
        if minlen <= n and len(chunk) == n and all(32 <= c < 127 for c in chunk):
            out.append(chunk.decode("ascii"))
            i += 1 + n
        else:
            i += 1
    return out


@dataclass
class Login:
    device_id: str   # note: this is the TOPIC's id + 1 (BLE-vs-WiFi MAC offset)
    strings: list    # [firmware id, model string, WiFi SSID]
    serial: int
    body_hex: str


def decode_login(payload) -> Login:
    frame = parse_frame(payload)
    if frame.protocol != 0x01:
        raise FrameError("not a login frame (protocol 0x%02X)" % frame.protocol)
    body = frame.body
    return Login(
        device_id=body[2:8].hex().upper(),
        strings=_scan_strings(body[8:]),
        serial=frame.serial,
        body_hex=body.hex(),
    )


def decode(payload):
    """Decode either packet type based on its protocol byte."""
    frame = parse_frame(payload)
    if frame.protocol == 0x9C:
        return decode_passthrough(payload)
    if frame.protocol == 0x01:
        return decode_login(payload)
    raise FrameError("unhandled protocol 0x%02X" % frame.protocol)


# --------------------------------------------------------------------------
if __name__ == "__main__":
    # Real captured telemetry. These carry no device identity -- the device id
    # appears only in the MQTT topic, never in a passthrough body.
    MASTER = (  # bank master: pack_count 6, bitmask 0x3F, summed capacity
        "7979003e9c0301510000ffff002e14b90092002800640baf0cf60cf30ba00b9e"
        "000309ab17700006003f004100000000061005050201060200000000c18e0004"
        "9bf40d0a"
    )
    SINGLE = (  # one battery: pack_count 1, bitmask 0x20, its own capacity
        "7979003e9c0306510000ffff002e14bb0015003000640ba60cf70cf40b9d0b9b"
        "000301e003e800010020004900000000071007010703070200000000e7cf0003"
        "08f50d0a"
    )
    # Synthetic login, built here with placeholder identity. A real one embeds
    # the module's MAC and the WiFi SSID it joined, so it is not reproduced.
    LOGIN = build_frame(
        0x01,
        bytes.fromhex("0000") + bytes.fromhex("001122334455") + bytes.fromhex("00018001")
        + b"\x0f" + b"JBD.BW03.01.011"
        + b"\x16" + b"ECO-LFP48100-3U-EXAMPL"
        + b"\x0c" + b"EXAMPLE-SSID",
        serial=1,
    )

    for name, pkt in (("master", MASTER), ("single battery", SINGLE)):
        t = decode(pkt)
        print("== %s ==" % name)
        for k, v in asdict(t).items():
            print("  %-20s %s" % (k, v))
        print("  is_master              %s" % t.is_master)
        print("  cross-check  remaining/full = %.1f%% vs SOC field %d"
              % (100 * t.capacity_remaining / t.capacity_full, t.soc))
        print("  cross-check  cell_min x16   = %.2f V vs voltage field %.2f V"
              % (16 * t.cell_min / 1000.0, t.voltage))
        print("  cross-check  bitmask popcount %d vs pack_count %d"
              % (bin(t.pack_bitmask).count("1"), t.pack_count))
        print()

    print("== login (synthetic) ==")
    for k, v in asdict(decode(LOGIN)).items():
        print("  %-20s %s" % (k, v))
    print()

    # Corruption must be rejected, never decoded.
    for name, pkt in (
        ("flipped nibble", MASTER[:40] + ("1" if MASTER[40] != "1" else "2") + MASTER[41:]),
        ("truncated", MASTER[:60] + "0d0a"),
        ("bad header", "7777" + MASTER[4:]),
    ):
        try:
            decode(pkt)
            print("REJECTION TEST FAILED: %s decoded" % name)
        except FrameError as e:
            print("rejected %-16s -> %s" % (name, e))
