"""
Loopback stand-in for mavlink-router + PX4 + LeafFC.

Sends PX4 and LeafFC heartbeats plus steady telemetry from both to a UDP port
on 127.0.0.1, optionally the heartbeat of a ground station, and answers
parameter-list, log-list and log-data requests with bursts. It also reads files
over MAVLink FTP: any path is a file of FILE_SIZE bytes, or of 1000 bytes if
"small" is in it, and listing a directory gets no answer. It runs as its own process so that it does not share a GIL with the
proxy under test.

Commands on stdin, one per line:
    px4 off | px4 on    stop / resume everything that comes from PX4
    leaf off | leaf on  stop / resume everything that comes from LeafFC
    gcs on | gcs off    start / stop the heartbeat of a ground station
    other on | other off    start / stop the heartbeat of a program that
                        pymavlink takes for a vehicle, from system 7
    echo on | echo off  send received heartbeats back, as a router may do
    armed | disarmed    what PX4's heartbeat says from now on
    status N            LeafFC sends LEAF_STATUS N from now on
    stats               print one JSON line with counters, and the LEAF_*
                        messages received so far as [type, command field]
    quit

Run by hand:  python tests/mavlink_sim.py --port 14551 --rate 700
"""
from __future__ import annotations

import argparse
import json
import os
import random
import select
import socket
import struct
import subprocess
import sys
import time
from collections import Counter, deque

os.environ.setdefault("MAVLINK20", "1")

from pymavlink.dialects.v20 import all as mav  # noqa: E402

HOST = "127.0.0.1"
FILE_SIZE = 2_000_000  # takes many seconds
LONG_LOG_ID = 100  # logs from this id on have FILE_SIZE bytes, others 9000

# MAVLink FTP
FTP_HEADER = struct.Struct("<HBBBBBBI")
FTP_TERMINATE, FTP_RESET, FTP_OPEN, FTP_BURST, FTP_ACK, FTP_NACK = 1, 2, 4, 15, 128, 129
FTP_END_OF_FILE = 6


class Simulator:
    def __init__(self, port: int, rate: float, tick_ms: float, params: int, logs: int, burst_rate: float,
                 leaf_rate: float):
        self.dest = (HOST, port)
        self.rate = rate
        self.tick = tick_ms / 1000.0
        self.params = params
        self.logs = logs
        self.burst_rate = burst_rate
        self.leaf_rate = leaf_rate
        self.px4_on = True
        self.leaf_on = True
        self.gcs_on = False
        self.other_on = False
        self.echo_on = False
        self.base_mode = 0
        self.leaf_status = None
        self.file_size = 0
        self.ftp_ops: list[int] = []
        self.running = True
        self.sent = Counter()
        self.received = Counter()
        self.leaf_inbox: list[list] = []
        self.reply: deque[bytes] = deque()

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((HOST, 0))
        self.sock.setblocking(False)
        self.px4 = mav.MAVLink(None, srcSystem=1, srcComponent=1)
        self.leaf = mav.MAVLink(None, srcSystem=1, srcComponent=191)
        fields = mav.MAVLink_leaf_heartbeat_message
        self.leaf_heartbeat = fields(*[
            b"" if kind == "char" else 0 for kind in fields.fieldtypes
        ]).pack(self.leaf)
        self.gcs = mav.MAVLink(None, srcSystem=255, srcComponent=190)
        self.other = mav.MAVLink(None, srcSystem=7, srcComponent=240)
        self.rx = mav.MAVLink(None)
        self.rx.robust_parsing = True

        # Rough mix of what PX4 streams in onboard mode, as (weight, message).
        mix = [
            (100, mav.MAVLink_attitude_message(1, .1, .2, .3, .01, .02, .03)),
            (50, mav.MAVLink_attitude_quaternion_message(1, 1., 0., 0., 0., 0., 0., 0.)),
            (50, mav.MAVLink_highres_imu_message(1, *[0.1] * 13, 0)),
            (50, mav.MAVLink_global_position_int_message(1, 1, 1, 1, 1, 1, 1, 1, 1)),
            (30, mav.MAVLink_local_position_ned_message(1, 1., 2., 3., 0., 0., 0.)),
            (10, mav.MAVLink_vfr_hud_message(1., 1., 1, 1, 1., 1.)),
            (10, mav.MAVLink_servo_output_raw_message(1, 0, *[1500] * 8)),
        ]
        weights = [w for w, _ in mix]
        packed = [m.pack(self.px4) for _, m in mix]
        self.telemetry = random.Random(0).choices(packed, weights, k=1000)

    # ---------------------------------------------------------------- sending
    def _send(self, buf: bytes, kind: str) -> None:
        try:
            self.sock.sendto(buf, self.dest)
            self.sent[kind] += 1
        except OSError:  # nobody is bound to the port at the moment
            self.sent["refused"] += 1

    def _heartbeats(self) -> None:
        if self.px4_on:
            self._send(mav.MAVLink_heartbeat_message(
                mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_PX4, self.base_mode, 0,
                mav.MAV_STATE_STANDBY, 3).pack(self.px4), "HEARTBEAT")
        if self.leaf_on:
            self._send(self.leaf_heartbeat, "LEAF_HEARTBEAT")
            if self.leaf_status is not None:
                self._send(mav.MAVLink_leaf_status_message(
                    self.leaf_status).pack(self.leaf), "LEAF_STATUS")
        if self.gcs_on:
            self._send(mav.MAVLink_heartbeat_message(
                mav.MAV_TYPE_GCS, mav.MAV_AUTOPILOT_INVALID, 0, 0,
                mav.MAV_STATE_ACTIVE, 3).pack(self.gcs), "GCS_HEARTBEAT")
        if self.other_on:
            self._send(mav.MAVLink_heartbeat_message(
                mav.MAV_TYPE_GENERIC, mav.MAV_AUTOPILOT_GENERIC, 0, 0,
                mav.MAV_STATE_ACTIVE, 3).pack(self.other), "OTHER_HEARTBEAT")

    def _leaf_telemetry(self) -> None:
        # Numbered, so that a test can see whether one went missing.
        self._send(mav.MAVLink_leaf_setpoint_offset_message(
            float(self.sent["leaf"]), 0, 0, 0).pack(self.leaf), "leaf")

    # -------------------------------------------------------------- receiving
    def _handle_requests(self) -> None:
        while True:
            try:
                data, _ = self.sock.recvfrom(65535)
            except OSError:  # nothing waiting, or a stale "connection refused"
                return
            for msg in self.rx.parse_buffer(data) or []:
                self.received[msg.get_type()] += 1
                if msg.get_type().startswith("LEAF_"):
                    fields = msg.to_dict()
                    self.leaf_inbox.append([msg.get_type(), next(
                        (fields[f] for f in ("state", "cmd", "mission_status") if f in fields), None)])
                if self.echo_on and msg.get_type() == "HEARTBEAT":
                    self._send(bytes(msg.get_msgbuf()), "echo")
                if self.px4_on:
                    self._answer(msg)

    def _answer(self, msg) -> None:
        kind = msg.get_type()
        if kind == "PARAM_REQUEST_LIST":
            for i in range(self.params):
                self.reply.append(mav.MAVLink_param_value_message(
                    f"SIM_{i:04d}".encode(), float(i), mav.MAV_PARAM_TYPE_REAL32,
                    self.params, i).pack(self.px4))
        elif kind == "LOG_REQUEST_LIST":
            for i in range(self.logs):
                self.reply.append(mav.MAVLink_log_entry_message(
                    i, self.logs, self.logs - 1, 1700000000 + i, 1000).pack(self.px4))
        elif kind == "LOG_REQUEST_DATA":
            size = FILE_SIZE if msg.id >= LONG_LOG_ID else 9000
            for ofs in range(msg.ofs, min(size, msg.ofs + msg.count), 90):
                self.reply.append(mav.MAVLink_log_data_message(
                    msg.id, ofs, 90, bytes([ofs // 90 % 256] * 90)).pack(self.px4))
        elif kind == "LOG_REQUEST_END":
            self.reply.clear()
        elif kind == "FILE_TRANSFER_PROTOCOL":
            self._answer_ftp(msg)

    def _answer_ftp(self, msg) -> None:
        seq, session, op, size, _, _, _, ofs = FTP_HEADER.unpack(bytes(msg.payload[:12]))
        self.ftp_ops.append(op)

        def answer(result, data=b"", offset=0, last=0, number=1):
            header = FTP_HEADER.pack((seq + number) % 65536, session, result, len(data), op, last, 0, offset)
            self.reply.append(mav.MAVLink_file_transfer_protocol_message(
                0, msg.get_srcSystem(), msg.get_srcComponent(),
                (header + data).ljust(251, b"\0")).pack(self.px4))

        if op in (FTP_TERMINATE, FTP_RESET):
            self.reply.clear()
            self.file_size = 0
            answer(FTP_ACK)
        elif op == FTP_OPEN:
            path = bytes(msg.payload[12:12 + size])
            self.file_size = 1000 if b"small" in path else FILE_SIZE
            answer(FTP_ACK, struct.pack("<I", self.file_size))
        elif op == FTP_BURST:
            if ofs >= self.file_size:
                answer(FTP_NACK, bytes([FTP_END_OF_FILE]), ofs)
            end = min(self.file_size, ofs + 239 * 1000)
            for n, start in enumerate(range(ofs, end, 239), 1):
                stop = min(start + 239, end)
                answer(FTP_ACK, b"x" * (stop - start), start, int(stop == end), n)

    def _command(self, line: str) -> None:
        if line == "px4 off":
            self.px4_on = False
            self.reply.clear()
        elif line == "px4 on":
            self.px4_on = True
        elif line in ("leaf off", "leaf on"):
            self.leaf_on = line == "leaf on"
        elif line in ("gcs off", "gcs on"):
            self.gcs_on = line == "gcs on"
        elif line in ("other off", "other on"):
            self.other_on = line == "other on"
        elif line in ("echo off", "echo on"):
            self.echo_on = line == "echo on"
        elif line in ("armed", "disarmed"):
            self.base_mode = mav.MAV_MODE_FLAG_SAFETY_ARMED if line == "armed" else 0
            self._heartbeats()
        elif line.startswith("status "):
            self.leaf_status = int(line.split()[1])
            self._heartbeats()
        elif line == "stats":
            print(json.dumps({"sent": self.sent, "received": self.received, "ftp": self.ftp_ops,
                              "waiting": len(self.reply),
                              "leaf_inbox": self.leaf_inbox}), flush=True)
        elif line == "quit":
            self.running = False

    # -------------------------------------------------------------- main loop
    def run(self) -> None:
        start = time.monotonic()
        next_heartbeat = start
        last = start
        telemetry_due = leaf_due = burst_due = 0.0
        n = 0
        print("ready", flush=True)
        while self.running:
            now = time.monotonic()
            elapsed, last = now - last, now
            self._handle_requests()

            if now >= next_heartbeat:
                self._heartbeats()
                next_heartbeat += 1.0

            telemetry_due += elapsed * self.rate
            while telemetry_due >= 1.0:
                telemetry_due -= 1.0
                n += 1
                if self.px4_on:
                    self._send(self.telemetry[n % 1000], "telemetry")

            leaf_due += elapsed * self.leaf_rate
            while leaf_due >= 1.0:
                leaf_due -= 1.0
                if self.leaf_on:
                    self._leaf_telemetry()

            burst_due = burst_due + elapsed * self.burst_rate if self.reply else 0.0
            while burst_due >= 1.0 and self.reply:
                burst_due -= 1.0
                self._send(self.reply.popleft(), "reply")

            ready, _, _ = select.select([sys.stdin], [], [], self.tick)
            if ready:
                # Unbuffered: select() does not see lines that readline() has
                # already taken from the pipe.
                data = os.read(sys.stdin.fileno(), 4096)
                for line in data.decode().splitlines() if data else ["quit"]:
                    self._command(line.strip())


class SimulatorProcess:
    """Start the simulator in its own process and talk to it over pipes."""

    def __init__(self, port: int, **options):
        args = [sys.executable, os.path.abspath(__file__), "--port", str(port)]
        for name, value in options.items():
            args += [f"--{name.replace('_', '-')}", str(value)]
        self._proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert self._proc.stdout.readline().strip() == "ready"

    def command(self, line: str) -> None:
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def stats(self) -> dict:
        self.command("stats")
        return json.loads(self._proc.stdout.readline())

    def close(self) -> None:
        if self._proc.poll() is None:
            self._proc.stdin.close()  # the simulator quits on end of input
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        self._proc.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--rate", type=float, default=700, help="telemetry messages per second from PX4")
    ap.add_argument("--leaf-rate", type=float, default=50, help="telemetry messages per second from LeafFC")
    ap.add_argument("--tick-ms", type=float, default=1.0, help="send everything that is due once per tick")
    ap.add_argument("--params", type=int, default=996)
    ap.add_argument("--logs", type=int, default=200)
    ap.add_argument("--burst-rate", type=float, default=2000, help="reply messages per second")
    a = ap.parse_args()
    Simulator(a.port, a.rate, a.tick_ms, a.params, a.logs, a.burst_rate, a.leaf_rate).run()
