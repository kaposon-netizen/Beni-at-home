import json
import stat
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from brain import Brain
from cloud_agent import ArkAgent
from dialogue import wake_request
from server import create_app
from voice_reply import GEMMA_VOICE_MODEL


class StudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_settings_are_applied_without_returning_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(folder)
            hub = app["hub"]
            hub.brain.installed_models = AsyncMock(return_value=[{"name": "fixture-vision:1b", "vision": True}])
            headers = {"X-Family-Admin": hub.token}
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.get("/api/studio/models")).status, 401)
                key = "synthetic-fixture-key"
                response = await client.post("/api/studio/models", headers=headers, json={
                    "local": "fixture-vision:1b", "provider": "openai",
                    "cloud_model": "fixture-cloud", "api_key": key,
                })
                self.assertEqual(response.status, 200)
                outcome = await response.json()
                self.assertTrue(outcome["has_key"])
                self.assertNotIn("api_key", outcome["settings"])
                self.assertNotIn(key, await response.text())
                self.assertEqual(hub.brain.model, "fixture-vision:1b")
                self.assertEqual(hub.voice_choice("stale-override"), hub.brain.model)
                self.assertEqual(hub.brain.vision_override, "fixture-vision:1b")
                self.assertEqual(stat.S_IMODE((Path(folder) / "studio.json").stat().st_mode), 0o600)
                self.assertNotIn(key, (Path(folder) / "studio.json").read_text())
                self.assertIn(key, (Path(folder) / "config.json").read_text())
                path = "/api/studio/models"
                offline = await client.post(path, headers=headers, json={"mode": "local"})
                self.assertIsNone((await offline.json())["external"])
                restored = await client.post(path, headers=headers, json={"mode": "hybrid"})
                result = await restored.json()
                self.assertEqual(result["external"]["text"], "fixture-cloud")
                self.assertTrue(result["has_key"])
                self.assertNotIn(key, await restored.text())
                new_provider = await client.post(path, headers=headers, json={
                    "mode": "hybrid", "provider": "gemini", "cloud_model": "gemini-fixture",
                })
                self.assertEqual(new_provider.status, 409)
                self.assertEqual(hub.studio.models["provider"], "openai")
                profile = await client.post("/api/studio/persona", headers=headers, json={
                    "name": "豆豆", "character": "喜欢讲太空故事", "tone": "soft", "rate": .9,
                })
                self.assertEqual((await profile.json())["name"], "豆豆")
                self.assertIn("喜欢讲太空故事", hub.studio.system("你是小贝"))
                self.assertEqual(wake_request("豆豆，豆豆，讲故事", "豆豆"), "讲故事")
                self.assertIsNone(wake_request("小贝，小贝", "豆豆"))
                self.assertEqual(wake_request("小杯，小杯，讲故事"), "讲故事")
                self.assertEqual((await client.post("/api/studio/navigation", headers=headers,
                                                   json={"model": "local"})).status, 200)

    async def test_migrates_private_settings_and_keeps_cloud_defaults_write_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = {"models": {"provider":"openai", "api_key":"synthetic-migrated-value",
                                  "cloud_model":"demo"}, "persona":{"name":"豆豆"}}
            (root / "studio.json").write_text(json.dumps(legacy))
            app = create_app(root)
            self.assertEqual(json.loads((root / "studio.json").read_text()), {"persona":legacy["persona"]})
            async with TestClient(TestServer(app)) as client:
                path = "/api/studio/cloud-defaults"
                body = {"enabled":True, "model":"example", "api_key":"synthetic-write-only-value"}
                self.assertEqual((await client.post(path, json=body)).status, 401)
                headers = {"X-Family-Admin":app["hub"].token}
                self.assertEqual(await (await client.post(path, headers=headers, json=body)).json(), {"configured":True})
                self.assertEqual(await (await client.get(path, headers=headers)).json(), {"configured":True})
                private = json.loads((root / "config.json").read_text())
                self.assertEqual({k:private["models"][k] for k in legacy["models"]}, legacy["models"])
                self.assertEqual({k:private["cloud_defaults"][k] for k in body}, body)

    async def test_model_catalog_and_inherited_runtime_versions(self):
        async def tags(_):
            return web.json_response({"models": [
                {"name": GEMMA_VOICE_MODEL}, {"name": "fixture-vision:1b"},
                {"name": "remote-alias:latest", "remote_host": "https://test.invalid"},
                {"name": "fixture:8b-cloud"},
            ]})

        async def model_info(request):
            name = (await request.json())["model"]
            return web.json_response({"capabilities": ["completion"] if name == GEMMA_VOICE_MODEL
                                      else ["completion", "vision"], "modelfile": "private model file"})

        ollama = web.Application()
        ollama.router.add_get("/api/tags", tags)
        ollama.router.add_post("/api/show", model_info)
        with tempfile.TemporaryDirectory() as folder:
            async with TestServer(ollama) as local:
                brain = Brain(str(local.make_url("/")), model="fixture-vision:1b")
                brain.worker.installed = lambda _name: False
                agent = ArkAgent("cloud-text:v1", "fixture-secret-key", voice_model="cloud-voice:v2")
                app = create_app(folder, brain, cloud_agent=agent, default_voice_model=GEMMA_VOICE_MODEL)
                async with TestClient(TestServer(app)) as client:
                    headers = {"X-Family-Admin": app["hub"].token}
                    response = await client.get("/api/studio/models", headers=headers)
                    data = await response.json()
                    self.assertEqual(data["installed"], [
                        {"name": GEMMA_VOICE_MODEL, "vision": False}, {"name": "fixture-vision:1b", "vision": True}])
                    self.assertEqual(data["defaults"], {
                        "local": "fixture-vision:1b", "vision": "fixture-vision:1b", "voice": "fixture-vision:1b"})
                    self.assertEqual(data["external"], {"provider": "ark", "text": "cloud-text:v1", "voice": "cloud-voice:v2"})
                    self.assertNotIn("fixture-secret-key", await response.text())
                    self.assertNotIn("private model file", await response.text())
                    for model in ("remote-alias:latest", "fixture:8b-cloud", "missing:latest"):
                        refused = await client.post("/api/studio/models", headers=headers, json={"voice": model})
                        self.assertEqual(refused.status, 409)
                        self.assertEqual(app["hub"].studio.models["voice"], "")
                        with self.assertRaisesRegex(ValueError, "本机 Ollama 没有"):
                            await brain.complete([], model=model)

    async def test_custom_skill_triggers_and_disabled_builtin_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(folder)
            hub = app["hub"]
            headers = {"X-Family-Admin": hub.token}
            async with TestClient(TestServer(app)) as client:
                path = "/api/studio/skills"
                created = await client.post(path, headers=headers, json={
                    "action": "save", "name": "晚安问候", "trigger": "晚安仪式",
                    "kind": "reply", "text": "晚安，明天再玩。",
                })
                skill, = (await created.json())["custom"]
                answer = await hub.companion_answer("晚安仪式！", None)
                self.assertEqual(answer.text, "晚安，明天再玩。")
                await client.post(path, headers=headers, json={"action": "toggle", "id": skill["id"], "enabled": False})
                self.assertIsNone(await hub.companion_answer("晚安仪式", None))
                await client.post(path, headers=headers, json={"action": "toggle", "id": "social", "enabled": False})
                disabled = await hub.companion_answer("讲个笑话", None)
                self.assertIn("停用了", disabled.text)

    async def test_profile_is_private_to_selected_member_and_used_by_local_dialogue(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(folder)
            hub = app["hub"]
            headers = {"X-Family-Admin": hub.token}
            hub.brain.chat = AsyncMock(return_value="一起做个小模型吧。")
            async with TestClient(TestServer(app)) as client:
                saved = await client.post("/api/memory/child5", headers=headers, json={
                    "action": "profile", "profile": {"nickname": "小客人", "guidance": "先给一个例子"},
                })
                self.assertEqual((await saved.json())["profile"]["nickname"], "小客人")
                other = await client.get("/api/memory/child10", headers=headers)
                self.assertEqual((await other.json())["profile"]["guidance"], "")
                family = await client.get("/api/memory/family", headers=headers)
                self.assertIsNone((await family.json())["profile"])
                answer = await client.post("/api/chat", headers=headers, json={
                    "child_id": "child5", "text": "我们玩个游戏吧", "local_only": True,
                })
                self.assertEqual(answer.status, 200)
                self.assertEqual(hub.brain.chat.call_args.args[0]["profile"]["guidance"], "先给一个例子")
