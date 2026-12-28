# ocrustar-ir

Drive an **OCRUSTAR / ELKSMART USB-C IR blaster** — a dongle built to plug into a
**phone** and be controlled by a vendor app — directly from **Windows**, in Python,
over raw USB.

No phone, no vendor app, no cloud. The dongle is bound to a WinUSB driver and
spoken to over its bulk USB endpoints, so a PC can **learn** (capture) infrared
signals from any remote and **transmit** them back.

Verified end-to-end on real hardware: signals captured from a physical A/C remote
were replayed through the dongle and the air conditioner reacted.

## What's inside

| Part | What it does |
|---|---|
| `ocrustar_ir/protocol.py` | Pure, I/O-free codec for the dongle's wire format (pulse-pair compression, LEB128 timings, the `D552` identity). |
| `ocrustar_ir/device.py` | USB transport (pyusb + WinUSB): identify handshake, learn, transmit. Reports *bytes written* / *controller-acked* / *AC-state-not-verified* as three separate facts. |
| `ocrustar_ir/service.py` | UI-independent service: connection lifecycle, serialised learn/send, on-disk capture library, honest result reporting. |
| `ac_control/fujitsu.py` | Self-contained Fujitsu A/C protocol encoder/decoder (5 remote models, modes, temps, fan, swing, checksum). |
| `tools/` | Standalone command-line tools (below). |
| `tests/` | 32 unit tests, no hardware needed. |

## The device

| | |
|---|---|
| Family | ELKSMART / OCRUSTAR USB-C IR blaster |
| VID / PID | `0x045C` / `0x0195` (identity `D552`) |
| Transport | USB bulk, endpoints `0x01` OUT / `0x81` IN, 64-byte packets |
| Driver | WinUSB (bound with [Zadig](https://zadig.akeo.ie/)) |

The protocol is host-initiated: the dongle only answers commands. An `A5 5A`-style
framing carries an identify handshake (`FC`/`FA`), a learn path (`FE`/`FD`) and a
transmit path whose timings are pulse-pair compressed and LEB128-encoded.

> **Why "AC-state-not-verified" everywhere:** an IR blaster is write-only to the
> air. It can confirm the USB controller accepted and acknowledged a frame, but it
> can never see whether the A/C actually obeyed. The code keeps those facts apart
> instead of pretending a sent frame is a confirmed action.

## Setup

1. Plug in the dongle.
2. Bind it to **WinUSB** with [Zadig](https://zadig.akeo.ie/) (select the dongle,
   choose the WinUSB driver, Replace/Install).
3. Install the Python deps:

   ```
   pip install -r requirements.txt
   ```

## Usage

Check the dongle is reachable (open + handshake + serial, nothing else):

```
python tools/ir_learn.py --check
```

Capture a button from the original remote (receive only, never transmits):

```
python tools/ir_learn.py --name cool24
```

Replay a capture (this emits real infrared; asks to confirm unless `--yes`):

```
python tools/ir_send.py captures/cool24.json
```

Not sure of the carrier? Sweep a capture across frequencies and watch which one the
device reacts to (the dongle does not report the learned carrier):

```
python tools/ir_sweep.py cool24 --freqs 36000 38000 40000 --yes
```

Diagnose how the dongle presents itself to Windows (read-only):

```
python tools/usb_diagnose.py
```

### Fujitsu A/C without learning

`ac_control/fujitsu.py` builds Fujitsu frames directly, so you can send states you
never captured:

```python
from ac_control import fujitsu

raw = fujitsu.build_bytes("turn_on", model="ARDB1", mode="cool", temp_c=26, fan="low")
# -> feed raw to ocrustar_ir transmit
```

Supports models `ARRAH2E`, `ARREB1E`, `ARRY4`, `ARDB1`, `ARJW2`; modes
auto/cool/dry/fan/heat; fan auto/high/med/low/quiet; 16–30 °C; swing; checksum.

## Tests

```
python -m unittest discover -s tests -v
```

No hardware required. They cover the wire codec, the device registry, and the
Fujitsu encoder — including **frames captured from a real remote that were
confirmed to work on the A/C**, re-encoded byte-for-byte.

## Prior art / references

This is an independent implementation. The following projects were studied to
understand the hardware and are credited as references — no code from them is
included here:

- [`deadboy18/Ocrustar-USB-IR`](https://github.com/deadboy18/Ocrustar-USB-IR) — the
  OCRUSTAR USB wire format (pulse-pair / LEB128), from the decompiled vendor app.
- [`iodn/android-ir-blaster`](https://github.com/iodn/android-ir-blaster) — an
  alternative timing-encoding variant (kept switchable in `protocol.py`).
- [IRremoteESP8266](https://github.com/crankyoldgit/IRremoteESP8266) — reference for
  the Fujitsu A/C protocol; `ac_control/fujitsu.py` is a clean-room reimplementation.
- The Fujitsu encoder was cross-checked against public captures from
  [Flipper-IRDB](https://github.com/Lucaslhm/Flipper-IRDB) (not bundled).

## License

[MIT](LICENSE) © 2026 Osama Shrefa.

Infrared is fire-and-forget: this project can confirm what it sent, never what the
target did. Point the blaster deliberately and use at your own risk.
