"""
USB transport for the ELKSMART / OCRUSTAR IR blaster (pyusb, Windows: WinUSB driver bound by the user).

This layer knows nothing about air conditioners. It can only
    * open the dongle and run the identify handshake,
    * learn (capture) a raw IR signal,
    * transmit raw mark/space timings.

Every transmit returns a TransmitResult that keeps three different facts apart:
    frames_written       bytes were accepted by the USB stack
    controller_acked     the dongle answered with its transmit acknowledgement (FF FF FF FF)
    ac_state_verified    ALWAYS False here: an IR dongle cannot see what the AC did
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Sequence

from . import protocol as P

log = logging.getLogger("ocrustar_ir.device")

_RAW_DUMP = Path(__file__).resolve().parent.parent / "logs" / "learn_raw.log"


def _dump_raw(kind: str, hex_text: str) -> None:
    """Keep the exact bytes of every learn report (for protocol analysis). Never raises."""
    try:
        _RAW_DUMP.parent.mkdir(exist_ok=True)
        with _RAW_DUMP.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {kind} {hex_text}\n")
    except OSError:
        pass

VID = 0x045C
# PIDs the vendor app accepts. Only the ones in VERIFIED_PIDS were confirmed by us on hardware.
KNOWN_PIDS = (0x0195, 0x02AA, 0x014A, 0x0134, 0x0184, 0x0130, 0x0189, 0x018F, 0x0131, 0x0132, 0x0133)
VERIFIED_PIDS = (0x0195,)   # handshake verified 2026-10-31 -> identity FC FC FC FC 70 01


class BlasterError(Exception):
    pass


class BlasterNotFound(BlasterError):
    pass


class BlasterBusy(BlasterError):
    pass


class HandshakeFailed(BlasterError):
    pass


class TransmitFailed(BlasterError):
    pass


class LearnTimeout(BlasterError):
    pass


class LearnCancelled(BlasterError):
    pass


@dataclass
class TransmitResult:
    frames_written: int
    controller_acked: bool
    ack_bytes: str
    elapsed_ms: float
    ac_state_verified: bool = field(default=False, init=False)   # never True: IR is one-way

    def summary(self) -> str:
        return (f"frames written to USB: {self.frames_written} | "
                f"controller ack (FF FF FF FF): {'YES' if self.controller_acked else 'NO'} | "
                f"AC state verified: NO (not possible with an IR-only dongle)")


def _hex(b: bytes | None) -> str:
    return " ".join(f"{x:02X}" for x in b) if b else ""


class OcrustarBlaster:
    def __init__(self, pid: int | None = None, mode: str = P.LARGE_MODE_TICKS):
        self._want_pid = pid
        self.mode = mode
        self._lock = threading.RLock()
        self._dev = None
        self._usb = None
        self._ep_in = None
        self._ep_out = None
        self._if = None
        self.pid: int | None = None
        self.identity: tuple[int, int] | None = None
        self.serial: str | None = None
        self.noise_ignored = 0
        self.last_raw_hex = ""

    # ------------------------------------------------------------------ open / close
    def open(self) -> None:
        with self._lock:
            if self._dev is not None:
                return
            try:
                import usb.core
                import usb.util
            except ImportError as e:  # pragma: no cover
                raise BlasterError("pyusb missing: pip install pyusb libusb-package") from e
            backend = None
            try:
                import libusb_package
                backend = libusb_package.get_libusb1_backend()
            except ImportError:
                pass
            pids = (self._want_pid,) if self._want_pid else KNOWN_PIDS
            dev = None
            for pid in pids:
                try:
                    dev = usb.core.find(idVendor=VID, idProduct=pid, backend=backend)
                except usb.core.NoBackendError as e:
                    raise BlasterError("no libusb backend: pip install libusb-package") from e
                if dev is not None:
                    self.pid = pid
                    break
            if dev is None:
                raise BlasterNotFound(
                    "blaster not visible to libusb. Plug it in and make sure WinUSB is bound "
                    "(run tools/usb_diagnose.py).")
            try:
                try:
                    cfg = dev.get_active_configuration()
                except usb.core.USBError:
                    dev.set_configuration()
                    cfg = dev.get_active_configuration()
                ep_in = ep_out = None
                intf_no = None
                for intf in cfg:
                    if intf.bInterfaceClass != 0xFF:
                        continue
                    for ep in intf:
                        if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                            continue
                        if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN:
                            ep_in = ep_in or ep
                        else:
                            ep_out = ep_out or ep
                    if ep_in and ep_out:
                        intf_no = intf.bInterfaceNumber
                        break
                if not (ep_in and ep_out):
                    raise BlasterError("no vendor-class bulk IN/OUT endpoint pair found")
                usb.util.claim_interface(dev, intf_no)
            except usb.core.USBError as e:
                raise BlasterBusy(f"cannot claim the device (is another program using it?): {e}") from e
            self._usb, self._dev, self._ep_in, self._ep_out, self._if = usb, dev, ep_in, ep_out, intf_no
            log.info("opened %04X:%04X interface %s", VID, self.pid, intf_no)

    def close(self) -> None:
        with self._lock:
            if self._dev is None:
                return
            try:
                self._usb.util.release_interface(self._dev, self._if)
            except Exception:  # noqa: BLE001
                pass
            try:
                self._usb.util.dispose_resources(self._dev)
            except Exception:  # noqa: BLE001
                pass
            self._dev = self._ep_in = self._ep_out = None
            self.identity = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def is_open(self) -> bool:
        return self._dev is not None

    # ------------------------------------------------------------------ raw I/O
    def _write(self, data: bytes, timeout: int = 500) -> None:
        try:
            self._ep_out.write(data, timeout=timeout)
        except self._usb.core.USBError as e:
            raise TransmitFailed(f"USB write failed: {e}") from e

    def _read(self, timeout: int = 150) -> bytes | None:
        try:
            return bytes(self._ep_in.read(16384, timeout=timeout))
        except self._usb.core.USBError:
            return None

    def _drain(self) -> bytes:
        got = b""
        while True:
            d = self._read(20)
            if not d:
                return got
            got += d

    # ------------------------------------------------------------------ handshake
    def handshake(self, attempts: int = 3) -> tuple[int, int]:
        """Identify handshake. Raises HandshakeFailed; returns the 2 identity bytes."""
        with self._lock:
            self._require_open()
            self._drain()   # discards e.g. the unsolicited iAP2 detect bytes FF 55 02 00 EE 10
            for n in range(1, attempts + 1):
                self._write(P.TOKEN_HELLO)
                buf = b""
                deadline = time.monotonic() + 0.9
                while time.monotonic() < deadline:
                    d = self._read(200)
                    if d:
                        buf += d
                        i = buf.find(P.TOKEN_HELLO)
                        if i >= 0 and len(buf) >= i + 6:
                            ident = (buf[i + 4], buf[i + 5])
                            self._write(P.TOKEN_ACK)
                            time.sleep(0.05)
                            self.identity = ident
                            log.info("handshake ok, identity %02X %02X", *ident)
                            return ident
                log.warning("handshake attempt %d/%d: no valid reply (got %s)", n, attempts, _hex(buf))
            raise HandshakeFailed("no valid FC FC FC FC xx yy reply; replug the dongle and retry")

    def read_serial(self) -> str | None:
        with self._lock:
            self._require_open()
            self._drain()
            self._write(P.TOKEN_SERIAL)
            buf = b""
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                d = self._read(150)
                if d:
                    buf += d
            i = buf.find(P.TOKEN_SERIAL)
            return _hex(buf[i + 4:]) if i >= 0 else None

    # ------------------------------------------------------------------ learn
    def learn(self, timeout: float = 15.0, cancel: threading.Event | None = None) -> list[int]:
        """Capture one IR signal from a remote held at the dongle.

        Raises LearnTimeout, or LearnCancelled when `cancel` is set.
        """
        with self._lock:
            self._require_ready()
            self._drain()
            self._write(P.TOKEN_LEARN_ON)
            buf = b""
            t0 = time.monotonic()
            last_rx = t0
            self.noise_ignored = 0
            try:
                while time.monotonic() - t0 < timeout:
                    if cancel is not None and cancel.is_set():
                        raise LearnCancelled("learning cancelled")
                    d = self._read(300)
                    if d:
                        buf += d
                        last_rx = time.monotonic()
                    payload, n = P.extract_learn_payload(buf)
                    got_header = n is not None
                    idle = (time.monotonic() - last_rx) > 0.7
                    if payload is None and got_header and idle:
                        # The device declared n bytes but stopped sending: use what arrived.
                        i = buf.find(P.TOKEN_LEARN_ON)
                        payload = bytes(buf[i + 6:])
                        log.warning("learn report truncated: got %d of %d declared bytes", len(payload), n)
                    if payload is None:
                        continue
                    self.last_raw_hex = _hex(buf)
                    t = P.decode_learned(payload)
                    if P.looks_like_noise(t):
                        # Ambient noise / unaimed remote: ignore it, re-arm learning, keep waiting.
                        self.noise_ignored += 1
                        log.warning("ignored noise report #%d (%d values, max %d us, %d zeros) - still waiting",
                                    self.noise_ignored, len(t), max(t, default=0), sum(1 for v in t if v == 0))
                        log.debug("noise raw: %s", self.last_raw_hex)
                        _dump_raw("ignored-noise", self.last_raw_hex)
                        buf = b""
                        last_rx = time.monotonic()
                        self._write(P.TOKEN_LEARN_OFF)
                        time.sleep(0.1)
                        self._drain()
                        self._write(P.TOKEN_LEARN_ON)
                        continue
                    _dump_raw("accepted", self.last_raw_hex)
                    return t
            finally:
                try:
                    self._write(P.TOKEN_LEARN_OFF)
                except BlasterError:
                    pass
            log.warning("learn timeout (%d noise reports ignored)", self.noise_ignored)
            raise LearnTimeout(
                f"no usable IR signal within {timeout:.0f}s"
                + (f" ({self.noise_ignored} noise report(s) ignored: aim the remote at the dongle's IR window, 1-3 cm)"
                   if self.noise_ignored else ""))

    # ------------------------------------------------------------------ transmit
    def transmit(self, timings: Sequence[int], freq_hz: int = 38000,
                 inter_frame_s: float = 0.002) -> TransmitResult:
        with self._lock:
            self._require_ready()
            frames = P.build_frames(freq_hz, timings, self.identity, self.mode)
            self._drain()
            t0 = time.monotonic()
            for fr in frames:
                self._write(fr)
                time.sleep(inter_frame_s)
            time.sleep(0.05)
            ack = self._read(250)
            acked = bool(ack) and ack[:4] == P.TOKEN_TX
            return TransmitResult(len(frames), acked, _hex(ack), (time.monotonic() - t0) * 1000)

    # ------------------------------------------------------------------ helpers
    def _require_open(self) -> None:
        if self._dev is None:
            raise BlasterError("device not open")

    def _require_ready(self) -> None:
        self._require_open()
        if self.identity is None:
            raise BlasterError("handshake not done")
