"""
DeviceRegistry - named devices (AC, ring light, TV, ...) whose commands point at saved IR captures.

    devices.json = {"devices": {"ac": {"name": "...", "commands": {"on": "<capture>", "off": "<capture>"}}}}

Pure storage + validation: no USB, no HTTP. A command is only a *reference* to a capture in captures/;
nothing here knows or claims what state a device is in (IR is one-way).
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")        # device id, command label and capture name
MAX_COMMANDS = 40


class DeviceError(ValueError):
    pass


class DeviceRegistry:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    # -- storage
    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            devices = data["devices"]
            if not isinstance(devices, dict):
                raise TypeError("'devices' must be an object")
            return devices
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise DeviceError(f"devices.json is unreadable: {e}") from e

    def _store(self, devices: dict[str, dict[str, Any]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"devices": devices}, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # -- API
    def list(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return self._load()

    def get(self, device_id: str) -> dict[str, Any]:
        d = self.list().get(device_id)
        if d is None:
            raise KeyError(device_id)
        return d

    def save(self, device_id: str, name: str, commands: dict[str, str], note: str = "") -> dict[str, Any]:
        if not isinstance(device_id, str) or not ID_RE.match(device_id):
            raise DeviceError("device id must be 1-40 chars: letters, digits, '_' or '-'")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise DeviceError("device name must be 1-60 characters")
        if not isinstance(commands, dict) or not commands or len(commands) > MAX_COMMANDS:
            raise DeviceError(f"commands must be an object with 1-{MAX_COMMANDS} entries")
        clean: dict[str, str] = {}
        for label, cap in commands.items():
            if not isinstance(label, str) or not ID_RE.match(label):
                raise DeviceError(f"bad command label {label!r}: letters, digits, '_' or '-' (max 40)")
            if not isinstance(cap, str) or not ID_RE.match(cap):
                raise DeviceError(f"bad capture name for command {label!r}")
            clean[label] = cap
        entry = {"name": name.strip(), "note": str(note)[:200], "commands": clean}
        with self._lock:
            devices = self._load()
            devices[device_id] = entry
            self._store(devices)
        return entry

    def delete(self, device_id: str) -> None:
        with self._lock:
            devices = self._load()
            if device_id not in devices:
                raise KeyError(device_id)
            del devices[device_id]
            self._store(devices)

    def capture_for(self, device_id: str, command: str) -> str:
        dev = self.get(device_id)
        cap = dev["commands"].get(command)
        if cap is None:
            raise KeyError(f"{device_id}/{command}")
        return cap
