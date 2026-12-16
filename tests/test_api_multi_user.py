"""多用户 API 端到端（进程内跑 ASGI，不联网、不碰真 sessions/）。

覆盖：鉴权闸门与 cookie、两个用户同名会话的隔离、一轮生成与落盘、
生成中禁止改会话、生成前落盘用户输入、崩溃恢复（末尾 user 块点「继续」）、
回滚 / fork / 删除、注销。
"""
import json
import unittest
from unittest import mock

import tests.support  # noqa: F401

from app import core
from tests.support import TEST_CARD, TEST_PRESET, TEST_USERS, AppTestCase


class AuthGateTest(AppTestCase):
    auth_enabled = True

    async def test_unauthenticated_is_rejected(self):
        r = await self.client.get("/api/sessions")
        self.assertEqual(r.status_code, 401)
        r = await self.client.get("/api/presets")
        self.assertEqual(r.status_code, 401)
        r = await self.client.get("/api/me")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["auth_enabled"])
        self.assertIsNone(r.json()["user"])

    async def test_login_sets_httponly_cookie(self):
        r = await self.client.post("/api/login", json={"username": "alice", "password": "wrong"})
        self.assertEqual(r.status_code, 401)
        r = await self.login("alice")
        cookie = r.headers.get("set-cookie", "").lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertEqual((await self.client.get("/api/me")).json()["user"], "alice")

    async def test_logout_invalidates(self):
        await self.login()
        await self.client.post("/api/logout")
        self.assertEqual((await self.client.get("/api/sessions")).status_code, 401)

    async def test_rate_limit_is_per_user(self):
        for _ in range(5):
            await self.client.post("/api/login", json={"username": "carol", "password": "nope"})
        r = await self.client.post("/api/login", json={"username": "carol", "password": "nope"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("次数过多", r.text)
        # 别人不受影响
        r = await self.client.post("/api/login", json={"username": "alice", "password": TEST_USERS["alice"]})
        self.assertEqual(r.status_code, 200)


class IsolationTest(AppTestCase):
    auth_enabled = True

    async def test_same_name_sessions_are_isolated(self):
        import httpx

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server_app),
                                     base_url="http://testserver") as alice, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server_app),
                                     base_url="http://testserver") as bob:
            for client, user, preset in ((alice, "alice", "GM-safe"), (bob, "bob", "GM-ptc")):
                r = await client.post("/api/login", json={"username": user, "password": TEST_USERS[user]})
                self.assertEqual(r.status_code, 200, r.text)
                r = await client.post("/api/sessions", json={"name": "same", "preset": preset,
                                                             "card": "龙娘x猫娘"})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["id"], "same", "API 只暴露裸会话名")
                self.assertEqual(r.json()["owner"], user)

            # 各自只看到自己的
            self.assertEqual([s["id"] for s in (await alice.get("/api/sessions")).json()], ["same"])
            self.assertEqual([s["id"] for s in (await bob.get("/api/sessions")).json()], ["same"])
            self.assertEqual((await alice.get("/api/sessions/same")).json()["preset"], "GM-safe")
            self.assertEqual((await bob.get("/api/sessions/same")).json()["preset"], "GM-ptc")

        # 落盘确实分了两层目录
        self.assertTrue((self.sessions_dir / "alice" / "same" / "state.json").exists())
        self.assertTrue((self.sessions_dir / "bob" / "same" / "state.json").exists())

    @property
    def server_app(self):
        from app import server
        return server.app

    async def test_new_session_inherits_own_users_params_only(self):
        import httpx

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server_app),
                                     base_url="http://testserver") as alice, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server_app),
                                     base_url="http://testserver") as bob:
            for client, user in ((alice, "alice"), (bob, "bob")):
                await client.post("/api/login", json={"username": user, "password": TEST_USERS[user]})
            await alice.post("/api/sessions", json={"name": "a1", "preset": "GM-safe",
                                                    "card": "龙娘x猫娘"})
            await alice.post("/api/sessions/a1/params", json={"temperature": 1.9})
            await bob.post("/api/sessions", json={"name": "b1", "preset": "GM-ptc",
                                                  "card": "龙娘x猫娘"})
            r = await bob.post("/api/sessions", json={"name": "b2", "preset": "GM-ptc",
                                                      "card": "龙娘x猫娘"})
            self.assertNotEqual(r.json()["temperature"], 1.9, "bob 的新会话继承了 alice 的参数")


class SessionNameTest(AppTestCase):
    """会话名里混进 "/" 会让内部会话键错位：core.session_key 用 "/" 分隔用户名与会话名，
    裸名带 "/" 时本地模式会落进 sessions/<前半截>/，前端拿裸 id 就再也找不回来
    （角色卡 id 是相对路径，games/<世界包>/<角色卡>.md 就会带 "/"）。"""

    def nested_cards(self, cid="世界包/角色卡"):
        """造一张带世界包前缀的角色卡——load_cards 用相对路径当 id，长这样。"""
        cards = dict(core.load_cards())
        cards[cid] = {**cards[TEST_CARD], "id": cid, "name": "包里的卡"}
        return cid, cards

    async def create(self, cid, cards, name=""):
        with mock.patch.object(core, "load_cards", lambda: cards):
            return await self.client.post("/api/sessions", json={
                "name": name, "preset": TEST_PRESET, "card": cid,
            })

    async def test_auto_name_from_nested_card_stays_bare(self):
        cid, cards = self.nested_cards()
        r = await self.create(cid, cards)
        self.assertEqual(r.status_code, 200, r.text)
        state = r.json()
        self.assertTrue(state["name"].startswith("角色卡-"), state["name"])
        self.assertNotIn("/", state["id"])
        self.assertIsNone(state["owner"], "本地模式没有用户名，不该凭空多出一层作用域")
        self.assertTrue((self.sessions_dir / state["id"] / "state.json").exists())
        self.assertFalse((self.sessions_dir / "世界包").exists(), "落进了 <包名>/<会话名> 错位目录")
        # 前端创建完就拿这个 id 去 GET 和列表：两处必须落在同一个目录
        self.assertEqual((await self.client.get(f"/api/sessions/{state['id']}")).status_code, 200)
        self.assertEqual([s["id"] for s in (await self.client.get("/api/sessions")).json()],
                         [state["id"]])

    async def test_typed_name_with_slash_stays_bare(self):
        cid, cards = self.nested_cards()
        # 名字的 strip + 归一化现在都在 core.create_session 里，前端原样传即可
        r = await self.create(cid, cards, name=" 我的/会话 ")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["id"], "我的-会话")
        self.assertEqual(r.json()["name"], "我的-会话")
        self.assertEqual((await self.client.get("/api/sessions/我的-会话")).status_code, 200)
        self.assertFalse((self.sessions_dir / "我的").exists())

    async def test_bare_key_repairs_stale_owner(self):
        """目录位置与 state.owner 打架时（错位目录、手工挪动后）以读取作用域为准：
        否则裸名读到的会话会写回 sessions/<owner>/，读与写永远对不上。"""
        d = self.sessions_dir / "s1"
        d.mkdir()
        (d / "state.json").write_text(
            json.dumps({"id": "s1", "name": "s1", "owner": "世界包"}), encoding="utf-8")
        state = core.load_state("s1")
        self.assertIsNone(state["owner"])
        core.save_state(state)
        self.assertFalse((self.sessions_dir / "世界包").exists())
        self.assertIsNone(json.loads((d / "state.json").read_text(encoding="utf-8"))["owner"])


class TurnFlowTest(AppTestCase):
    """单用户（本地模式，auth 关）下的完整一轮。"""

    async def test_start_and_chat(self):
        await self.new_session()
        code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        kinds = [e["type"] for e in events]
        self.assertIn("content", kinds)
        self.assertIn("done", kinds)
        # 落盘信号必须在本轮结束前发出，前端靠它决定「就地定稿」而不是整页重建
        self.assertEqual(kinds.count("saved"), 1)
        self.assertGreater(kinds.index("saved"), kinds.index("done"))

        state = await self.get_session()
        self.assertEqual([e["role"] for e in state["history"]], ["assistant"])
        self.assertIn("假模型", state["history"][0]["content"])
        self.assertIsNone(state["generating"])

        await self.turn("/chat", {"input": "我向前走"})
        state = await self.get_session()
        self.assertEqual([e["role"] for e in state["history"]],
                         ["assistant", "user", "assistant"])
        self.assertEqual(state["history"][1]["content"], "我向前走")

    async def test_options_are_generated_and_stored(self):
        await self.new_session()
        r = await self.client.post("/api/sessions/s1/options", json={"enabled": True})
        self.assertEqual(r.status_code, 200)
        await self.turn("/start")
        entry = (await self.get_session())["history"][0]
        self.assertEqual(entry["options"], ["先去公会看看", "直接出城"])

    async def test_options_prompt_failure_keeps_body(self):
        """预设选项块坏了（空块/宏错）：正文照常落盘，只把错误记进 options_error。"""
        await self.new_session()
        await self.client.post("/api/sessions/s1/options", json={"enabled": True})
        with mock.patch.object(
            core, "build_options_input", side_effect=ValueError("预设的 <preset_options> 坏了")
        ):
            code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        self.assertIn("options_error", [e["type"] for e in events])
        self.assertNotIn("options", [e["type"] for e in events])
        entry = (await self.get_session())["history"][0]
        self.assertIn("假模型", entry["content"])
        self.assertIn("<preset_options>", entry["options_error"])

    async def test_generation_failure_is_persisted(self):
        await self.new_session()
        self.llm.fail = True
        code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        self.assertTrue([e for e in events if e["type"] == "error"])
        self.assertIn("saved", [e["type"] for e in events],
                      "失败也要发落盘信号，前端才能就地定稿而不是丢掉 live 块")
        entry = (await self.get_session())["history"][0]
        self.assertIn("error", entry, "失败也要落盘（带 error 标记），不能丢半截")
        self.assertEqual((await self.get_session())["last_error"]["message"], "假模型故意失败")

    async def test_user_input_is_persisted_before_generation(self):
        """生成中途进程被杀也不能丢用户输入：开局时就写进 history。"""
        await self.new_session()
        await self.turn("/start")
        code, events = await self.turn("/chat", {"input": "这句不能丢"})
        self.assertEqual(code, 200)
        # 模拟「进程在生成中途被杀」：磁盘上只留一个没有回复的用户块
        history = core.load_history(self.key(None))
        self.write_history(None, history[:-1] + [{"role": "user", "content": "崩在半路的一句"}])
        state = await self.get_session()
        self.assertEqual(state["history"][-1]["role"], "user")
        self.assertIsNone(state["generating"])
        # 前端那个「继续」走的就是 regenerate
        await self.turn("/regenerate")
        state = await self.get_session()
        self.assertEqual([e["role"] for e in state["history"]][-2:], ["user", "assistant"])
        self.assertEqual(state["history"][-2]["content"], "崩在半路的一句")

    async def test_rollback_fork_delete(self):
        await self.new_session()
        await self.turn("/start")
        await self.turn("/chat", {"input": "往前走"})

        r = await self.client.post("/api/sessions/s1/rollback", json={"index": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["input"], "往前走")
        self.assertEqual(len((await self.get_session())["history"]), 1)

        r = await self.client.post("/api/sessions/s1/fork", json={"index": 0})
        self.assertEqual(r.status_code, 400, "0 号不是用户块")

        await self.turn("/regenerate")
        await self.turn("/chat", {"input": "再走一步"})
        r = await self.client.post("/api/sessions/s1/fork", json={"index": 1})
        self.assertEqual(r.status_code, 200, r.text)
        fork_id = r.json()["id"]
        self.assertEqual(r.json()["owner"], None)
        self.assertEqual((await self.client.get(f"/api/sessions/{fork_id}")).status_code, 200)
        self.assertEqual(len((await self.client.get("/api/sessions")).json()), 2)

        self.assertEqual((await self.client.delete(f"/api/sessions/{fork_id}")).status_code, 200)
        self.assertEqual((await self.client.delete("/api/sessions/s1")).status_code, 200)
        self.assertEqual((await self.client.get("/api/sessions/s1")).status_code, 404)

    async def test_session_list_reports_generating(self):
        await self.new_session()
        from app import server
        key = self.key(None)
        server._active[key] = {"finished": False, "mode": "chat", "user_input": "输入"}
        self.addCleanup(server._active.pop, key, None)
        rows = (await self.client.get("/api/sessions")).json()
        self.assertEqual(rows[0]["generating"], "chat")
        self.assertEqual((await self.get_session())["generating"]["mode"], "chat")

    async def test_last_error_is_reported_and_cleared(self):
        await self.new_session()
        with mock.patch.object(core, "build_input", side_effect=ValueError("宏坏了")):
            code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        self.assertTrue([e for e in events if e["type"] == "error"])
        state = await self.get_session()
        self.assertEqual(state["last_error"]["message"], "宏坏了")
        self.assertIsNone(state["generating"])
        row = (await self.client.get("/api/sessions")).json()[0]
        self.assertEqual(row["last_error"]["message"], "宏坏了")

        r = await self.client.post("/api/sessions/s1/dismiss_error")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone((await self.get_session())["last_error"])

        # 开新一轮会清掉上一轮的错误；这一轮成功后也不该再出现
        with mock.patch.object(core, "build_input", side_effect=ValueError("再来一次")):
            await self.turn("/start")
        self.assertEqual((await self.get_session())["last_error"]["message"], "再来一次")
        await self.turn("/start")
        state = await self.get_session()
        self.assertIsNone(state["last_error"])
        self.assertEqual([e["role"] for e in state["history"]], ["assistant"])

    async def test_regen_options_error_is_reported_and_cleared(self):
        await self.new_session()
        await self.turn("/start")
        from app import server
        with mock.patch.object(server, "generate_options", side_effect=RuntimeError("选项接口炸了")):
            code, events = await self.turn("/regenerate_options")
        self.assertEqual(code, 200)
        state = await self.get_session()
        self.assertIn("选项接口炸了", state["last_error"]["message"])
        # 重新生成成功会清掉上一次失败
        await self.turn("/regenerate_options")
        self.assertIsNone((await self.get_session())["last_error"])

    async def test_world_run_tool_call(self):
        await self.new_session()
        self.llm.tool_programs = ["state['hp'] = 7\nprint('开局血量', state['hp'])"]
        code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        tools_used = [e for e in events if e["type"] == "tool"]
        self.assertEqual(len(tools_used), 1)
        self.assertIn("hp", tools_used[0]["result"])

        entry = (await self.get_session())["history"][0]
        self.assertEqual(entry["rounds"][0]["calls"][0]["name"], "world_run")
        # 世界状态落盘了
        self.assertEqual(core.load_state(self.key(None))["chat_id"],
                         (await self.get_session())["chat_id"])
        from app import world
        self.assertEqual(world._runtimes[self.key(None)]["ns"]["state"]["hp"], 7)


class OptionsGeneratorApiTest(AppTestCase):
    """选项生成器的列表 / 预览 / 切换端点，以及换预设后的回退。"""

    def catalog(self, card_generators=True):
        presets = dict(core.load_presets())
        presets[TEST_PRESET] = {
            **presets[TEST_PRESET],
            "options_generators": [
                {"name": "预设内", "text": "请给 {{user_setting}} 生成选项\n- 甲"},
            ],
        }
        cards = dict(core.load_cards())
        cards[TEST_CARD] = {
            **cards[TEST_CARD],
            "options_generators": (
                [{"name": "卡内", "text": "角色卡指令\n- 乙"}] if card_generators else []
            ),
        }
        return presets, cards

    async def test_list_render_and_select(self):
        presets, cards = self.catalog()
        with (
            mock.patch.object(core, "load_presets", return_value=presets),
            mock.patch.object(core, "load_cards", return_value=cards),
        ):
            state = await self.new_session()
            self.assertEqual(state["options_generator"], "card:卡内")
            state = await self.get_session()
            self.assertEqual(state["options_generator"], "card:卡内")
            self.assertEqual(state["options_generator_label"], "角色卡 · 卡内")

            data = (await self.client.get("/api/sessions/s1/options_generators")).json()
            self.assertEqual(
                [g["id"] for g in data["generators"]],
                ["card:卡内", "preset:预设内", "builtin"],
            )
            self.assertEqual(data["selected"], "card:卡内")

            rendered = (await self.client.get(
                "/api/sessions/s1/options_generators/render",
                params={"id": "preset:预设内"},
            )).json()
            self.assertIn("生成选项", rendered["text"])

            r = await self.client.post(
                "/api/sessions/s1/options_generator", json={"id": "preset:预设内"}
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["options_generator"], "preset:预设内")
            self.assertEqual(
                (await self.get_session())["options_generator"], "preset:预设内"
            )

            r = await self.client.post(
                "/api/sessions/s1/options_generator", json={"id": "preset:不存在"}
            )
            self.assertEqual(r.status_code, 400)

    async def test_switch_preset_falls_back_when_selection_disappears(self):
        presets, cards = self.catalog(card_generators=False)
        presets["other"] = {
            **presets[TEST_PRESET],
            "id": "other",
            "name": "other",
            "options_generators": [{"name": "另一个", "text": "别的指令"}],
        }
        with (
            mock.patch.object(core, "load_presets", return_value=presets),
            mock.patch.object(core, "load_cards", return_value=cards),
        ):
            state = await self.new_session()
            self.assertEqual(state["options_generator"], "preset:预设内")
            r = await self.client.post("/api/sessions/s1/preset", json={"preset": "other"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["options_generator"], "preset:另一个")
            self.assertEqual(r.json()["options_generator_label"], "预设 · 另一个")

    async def test_switch_preset_does_not_carry_same_named_block(self):
        """同名块也属于旧预设：换预设后落到新预设的默认项，而不是静默沿用同名块。"""
        presets, cards = self.catalog(card_generators=False)
        presets["other"] = {
            **presets[TEST_PRESET],
            "id": "other",
            "name": "other",
            "options_generators": [
                {"name": "另一个", "text": "新预设的默认指令"},
                {"name": "预设内", "text": "同名但内容不同"},
            ],
        }
        with (
            mock.patch.object(core, "load_presets", return_value=presets),
            mock.patch.object(core, "load_cards", return_value=cards),
        ):
            await self.new_session()
            r = await self.client.post("/api/sessions/s1/preset", json={"preset": "other"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["options_generator"], "preset:另一个")


if __name__ == "__main__":
    unittest.main()
