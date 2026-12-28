#!/usr/bin/env python3
"""
ir_sweep.py - replay ONE saved capture at several carrier frequencies, one send every few seconds,
announcing which frequency is being sent, so you can see at which one the device reacts.

THIS EMITS REAL INFRARED (once per frequency). Point the dongle at the device first.
Close the web panel's connection first (button "فصل") - only one program can hold the USB device.

  python tools/ir_sweep.py ring_power --yes
  python tools/ir_sweep.py ring_power --freqs 36000 40000 --gap 6 --yes

Caveat: the carrier is NOT stored in learned captures (the dongle does not report it), so 38 kHz was an
assumption. The header bytes for other frequencies come from the same formula as 38 kHz; only 38 kHz
has been proven on this unit (it controlled the AC).
If the device is a power TOGGLE, two successful sends cancel each other: watch for any single reaction
and note the number printed at that moment.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ocrustar_ir import BlasterError, OcrustarBlaster, protocol as P  # noqa: E402

DEFAULT_FREQS = [36000, 40000, 33000, 56000, 30000, 38000]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", help="capture name in captures/ (without .json)")
    ap.add_argument("--freqs", type=int, nargs="+", default=DEFAULT_FREQS)
    ap.add_argument("--gap", type=float, default=5.0, help="seconds between sends (default 5)")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.WARNING)

    cap = json.loads((ROOT / "captures" / f"{a.name}.json").read_text(encoding="utf-8"))
    timings = P.validate_timings(cap["timings_us"])
    bad = [f for f in a.freqs if not 20_000 <= f <= 60_000]
    if bad:
        print(f"[X] frequencies outside 20-60 kHz: {bad}")
        return 3
    print(f"Capture '{a.name}': {len(timings)} values. Will send once at each of: {a.freqs} Hz, {a.gap:.0f}s apart.")
    if not a.yes and input("This EMITS INFRARED. Type YES to continue: ").strip() != "YES":
        print("Cancelled.")
        return 1
    try:
        with OcrustarBlaster(pid=0x0195) as dev:
            dev.handshake()
            for n, f in enumerate(a.freqs, 1):
                print(f"\n>>> #{n}/{len(a.freqs)}  sending at {f} Hz  - watch the device now", flush=True)
                res = dev.transmit(timings, f)
                print(f"    {res.summary()}")
                if n < len(a.freqs):
                    time.sleep(a.gap)
        print("\nDone. Tell me the number (#) at which the device reacted, or 'none'.")
        return 0
    except BlasterError as e:
        print(f"[X] {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
