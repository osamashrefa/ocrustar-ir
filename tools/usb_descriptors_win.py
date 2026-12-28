"""
usb_descriptors_win.py - READ-ONLY USB descriptor reader for Windows, no driver needed.

How it works
    Windows' USB hub driver exposes IOCTLs (the same ones Microsoft's USBView uses)
    that return the descriptors the device reported at enumeration time, even when
    the device itself has NO function driver (Device Manager "Code 28").

    1. Find the device-interface path of the hub the device is plugged into.
    2. IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX  -> device descriptor.
    3. IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION -> configuration + string descriptors.

    These are GET_DESCRIPTOR control reads, answered by the hub driver from the
    device. Nothing is written to the device, no driver is installed or changed.

Limits
    Raw bulk communication (the actual protocol) still needs a driver that exposes
    the pipes to user mode, e.g. WinUSB. This module only reads descriptors.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

# ---- constants ----------------------------------------------------------
GUID_DEVINTERFACE_USB_HUB = "{F18A0E88-C30C-11D0-8815-00A0C906BED8}"
DIGCF_PRESENT = 0x2
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_WRITE = 0x40000000
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX = 0x220448
IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION = 0x220410

USB_SPEEDS = {0: "Low (1.5 Mb/s)", 1: "Full (12 Mb/s)", 2: "High (480 Mb/s)", 3: "Super (5 Gb/s)"}
CONN_STATUS = {0: "NoDeviceConnected", 1: "DeviceConnected", 2: "DeviceFailedEnumeration",
               3: "DeviceGeneralFailure", 4: "DeviceCausedOvercurrent", 5: "DeviceNotEnoughPower",
               6: "DeviceNotEnoughBandwidth", 7: "DeviceHubNestedTooDeeply", 8: "DeviceInLegacyHub"}


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_string(cls, s: str) -> "GUID":
        g = GUID()
        ole32 = ctypes.windll.ole32
        if ole32.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g)) != 0:
            raise ValueError(f"bad GUID {s}")
        return g


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", GUID),
                ("Flags", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]


class SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", GUID),
                ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]


class USB_NODE_CONNECTION_INFORMATION_EX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("ConnectionIndex", wintypes.ULONG),
        ("DeviceDescriptor", ctypes.c_ubyte * 18),
        ("CurrentConfigurationValue", ctypes.c_ubyte),
        ("Speed", ctypes.c_ubyte),
        ("DeviceIsHub", ctypes.c_ubyte),
        ("DeviceAddress", wintypes.USHORT),
        ("NumberOfOpenPipes", wintypes.ULONG),
        ("ConnectionStatus", wintypes.ULONG),
    ]


class USB_DESCRIPTOR_REQUEST_HDR(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("ConnectionIndex", wintypes.ULONG),
        ("bmRequest", ctypes.c_ubyte),
        ("bRequest", ctypes.c_ubyte),
        ("wValue", wintypes.USHORT),
        ("wIndex", wintypes.USHORT),
        ("wLength", wintypes.USHORT),
    ]


def _setupapi():
    s = ctypes.WinDLL("setupapi", use_last_error=True)
    s.SetupDiGetClassDevsW.restype = wintypes.HANDLE
    s.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    s.SetupDiEnumDeviceInterfaces.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(GUID),
                                              wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
    s.SetupDiGetDeviceInterfaceDetailW.argtypes = [wintypes.HANDLE, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                   ctypes.c_void_p, wintypes.DWORD,
                                                   ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(SP_DEVINFO_DATA)]
    s.SetupDiGetDeviceInstanceIdW.argtypes = [wintypes.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA),
                                              wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    s.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    return s


def _find_hub_path(hub_instance_id: str) -> str | None:
    s = _setupapi()
    guid = GUID.from_string(GUID_DEVINTERFACE_USB_HUB)
    hdev = s.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if hdev in (None, INVALID_HANDLE_VALUE):
        return None
    try:
        idx = 0
        while True:
            did = SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not s.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), idx, ctypes.byref(did)):
                return None
            idx += 1
            needed = wintypes.DWORD(0)
            s.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), None, 0, ctypes.byref(needed), None)
            buf = ctypes.create_string_buffer(needed.value)
            # cbSize of SP_DEVICE_INTERFACE_DETAIL_DATA_W: 8 on 64-bit, 6 on 32-bit
            ctypes.c_uint32.from_buffer(buf).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            dinfo = SP_DEVINFO_DATA()
            dinfo.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            if not s.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), buf, needed.value, None,
                                                      ctypes.byref(dinfo)):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            idbuf = ctypes.create_unicode_buffer(512)
            if s.SetupDiGetDeviceInstanceIdW(hdev, ctypes.byref(dinfo), idbuf, 512, None):
                if idbuf.value.upper() == hub_instance_id.upper():
                    return path
    finally:
        s.SetupDiDestroyDeviceInfoList(hdev)


def _ioctl(handle, code: int, inbuf, out_size: int) -> bytes | None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    out = ctypes.create_string_buffer(out_size)
    ret = wintypes.DWORD(0)
    inp = ctypes.create_string_buffer(bytes(inbuf), len(bytes(inbuf)))
    ok = k32.DeviceIoControl(handle, code, inp, len(bytes(inbuf)), out, out_size, ctypes.byref(ret), None)
    if not ok:
        return None
    return out.raw[:ret.value]


def _get_descriptor(handle, port: int, desc_type: int, index: int, lang: int, length: int) -> bytes | None:
    hdr = USB_DESCRIPTOR_REQUEST_HDR(port, 0x80, 0x06, (desc_type << 8) | index, lang, length)
    out = _ioctl(handle, IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION, bytes(hdr), ctypes.sizeof(hdr) + length)
    if out is None:
        return None
    return out[ctypes.sizeof(hdr):]


def _get_string(handle, port: int, index: int) -> str | None:
    if not index:
        return None
    d = _get_descriptor(handle, port, 3, index, 0x0409, 255)
    if not d or len(d) < 2 or d[1] != 3:
        return None
    return d[2:d[0]].decode("utf-16-le", errors="replace")


def parse_configuration(cfg: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {"bNumInterfaces": cfg[4], "bConfigurationValue": cfg[5],
                           "bmAttributes": f"0x{cfg[7]:02X}", "max_power_mA": cfg[8] * 2,
                           "interfaces": [], "other_descriptors": []}
    pos = cfg[0]
    cur = None
    while pos + 2 <= len(cfg):
        ln, typ = cfg[pos], cfg[pos + 1]
        if ln == 0:
            break
        body = cfg[pos:pos + ln]
        if typ == 4:  # interface
            cur = {"number": body[2], "alt": body[3], "num_endpoints": body[4],
                   "class": f"0x{body[5]:02X}", "subclass": f"0x{body[6]:02X}", "protocol": f"0x{body[7]:02X}",
                   "iInterface": body[8], "endpoints": []}
            out["interfaces"].append(cur)
        elif typ == 5 and cur is not None:  # endpoint
            ea, attr = body[2], body[3]
            cur["endpoints"].append({
                "addr": f"0x{ea:02X}", "dir": "IN" if ea & 0x80 else "OUT",
                "type": {0: "control", 1: "iso", 2: "bulk", 3: "interrupt"}[attr & 3],
                "max_packet": body[4] | (body[5] << 8), "interval": body[6]})
        else:
            out["other_descriptors"].append({"type": f"0x{typ:02X}", "hex": body.hex(" ")})
        pos += ln
    return out


def read_descriptors(hub_instance_id: str, port: int) -> dict[str, Any]:
    """Return device + configuration + string descriptors for the device on `port` of the hub."""
    res: dict[str, Any] = {"ok": False}
    path = _find_hub_path(hub_instance_id)
    if not path:
        res["error"] = f"could not locate hub interface for {hub_instance_id}"
        return res
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateFileW(path, GENERIC_WRITE, FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
    if h in (None, INVALID_HANDLE_VALUE):
        res["error"] = f"cannot open hub (win32 error {ctypes.get_last_error()}); path={path}"
        return res
    try:
        req = USB_NODE_CONNECTION_INFORMATION_EX()
        req.ConnectionIndex = port
        raw = _ioctl(h, IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX, bytes(req), 512)
        if not raw or len(raw) < ctypes.sizeof(USB_NODE_CONNECTION_INFORMATION_EX):
            res["error"] = f"GET_NODE_CONNECTION_INFORMATION_EX failed (win32 error {ctypes.get_last_error()})"
            return res
        info = USB_NODE_CONNECTION_INFORMATION_EX.from_buffer_copy(raw)
        dd = bytes(info.DeviceDescriptor)
        res["connection_status"] = CONN_STATUS.get(info.ConnectionStatus, str(info.ConnectionStatus))
        res["speed"] = USB_SPEEDS.get(info.Speed, str(info.Speed))
        if info.ConnectionStatus != 1:
            res["error"] = f"port reports {res['connection_status']}"
            return res
        res["device"] = {
            "bcdUSB": f"0x{dd[3] << 8 | dd[2]:04X}", "bDeviceClass": f"0x{dd[4]:02X}",
            "bDeviceSubClass": f"0x{dd[5]:02X}", "bDeviceProtocol": f"0x{dd[6]:02X}",
            "bMaxPacketSize0": dd[7], "idVendor": f"0x{dd[9] << 8 | dd[8]:04X}",
            "idProduct": f"0x{dd[11] << 8 | dd[10]:04X}", "bcdDevice": f"0x{dd[13] << 8 | dd[12]:04X}",
            "iManufacturer": dd[14], "iProduct": dd[15], "iSerialNumber": dd[16],
            "bNumConfigurations": dd[17],
            "manufacturer": _get_string(h, port, dd[14]),
            "product": _get_string(h, port, dd[15]),
            "serial": _get_string(h, port, dd[16]),
        }
        head = _get_descriptor(h, port, 2, 0, 0, 9)
        if not head or len(head) < 9:
            res["error"] = "could not read configuration descriptor header"
            return res
        total = head[2] | (head[3] << 8)
        cfg = _get_descriptor(h, port, 2, 0, 0, total)
        if not cfg or len(cfg) < total:
            res["error"] = "could not read full configuration descriptor"
            return res
        res["configuration"] = parse_configuration(cfg)
        res["configuration_raw_hex"] = cfg.hex(" ")
        for itf in res["configuration"]["interfaces"]:
            itf["name"] = _get_string(h, port, itf["iInterface"])
        res["ok"] = True
        return res
    finally:
        k32.CloseHandle(h)
