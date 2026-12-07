import base64
import json
from pathlib import Path
import stat
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from server import create_app
from family.private_config import locked_update


class PrivateConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_replace_clear_and_no_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            key = X25519PrivateKey.generate()
            def encode(raw):
                return base64.b64encode(raw).decode()
            sdk = dict(local_ip="192.0.2.1", private_key=encode(key.private_bytes_raw()),
                       public_key=encode(key.public_key().public_bytes_raw()),
                       pair_id=encode(bytes(16)), device_public_key=encode(X25519PrivateKey.generate().public_key().public_bytes_raw()))
            with locked_update(path) as doc:
                doc["schema_version"] = 1
                doc["models"] = {"api_key": "synthetic-cloud-token"}
            async with TestClient(TestServer(create_app(path))) as client:
                url = "/api/settings/sdk"
                for method, body, expected in (("get", None, False), ("post", sdk, True), ("get", None, True)):
                    response = await client.request(method, url, json=body)
                    self.assertEqual(await response.json(), {"configured": expected})
                before = path.read_bytes()
                denied = await client.post(url, json={"clear":True}, headers={"Origin":"https://example.org"})
                self.assertEqual(denied.status, 403)
                bad = await client.post(url, json={**sdk, "pair_id":"not valid"})
                self.assertEqual(bad.status, 400)
                self.assertEqual(before, path.read_bytes())
                self.assertEqual((await client.get("/config.json")).status, 404)
                self.assertEqual(await (await client.post(url, json={"clear":True})).json(), {"configured":False})
                saved = json.loads(path.read_text())
                self.assertEqual(saved["models"], {"api_key":"synthetic-cloud-token"})
                self.assertTrue(saved["sdk"])
                self.assertFalse(any(saved["sdk"].values()))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
