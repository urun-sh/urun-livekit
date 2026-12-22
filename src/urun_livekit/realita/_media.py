"""RTP handling between the media tap and the decoders.

H.264 packets are reassembled into Annex B access units (RFC 6184: single NAL
unit, STAP-A and FU-A). After a loss the assembler emits nothing until the next
IDR picture, so the decoder never sees a broken reference chain.

`MediaClock` puts audio and video on one timeline: the sender report of each
track maps its RTP timestamps to the sender's wall clock.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

VIDEO_CLOCK = 90_000
AUDIO_CLOCK = 48_000

_START_CODE = b"\x00\x00\x00\x01"
_IDR = 5
_STAP_A = 24
_FU_A = 28


@dataclass(frozen=True)
class RtpPacket:
    sequence: int
    timestamp: int
    marker: bool
    payload: bytes


def parse_rtp(data: bytes) -> RtpPacket:
    first, second, sequence, timestamp = struct.unpack_from(">BBHI", data)
    offset = 12 + 4 * (first & 0x0F)
    if first & 0x10:
        (words,) = struct.unpack_from(">H", data, offset + 2)
        offset += 4 + 4 * words
    end = len(data) - (data[-1] if first & 0x20 else 0)
    return RtpPacket(sequence, timestamp, bool(second & 0x80), data[offset:end])


def _delta(a: int, b: int, bits: int) -> int:
    """Signed distance from ``b`` to ``a`` on a wrapping counter."""
    half = 1 << (bits - 1)
    return ((a - b + half) % (1 << bits)) - half


@dataclass(frozen=True)
class AccessUnit:
    timestamp: int
    data: bytes
    keyframe: bool


class H264Assembler:
    """Reorders video packets and yields decodable access units.

    A missing packet is waited for while newer packets cover ``window`` seconds
    of video, then it counts as lost. The wait is a time, not a packet count: a
    retransmission takes a round trip, however many packets the bitrate sends
    meanwhile.
    """

    def __init__(self, window: float = 0.5) -> None:
        self._window = window * VIDEO_CLOCK
        self._newest: int | None = None
        self._gap_since: int | None = None
        self._pending: dict[int, RtpPacket] = {}
        self._next: int | None = None
        self._nals: list[bytes] = []
        self._fragment: bytearray | None = None
        self._timestamp: int | None = None
        self._keyframe = False
        # A stream is decodable from an IDR picture on.
        self.needs_keyframe = True
        self.losses = 0

    def push(self, packet: RtpPacket) -> list[AccessUnit]:
        if self._next is None:
            self._next = packet.sequence
        if _delta(packet.sequence, self._next, 16) < 0:
            return []
        self._pending[packet.sequence] = packet
        if self._newest is None or _delta(packet.timestamp, self._newest, 32) > 0:
            self._newest = packet.timestamp
        units: list[AccessUnit] = []
        while self._pending:
            current = self._pending.pop(self._next, None)
            if current is None:
                if self._gap_since is None:
                    # Measured from the packet after the gap, not from now:
                    # gaps queued behind one another are waited for together,
                    # not in turn, and a keyframe behind them is not held back.
                    following = min(self._pending, key=lambda s: _delta(s, self._next or 0, 16))
                    self._gap_since = self._pending[following].timestamp
                if _delta(self._newest, self._gap_since, 32) <= self._window:
                    break
                self._gap_since = None
                self._drop()
                self._next = min(self._pending, key=lambda s: _delta(s, self._next or 0, 16))
                continue
            self._gap_since = None
            self._next = (self._next + 1) & 0xFFFF
            unit = self._consume(current)
            if unit is not None:
                units.append(unit)
        return units

    def _drop(self) -> None:
        self.losses += 1
        self.needs_keyframe = True
        self._nals.clear()
        self._fragment = None
        self._timestamp = None
        self._keyframe = False

    def _add(self, nal: bytes) -> None:
        self._nals.append(nal)
        if nal and nal[0] & 0x1F == _IDR:
            self._keyframe = True

    def _consume(self, packet: RtpPacket) -> AccessUnit | None:
        payload = packet.payload
        if not payload:
            # A padding-only packet belongs to no picture.
            return None
        if self._timestamp is not None and packet.timestamp != self._timestamp:
            # The previous picture never got its marker packet.
            self._drop()
        self._timestamp = packet.timestamp
        kind = payload[0] & 0x1F
        if kind == _STAP_A:
            offset = 1
            while offset + 2 <= len(payload):
                (size,) = struct.unpack_from(">H", payload, offset)
                self._add(payload[offset + 2 : offset + 2 + size])
                offset += 2 + size
        elif kind == _FU_A and len(payload) > 2:
            header = payload[1]
            if header & 0x80:
                self._fragment = bytearray([(payload[0] & 0xE0) | (header & 0x1F)])
            if self._fragment is not None:
                self._fragment += payload[2:]
                if header & 0x40:
                    self._add(bytes(self._fragment))
                    self._fragment = None
        else:
            self._add(payload)
        if not packet.marker:
            return None
        nals, keyframe, timestamp = self._nals, self._keyframe, self._timestamp
        self._nals, self._keyframe, self._timestamp = [], False, None
        if not nals or (self.needs_keyframe and not keyframe):
            return None
        self.needs_keyframe = False
        data = b"".join(_START_CODE + nal for nal in nals)
        return AccessUnit(timestamp, data, keyframe)


class MediaClock:
    """Seconds on a shared timeline for one track's RTP timestamps.

    Before the first sender report the first packet's arrival time anchors the
    track; a report replaces that estimate with the sender's own clock, so both
    tracks line up as the sender captured them.
    """

    def __init__(self, rate: int) -> None:
        self.rate = rate
        self._rtp: int | None = None
        self._seconds = 0.0
        self.synchronized = False

    def arrival(self, rtp: int, now: float) -> None:
        if self._rtp is None:
            self._rtp, self._seconds = rtp, now

    def sender_report(self, ntp: float, rtp: int, local_minus_ntp: float) -> None:
        self._rtp, self._seconds = rtp, ntp + local_minus_ntp
        self.synchronized = True

    def seconds(self, rtp: int) -> float:
        if self._rtp is None:
            raise RuntimeError("no packet or sender report seen")
        return self._seconds + _delta(rtp, self._rtp, 32) / self.rate
