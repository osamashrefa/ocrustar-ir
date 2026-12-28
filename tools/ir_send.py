#!/usr/bin/env python3
"""
ir_send.py - replay a captured signal (captures/<name>.json) through the OCRUSTAR dongle.

THIS EMITS REAL INFRARED. It asks for confirmation unless --yes is given.

  python tools/ir_send.py captures/temp_up.json
  python tools/ir_send.py captures/temp_up.json --freq 38000 --mode ticks
  python tools/ir_send.py captures/temp_up.json --mode raw        # alternative encoding of values > 2032 us

What the output means (these are three DIFFERENT facts):
  frames written    the USB stack accepted the data
  controller ack    the dongle answered FF FF FF FF
  AC state          NEVER verified by this tool. Look at / listen to the AC, or use the
                    phone-camera check (IR LED shows as a faint purple flash).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocrustar_ir import BlasterError, OcrustarBlaster, protocol as P  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("capture", help="captures/<name>.json")
    ap.add_argument("--freq", type=int, help="carrier Hz (default: value stored in the capture, 38000)")
    ap.add_argument("--mode", choices=[P.LARGE_MODE_TICKS, P.LARGE_MODE_RAW], default=P.LARGE_MODE_TICKS)
    ap.add_argument("--times", type=int, default=1, help="send N times (1 s apart)")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    ap.add_argument("--dry-run", action="store_true", help="encode and print frames, do not touch the device")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING, format="%(name)s: %(message)s")

    cap = json.loads(Path(a.capture).read_text(encoding="utf-8"))
    timings = cap["timings_us"]
    freq = a.freq or cap.get("carrier_hz_assumed", 38000)
    print(f"Capture '{cap['name']}': {len(timings)} values, {sum(timings)/1000:.0f} ms, carrier {freq} Hz, "
          f"encoding mode '{a.mode}'")

    if a.dry_run:
        frames = P.build_frames(freq, timings, P.IDENTITY_D552, a.mode)
        print(f"{len(frames)} frame(s):")
        for f in frames:
            print("  " + " ".join(f"{b:02X}" for b in f))
        return 0

    if not a.yes:
        ans = input("This will EMIT INFRARED toward whatever the dongle faces (if this is a power/mode "
                    "button the AC will react). Type YES to continue: ")
        if ans.strip() != "YES":
            print("Cancelled.")
            return 1
    import time
    try:
        with OcrustarBlaster(pid=0x0195, mode=a.mode) as dev:
            ident = dev.handshake()
            print(f"[OK] handshake identity {ident[0]:02X} {ident[1]:02X}")
            for i in range(a.times):
                res = dev.transmit(timings, freq)
                print(f"[{i + 1}/{a.times}] {res.summary()}  ({res.elapsed_ms:.0f} ms, ack bytes: {res.ack_bytes or '-'})")
                if i + 1 < a.times:
                    time.sleep(1.0)
        print("\nNow check the AC yourself - this tool cannot know whether it reacted.")
        return 0
    except P.ProtocolError as e:
        print(f"[X] cannot encode: {e}")
        return 3
    except BlasterError as e:
        print(f"[X] {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
