#!/usr/bin/env python3
"""Read-only Modbus probe for the Adlar Aurora III.

Checks whether the unit answers on the register blocks found on the Grant
Aerona 290 (made by Axen) that are missing from Adlar's own list, and compares
every value with aurora3_registers.csv.

It only sends function codes 03 and 04 (read). It never writes.

    python3 aurora3_probe.py 192.168.1.95 --rtu   # gateway in Transparent Mode
    python3 aurora3_probe.py 192.168.1.95         # gateway in ModbusTCP<=>ModbusRTU mode

The values are written to tmp/aurora3_dump_<time>.csv, next to this script.

Pause Home Assistant's polling first: two clients on one gateway can receive
each other's replies. Run it once idle and once while the compressor runs.
"""

import argparse
import csv
import socket
import struct
import sys
import time
from pathlib import Path

BLOCKS = [  # (type, first, last)
    ("input", 0, 131),
    ("input", 1200, 1238),
    ("holding", 2100, 2114),
    ("holding", 2150, 2155),
    ("holding", 6000, 6274),
    ("input", 4000, 4274),
    ("input", 5000, 5274),
]
FUNCTION = {"holding": 3, "input": 4}
CHUNK = 10  # the size Grant's own controller uses


class ModbusError(Exception):
    """The unit answered with a Modbus exception code."""


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class Client:
    def __init__(self, host, port, slave, rtu, timeout):
        self.address, self.slave, self.rtu, self.timeout = (host, port), slave, rtu, timeout
        self.sock, self.tid = None, 0

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def _exactly(self, n):
        data = b""
        while len(data) < n:
            part = self.sock.recv(n - len(data))
            if not part:
                raise ConnectionError("gateway closed the connection")
            data += part
        return data

    def read(self, function, start, count):
        if not self.sock:
            self.sock = socket.create_connection(self.address, self.timeout)
        pdu = struct.pack(">BHH", function, start, count)
        if self.rtu:
            frame = bytes([self.slave]) + pdu
            self.sock.sendall(frame + crc16(frame))
            head = self._exactly(3)
            rest = self._exactly(2 if head[1] & 0x80 else head[2] + 2)
            if crc16(head + rest[:-2]) != rest[-2:]:
                raise ConnectionError("bad checksum")
            unit, reply = head[0], head[1:] + rest[:-2]
        else:
            self.tid = self.tid % 0xFFFF + 1
            self.sock.sendall(struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, self.slave) + pdu)
            tid, _, length, unit = struct.unpack(">HHHB", self._exactly(7))
            reply = self._exactly(length - 1)
            if tid != self.tid:
                raise ConnectionError("reply belongs to another request")
        if unit != self.slave or reply[0] & 0x7F != function:
            raise ConnectionError("reply belongs to another request")
        if reply[0] & 0x80:
            raise ModbusError(reply[1])
        if reply[1] != 2 * count or len(reply) != 2 + 2 * count:
            raise ConnectionError("reply has the wrong length")
        return struct.unpack(f">{count}H", reply[2:])


def read_retry(client, function, start, count, delay):
    """Return the values, or None if the unit rejects or ignores the request."""
    for _ in range(3):
        time.sleep(delay)
        try:
            return client.read(function, start, count)
        except ModbusError:
            return None
        except OSError as error:  # timeouts and ConnectionError included
            last = error
            client.close()
    print(f"  no usable reply at {start}: {last}", file=sys.stderr)
    return None


def read_block(client, kind, first, last, delay):
    values, function = {}, FUNCTION[kind]
    if all(read_retry(client, function, a, 1, delay) is None for a in (first, last)):
        return values  # block absent: skip it instead of timing out on every chunk
    for start in range(first, last + 1, CHUNK):
        count = min(CHUNK, last - start + 1)
        got = read_retry(client, function, start, count, delay)
        if got is not None:
            values.update(zip(range(start, start + count), got))
            continue
        for address in range(start, start + count):
            single = read_retry(client, function, address, 1, delay)
            if single is not None:
                values[address] = single[0]
    return values


def signed(value):
    return value - 0x10000 if value >= 0x8000 else value


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--slave", type=int, default=1, help="1 (default) or 251")
    ap.add_argument("--rtu", action="store_true", help="RTU frames over TCP (transparent gateway)")
    ap.add_argument("--delay", type=float, default=0.3, help="pause between requests, seconds")
    ap.add_argument("--timeout", type=float, default=3)
    ap.add_argument("--map", type=Path, default=Path(__file__).with_name("aurora3_registers.csv"))
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "tmp" / time.strftime("aurora3_dump_%Y%m%d_%H%M%S.csv"))
    args = ap.parse_args()

    with args.map.open(newline="") as f:
        known = {(r["type"], int(r["address"])): r for r in csv.DictReader(f)}

    client = Client(args.host, args.port, args.slave, args.rtu, args.timeout)
    data = {}
    for kind, first, last in BLOCKS:
        print(f"reading {kind} {first}-{last} ...", file=sys.stderr)
        got = read_block(client, kind, first, last, args.delay)
        data.update({(kind, a): v for a, v in got.items()})
        print(f"  {len(got)} of {last - first + 1} answered", file=sys.stderr)
    client.close()
    if not data:
        sys.exit("Nothing answered. Check host and port, try --slave 251 or --rtu.")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow("type address raw signed grant_value min max name scale unit status".split())
        for (kind, a), raw in data.items():
            if kind == "input" and a >= 4000:
                continue  # limits are printed next to the service registers
            row = known.get((kind, a), {})
            limits = ["", ""]
            if kind == "holding" and a >= 6000:
                limits = [signed(data[k]) if k in data else "" for k in (("input", a - 1000), ("input", a - 2000))]
            out.writerow([kind, a, raw, signed(raw), row.get("grant_value", ""), *limits,
                          *(row.get(k, "") for k in ("name", "scale", "unit", "status"))])

    def reg(a, kind="input"):
        return data.get((kind, a))

    def pair(a):
        return None if reg(a) is None or reg(a + 1) is None else reg(a) << 16 | reg(a + 1)

    def verdict(ok):
        return "not answered" if ok is None else "yes" if ok else "NO"

    def equals(a, value):
        return None if reg(a) is None else reg(a) == value

    triples = [(signed(data["input", 5000 + i]), signed(data["holding", 6000 + i]), signed(data["input", 4000 + i]))
               for i in range(275)
               if {("input", 5000 + i), ("holding", 6000 + i), ("input", 4000 + i)} <= data.keys()]
    print("\nSame layout as the Grant/Axen unit?")
    print(f"  input 0 = 132 (size of block 0-131)       {verdict(equals(0, 132))}")
    print(f"  input 9 = 4355                            {verdict(equals(9, 4355))}")
    print(f"  input 131 = 275 (size of service block)   {verdict(equals(131, 275))}")
    print(f"  input 1200 = 39 (size of energy block)    {verdict(equals(1200, 39))}")
    print(f"  min <= service value <= max               "
          f"{sum(lo <= v <= hi for lo, v, hi in triples)} of {len(triples)} registers")
    print(f"  input 3 = holding 6123 (curve setting)    "
          f"{verdict(None if None in (reg(3), reg(6123, 'holding')) else reg(3) == reg(6123, 'holding'))}")

    print("\nEnergy block (compare with Menu > Information > Energy Information)")
    for label, value, factor, unit in [
        ("electrical total", pair(1202), 100, "kWh"), ("electrical heating", pair(1206), 100, "kWh"),
        ("electrical DHW", pair(1208), 100, "kWh"), ("thermal heating", pair(1212), 100, "kWh"),
        ("thermal DHW", pair(1214), 100, "kWh"), ("thermal power now", pair(1234), 1, "W"),
        ("electrical power now", pair(1230), 1, "W"), ("COP reported by unit", reg(1238), 100, ""),
    ]:
        print(f"  {label:<22}", "not answered" if value is None else f"{value / factor:g} {unit}")
    print(f"\nAll values: {args.out}")


if __name__ == "__main__":
    main()
