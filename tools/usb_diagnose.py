#!/usr/bin/env python3
"""
usb_diagnose.py - Windows USB diagnostic for the OCRUSTAR Smart IR Blaster (USB-C).

PURPOSE
    Find out, from facts rather than assumptions, how the dongle presents itself
    to THIS Windows PC and whether the documented raw-USB protocol can reach it.

WHAT IT DOES (read-only by default)
    1. Enumerates present USB / HID / audio devices through Windows PnP
       (PowerShell, no extra Python packages needed).
    2. Picks out the blaster (VID 0x045C = ELKSMART/OCRUSTAR family, name hints,
       an explicit --vid/--pid, or by plug-in diffing with --identify).
    3. Reports VID/PID, interface classes, bound Windows driver, driver status.
    4. Classifies the transport: vendor-bulk / Apple-iAP style / USB-audio / HID / CDC.
    5. Optional --probe (needs pyusb + libusb AND a WinUSB/libusb driver already
       bound by YOU): reads descriptors and performs the documented, harmless
       identify handshake. It NEVER transmits IR and NEVER enters learn mode.

WHAT IT NEVER DOES
    - Install, replace, update or roll back any USB driver.
    - Install Python packages.
    - Send any IR signal.

USAGE
    python tools/usb_diagnose.py                  # report on the blaster
    python tools/usb_diagnose.py --identify       # plug-in diffing (recommended 1st run)
    python tools/usb_diagnose.py --all            # also list every USB device
    python tools/usb_diagnose.py --probe          # + descriptor read + handshake
    python tools/usb_diagnose.py --vid 045C --pid 0132
    python tools/usb_diagnose.py --json

EXIT CODES
    0  device found and verdict is positive (READY_FOR_PROBE / PROTOCOL_CONFIRMED)
    1  device found but not usable as-is (see verdict)
    2  device not found
    3  diagnostic itself failed (PowerShell / parsing)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PS_SCRIPT = HERE / "_enum_usb.ps1"
DEFAULT_REPORT = HERE.parent / "diagnostics" / "usb_report.json"

# --------------------------------------------------------------------------
# Knowledge base. Every entry states its evidence level.
# --------------------------------------------------------------------------
ELKSMART_VID = 0x045C

# PIDs whitelisted by the vendor Android app, as reported by deadboy18/Ocrustar-USB-IR
# (decompiled APK). "Whitelisted" means the app will try to use them. It does NOT mean
# the wire protocol is documented for each PID.
ELKSMART_PIDS: dict[int, tuple[str, str]] = {
    0x02AA: ("vendor-bulk",
             "Documented + working open-source driver (deadboy18/Ocrustar-USB-IR). "
             "Handshake FC FC FC FC -> FC FC FC FC 02 AA."),
    0x0132: ("iap2-style",
             "Reported (ariemeir write-up) as class 0xFF / subclass 0xF0, interface string "
             "'iAP Interface' (Apple iAP2 accessory). Raw-USB use from a PC is NOT documented."),
    0x0131: ("unknown", "Whitelisted by vendor app; wire protocol not independently documented."),
    0x0130: ("unknown", "Whitelisted by vendor app; wire protocol not independently documented."),
    0x0133: ("unknown", "Whitelisted by vendor app; wire protocol not independently documented."),
    0x0134: ("unknown", "Whitelisted by vendor app ('5s'); wire protocol not independently documented."),
    0x014A: ("unknown", "Whitelisted by vendor app ('old 229'); wire protocol not independently documented."),
    0x0184: ("unknown", "Whitelisted by vendor app ('foreign trade'); wire protocol not independently documented."),
    0x0189: ("unknown", "Whitelisted by vendor app; wire protocol not independently documented."),
    0x018F: ("unknown", "Whitelisted by vendor app; wire protocol not independently documented."),
    0x0195: ("unknown",
             "Whitelisted by vendor Android app as '4s' / tag '405'. NOT tested by deadboy18/Ocrustar-USB-IR "
             "(tested 02AA only); deadboy18/iRemote lists it but GUESSES encoding (D552 if identity reply is "
             "unrecognised). Encoding for this PID is UNVERIFIED."),
}

# Different product that is often confused with this one. It uses a different protocol.
OTHER_KNOWN = {
    (0x10C4, 0x8468): "Tiqiaa / Tview USB IR dongle - DIFFERENT protocol, not an OCRUSTAR device.",
    (0x045E, 0x8468): "Tiqiaa / Tview USB IR dongle (alt VID) - DIFFERENT protocol.",
}

NAME_HINTS = ("ocrustar", "elksmart", "elk smart", "smtctl", "ir blaster", "smart ir", "iap interface")

RAW_ACCESS_SERVICES = {"winusb", "libusbk", "libusb0"}

USB_CLASS_NAMES = {
    0x01: "Audio", 0x02: "CDC-Control", 0x03: "HID", 0x08: "Mass-Storage",
    0x09: "Hub", 0x0A: "CDC-Data", 0xE0: "Wireless", 0xEF: "Misc", 0xFF: "Vendor-specific",
}

PROBLEM_CODES = {
    0: "OK",
    10: "Device cannot start",
    22: "Device disabled",
    28: "No driver installed for this device",
    31: "Device not working properly",
    43: "Windows stopped the device (it reported a problem / descriptor request failed)",
    45: "Device not connected",
}

PROBLEM_NAME_TO_CODE = {
    "CM_PROB_NOT_CONFIGURED": 1, "CM_PROB_FAILED_START": 10, "CM_PROB_DISABLED": 22,
    "CM_PROB_FAILED_INSTALL": 28, "CM_PROB_FAILED_ADD": 31, "CM_PROB_DRIVER_FAILED_LOAD": 39,
    "CM_PROB_HARDWARE_DISABLED": 22, "CM_PROB_FAILED_POST_START": 43, "CM_PROB_PHANTOM": 45,
}


def problem_code_of(rec: dict[str, Any]) -> int:
    pc = rec.get("ProblemCode")
    if isinstance(pc, int) and pc:
        return pc
    name = (rec.get("ProblemName") or "").strip()
    if name and name != "CM_PROB_NONE":
        return PROBLEM_NAME_TO_CODE.get(name, -1)
    return 0


VIDPID_RE = re.compile(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", re.I)
MI_RE = re.compile(r"&MI_([0-9A-F]{2})", re.I)
CLASS_RE = re.compile(r"^USB\\Class_([0-9A-F]{2})(?:&SubClass_([0-9A-F]{2}))?(?:&Prot_([0-9A-F]{2}))?$", re.I)
NO_CONTAINER = "{00000000-0000-0000-FFFF-FFFFFFFFFFFF}"


# --------------------------------------------------------------------------
# Windows enumeration
# --------------------------------------------------------------------------
def enumerate_windows() -> list[dict[str, Any]]:
    if sys.platform != "win32":
        raise RuntimeError("This diagnostic targets Windows (uses PowerShell PnP).")
    if not PS_SCRIPT.exists():
        raise RuntimeError(f"Missing helper script: {PS_SCRIPT}")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS_SCRIPT)],
        capture_output=True, timeout=120,
    )
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not out:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"PowerShell enumeration failed (rc={proc.returncode}): {err or 'no output'}")
    data = json.loads(out)
    if isinstance(data, dict):
        data = [data]
    for rec in data:
        for k in ("HardwareIds", "CompatibleIds"):
            v = rec.get(k)
            if v is None:
                rec[k] = []
            elif isinstance(v, str):
                rec[k] = [v]
            else:
                rec[k] = [x for x in v if x]
    return data


def vidpid_of(rec: dict[str, Any]) -> tuple[int, int] | None:
    m = VIDPID_RE.search(rec.get("InstanceId") or "")
    return (int(m.group(1), 16), int(m.group(2), 16)) if m else None


def interface_class_of(rec: dict[str, Any]) -> tuple[int, int | None, int | None] | None:
    best = None
    for cid in rec.get("CompatibleIds", []):
        m = CLASS_RE.match(cid)
        if m:
            cand = (int(m.group(1), 16),
                    int(m.group(2), 16) if m.group(2) else None,
                    int(m.group(3), 16) if m.group(3) else None)
            # prefer the most specific entry
            if best is None or sum(x is not None for x in cand) > sum(x is not None for x in best):
                best = cand
    return best


def is_usb_function_node(rec: dict[str, Any]) -> bool:
    iid = rec.get("InstanceId") or ""
    return iid.upper().startswith(("USB\\VID_", "HID\\VID_"))


# --------------------------------------------------------------------------
# Candidate selection
# --------------------------------------------------------------------------
def name_blob(rec: dict[str, Any]) -> str:
    parts = [rec.get("FriendlyName"), rec.get("BusDescription"), rec.get("Manufacturer")]
    return " ".join(p for p in parts if p).lower()


def candidate_ids(records, vid=None, pid=None, new_ids=None) -> set[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    for rec in records:
        vp = vidpid_of(rec)
        if not vp:
            continue
        if vid is not None:
            if vp[0] == vid and (pid is None or vp[1] == pid):
                found.add(vp)
            continue
        if vp[0] == ELKSMART_VID:
            found.add(vp)
        elif any(h in name_blob(rec) for h in NAME_HINTS):
            found.add(vp)
        elif new_ids and rec["InstanceId"] in new_ids:
            found.add(vp)
    return found


def related_nodes(records, vp: tuple[int, int]) -> list[dict[str, Any]]:
    vid, pid = vp
    base = [r for r in records if vidpid_of(r) == vp]
    containers = {r.get("ContainerId") for r in base if r.get("ContainerId")} - {NO_CONTAINER}
    nodes = list(base)
    seen = {r["InstanceId"] for r in nodes}
    for r in records:
        if r["InstanceId"] in seen:
            continue
        if r.get("Class") in ("AudioEndpoint", "MEDIA") and r.get("ContainerId") in containers:
            nodes.append(r)
            seen.add(r["InstanceId"])
    return nodes


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
def analyze(nodes: list[dict[str, Any]], vp: tuple[int, int]) -> dict[str, Any]:
    vid, pid = vp
    notes: list[str] = []
    node_info = []
    transports: set[str] = set()
    raw_access = False
    problems: list[str] = []
    no_driver = False

    for n in nodes:
        svc = (n.get("Service") or "").strip()
        icls = interface_class_of(n)
        pc = problem_code_of(n)
        node_info.append({
            "instance_id": n["InstanceId"],
            "name": n.get("FriendlyName") or n.get("BusDescription"),
            "windows_class": n.get("Class"),
            "status": n.get("Status"),
            "problem_code": pc,
            "problem_text": PROBLEM_CODES.get(pc, f"code {pc}"),
            "service": svc or None,
            "driver_provider": n.get("DriverProvider"),
            "driver_version": n.get("DriverVersion"),
            "driver_inf": n.get("DriverInf"),
            "usb_interface_class": (
                {"class": f"0x{icls[0]:02X}", "class_name": USB_CLASS_NAMES.get(icls[0], "?"),
                 "subclass": None if icls[1] is None else f"0x{icls[1]:02X}",
                 "protocol": None if icls[2] is None else f"0x{icls[2]:02X}"}
                if icls else None),
            "hardware_ids": n.get("HardwareIds"),
            "container_id": n.get("ContainerId"),
        })
        if pc:
            problems.append(f"{n['InstanceId']}: {PROBLEM_CODES.get(pc, pc)}")
            if pc == 28:
                no_driver = True
        low = svc.lower()
        if low in RAW_ACCESS_SERVICES:
            raw_access = True
        if n.get("Class") in ("AudioEndpoint", "MEDIA") or low in ("usbaudio", "usbaudio2"):
            transports.add("usb-audio")
        if low == "hidusb" or (icls and icls[0] == 0x03):
            transports.add("hid")
        if low == "usbser" or (icls and icls[0] in (0x02, 0x0A)):
            transports.add("cdc-serial")
        if icls and icls[0] == 0xFF:
            transports.add("vendor-specific")
            if icls[1] == 0xF0:
                transports.add("iap-style(subclass 0xF0)")

    known = ELKSMART_PIDS.get(pid) if vid == ELKSMART_VID else None
    other = OTHER_KNOWN.get(vp)

    if vid == 0 and pid == 0:
        verdict = "USB_ENUMERATION_FAILED"
        notes.append("VID/PID 0000:0000 means Windows could not read the device descriptor. "
                     "Try another port/cable (avoid hubs); this is a hardware/power/port problem.")
    elif other:
        verdict = "WRONG_DEVICE_FAMILY"
        notes.append(other)
    elif problems and not no_driver:
        verdict = "WINDOWS_REPORTS_PROBLEM"
    elif transports == {"usb-audio"} or ("usb-audio" in transports and "vendor-specific" not in transports):
        verdict = "AUDIO_CLASS_DEVICE"
        notes.append("Device exposes only USB-Audio. The documented raw-bulk protocol does not apply. "
                     "An audio-modulated IR path would need separate research and is NOT implemented.")
    elif "vendor-specific" in transports or (known and known[0] in ("vendor-bulk", "iap2-style", "unknown")):
        if raw_access:
            verdict = "READY_FOR_PROBE"
        else:
            verdict = "NEEDS_RAW_USB_DRIVER"
            notes.append("Vendor-class device without a WinUSB/libusb driver. Raw access from Python "
                         "requires YOU to bind WinUSB (e.g. with Zadig). This tool never does that.")
            if no_driver:
                notes.append("Windows shows 'no driver' (Code 28) - normal for vendor-class devices without inbox driver.")
    elif "hid" in transports and "vendor-specific" not in transports:
        verdict = "HID_ONLY"
        notes.append("Enumerated as HID. Not the documented vendor-bulk layout - needs a HID report capture/analysis.")
    else:
        verdict = "UNCLASSIFIED"
        notes.append("Could not classify the transport from PnP data alone. Run with --probe after "
                     "binding WinUSB, or send me this report.")

    if known and "iap2-style" == known[0]:
        notes.append("PID 0x0132 is publicly reported as an Apple iAP2 (MFi) accessory. A vendor handshake "
                     "reply over raw USB is UNVERIFIED for this PID; --probe will test it.")

    return {
        "vid": f"0x{vid:04X}", "pid": f"0x{pid:04X}",
        "family": ("OCRUSTAR/ELKSMART (VID 0x045C)" if vid == ELKSMART_VID else "other / name-hint match"),
        "known_variant": ({"kind": known[0], "evidence": known[1]} if known else None),
        "transports_inferred": sorted(transports),
        "raw_usb_access_ready": raw_access,
        "windows_problems": problems,
        "nodes": node_info,
        "verdict": verdict,
        "notes": notes,
        "probe": None,
    }


def attach_descriptors(rep: dict[str, Any], records, vp: tuple[int, int]) -> None:
    """Read real USB descriptors through the hub driver (read-only, works with Code 28)."""
    top = next((r for r in records
                if vidpid_of(r) == vp and r["InstanceId"].upper().startswith("USB\\VID_")
                and "&MI_" not in r["InstanceId"].upper() and r.get("Parent") and r.get("PortAddress") is not None),
               None)
    if top is None:
        rep["descriptors"] = {"ok": False, "error": "top-level USB node / hub port not found"}
        return
    try:
        from usb_descriptors_win import read_descriptors  # type: ignore
        d = read_descriptors(top["Parent"], int(top["PortAddress"]))
    except Exception as e:  # noqa: BLE001
        d = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    rep["descriptors"] = d
    if not d.get("ok"):
        return
    cfg = d["configuration"]
    vendor_bulk = False
    for itf in cfg["interfaces"]:
        bulk_in = any(e["type"] == "bulk" and e["dir"] == "IN" for e in itf["endpoints"])
        bulk_out = any(e["type"] == "bulk" and e["dir"] == "OUT" for e in itf["endpoints"])
        if itf["class"] == "0xFF" and bulk_in and bulk_out:
            vendor_bulk = True
        if itf["class"] == "0x01":
            rep["transports_inferred"] = sorted(set(rep["transports_inferred"]) | {"usb-audio"})
        if itf["class"] == "0x03":
            rep["transports_inferred"] = sorted(set(rep["transports_inferred"]) | {"hid"})
    rep["vendor_bulk_pair_in_descriptors"] = vendor_bulk
    if vendor_bulk:
        rep["notes"].append("Descriptors (read from the hub) show a vendor-class interface with one bulk IN and "
                            "one bulk OUT endpoint: structurally the same layout the documented protocol uses.")
    names = [i.get("name") for i in cfg["interfaces"] if i.get("name")]
    if any("iap" in n.lower() for n in names):
        rep["notes"].append("Interface string contains 'iAP' (Apple iAP2/MFi accessory interface). On a PC this "
                            "means the firmware MAY speak iAP2 framing instead of the vendor FC/FA handshake. "
                            "Only the handshake probe can settle that.")


# --------------------------------------------------------------------------
# Optional active probe (pyusb). Read descriptors + documented identify handshake.
# --------------------------------------------------------------------------
def _hex(b: bytes) -> str:
    return " ".join(f"{x:02X}" for x in b)


def probe_device(vid: int, pid: int) -> dict[str, Any]:
    res: dict[str, Any] = {"performed": True, "steps": [], "result": None}

    def step(msg: str):
        res["steps"].append(msg)

    try:
        import usb.core  # type: ignore
        import usb.util  # type: ignore
    except ImportError:
        res["result"] = "PYUSB_MISSING"
        step("pyusb is not installed. Install yourself with: pip install pyusb libusb-package")
        return res

    backend = None
    try:
        import libusb_package  # type: ignore
        backend = libusb_package.get_libusb1_backend()
        step("backend: libusb-package")
    except ImportError:
        step("backend: system libusb (libusb-package not installed)")

    try:
        dev = usb.core.find(idVendor=vid, idProduct=pid, backend=backend)
    except usb.core.NoBackendError:
        res["result"] = "NO_LIBUSB_BACKEND"
        step("No libusb backend. pip install libusb-package")
        return res
    if dev is None:
        res["result"] = "NOT_ACCESSIBLE"
        step("libusb cannot see the device. It is only visible to libusb when a WinUSB/libusbK/libusb0 "
             "driver is bound to it.")
        return res

    # descriptors
    desc: dict[str, Any] = {"bcdUSB": f"0x{dev.bcdUSB:04X}", "bDeviceClass": dev.bDeviceClass, "interfaces": []}
    for attr, key in (("iManufacturer", "manufacturer"), ("iProduct", "product"), ("iSerialNumber", "serial")):
        try:
            desc[key] = usb.util.get_string(dev, getattr(dev, attr)) if getattr(dev, attr) else None
        except Exception as e:  # noqa: BLE001
            desc[key] = f"<unreadable: {e}>"
    ep_in = ep_out = None
    claimed_if = None
    try:
        cfg = dev.get_active_configuration()
    except usb.core.USBError:
        try:
            dev.set_configuration()
            cfg = dev.get_active_configuration()
        except usb.core.USBError as e:
            res["descriptors"] = desc
            res["result"] = "CONFIG_FAILED"
            step(f"Cannot read configuration: {e}")
            return res
    for intf in cfg:
        entry = {"number": intf.bInterfaceNumber, "class": f"0x{intf.bInterfaceClass:02X}",
                 "subclass": f"0x{intf.bInterfaceSubClass:02X}", "protocol": f"0x{intf.bInterfaceProtocol:02X}",
                 "endpoints": []}
        try:
            entry["name"] = usb.util.get_string(dev, intf.iInterface) if intf.iInterface else None
        except Exception:  # noqa: BLE001
            entry["name"] = None
        for ep in intf:
            d_in = usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN
            kind = {0: "control", 1: "iso", 2: "bulk", 3: "interrupt"}[usb.util.endpoint_type(ep.bmAttributes)]
            entry["endpoints"].append({"addr": f"0x{ep.bEndpointAddress:02X}", "dir": "IN" if d_in else "OUT",
                                       "type": kind, "max_packet": ep.wMaxPacketSize})
            if kind == "bulk" and intf.bInterfaceClass == 0xFF:
                if d_in and ep_in is None:
                    ep_in = ep
                    claimed_if = intf.bInterfaceNumber
                if (not d_in) and ep_out is None:
                    ep_out = ep
        desc["interfaces"].append(entry)
    res["descriptors"] = desc
    step("descriptors read OK")

    if not (ep_in and ep_out):
        res["result"] = "NO_VENDOR_BULK_ENDPOINTS"
        step("No vendor-class bulk IN+OUT endpoint pair. The documented raw protocol cannot be spoken.")
        return res

    try:
        usb.util.claim_interface(dev, claimed_if)
    except Exception as e:  # noqa: BLE001
        step(f"claim_interface({claimed_if}) failed: {e}")

    def read(timeout=200) -> bytes | None:
        try:
            return bytes(ep_in.read(16384, timeout=timeout))
        except usb.core.USBError:
            return None

    try:
        # 1. passive listen: does the device talk first? (e.g. iAP2 detect bytes)
        unsolicited = []
        for _ in range(3):
            d = read(150)
            if d:
                unsolicited.append(_hex(d))
        res["unsolicited_bytes"] = unsolicited
        step(f"passive listen: {unsolicited or 'nothing'}")

        # 2. documented identify handshake (write 4 bytes, read reply)
        reply = None
        for attempt in range(1, 4):
            try:
                ep_out.write(bytes([0xFC] * 4), timeout=500)
            except usb.core.USBError as e:
                step(f"write FC FC FC FC failed: {e}")
                res["result"] = "WRITE_FAILED"
                return res
            for _ in range(4):
                d = read(250)
                if d:
                    reply = d
                    break
            if reply:
                break
            step(f"attempt {attempt}: no reply")
        if reply is None:
            res["result"] = "NO_RESPONSE"
            step("Device accepted the write but never answered the identify command.")
            return res

        res["identify_reply"] = _hex(reply)
        step(f"identify reply: {_hex(reply)}")
        if reply[:4] == bytes([0xFC] * 4) and len(reply) >= 6:
            ident = reply[4:6]
            res["identity"] = _hex(ident)
            known_ident = {bytes([0x02, 0xAA]): "D226 (pulse compression + Huffman)",
                           bytes([0x70, 0x01]): "D552 (pulse compression only)"}.get(bytes(ident))
            res["identity_known"] = known_ident
            # complete documented handshake with ACK (no IR is emitted)
            try:
                ep_out.write(bytes([0xFA] * 4), timeout=500)
                step("sent ACK FA FA FA FA (documented; emits no IR)")
            except usb.core.USBError as e:
                step(f"ACK write failed: {e}")
            res["result"] = "PROTOCOL_CONFIRMED" if known_ident else "VENDOR_REPLY_UNKNOWN_IDENTITY"
            if not known_ident:
                step(f"Reply has the vendor header but identity {_hex(ident)} is not one of the "
                     "documented ones (02 AA / 70 01). Encoding for this identity is UNVERIFIED.")
        elif reply[:2] in (b"\xFF\x55", b"\xFF\x5A"):
            res["result"] = "IAP2_LINK_LAYER"
            step("Reply looks like an Apple iAP2 link-layer frame (FF 55 / FF 5A), not the vendor FC handshake.")
        else:
            res["result"] = "UNKNOWN_REPLY"
        return res
    finally:
        try:
            usb.util.release_interface(dev, claimed_if)
        except Exception:  # noqa: BLE001
            pass
        usb.util.dispose_resources(dev)


def apply_probe_to_verdict(rep: dict[str, Any]) -> None:
    p = rep.get("probe")
    if not p:
        return
    r = p.get("result")
    mapping = {
        "PROTOCOL_CONFIRMED": "PROTOCOL_CONFIRMED",
        "VENDOR_REPLY_UNKNOWN_IDENTITY": "VENDOR_REPLY_UNKNOWN_IDENTITY",
        "IAP2_LINK_LAYER": "IAP2_ONLY_NOT_SUPPORTED_ON_PC",
        "NO_RESPONSE": "NO_PROTOCOL_RESPONSE",
        "NOT_ACCESSIBLE": "NEEDS_RAW_USB_DRIVER",
        "PYUSB_MISSING": rep["verdict"],
        "NO_LIBUSB_BACKEND": rep["verdict"],
    }
    rep["verdict"] = mapping.get(r, rep["verdict"] if r not in ("UNKNOWN_REPLY",) else "UNKNOWN_PROTOCOL")


# --------------------------------------------------------------------------
# Presentation
# --------------------------------------------------------------------------
VERDICT_HELP = {
    "PROTOCOL_CONFIRMED": "Windows + raw USB + vendor handshake all work. The Python service can be built on this.",
    "VENDOR_REPLY_UNKNOWN_IDENTITY": "Device speaks the vendor handshake but with an undocumented identity; "
                                     "IR encoding must be verified on hardware before use.",
    "READY_FOR_PROBE": "Windows sees the device and a raw-USB driver is bound. Re-run with --probe to test the protocol.",
    "NEEDS_RAW_USB_DRIVER": "Windows enumerates the device but no WinUSB/libusb driver is bound. Python cannot talk to it "
                            "until YOU bind WinUSB (Zadig). This tool will not do it.",
    "IAP2_ONLY_NOT_SUPPORTED_ON_PC": "Device answers with Apple iAP2 framing. No documented PC protocol; not usable with the "
                                     "vendor handshake. Do not build on this device without further reverse engineering.",
    "NO_PROTOCOL_RESPONSE": "Raw access works but the device ignores the documented handshake. Protocol not confirmed.",
    "AUDIO_CLASS_DEVICE": "USB-Audio device. Different mechanism (audio-modulated IR); not covered by this POC.",
    "HID_ONLY": "HID-only enumeration; needs separate analysis.",
    "USB_ENUMERATION_FAILED": "Windows could not read the device descriptor. Try another port / cable / no hub.",
    "WINDOWS_REPORTS_PROBLEM": "Windows reports a driver/device error. See problem list.",
    "WRONG_DEVICE_FAMILY": "This is not an OCRUSTAR/ELKSMART device.",
    "UNKNOWN_PROTOCOL": "Device replied with something not recognised.",
    "UNCLASSIFIED": "Not enough information.",
}
POSITIVE = {"PROTOCOL_CONFIRMED", "READY_FOR_PROBE", "VENDOR_REPLY_UNKNOWN_IDENTITY"}


def print_report(reports: list[dict[str, Any]], all_devices: list[dict[str, Any]] | None) -> None:
    line = "=" * 74
    print(line)
    print(" OCRUSTAR Smart IR Blaster - Windows USB diagnostic")
    print(f" {datetime.now():%Y-%m-%d %H:%M:%S}   (read-only; no drivers touched, no IR sent)")
    print(line)

    if all_devices is not None:
        print("\nAll present USB/HID functions seen by Windows:")
        seen = set()
        for r in sorted(all_devices, key=lambda x: x["InstanceId"]):
            vp = vidpid_of(r)
            if not vp or not is_usb_function_node(r):
                continue
            key = r["InstanceId"]
            if key in seen:
                continue
            seen.add(key)
            print(f"  {vp[0]:04X}:{vp[1]:04X}  {(r.get('Service') or '-'):<10} "
                  f"{(r.get('FriendlyName') or r.get('BusDescription') or '?')[:44]}")

    if not reports:
        print("\n[X] No OCRUSTAR/ELKSMART device found (no VID 0x045C, no name match).")
        print("    - Plug the blaster directly into a PC USB port (not a hub), wait 5 s, re-run.")
        print("    - Use  --identify  to find it by plugging it in while the script watches.")
        print("    - Use  --all       to list everything, then  --vid XXXX --pid YYYY.")
        return

    for rep in reports:
        print(f"\n--- Device {rep['vid'][2:]}:{rep['pid'][2:]}  [{rep['family']}] ---")
        kv = rep["known_variant"]
        if kv:
            print(f"  Known variant : {kv['kind']}")
            print(f"  Evidence      : {kv['evidence']}")
        else:
            print("  Known variant : none in my table (PID unknown / not documented)")
        print(f"  Transport(s)  : {', '.join(rep['transports_inferred']) or 'unknown'}   (inferred from Windows PnP IDs)")
        for n in rep["nodes"]:
            ic = n["usb_interface_class"]
            ic_txt = (f"class {ic['class']} {ic['class_name']}"
                      + (f" sub {ic['subclass']}" if ic['subclass'] else "")) if ic else "class n/a"
            print(f"  * {n['instance_id']}")
            print(f"      name={n['name']!r}  win-class={n['windows_class']}  status={n['status']}")
            print(f"      driver service={n['service'] or '(none)'}  provider={n['driver_provider']}  "
                  f"inf={n['driver_inf']}  ver={n['driver_version']}")
            print(f"      {ic_txt}   problem={n['problem_code']} ({n['problem_text']})")
        print(f"  Raw-USB driver bound (WinUSB/libusb): {'YES' if rep['raw_usb_access_ready'] else 'NO'}")

        d = rep.get("descriptors")
        if d:
            if d.get("ok"):
                dev, cfg = d["device"], d["configuration"]
                print("  USB descriptors (read from Windows hub driver, read-only):")
                print(f"      device : USB {dev['bcdUSB']}  class {dev['bDeviceClass']}  "
                      f"{dev['idVendor']}:{dev['idProduct']}  bcdDevice {dev['bcdDevice']}  speed {d['speed']}")
                print(f"      strings: manufacturer={dev['manufacturer']!r} product={dev['product']!r} "
                      f"serial={dev['serial']!r}")
                print(f"      config : {cfg['bNumInterfaces']} interface(s), bus power {cfg['max_power_mA']} mA")
                for i in cfg["interfaces"]:
                    print(f"      interface {i['number']} alt {i['alt']}: class {i['class']} sub {i['subclass']} "
                          f"prot {i['protocol']} name={i.get('name')!r}")
                    for e in i["endpoints"]:
                        print(f"          endpoint {e['addr']} {e['dir']:<3} {e['type']:<9} max {e['max_packet']}B")
                    if not i["endpoints"]:
                        print("          (no endpoints)")
                if cfg["other_descriptors"]:
                    print(f"      extra descriptors: {len(cfg['other_descriptors'])} "
                          f"(see JSON report)")
            else:
                print(f"  USB descriptors: unavailable ({d.get('error')})")
        p = rep.get("probe")
        if p:
            print("  Active probe  :")
            for s in p["steps"]:
                print(f"      - {s}")
            d = p.get("descriptors")
            if d:
                print(f"      descriptors: USB {d['bcdUSB']}, mfr={d.get('manufacturer')!r}, "
                      f"product={d.get('product')!r}, serial={d.get('serial')!r}")
                for i in d["interfaces"]:
                    eps = ", ".join(f"{e['addr']} {e['dir']} {e['type']}/{e['max_packet']}" for e in i["endpoints"])
                    print(f"      interface {i['number']}: class {i['class']} sub {i['subclass']} "
                          f"prot {i['protocol']} name={i.get('name')!r}  [{eps}]")
            print(f"      probe result: {p['result']}")
        else:
            print("  Active probe  : not run (use --probe after a raw-USB driver is bound by you)")

        for note in rep["notes"]:
            print(f"  NOTE: {note}")
        print(f"\n  VERDICT: {rep['verdict']}")
        print(f"           {VERDICT_HELP.get(rep['verdict'], '')}")
    print()
    print("Reminder: an IR 'transmitted' status never proves the AC changed state. "
          "This diagnostic only verifies PC <-> dongle communication.")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Windows USB diagnostic for the OCRUSTAR USB-C IR blaster.")
    ap.add_argument("--vid", help="hex VID to inspect (e.g. 045C)")
    ap.add_argument("--pid", help="hex PID to inspect (e.g. 0132)")
    ap.add_argument("--all", action="store_true", help="also list every USB/HID function")
    ap.add_argument("--identify", action="store_true",
                    help="snapshot, ask you to plug the blaster in, snapshot again, report what appeared")
    ap.add_argument("--probe", action="store_true",
                    help="read descriptors + documented identify handshake via pyusb (never sends IR)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    ap.add_argument("--no-save", action="store_true", help="do not write diagnostics/usb_report.json")
    args = ap.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    vid = int(args.vid, 16) if args.vid else None
    pid = int(args.pid, 16) if args.pid else None

    try:
        new_ids = None
        if args.identify:
            print("Step 1/2: make sure the blaster is UNPLUGGED, then press Enter.")
            input()
            before = {r["InstanceId"] for r in enumerate_windows()}
            print("Step 2/2: plug the blaster into the PC now, wait ~5 seconds, then press Enter.")
            input()
            time.sleep(1.0)
            records = enumerate_windows()
            new_ids = {r["InstanceId"] for r in records} - before
            print(f"  {len(new_ids)} new device node(s) appeared.")
        else:
            records = enumerate_windows()
    except Exception as e:  # noqa: BLE001
        print(f"Diagnostic failed: {e}", file=sys.stderr)
        return 3

    if args.identify and new_ids:
        # Any new USB node is a candidate, regardless of VID.
        cands = {vidpid_of(r) for r in records if r["InstanceId"] in new_ids and vidpid_of(r)}
    else:
        cands = candidate_ids(records, vid, pid)

    reports = []
    for vp in sorted(c for c in cands if c):
        rep = analyze(related_nodes(records, vp), vp)
        if args.probe:
            if rep["verdict"] in ("READY_FOR_PROBE", "NEEDS_RAW_USB_DRIVER", "UNCLASSIFIED"):
                rep["probe"] = probe_device(*vp)
                apply_probe_to_verdict(rep)
            else:
                rep["probe"] = {"performed": False, "steps": [f"skipped: verdict {rep['verdict']}"], "result": "SKIPPED"}
        attach_descriptors(rep, records, vp)
        reports.append(rep)

    payload = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "devices": reports,
    }
    if not args.no_save:
        DEFAULT_REPORT.parent.mkdir(parents=True, exist_ok=True)
        DEFAULT_REPORT.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print_report(reports, records if args.all else None)
        if not args.no_save:
            print(f"Report saved to: {DEFAULT_REPORT}")

    if not reports:
        return 2
    return 0 if any(r["verdict"] in POSITIVE for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
