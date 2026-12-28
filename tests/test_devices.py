import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ocrustar_ir.devices import DeviceError, DeviceRegistry  # noqa: E402


class Registry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reg = DeviceRegistry(Path(self.tmp.name) / "devices.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty(self):
        self.assertEqual(self.reg.list(), {})

    def test_save_get_delete(self):
        self.reg.save("tv", "التلفزيون", {"power": "tv_power"})
        self.assertEqual(self.reg.capture_for("tv", "power"), "tv_power")
        self.assertEqual(self.reg.get("tv")["name"], "التلفزيون")
        self.reg.delete("tv")
        with self.assertRaises(KeyError):
            self.reg.get("tv")

    def test_update_replaces(self):
        self.reg.save("ring", "Ring light", {"on": "a"})
        self.reg.save("ring", "Ring light", {"on": "b", "off": "c"})
        self.assertEqual(self.reg.get("ring")["commands"], {"on": "b", "off": "c"})

    def test_unknown_command(self):
        self.reg.save("tv", "TV", {"power": "x"})
        with self.assertRaises(KeyError):
            self.reg.capture_for("tv", "vol_up")

    def test_validation(self):
        bad = [("../x", "n", {"a": "b"}), ("ok", "", {"a": "b"}), ("ok", "n", {}),
               ("ok", "n", {"bad label": "b"}), ("ok", "n", {"a": "../etc"}), ("ok", "n", {"a": 5})]
        for dev_id, name, cmds in bad:
            with self.assertRaises(DeviceError, msg=(dev_id, name, cmds)):
                self.reg.save(dev_id, name, cmds)

    def test_corrupt_file(self):
        self.reg.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(DeviceError):
            self.reg.list()


if __name__ == "__main__":
    unittest.main()
