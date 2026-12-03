import json
import stat
import tempfile
import unittest
from pathlib import Path

from private_config import ensure_config, locked_update


class ConfigMigrationTests(unittest.TestCase):
    def test_merge_once_and_keep_an_intentional_clear(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            legacy = root / "export.md"
            legacy.write_text('SDK export\n```json\n{"pair_id":"synthetic-pair"}\n```')
            (root / "studio.json").write_text(json.dumps({"models":{"provider":"openai",
                "cloud_model":"demo", "api_key":"synthetic-only-key"}}))
            (root / "cloud-chat.json").write_text('{"enabled":true,"external_project":"unused"}')
            path = ensure_config(root, legacy_sdk=legacy)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            data = json.loads(path.read_text())
            self.assertEqual(data["sdk"]["pair_id"], "synthetic-pair")
            self.assertEqual(data["models"]["api_key"], "synthetic-only-key")
            self.assertFalse(data["cloud_defaults"]["enabled"])
            self.assertNotIn("external_project", path.read_text())
            with locked_update(path) as config:
                config["sdk"] = {}
            self.assertEqual(json.loads(ensure_config(root, legacy_sdk=legacy).read_text())["sdk"], {})

    def test_empty_install_and_reject_malformed_config_without_overwriting(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path = ensure_config(root)
            self.assertEqual(json.loads(path.read_text())["models"]["api_key"], "")
            for invalid in ('broken', '{"schema_version":2}', '{"schema_version":1,"models":[]}'):
                path.write_text(invalid)
                with self.assertRaises(ValueError):
                    ensure_config(root)
                self.assertEqual(path.read_text(), invalid)
