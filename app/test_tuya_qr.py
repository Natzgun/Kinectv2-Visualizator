import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from tuya_qr import (
    fetch_devices, load_session, merge_into_config, qr_png_bytes, save_session,
)


class TuyaQrTests(unittest.TestCase):
    def test_save_and_load_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            session = {
                "user_code": "U123",
                "terminal_id": "term-1",
                "endpoint": "https://openapi.tuyaus.com",
                "token_info": {"access_token": "tok"},
            }
            save_session(session, path)
            self.assertEqual(load_session(path), session)

    def test_qr_png_bytes_produces_valid_png_header(self):
        data = qr_png_bytes("haauthorize--qrLogin?token=abc")
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_merge_into_config_preserves_bindings_and_adds_new_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "smart-devices.json"
            config.write_text(json.dumps({
                "scan_networks": ["10.232.1.0/24"],
                "devices": [
                    {
                        "name": "Enchufe",
                        "type": "plug",
                        "id": "old-plug-id",
                        "key": "old-key",
                        "ip": "10.232.1.207",
                        "version": 3.5,
                        "bindings": {"P": "toggle"},
                    }
                ],
            }), encoding="utf-8")

            merged = merge_into_config(config, [
                {"id": "new-plug-id", "key": "new-key", "name": "Enchufe", "category": "cz", "type": "plug"},
                {"id": "bulb-1", "key": "bulb-key", "name": "Foco", "category": "dj", "type": "bulb"},
            ])

            self.assertEqual(len(merged), 2)
            self.assertEqual(merged[0]["id"], "new-plug-id")
            self.assertEqual(merged[0]["key"], "new-key")
            self.assertEqual(merged[0]["bindings"], {"P": "toggle"})
            self.assertEqual(merged[0]["ip"], "10.232.1.207")
            self.assertEqual(merged[1]["id"], "bulb-1")
            self.assertEqual(merged[1]["ip"], "auto")
            self.assertEqual(merged[1]["type"], "bulb")

    def test_fetch_devices_reads_homes_and_filters_missing_keys(self):
        class FakeManager:
            def __init__(self, *args):
                self.home_repository = types.SimpleNamespace(
                    query_homes=lambda: [types.SimpleNamespace(id="home-1")]
                )
                self.device_repository = types.SimpleNamespace(
                    query_devices_by_home=lambda hid: [
                        types.SimpleNamespace(id="p1", local_key="k1", name="Plug", category="cz", online=True),
                        types.SimpleNamespace(id="b1", local_key="k2", name="Bulb", category="dj", online=False),
                        types.SimpleNamespace(id="skip", local_key="", name="NoKey", category="cz", online=True),
                    ]
                )

        prev = sys.modules.get("tuya_sharing")
        sys.modules["tuya_sharing"] = types.SimpleNamespace(Manager=FakeManager)
        try:
            devices = fetch_devices({
                "user_code": "U1",
                "terminal_id": "t1",
                "endpoint": "https://example.invalid",
                "token_info": {"access_token": "tok"},
            })
            self.assertEqual(devices, [
                {"id": "p1", "key": "k1", "name": "Plug", "category": "cz", "type": "plug", "online": True},
                {"id": "b1", "key": "k2", "name": "Bulb", "category": "dj", "type": "bulb", "online": False},
            ])
        finally:
            if prev is None:
                sys.modules.pop("tuya_sharing", None)
            else:
                sys.modules["tuya_sharing"] = prev


if __name__ == "__main__":
    unittest.main()
