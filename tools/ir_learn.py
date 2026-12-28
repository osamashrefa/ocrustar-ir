#!/usr/bin/env python3
"""
ir_learn.py - capture IR signals from the ORIGINAL AC remote with the OCRUSTAR dongle.

This only RECEIVES. It never transmits IR.

  python tools/ir_learn.py --check                 # open + handshake + serial, nothing else
  python tools/ir_learn.py --name temp_up          # capture one button -> captures/temp_up.json
  python tools/ir_learn.py --name cool24 --repeat 3  # capture the same button 3 times and compare

How to hold the remote: point it at the dongle's IR window from ~2-5 cm, press ONE button once.
Do not press buttons that your AC would act on while testing from far away: the capture
itself does not emit anything, but the remote you hold still talks to the AC if it points at it.
Hold it with the front facing the dongle and your body between the remote and the AC.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocrustar_ir import (BlasterError, LearnTimeout, OcrustarBlaster, protocol as P)  # noqa: E402
from ocrustar_ir.service import fujitsu_summary  # noqa: E402

CAPTURES = Path(__file__).resolve().parent.parent / "captures"


def analyse(t: list[int]) -> dict:
    frames = P.split_frames(t)
    return {
        "values": len(t),
        "total_ms": round(sum(t) / 1000, 1),
        "frames": [len(f) for f in frames],
        "first_values_us": t[:8],
        "longest_gap_us": max(t[1::2]) if len(t) > 1 else 0,
        "looks_like_noise": bool(t) and (len(t) < 8 or max(t) < 1000),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="open + handshake only")
    ap.add_argument("--name", help="capture name (file: captures/<name>.json)")
    ap.add_argument("--repeat", type=int, default=1, help="capture the same button N times")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING, format="%(name)s: %(message)s")

    try:
        with OcrustarBlaster(pid=0x0195) as dev:
            ident = dev.handshake()
            print(f"[OK] handshake: identity {ident[0]:02X} {ident[1]:02X}  (70 01 = D552)")
            sn = dev.read_serial()
            print(f"[OK] serial reply: {sn or '(none)'}")
            if a.check or not a.name:
                print("Nothing captured (use --name NAME to capture a button).")
                return 0

            caps = []
            for i in range(1, a.repeat + 1):
                input(f"\nCapture {i}/{a.repeat}: press Enter, THEN press the button once while pointing the "
                      f"remote at the dongle (2-5 cm)... ")
                try:
                    t = dev.learn(a.timeout)
                except LearnTimeout as e:
                    print(f"[X] {e}")
                    print("    If this repeats the dongle may have no receiver (some units transmit only).")
                    return 1
                info = analyse(t)
                print(f"[OK] captured {info['values']} values, {info['total_ms']} ms, frames={info['frames']}")
                print(f"     first values (us): {info['first_values_us']}   longest gap: {info['longest_gap_us']} us")
                if info["looks_like_noise"]:
                    print("[!] This looks like noise (very short / tiny values). Aim better and retry.")
                fjs = fujitsu_summary(t)
                if fjs.get("decoded"):
                    print(f"[FUJITSU] bytes: {fjs['hex']}  checksum_ok={fjs['checksum_ok']}  "
                          f"model~{fjs['model_guess']} ({fjs['model_note']})  cmd={fjs['command']} "
                          f"mode={fjs['mode']} temp={fjs['temp_c']} fan={fjs['fan']} swing={fjs['swing']}")
                else:
                    print("[i] Not decodable as Fujitsu AC (could be noise, a partial capture, or another protocol).")
                caps.append(t)

            if len(caps) > 1:
                same = all(c == caps[0] for c in caps)
                near = all(len(c) == len(caps[0]) and
                           all(abs(x - y) <= 64 for x, y in zip(c, caps[0])) for c in caps)
                print(f"\nRepeat consistency: identical={same}  within 64us={near}")

            CAPTURES.mkdir(exist_ok=True)
            out = CAPTURES / f"{a.name}.json"
            out.write_text(json.dumps({
                "name": a.name,
                "captured_at": datetime.now().isoformat(timespec="seconds"),
                "device": {"vid": "0x045C", "pid": "0x0195", "identity": f"{ident[0]:02X} {ident[1]:02X}"},
                "carrier_hz_assumed": 38000,
                "carrier_note": "The learn reply carries NO carrier frequency; 38 kHz is an assumption.",
                "timings_us": caps[0],
                "all_captures_us": caps if len(caps) > 1 else None,
            }, indent=1), encoding="utf-8")
            print(f"Saved: {out}")
            return 0
    except BlasterError as e:
        print(f"[X] {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
