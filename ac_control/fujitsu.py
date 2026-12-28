"""
Fujitsu / Fujitsu General / O General air-conditioner IR protocol: encoder + decoder (pure, no I/O).

WHY THIS EXISTS
    The KT-109II remote of this project is set to brand code 040 = FUJITSU (KT-109II manual),
    and the AC is a "Super General". Whether the AC (and that remote) really speak this
    protocol is a HYPOTHESIS until a captured frame from the real remote decodes with a
    valid checksum. tools/ir_learn.py and the web page now try this decoder on every capture.

SOURCE OF THE FORMAT
    Byte layout, checksum rules and timings were re-implemented from reading
    crankyoldgit/IRremoteESP8266  src/ir_Fujitsu.{h,cpp}  (LGPL-2.1).  This is an independent
    Python re-implementation of the format, not a copy of the code. It is verified against REAL
    remote captures from Flipper-IRDB (ACs/Fujitsu/Fujitsu_AC.ir) in tests/test_fujitsu.py.

SCOPE (what is implemented, nothing more)
    models   ARRAH2E (default), ARREB1E, ARRY4, ARDB1, ARJW2         (16 / 15 byte long frames)
    decoding ARREW4E frames are recognised and reported as unsupported, never guessed
    commands turn_on (full state, power bit set), stay_on (full state, power bit clear), turn_off
    NOT implemented: timers, econo/powerful, swing "step/toggle" special commands, Fahrenheit

    ARRAH2E vs ARREB1E vs ARRY4 are often indistinguishable from one frame. The upstream project warns
    that sending the wrong model's swing command can lock some units; this module therefore never
    sends swing special commands, and only the user's capture can pick the model.

Timing (us): header 3324/1574, bit mark 448, one-space 1182, zero-space 390, footer mark 448,
gap >= 8100, 38 kHz, bytes sent LSB first.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

HDR_MARK, HDR_SPACE = 3324, 1574
BIT_MARK, ONE_SPACE, ZERO_SPACE = 448, 1182, 390
MIN_GAP = 8100
CARRIER_HZ = 38000

LONG_LEN, SHORT_LEN = 16, 7

MODES = {"auto": 0, "cool": 1, "dry": 2, "fan": 3, "heat": 4}
FANS = {"auto": 0, "high": 1, "med": 2, "low": 3, "quiet": 4}
SWINGS = {"off": 0, "vertical": 1, "horizontal": 2, "both": 3}
CMD_OFF = 0x02

MODELS = ("ARRAH2E", "ARREB1E", "ARRY4", "ARDB1", "ARJW2")
_SHORT_FRAME_MODELS = ("ARDB1", "ARJW2")          # 15-byte long / 6-byte short frames
_NO_HORIZONTAL = ("ARDB1", "ARREB1E", "ARRY4")


class FujitsuError(ValueError):
    pass


@dataclass
class FujitsuFrame:
    raw: bytes
    checksum_ok: bool
    is_long: bool
    model: str                      # best guess; see model_note
    model_note: str
    command: str                    # turn_on | stay_on | turn_off | special:0xNN
    # long frames only
    mode: str | None = None
    temp_c: int | None = None
    fan: str | None = None
    swing: str | None = None
    power_bit: bool | None = None
    device_id: int = 0
    extra: dict | None = None


def _inv(d: dict[str, int], v: int) -> str:
    for k, x in d.items():
        if x == v:
            return k
    return f"?{v}"


def _sum(b: Sequence[int]) -> int:
    return sum(b) & 0xFF


# ------------------------------------------------------------------ encoder
def build_bytes(command: str = "turn_on", *, model: str = "ARRAH2E", mode: str = "cool", temp_c: int = 24,
                fan: str = "auto", swing: str = "off", device_id: int = 0) -> bytes:
    """Frame bytes for one command.

    command 'turn_off'            -> short frame (power off)
    command 'turn_on' / 'stay_on' -> long frame carrying the full state; 'turn_on' sets the power bit
    """
    if model not in MODELS:
        raise FujitsuError(f"unsupported model {model!r} (supported: {', '.join(MODELS)})")
    if command not in ("turn_on", "stay_on", "turn_off"):
        raise FujitsuError(f"unsupported command {command!r}")
    if not 0 <= device_id <= 3:
        raise FujitsuError("device_id must be 0..3")
    short_model = model in _SHORT_FRAME_MODELS
    head = [0x14, 0x63, device_id << 4, 0x10, 0x10]

    if command == "turn_off":
        # 7 bytes (cmd + its complement) for EVERY model. Upstream IRremoteESP8266 drops the complement
        # byte for ARDB1/ARJW2, but the real remote on this project's AC (15-byte long frames, i.e. the
        # ARDB1 family) was captured sending the 7-byte form 14 63 00 10 10 02 FD and the AC obeyed
        # its replay, so the observed form wins.
        return bytes(head + [CMD_OFF, ~CMD_OFF & 0xFF])

    if mode not in MODES:
        raise FujitsuError(f"unknown mode {mode!r}")
    if fan not in FANS:
        raise FujitsuError(f"unknown fan {fan!r}")
    if swing not in SWINGS:
        raise FujitsuError(f"unknown swing {swing!r}")
    if not isinstance(temp_c, int) or not 16 <= temp_c <= 30:
        raise FujitsuError("temp_c must be an integer 16..30")

    sw = SWINGS[swing]
    if model in _NO_HORIZONTAL and sw > 1:
        raise FujitsuError(f"model {model} has no horizontal swing")
    if short_model:
        sw = 0                                   # ARDB1/ARJW2 frames always carry swing 0
    length = LONG_LEN - 1 if short_model else LONG_LEN
    b = bytearray(length)
    b[0:5] = bytes(head)
    b[5] = 0xFC if short_model else 0xFE
    b[6] = length - 7
    b[7] = 0x30
    # byte 8: bit0 power, bit1 Fahrenheit flag (always 0 = Celsius), bits 2-7 = (temp-16)*4
    b[8] = ((1 if command == "turn_on" else 0) | (((temp_c - 16) * 4) << 2)) & 0xFF
    b[9] = MODES[mode]
    b[10] = FANS[fan] | (sw << 4)
    if short_model:
        b[length - 1] = (0x9B - _sum(b[:length - 1])) & 0xFF
    else:
        b[14] = 0x20                              # the protocol's constant 'unknown' bit (bit 5)
        b[15] = (0 - _sum(b[7:15])) & 0xFF
    return bytes(b)


def bytes_to_timings(frame: bytes) -> list[int]:
    """Frame bytes -> mark/space microseconds (mark first), ending with footer mark + gap."""
    t = [HDR_MARK, HDR_SPACE]
    for byte in frame:
        for bit in range(8):                      # LSB first
            t += [BIT_MARK, ONE_SPACE if (byte >> bit) & 1 else ZERO_SPACE]
    t += [BIT_MARK, MIN_GAP]
    return t


def encode(command: str = "turn_on", **kw) -> list[int]:
    return bytes_to_timings(build_bytes(command, **kw))


# ------------------------------------------------------------------ decoder
def _timings_to_bytes(t: Sequence[int]) -> bytes | None:
    """Decode one frame (header .. footer) from timings; None if it is not Fujitsu-shaped."""
    if len(t) < 2 + 16 * 6:
        return None
    if not (2500 <= t[0] <= 4200 and 1100 <= t[1] <= 2100):
        return None
    bits: list[int] = []
    i = 2
    while i + 1 < len(t):
        mark, space = t[i], t[i + 1]
        if mark > 900:                            # not a bit mark -> end of data
            break
        if space >= 4000:                         # footer mark + gap
            break
        if not 150 <= mark <= 900:
            return None
        bits.append(1 if space > 800 else 0)
        i += 2
    if len(bits) % 8 or len(bits) < 8 * 6:
        return None
    return bytes(sum(bits[n * 8 + k] << k for k in range(8)) for n in range(len(bits) // 8))


def split_frames(timings: Sequence[int]) -> list[list[int]]:
    """Split a capture into frames at each header (first mark ~3.3 ms)."""
    starts = [i for i in range(0, len(timings) - 1, 2)
              if 2500 <= timings[i] <= 4200 and 1100 <= timings[i + 1] <= 2100]
    out = []
    for n, s in enumerate(starts):
        e = starts[n + 1] if n + 1 < len(starts) else len(timings)
        out.append(list(timings[s:e]))
    return out


def decode_bytes(raw: bytes) -> FujitsuFrame:
    n = len(raw)
    if n < 6 or raw[0] != 0x14 or raw[1] != 0x63:
        raise FujitsuError("missing 0x14 0x63 signature")
    dev_id = (raw[2] >> 4) & 3
    cmd = raw[5]
    if n in (SHORT_LEN, SHORT_LEN - 1):
        ok = (n == SHORT_LEN - 1) or raw[6] == (~raw[5] & 0xFF)
        model = "ARDB1/ARJW2" if n == SHORT_LEN - 1 else "ARRAH2E/ARREB1E/ARRY4"
        name = {CMD_OFF: "turn_off"}.get(cmd, f"special:0x{cmd:02X}")
        return FujitsuFrame(raw, ok, False, model, "short frames carry no model-specific data", name,
                            device_id=dev_id)
    if n not in (LONG_LEN, LONG_LEN - 1) or cmd not in (0xFE, 0xFC):
        raise FujitsuError(f"unrecognised frame (length {n}, cmd byte 0x{cmd:02X})")

    short_model = n == LONG_LEN - 1
    if short_model:
        ok = raw[n - 1] == (0x9B - _sum(raw[:n - 1])) & 0xFF
    else:
        ok = raw[n - 1] == (0 - _sum(raw[7:n - 1])) & 0xFF
    if raw[7] == 0x31:
        raise FujitsuError("ARREW4E (protocol byte 0x31) frame: recognised but NOT supported by this module")

    b8, b9, b10, b14 = raw[8], raw[9], raw[10], (raw[14] if not short_model else 0)
    swing_v = (b10 >> 4) & 3
    if short_model:
        model, note = ("ARJW2" if swing_v > 1 else "ARDB1"), "15-byte frame"
    else:
        model, note = "ARRAH2E", "16-byte frame; ARREB1E/ARRY4 cannot always be told apart"
        if b14 & 0x80:
            model, note = "ARREB1E", "outside-quiet bit set"
        elif (b14 & 0x08 or b9 & 0x08):
            model, note = "ARRY4", "filter/clean bit set"
    temp = ((b8 >> 2) & 0x3F) // 4 + 16
    power = bool(b8 & 1)
    return FujitsuFrame(
        raw=raw, checksum_ok=ok, is_long=True, model=model, model_note=note,
        command="turn_on" if power else "stay_on", mode=_inv(MODES, b9 & 7), temp_c=temp,
        fan=_inv(FANS, b10 & 7), swing=_inv(SWINGS, swing_v), power_bit=power, device_id=dev_id,
        extra={"timer_bytes": raw[11:14].hex(), "flags_byte14": f"0x{b14:02X}", "celsius_flag": not (b8 & 2)})


def decode(timings: Sequence[int]) -> list[FujitsuFrame]:
    """All Fujitsu frames found in a capture (empty list if it is not this protocol)."""
    frames = []
    for seg in split_frames(timings):
        raw = _timings_to_bytes(seg)
        if raw is None:
            continue
        try:
            frames.append(decode_bytes(raw))
        except FujitsuError:
            continue
    return frames
