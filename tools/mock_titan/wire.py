"""Every frame on the exchange's interface, both ways, as the exchange's kernel saw it.

`WireCapture` reads an AF_PACKET socket bound to the interface (a TAP in the lab, `ens16f0` on
the bench). The kernel stamps each frame as it passes, so the times are the exchange's own: a
frame the card sent is stamped as it arrived, and a frame the exchange sent as it left. Its `ring`
keeps the latest `RING` frames, numbered, and hands out the ones after a cursor, as the console's
capture panel polls them over the control channel. Needs CAP_NET_RAW (the daemon runs as
root in its namespace).
"""

from __future__ import annotations

import socket
import struct
import time
from collections import deque
from dataclasses import dataclass

ETH_P_ALL = 0x0003
PACKET_OUTGOING = 4  # sll_pkttype of a frame this host sent
RING = 8192
SNAP = 16384  # bytes kept of a frame: more than a jumbo frame the lab sends
READS = 256  # frames taken per call, so a busy wire cannot hold the exchange's loop
SO_TIMESTAMPNS = 35  # Linux; not in Python's socket module. A 64-bit timespec on 64-bit hosts
TIMESPEC = struct.Struct("qq")


@dataclass(frozen=True)
class WireFrame:
    seq: int
    time_ns: int
    outgoing: bool  # the exchange sent it: towards the card
    frame: bytes


class FrameRing:
    """The latest frames, numbered from 0 as they come."""

    def __init__(self, size: int = RING) -> None:
        self.frames: deque[WireFrame] = deque(maxlen=size)
        self.next_seq = 0

    def add(self, time_ns: int, outgoing: bool, frame: bytes) -> None:
        self.frames.append(WireFrame(self.next_seq, time_ns, outgoing, frame))
        self.next_seq += 1

    def since(self, seq: int, max_bytes: int) -> tuple[list[WireFrame], int, int]:
        """The frames from number `seq` on, until `max_bytes` of frame data (at least one); then
        the cursor for the next call, and how many frames after `seq` were already pushed out."""
        first = self.frames[0].seq if self.frames else self.next_seq
        out: list[WireFrame] = []
        size = 0
        for f in self.frames:
            if f.seq < seq:
                continue
            if out and size + len(f.frame) > max_bytes:
                break
            out.append(f)
            size += len(f.frame)
        cursor = out[-1].seq + 1 if out else max(seq, first)
        return out, cursor, max(0, first - seq)


class WireCapture:
    def __init__(self, iface: str, ring: int = RING) -> None:
        self.iface = iface
        self.ring = FrameRing(ring)
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            self.sock.bind((iface, 0))
        except OSError:
            self.sock.close()
            raise
        self.sock.setblocking(False)
        self.errors = 0
        self.truncated = 0  # frames longer than SNAP, kept cut (GRO on a physical NIC)

    def read(self) -> int:
        """Take what the kernel holds, up to READS frames; the frames taken."""
        for n in range(READS):
            try:
                data, ancillary, flags, address = self.sock.recvmsg(SNAP, socket.CMSG_SPACE(16))
            except BlockingIOError:
                return n
            except OSError:  # e.g. the interface went down: count it, and keep the exchange up
                self.errors += 1
                return n
            stamp = time.time_ns()
            for level, kind, value in ancillary:
                if (level, kind) == (socket.SOL_SOCKET, SO_TIMESTAMPNS):
                    sec, nsec = TIMESPEC.unpack_from(value)
                    stamp = sec * 1_000_000_000 + nsec
            self.truncated += bool(flags & socket.MSG_TRUNC)
            self.ring.add(stamp, address[2] == PACKET_OUTGOING, data)
        return READS

    def close(self) -> None:
        self.sock.close()
