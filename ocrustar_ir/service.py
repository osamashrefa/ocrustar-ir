"""
BlasterService - UI-independent service around OcrustarBlaster.

Responsibilities
    * connection lifecycle: connect / disconnect / automatic reconnect before an operation
    * one hardware operation at a time (learn / send are serialised)
    * non-blocking learning (background thread, pollable state, cancellable)
    * capture library on disk (captures/<name>.json)
    * bounded in-memory event log + file log
    * honest result reporting (written / controller-acked / AC-state-NOT-verified)

No HTTP, no HTML here: any front end (the localhost page, a future smart-home hub) can call it.
"""

from __future__ import annotations

import collections
import json
import logging
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from ac_control import fujitsu
from . import protocol as P
from .devices import DeviceError, DeviceRegistry
from .device import (BlasterError, HandshakeFailed, LearnCancelled, LearnTimeout, OcrustarBlaster,
                     TransmitFailed)

log = logging.getLogger("ocrustar_ir.service")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class ServiceBusy(BlasterError):
    pass


class BadRequest(ValueError):
    pass


class NotFound(KeyError):
    pass


class _MemoryLog(logging.Handler):
    def __init__(self, maxlen: int = 300):
        super().__init__(level=logging.INFO)
        self.buf: collections.deque[dict[str, str]] = collections.deque(maxlen=maxlen)
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.buf.append({"t": datetime.now().strftime("%H:%M:%S"), "level": record.levelname,
                         "msg": self.format(record)})


def analyse(t: list[int]) -> dict[str, Any]:
    frames = P.split_frames(t)
    return {
        "values": len(t),
        "total_ms": round(sum(t) / 1000, 1),
        "frames": [len(f) for f in frames],
        "longest_gap_us": max(t[1::2]) if len(t) > 1 else 0,
        "looks_like_noise": P.looks_like_noise(t),
        "fujitsu": fujitsu_summary(t),
    }


def fujitsu_summary(t: list[int]) -> dict[str, Any]:
    """Does this capture decode as the Fujitsu AC protocol? (evidence for/against the KT-109II code 040 = Fujitsu idea)"""
    try:
        frames = fujitsu.decode(t)
    except Exception as e:                      # analysis must never break learning
        return {"decoded": False, "error": str(e)}
    if not frames:
        return {"decoded": False}
    f = frames[0]
    return {
        "decoded": True, "frames": len(frames), "hex": f.raw.hex(" ").upper(), "checksum_ok": f.checksum_ok,
        "model_guess": f.model, "model_note": f.model_note, "command": f.command, "mode": f.mode,
        "temp_c": f.temp_c, "fan": f.fan, "swing": f.swing,
    }


class BlasterService:
    def __init__(self, root: Path, pid: int = 0x0195):
        self.root = Path(root)
        self.captures_dir = self.root / "captures"
        self.devices = DeviceRegistry(self.root / "devices.json")
        self.pid = pid
        self.mode = P.LARGE_MODE_TICKS

        self._dev: OcrustarBlaster | None = None
        self._state_lock = threading.RLock()     # protects the fields below (never held during I/O)
        self._op_lock = threading.Lock()         # one hardware operation at a time
        self.connected = False
        self.identity: str | None = None
        self.serial: str | None = None
        self.last_error: str | None = None
        self.last_send: dict[str, Any] | None = None

        self._learn_thread: threading.Thread | None = None
        self._learn_cancel = threading.Event()
        self.learn_state: dict[str, Any] = {"state": "idle"}
        self._pending: list[int] | None = None

        self._mem = _MemoryLog()
        logging.getLogger("ocrustar_ir").addHandler(self._mem)
        logging.getLogger("ocrustar_ir").setLevel(logging.INFO)
        (self.root / "logs").mkdir(exist_ok=True)
        fh = logging.FileHandler(self.root / "logs" / "blaster.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger("ocrustar_ir").addHandler(fh)

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        with self._state_lock:
            learn = dict(self.learn_state)
            if learn.get("state") == "waiting" and self._dev is not None:
                learn["noise_ignored"] = self._dev.noise_ignored
            return {
                "connected": self.connected,
                "pid": f"0x{self.pid:04X}",
                "identity": self.identity,
                "identity_supported": self.identity == "70 01",
                "serial": self.serial,
                "last_error": self.last_error,
                "encoding_mode": self.mode,
                "busy": self._op_lock.locked(),
                "learn": learn,
                "pending_capture": analyse(self._pending) if self._pending else None,
                "last_send": self.last_send,
            }

    def _set_error(self, msg: str | None) -> None:
        with self._state_lock:
            self.last_error = msg

    # ------------------------------------------------------------------ connection
    def connect(self) -> dict[str, Any]:
        if not self._op_lock.acquire(blocking=False):
            raise ServiceBusy("another operation is running")
        try:
            self._connect_locked()
        finally:
            self._op_lock.release()
        return self.status()

    def _connect_locked(self) -> dict[str, Any]:
        self._close_quiet()
        dev = OcrustarBlaster(pid=self.pid, mode=self.mode)
        try:
            dev.open()
            ident = dev.handshake()
            serial = None
            try:
                serial = dev.read_serial()
            except BlasterError:
                pass
        except BlasterError as e:
            dev.close()
            with self._state_lock:
                self.connected = False
                self.identity = None
                self.last_error = f"{type(e).__name__}: {e}"
            log.error("connect failed: %s", e)
            raise
        with self._state_lock:
            self._dev = dev
            self.connected = True
            self.identity = f"{ident[0]:02X} {ident[1]:02X}"
            self.serial = serial
            self.last_error = None
        if ident != P.IDENTITY_D552:
            log.warning("identity %s has no verified encoder: sending is disabled", self.identity)
        log.info("connected, identity %s", self.identity)
        return self.status()

    def disconnect(self) -> dict[str, Any]:
        if not self._op_lock.acquire(blocking=False):
            raise ServiceBusy("another operation is running")
        try:
            self._close_quiet()
            log.info("disconnected")
        finally:
            self._op_lock.release()
        return self.status()

    def _close_quiet(self) -> None:
        with self._state_lock:
            dev, self._dev = self._dev, None
            self.connected = False
        if dev:
            dev.close()

    def _ensure_ready(self) -> OcrustarBlaster:
        """Called with _op_lock held. Health-check the link; reconnect once if it is gone."""
        dev = self._dev
        if dev is not None and dev.is_open:
            try:
                dev.handshake(attempts=1)           # cheap, harmless, proves the dongle still answers
                return dev
            except BlasterError as e:
                log.warning("link check failed (%s) - reconnecting", e)
        self._connect_locked()
        assert self._dev is not None
        return self._dev

    # ------------------------------------------------------------------ learn
    def start_learn(self, timeout: float = 20.0) -> dict[str, Any]:
        timeout = max(3.0, min(float(timeout), 60.0))
        if not self._op_lock.acquire(blocking=False):
            raise ServiceBusy("another operation is running")
        try:
            self._ensure_ready()
        except BlasterError:
            self._op_lock.release()
            raise
        self._learn_cancel.clear()
        with self._state_lock:
            self._pending = None
            self.learn_state = {"state": "waiting", "timeout_s": timeout, "started": time.time()}
        log.info("learning started (%.0fs): press ONE button on the remote at 2-5 cm", timeout)

        def work() -> None:
            try:
                t = self._dev.learn(timeout, self._learn_cancel)
                info = analyse(t)
                with self._state_lock:
                    self._pending = t
                    self.learn_state = {"state": "captured", "info": info, "timings_us": t}
                log.info("captured %d values, %.1f ms", info["values"], info["total_ms"])
            except LearnCancelled:
                with self._state_lock:
                    self.learn_state = {"state": "cancelled"}
                log.info("learning cancelled")
            except LearnTimeout as e:
                with self._state_lock:
                    self.learn_state = {"state": "timeout", "error": str(e)}
                log.warning("%s", e)
            except BlasterError as e:
                with self._state_lock:
                    self.learn_state = {"state": "error", "error": f"{type(e).__name__}: {e}"}
                    self.connected = False
                log.error("learn failed: %s", e)
            finally:
                self._op_lock.release()

        self._learn_thread = threading.Thread(target=work, name="learn", daemon=True)
        self._learn_thread.start()
        return self.status()

    def cancel_learn(self) -> None:
        self._learn_cancel.set()

    def save_pending(self, name: str, note: str = "") -> dict[str, Any]:
        self._check_name(name)
        with self._state_lock:
            t = self._pending
            ident = self.identity
        if not t:
            raise BadRequest("no captured signal to save")
        path = self.captures_dir / f"{name}.json"
        if path.exists():
            raise BadRequest(f"capture '{name}' already exists (delete it first or pick another name)")
        self.captures_dir.mkdir(exist_ok=True)
        path.write_text(json.dumps({
            "name": name,
            "note": note[:200],
            "captured_at": datetime.now().isoformat(timespec="seconds"),
            "device": {"vid": "0x045C", "pid": f"0x{self.pid:04X}", "identity": ident},
            "carrier_hz_assumed": 38000,
            "carrier_note": "The learn reply carries NO carrier frequency; 38 kHz is an assumption.",
            "timings_us": t,
        }, indent=1), encoding="utf-8")
        with self._state_lock:
            self._pending = None
            self.learn_state = {"state": "idle"}
        log.info("saved capture '%s'", name)
        return self.get_capture(name)

    # ------------------------------------------------------------------ library
    @staticmethod
    def _check_name(name: str) -> None:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise BadRequest("name must be 1-40 chars: letters, digits, '_' or '-'")

    def list_captures(self) -> list[dict[str, Any]]:
        out = []
        if self.captures_dir.exists():
            for p in sorted(self.captures_dir.glob("*.json")):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    t = d["timings_us"]
                    out.append({"name": p.stem, "note": d.get("note", ""), "captured_at": d.get("captured_at"),
                                "carrier_hz": d.get("carrier_hz_assumed", 38000), **analyse(t)})
                except Exception as e:  # noqa: BLE001
                    out.append({"name": p.stem, "error": f"unreadable: {e}"})
        return out

    def get_capture(self, name: str) -> dict[str, Any]:
        self._check_name(name)
        p = self.captures_dir / f"{name}.json"
        if not p.exists():
            raise NotFound(name)
        d = json.loads(p.read_text(encoding="utf-8"))
        d["info"] = analyse(d["timings_us"])
        return d

    def delete_capture(self, name: str) -> None:
        self._check_name(name)
        p = self.captures_dir / f"{name}.json"
        if not p.exists():
            raise NotFound(name)
        p.unlink()
        log.info("deleted capture '%s'", name)

    # ------------------------------------------------------------------ devices
    def list_devices(self) -> list[dict[str, Any]]:
        """Devices with each command resolved against the capture library (missing/undecodable flagged)."""
        try:
            devices = self.devices.list()
        except DeviceError as e:
            raise BadRequest(str(e)) from e
        caps = {c["name"]: c for c in self.list_captures()}
        out = []
        for dev_id, d in devices.items():
            cmds = []
            for label, cap_name in d.get("commands", {}).items():
                c = caps.get(cap_name)
                fj = (c or {}).get("fujitsu")
                cmds.append({
                    "command": label, "capture": cap_name,
                    "available": bool(c) and "error" not in c,
                    "values": (c or {}).get("values"),
                    "fujitsu": fj,
                })
            out.append({"id": dev_id, "name": d.get("name", dev_id), "note": d.get("note", ""), "commands": cmds})
        return out

    def save_device(self, device_id: str, name: str, commands: dict[str, str], note: str = "") -> dict[str, Any]:
        try:
            for cap in (commands or {}).values():
                self._check_name(cap)
            entry = self.devices.save(device_id, name, commands, note)
        except DeviceError as e:
            raise BadRequest(str(e)) from e
        log.info("saved device '%s' (%d commands)", device_id, len(entry["commands"]))
        return {"id": device_id, **entry}

    def delete_device(self, device_id: str) -> None:
        try:
            self.devices.delete(device_id)
        except KeyError as e:
            raise NotFound(device_id) from e
        except DeviceError as e:
            raise BadRequest(str(e)) from e
        log.info("deleted device '%s'", device_id)

    def send_device_command(self, device_id: str, command: str, times: int = 1) -> dict[str, Any]:
        try:
            cap_name = self.devices.capture_for(device_id, command)
        except KeyError as e:
            raise NotFound(f"{device_id}/{command}") from e
        except DeviceError as e:
            raise BadRequest(str(e)) from e
        result = self.send_capture(cap_name, times)
        result["device"], result["command"] = device_id, command
        result["note"] = "IR is one-way: this does NOT prove the device changed state."
        log.info("device command %s/%s -> capture '%s'", device_id, command, cap_name)
        return result

    # ------------------------------------------------------------------ send
    def send_capture(self, name: str, times: int = 1, freq_hz: int | None = None,
                     mode: str | None = None) -> dict[str, Any]:
        cap = self.get_capture(name)
        return self.send_raw(cap["timings_us"], freq_hz or cap.get("carrier_hz_assumed", 38000),
                             times, mode, label=name)

    def send_raw(self, timings: list[int], freq_hz: int = 38000, times: int = 1,
                 mode: str | None = None, label: str = "raw") -> dict[str, Any]:
        times = max(1, min(int(times), 5))
        mode = mode or self.mode
        if mode not in (P.LARGE_MODE_TICKS, P.LARGE_MODE_RAW):
            raise BadRequest("unknown encoding mode")
        try:
            timings = P.validate_timings(timings)
            if not 20_000 <= int(freq_hz) <= 60_000:
                raise P.ProtocolError("carrier must be 20000-60000 Hz")
        except P.ProtocolError as e:
            raise BadRequest(str(e)) from e
        if not self._op_lock.acquire(blocking=False):
            raise ServiceBusy("another operation is running (learning in progress?)")
        try:
            dev = self._ensure_ready()
            dev.mode = mode
            results = []
            for i in range(times):
                r = dev.transmit(timings, int(freq_hz))
                results.append(asdict(r))
                log.info("send '%s' %d/%d: %s", label, i + 1, times, r.summary())
                if i + 1 < times:
                    time.sleep(1.0)
            summary = {
                "label": label, "at": datetime.now().strftime("%H:%M:%S"), "mode": mode, "freq_hz": int(freq_hz),
                "times": times,
                "frames_written": results[-1]["frames_written"],
                "controller_acked": all(r["controller_acked"] for r in results),
                "ac_state_verified": False,
                "note": "IR is one-way: this does NOT prove the AC changed state.",
            }
            with self._state_lock:
                self.last_send = summary
            return summary
        except P.UnsupportedIdentity as e:
            raise BadRequest(str(e)) from e
        except (TransmitFailed, HandshakeFailed, BlasterError) as e:
            with self._state_lock:
                self.connected = False
                self.last_error = f"{type(e).__name__}: {e}"
            log.error("send failed: %s", e)
            raise
        finally:
            self._op_lock.release()

    # ------------------------------------------------------------------ log
    def log_tail(self, n: int = 100) -> list[dict[str, str]]:
        return list(self._mem.buf)[-n:]

    def shutdown(self) -> None:
        self.cancel_learn()
        self._close_quiet()
