"""外部 agent 测试会话：save_user_config=False 不回写用户默认配置，会话本身与侧栏照常可见。"""
import json

from app import core
from tests.support import TEST_CARD, TEST_PRESET, AppTestCase


class SaveUserConfigTests(AppTestCase):
    def user_config_bytes(self) -> bytes | None:
        path = core._user_config_path(None)
        return path.read_bytes() if path.exists() else None

    async def test_default_session_still_writes_user_config(self):
        r = await self.client.post("/api/sessions", json={
            "name": "normal1", "preset": TEST_PRESET, "card": TEST_CARD,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("save_user_config", r.json())
        self.assertEqual(core.load_user_config(None).get("preset"), TEST_PRESET)

    async def test_test_session_blocks_all_preference_writes_and_stays_visible(self):
        core.update_user_config(None, lambda p: p.update({
            "preset": TEST_PRESET,
            "endpoint": 0,
            "temperatures": {"0": 1.1},
            "options_enabled": False,
        }))
        before = self.user_config_bytes()

        r = await self.client.post("/api/sessions", json={
            "name": "test-probe-1", "preset": TEST_PRESET, "card": TEST_CARD,
            "save_user_config": False,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["save_user_config"], False)
        self.assertEqual(self.user_config_bytes(), before)

        r = await self.client.post("/api/sessions/test-probe-1/params", json={
            "temperature": 0.25, "max_tokens": 1234,
        })
        self.assertEqual(r.status_code, 200, r.text)
        r = await self.client.post("/api/sessions/test-probe-1/endpoint", json={"index": 0})
        self.assertEqual(r.status_code, 200, r.text)
        # 关配置回写后切端点仍按用户偏好表刷新会话温度，但不改偏好表本身
        self.assertAlmostEqual(r.json()["temperature"], 1.1)

        r = await self.client.post("/api/sessions/test-probe-1/reasoning_effort",
                                   json={"effort": core.EFFORT_LEVELS[-1]})
        self.assertEqual(r.status_code, 200, r.text)
        r = await self.client.post("/api/sessions/test-probe-1/options", json={"enabled": True})
        self.assertEqual(r.status_code, 200, r.text)

        gens = (await self.client.get(
            "/api/sessions/test-probe-1/options_generators"
        )).json()["generators"]
        self.assertTrue(gens)
        r = await self.client.post("/api/sessions/test-probe-1/options_generator",
                                   json={"id": gens[-1]["id"]})
        self.assertEqual(r.status_code, 200, r.text)

        # 换到另一个存在的预设（仓库白名单里的 GM-ptc）
        if "GM-ptc" in core.load_presets():
            r = await self.client.post("/api/sessions/test-probe-1/preset",
                                       json={"preset": "GM-ptc"})
            self.assertEqual(r.status_code, 200, r.text)

        self.assertEqual(self.user_config_bytes(), before)
        snap = await self.get_session("test-probe-1")
        self.assertEqual(snap["max_tokens"], 1234)
        self.assertIs(snap["options_enabled"], True)
        self.assertIs(snap["save_user_config"], False)

        listing = (await self.client.get("/api/sessions")).json()
        self.assertIn("test-probe-1", [s["id"] for s in listing])

    async def test_fork_preserves_no_user_config_write(self):
        r = await self.client.post("/api/sessions", json={
            "name": "test-base", "preset": TEST_PRESET, "card": TEST_CARD,
            "save_user_config": False,
        })
        self.assertEqual(r.status_code, 200, r.text)
        status, _ = await self.turn("/start", name="test-base")
        self.assertEqual(status, 200)
        status, _ = await self.turn("/chat", {"input": "第二句"}, name="test-base")
        self.assertEqual(status, 200)
        history = core.load_history("test-base")
        user_idx = next(i for i, e in enumerate(history) if e["role"] == "user")

        r = await self.client.post("/api/sessions/test-base/fork",
                                   json={"index": user_idx})
        self.assertEqual(r.status_code, 200, r.text)
        fork_id = r.json()["id"]
        self.assertIs(r.json().get("save_user_config"), False)

        before = self.user_config_bytes()
        r = await self.client.post(f"/api/sessions/{fork_id}/params",
                                   json={"temperature": 1.8})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.user_config_bytes(), before)

    async def test_world_endpoint_reads_committed_state(self):
        await self.new_session("test-world")
        r = await self.client.get("/api/sessions/test-world/world")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("尚未使用 world_run", r.json()["text"])

        self.llm.tool_programs.append("state['hp'] = 42\nprint('hp set')")
        status, events = await self.turn("/chat", {"input": "看看状态"}, name="test-world")
        self.assertEqual(status, 200, events)
        r = await self.client.get("/api/sessions/test-world/world")
        self.assertEqual(r.status_code, 200)
        self.assertIn('"hp": 42', r.json()["text"])

        r = await self.client.get("/api/sessions/no-such-session/world")
        self.assertEqual(r.status_code, 404)
