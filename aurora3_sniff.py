#!/usr/bin/env python3
"""Listen-only Modbus RTU monitor for the Adlar Aurora III.

Shows what the JAN module and the heat pump say to each other. It never sends
anything: it opens a TCP connection to the gateway and only receives.

The gateway must be in Transparent Mode. Keep Home Assistant and the probe
disconnected while this runs. Stop with Ctrl-C.

    python3 aurora3_sniff.py 192.168.1.95
    python3 aurora3_sniff.py --replay tmp/aurora3_sniff_<time>_raw.txt   # decode a recording again

Three files are written to tmp/, next to this script: _raw.txt (every byte, with
times), _events.csv (new values, changes, writes and errors) and _registers.csv
(one line per register).
"""

import argparse
import csv
import signal
import socket
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

from aurora3_probe import crc16

KIND = {3: "holding", 4: "input", 6: "holding", 16: "holding"}
MAX_FRAME = 256
REPLY_WINDOW = 3.0  # seconds within which a reply belongs to the last request


def lengths(buf, i):
    """Possible total frame lengths for a frame starting at buf[i]."""
    left = len(buf) - i
    if left < 5:
        return []
    fc = buf[i + 1]
    if fc & 0x80:
        return [5]
    if fc in (1, 2, 3, 4):
        count = int.from_bytes(buf[i + 4 : i + 6], "big")
        request = 1 <= count <= (125 if fc > 2 else 2000)  # the Modbus limits
        return ([8] if request else []) + [5 + buf[i + 2]]
    if fc in (5, 6):
        return [8]
    if fc in (15, 16):
        return [8] + ([9 + buf[i + 6]] if left > 6 else [])
    return []


def next_frame(buf):
    """Return (bytes to skip, frame) for the first valid frame, or None."""
    for i in range(len(buf)):
        for n in lengths(buf, i):
            if 5 <= n <= MAX_FRAME and i + n <= len(buf):
                frame = bytes(buf[i : i + n])
                if crc16(frame[:-2]) == frame[-2:]:
                    return i, frame
    return None


class Monitor:
    def __init__(self, names, events, show_changes):
        self.names, self.events, self.show_changes = names, events, show_changes
        self.buf = bytearray()
        self.pending = {}  # slave -> (function, start, count, values, time)
        self.regs = {}  # (slave, kind, address) -> statistics
        self.blocks = {}  # (slave, function, start, count) -> [requests, replies, first time, last time]
        self.orphans = {}  # (slave, function, number of values) -> count
        self.errors = set()
        self.bytes = self.frames = self.skipped = self.writes = 0

    def label(self, kind, address):
        name, scale, unit, _ = self.names.get((kind, address), ("(not in the map)", "", "", ""))
        return f"{kind} {address} {name}", f"[{scale} {unit}]".replace("[ ", "[").replace(" ]", "]") if scale or unit else ""

    def say(self, now, text):
        print(f"{datetime.fromtimestamp(now):%H:%M:%S}  {text}", flush=True)

    def event(self, now, what, slave, kind, address, old, new):
        name = self.names.get((kind, address), ("",))[0]
        stamp = datetime.fromtimestamp(now).isoformat(timespec="milliseconds")
        self.events.writerow([stamp, what, slave, kind, address, name, old, new])

    def feed(self, now, data):
        self.bytes += len(data)
        self.buf += data
        while (found := next_frame(self.buf)) is not None:
            skip, frame = found
            self.skipped += skip
            del self.buf[: skip + len(frame)]
            self.frames += 1
            self.handle(now, frame)
        if len(self.buf) > MAX_FRAME:  # longer than any frame: the oldest bytes are noise
            extra = len(self.buf) - MAX_FRAME
            self.skipped += extra
            del self.buf[:extra]

    def handle(self, now, f):
        slave, fc = f[0], f[1]
        asked = self.pending.get(slave)
        if asked and now - asked[4] > REPLY_WINDOW:
            asked = None
        if fc & 0x80:
            self.pending.pop(slave, None)
            what = f"function {fc & 0x7F}" + (f" at {asked[1]} (count {asked[2]})" if asked else "")
            if (slave, what, f[2]) not in self.errors:
                self.errors.add((slave, what, f[2]))
                self.say(now, f"ERROR reply {f[2]} from slave {slave} to {what}")
            self.event(now, "error", slave, KIND.get(fc & 0x7F, ""), asked[1] if asked else "", "", f[2])
        elif fc in (3, 4):
            # A reply of 8 bytes would hold 1.5 registers, so 8 bytes is always a request.
            if len(f) == 8:
                start, count = struct.unpack(">HH", f[2:6])
                self.pending[slave] = (fc, start, count, None, now)
                key = (slave, fc, start, count)
                if key not in self.blocks:
                    self.blocks[key] = [0, 0, now, now]
                    self.say(now, f"new request: slave {slave} {KIND[fc]} {start}-{start + count - 1}")
                self.blocks[key][0] += 1
                self.blocks[key][3] = now
            elif asked and asked[0] == fc and f[2] == 2 * asked[2]:
                self.pending.pop(slave)
                self.blocks[(slave, *asked[:3])][1] += 1
                values = struct.unpack(f">{asked[2]}H", f[3:-2])
                for address, value in enumerate(values, asked[1]):
                    self.seen(now, slave, KIND[fc], address, value)
            else:
                self.unasked(now, slave, fc, f[3:-2])
        elif fc == 6 or (fc == 16 and len(f) > 8):
            start, second = struct.unpack(">HH", f[2:6])
            values = (second,) if fc == 6 else struct.unpack(f">{f[6] // 2}H", f[7:-2])
            if fc == 6 and asked and asked[:4] == (6, start, 1, values):
                self.pending.pop(slave)  # the heat pump repeats the request to confirm it
                return
            self.pending[slave] = (fc, start, len(values), values, now)
            for address, value in enumerate(values, start):
                self.written(now, slave, address, value)
        elif fc == 16:
            self.pending.pop(slave, None)
        else:  # coils and discrete inputs: not expected here
            if (slave, fc) not in self.errors:
                self.errors.add((slave, fc))
                self.say(now, f"unexpected function {fc} for slave {slave}: {f.hex()}")

    def unasked(self, now, slave, fc, data):
        """An answer whose request was not on the line: probably sent through this gateway."""
        values = struct.unpack(f">{len(data) // 2}H", data[: len(data) // 2 * 2])
        self.orphans[slave, fc, len(values)] = self.orphans.get((slave, fc, len(values)), 0) + 1
        if self.orphans[slave, fc, len(values)] == 1:
            self.say(now, f"answer without a request: slave {slave} {KIND.get(fc, fc)}, {len(values)} values: {' '.join(map(str, values))}")
        self.event(now, "answer without request", slave, KIND.get(fc, ""), "", "", " ".join(map(str, values)))

    def stats(self, slave, kind, address, value):
        return self.regs.setdefault(
            (slave, kind, address), {"reads": 0, "changes": 0, "writes": 0, "first": value, "last": None, "min": value, "max": value}
        )

    def seen(self, now, slave, kind, address, value):
        r = self.stats(slave, kind, address, value)
        if r["last"] is None:
            self.event(now, "first", slave, kind, address, "", value)
        elif r["last"] != value:
            r["changes"] += 1
            self.event(now, "change", slave, kind, address, r["last"], value)
            if self.show_changes:
                name, unit = self.label(kind, address)
                self.say(now, f"  {name}: {r['last']} -> {value} {unit}")
        r["reads"] += 1
        r["last"], r["min"], r["max"] = value, min(r["min"], value), max(r["max"], value)

    def written(self, now, slave, address, value):
        r = self.stats(slave, "holding", address, value)
        r["writes"] += 1
        self.writes += 1
        old = "?" if r["last"] is None else r["last"]
        name, unit = self.label("holding", address)
        self.say(now, f"*** WRITE slave {slave} {name}: {old} -> {value} {unit}")
        self.event(now, "write", slave, "holding", address, old, value)

    def status(self):
        text = f"{self.bytes} bytes, {self.frames} messages, {len(self.regs)} registers, {self.writes} writes"
        noise = self.skipped + len(self.buf)
        if self.orphans:
            text += f", {sum(self.orphans.values())} answers without a request"
        return text + (f", {noise} bytes not decoded" if noise else "")

    def save_registers(self, path):
        with open(path, "w", newline="") as handle:
            out = csv.writer(handle)
            out.writerow("slave,type,address,name,scale,unit,map_status,reads,changes,writes,first,last,min,max".split(","))
            for (slave, kind, address), r in sorted(self.regs.items()):
                info = self.names.get((kind, address), ("", "", "", "not in the map"))
                out.writerow([slave, kind, address, *info, *(r[k] for k in ("reads", "changes", "writes", "first", "last", "min", "max"))])

    def summary(self):
        print(f"\nTotal: {self.status()}")
        for (slave, fc, start, count), (asked, answered, first, last) in sorted(self.blocks.items()):
            every = f", about every {(last - first) / (asked - 1):.1f} s" if asked > 1 else ""
            print(f"  slave {slave} {KIND[fc]} {start}-{start + count - 1}: asked {asked}x, answered {answered}x{every}")
        for (slave, fc, count), times in sorted(self.orphans.items()):
            print(f"  slave {slave} {KIND.get(fc, fc)}, {count} values: {times} answers without a request")


def load_names(path):
    with open(path, newline="") as handle:
        return {(r["type"], int(r["address"])): (r["name"], r["scale"], r["unit"], r["status"]) for r in csv.DictReader(handle)}


def connect(host, port):
    """Keep trying until the gateway is up."""
    told = False
    while True:
        try:
            sock = socket.create_connection((host, port), 3)
        except OSError as error:
            if not told:
                print(f"Waiting for {host}:{port} ({error})", flush=True)
                told = True
            time.sleep(2)
            continue
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)  # notice a gateway that lost power
        for option, value in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, option):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
        sock.settimeout(1)
        return sock


def listen(args, monitor, raw, registers):
    next_status = time.time() + args.status
    while True:
        sock = connect(args.host, args.port)
        monitor.buf.clear()
        monitor.say(time.time(), f"connected to {args.host}:{args.port}, listening only")
        with sock:
            while True:
                try:
                    data = sock.recv(4096)
                except socket.timeout:
                    data = None
                except OSError as error:
                    monitor.say(time.time(), f"connection lost: {error}")
                    break
                now = time.time()
                if data == b"":
                    monitor.say(now, "the gateway closed the connection")
                    break
                if data:
                    raw.write(f"{now:.3f} {data.hex()}\n")
                    raw.flush()
                    monitor.feed(now, data)
                if now >= next_status:
                    next_status = now + args.status
                    monitor.say(now, monitor.status() + hint(monitor))
                    args.events_handle.flush()
                    monitor.save_registers(registers)
        time.sleep(1)


def hint(monitor):
    if not monitor.bytes:
        return " - silence: is the JAN on, and the gateway in Transparent Mode?"
    if not monitor.frames:
        return " - only noise: check A/B and 9600, 8 data bits, no parity, 2 stop bits"
    return ""


def stop(*_):
    raise KeyboardInterrupt


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--replay", type=Path, help="decode an earlier _raw.txt instead of listening")
    ap.add_argument("--changes", action="store_true", help="also print every changed value")
    ap.add_argument("--status", type=float, default=30, help="seconds between status lines")
    ap.add_argument("--map", type=Path, default=Path(__file__).with_name("aurora3_registers.csv"))
    args = ap.parse_args()
    if bool(args.host) == bool(args.replay):
        ap.error("give either the gateway's address or --replay")
    signal.signal(signal.SIGTERM, stop)

    folder = Path(__file__).resolve().parent / "tmp"
    folder.mkdir(exist_ok=True)
    base = folder / f"aurora3_sniff_{datetime.now():%Y%m%d_%H%M%S}"
    registers = f"{base}_registers.csv"
    with open(f"{base}_events.csv", "w", newline="") as args.events_handle:
        events = csv.writer(args.events_handle)
        events.writerow("time,event,slave,type,address,name,old,new".split(","))
        monitor = Monitor(load_names(args.map), events, args.changes)
        try:
            if args.replay:
                for line in args.replay.read_text().splitlines():
                    when, _, data = line.partition(" ")
                    monitor.feed(float(when), bytes.fromhex(data))
            else:
                with open(f"{base}_raw.txt", "w") as raw:
                    listen(args, monitor, raw, registers)
        except KeyboardInterrupt:
            pass
        monitor.save_registers(registers)
    monitor.summary()
    if not args.replay:
        print(hint(monitor).lstrip(" -"))
    print(f"Files: {base}_*")


if __name__ == "__main__":
    sys.exit(main())
