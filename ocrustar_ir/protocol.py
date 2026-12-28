"""
Pure (no I/O) protocol helpers for the ELKSMART / OCRUSTAR USB IR blaster.

Source of the wire format: deadboy18/Ocrustar-USB-IR (MIT licence), itself derived from
the decompiled vendor APK and verified on PID 0x02AA hardware. Re-implemented here and
SCOPED to what has been confirmed for THIS device:

    VID 0x045C / PID 0x0195 answered the identify command with  FC FC FC FC 70 01
    -> identity "D552": pulse-pair compression, NO Huffman stage.

Only the D552 transmit path is implemented. Any other identity raises
UnsupportedIdentity instead of guessing an encoding.

Status of each piece for PID 0x0195 on Windows:
    handshake (FC / FA)          VERIFIED on this device
    learn  (FE / FD)             VERIFIED on this device (captured real remote signals)
    transmit encoding (D552)     VERIFIED on this device (replayed frames; the AC reacted)

Known source disagreement (why transmit stays "unverified" until the AC reacts):
    * deadboy18: all timings are LEB128-encoded after dividing by 16, the two most
      frequent pulse pairs are ordered by total duration.
    * iodn/android-ir-blaster: values > 2032 us are LEB128-encoded WITHOUT dividing by 16
      and the pairs are ordered by frequency.
    This module follows deadboy18 (the variant reported working end-to-end). The
    `large_value_mode` switch exists so the alternative can be tested on hardware.
"""

from __future__ import annotations

from collections import Counter
from typing import Sequence

TOKEN_HELLO = bytes([0xFC] * 4)
TOKEN_ACK = bytes([0xFA] * 4)
TOKEN_SERIAL = bytes([0xFB] * 4)
TOKEN_LEARN_ON = bytes([0xFE] * 4)
TOKEN_LEARN_OFF = bytes([0xFD] * 4)
TOKEN_TX = bytes([0xFF] * 4)

IDENTITY_D552 = (0x70, 0x01)
IDENTITY_D226 = (0x02, 0xAA)

MAX_SIGNAL_US = 1_000_000          # vendor app rejects signals longer than 1 s
TRAILING_GAP_US = 10_000           # used when a signal has an odd number of values
FRAME_PAYLOAD = 62                 # data bytes per USB frame (+1 checksum byte when full)

LARGE_MODE_TICKS = "ticks"         # deadboy18: LEB128(round(us/16)) for everything  (default)
LARGE_MODE_RAW = "raw"             # iodn: values > 2032 us LEB128'd as raw microseconds


class ProtocolError(ValueError):
    pass


class UnsupportedIdentity(ProtocolError):
    pass


def mangle_byte(value: int) -> int:
    """Bit-reverse then invert one byte (used for frequency, length and checksum bytes)."""
    v = value & 0xFF
    rev = 0
    for _ in range(8):
        rev = (rev << 1) | (v & 1)
        v >>= 1
    return (~rev) & 0xFF


def frame_checksum(frame62: bytes) -> int:
    s = sum(frame62[:FRAME_PAYLOAD])
    return mangle_byte((s & 0xF0) | ((s >> 8) & 0x0F))


def encode_value(us: int, mode: str = LARGE_MODE_TICKS) -> list[int]:
    """Encode one duration. Values 0 and 1 are dictionary indexes and pass through unchanged."""
    if us <= 1:
        return [us]
    if mode == LARGE_MODE_RAW and us > 2032:
        v = us
    else:
        v = max(2, int(us / 16.0 + 0.5))      # clamp: 0/1 would collide with dictionary indexes
    out: list[int] = []
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            b |= 0x80
        if b == 0xFF:
            b = 0xFE                            # 0xFF is reserved as the dictionary separator
        out.append(b)
        if not v:
            break
    return out


def validate_timings(timings: Sequence[int]) -> list[int]:
    t = [int(x) for x in timings]
    if not t:
        raise ProtocolError("empty signal")
    if any(x < 0 for x in t):
        raise ProtocolError("negative duration")
    # The dongle's learn reports start with a (0, 0) pair. A literal 0 in the transmit stream is a
    # dictionary index (not a duration), so replaying it would inject two bogus pulses before the
    # real header and corrupt the frame.
    while len(t) >= 2 and t[0] == 0 and t[1] == 0:
        del t[:2]
    if not t:
        raise ProtocolError("empty signal")
    if any(x == 0 for x in t):
        raise ProtocolError("zero-length mark/space inside the signal: capture is corrupt, re-learn it")
    if len(t) % 2:
        t.append(TRAILING_GAP_US)
    if sum(t) >= MAX_SIGNAL_US:
        raise ProtocolError(f"signal longer than {MAX_SIGNAL_US} us ({sum(t)} us) - vendor app refuses these")
    return t


def compress_pulses(timings: Sequence[int], mode: str = LARGE_MODE_TICKS) -> bytes:
    t = validate_timings(timings)
    pairs = [(t[i], t[i + 1]) for i in range(0, len(t), 2)]
    common = [p for p, _ in Counter(pairs).most_common(2)]
    if len(common) == 1:
        common.append(common[0])
    common.sort(key=lambda p: p[0] + p[1])      # shorter pair -> index 0
    p0, p1 = common
    out: list[int] = []
    for v in (p1[0], p1[1], p0[0], p0[1]):      # header order: longer pair first
        out += encode_value(v, mode)
    out += [0xFF, 0xFF, 0xFF]
    for p in pairs:
        if p == p0:
            out.append(0x00)
        elif p == p1:
            out.append(0x01)
        else:
            out += encode_value(p[0], mode) + encode_value(p[1], mode)
    return bytes(out)


def build_frames(freq_hz: int, timings: Sequence[int], identity: tuple[int, int],
                 mode: str = LARGE_MODE_TICKS) -> list[bytes]:
    """Timings (us, mark first) -> list of USB bulk-OUT frames for a D552 device."""
    if tuple(identity) != IDENTITY_D552:
        raise UnsupportedIdentity(
            f"identity {identity[0]:02X} {identity[1]:02X} has no verified encoder in this project "
            "(only D552 = 70 01 is implemented)")
    if not 20_000 <= freq_hz <= 60_000:
        raise ProtocolError(f"carrier {freq_hz} Hz outside the plausible 20-60 kHz IR range")
    payload = compress_pulses(timings, mode)
    f = freq_hz + 0x7FFFF
    msg = bytearray(TOKEN_TX)
    msg += bytes([mangle_byte(f >> 8), mangle_byte(f >> 16), mangle_byte(f),
                  mangle_byte(len(payload) >> 8), mangle_byte(len(payload))])
    msg += payload
    frames: list[bytes] = []
    for off in range(0, len(msg), FRAME_PAYLOAD):
        chunk = bytes(msg[off:off + FRAME_PAYLOAD])
        if len(chunk) == FRAME_PAYLOAD:
            chunk += bytes([frame_checksum(chunk)])
        frames.append(chunk)
    return frames


def decode_learned(raw: bytes) -> list[int]:
    """Learn-mode payload -> durations in us (mark first). Resolution is 16 us."""
    out: list[int] = []
    carry = 0
    for b in raw:
        if b < 0xFF:
            out.append(b * 16 + carry)
            carry = 0
        else:
            carry += 0xFF0
    return out


def extract_learn_payload(buf: bytes) -> tuple[bytes | None, int | None]:
    """Find `FE FE FE FE len_hi len_lo data...` in an accumulating buffer.

    Returns (payload, expected_len). payload is None until all `expected_len` bytes arrived.
    """
    i = buf.find(TOKEN_LEARN_ON)
    if i < 0 or len(buf) < i + 6:
        return None, None
    n = (buf[i + 4] << 8) | buf[i + 5]
    data = buf[i + 6:i + 6 + n]
    return (bytes(data) if len(data) >= n else None), n


def looks_like_noise(t: Sequence[int]) -> bool:
    """Heuristic for a learn report that is ambient noise rather than a remote's frame.

    A real IR frame has no zero-length marks/spaces, enough edges, and at least one
    long element (header / gap). The captures seen on this unit when no remote was
    properly aimed were full of zeros and tiny values (e.g. 2240,0,16,0,48,0,128,0,...).
    """
    if len(t) < 6 or max(t, default=0) < 1000:
        return True
    zeros = sum(1 for v in t if v == 0)
    return zeros / len(t) > 0.25


def split_frames(timings: Sequence[int], gap_us: int = 15_000) -> list[list[int]]:
    """Split a capture into sub-frames wherever a space is >= gap_us (AC remotes send several)."""
    frames: list[list[int]] = []
    cur: list[int] = []
    for i, v in enumerate(timings):
        cur.append(v)
        if i % 2 == 1 and v >= gap_us:
            frames.append(cur)
            cur = []
    if cur:
        frames.append(cur)
    return frames
