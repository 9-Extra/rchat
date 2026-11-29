"""上下文拼装：开头快照只渲一次，用户输入的 <preset_user_input> 渲一次即落盘。"""
import copy
import pathlib
import tempfile
from unittest import mock

import tests.support  # noqa: F401

from app import core, server
from tests.support import AppTestCase, FakeLLM

HEAD_PRESET = """\
---
name: head-test
tools: []
---
<preset_section role="system">
开场：{{user_input}}
时间戳：{{time.time()}}
</preset_section>
<preset_section role="user">
{{user_input}}
</preset_section>
"""

OTHER_PRESET = """\
---
name: other-test
tools: []
---
<preset_section role="system">
另一个开场：{{user_input}}
</preset_section>
"""

TEMPLATE_PRESET = """\
---
name: tpl-test
tools: []
---
<preset_section role="system">
你是测试主持。
</preset_section>
<preset_section role="user">
{{user_input}}
</preset_section>
<preset_user_input>
<q>{{user_input}}</q>
</preset_user_input>
"""


PLAIN_PRESET = """\
---
name: plain-test
tools: []
---
<preset_section role="system">
没有模板。
</preset_section>
"""


class RecordingLLM(FakeLLM):
    def __init__(self):
        super().__init__()
        self.inputs = []

    async def __call__(self, input_items, turn, run_tool):
        self.inputs.append(copy.deepcopy(input_items))
        async for event in super().__call__(input_items, turn, run_tool):
            yield event


def use_presets(test, files: dict) -> pathlib.Path:
    tmp = tempfile.TemporaryDirectory(prefix="rchat-context-preset-")
    test.addCleanup(tmp.cleanup)
    directory = pathlib.Path(tmp.name)
    for name, text in files.items():
        (directory / f"{name}.md").write_text(text, encoding="utf-8")
    patch = mock.patch.object(core, "PRESET_DIR", directory)
    patch.start()
    test.addCleanup(patch.stop)
    core._CACHE.pop("presets", None)
    test.addCleanup(core._CACHE.pop, "presets", None)
    return directory


class _ContextTestCase(AppTestCase):
    presets: dict = {}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.preset_dir = use_presets(self, self.presets)
        self.rec = RecordingLLM()
        patch = mock.patch.object(server, "stream_body", self.rec)
        patch.start()
        self.addCleanup(patch.stop)


class HeadSnapshotTest(_ContextTestCase):
    presets = {"head": HEAD_PRESET, "other": OTHER_PRESET}

    async def test_head_rendered_once_and_survives_time(self):
        await self.new_session(preset="head")
        await self.turn("/start")
        first = self.rec.inputs[-1]
        self.assertIn("时间戳：", first[0]["content"])

        await self.turn("/chat", {"input": "第二句"})
        second = self.rec.inputs[-1]
        self.assertEqual(second[:len(first)], first, "开头只在会话开始时渲一次")

        state = await self.get_session()
        self.assertIn("head", state)
        self.assertIn("head_key", state)
        self.assertTrue(state["head"][0]["content"].startswith("开场："))

    async def test_opening_input_change_rebuilds_head(self):
        await self.new_session(preset="head")
        await self.turn("/chat", {"input": "第一句"})
        self.assertTrue((await self.get_session())["head"][0]["content"].startswith("开场：第一句"))

        r = await self.client.post("/api/sessions/s1/opening_input", json={"text": "改过的开场"})
        self.assertEqual(r.status_code, 200)
        await self.turn("/chat", {"input": "第二句"})
        self.assertIn("开场：改过的开场", self.rec.inputs[-1][0]["content"])

    async def test_switching_preset_rebuilds_head(self):
        await self.new_session(preset="head")
        await self.turn("/start")
        r = await self.client.post("/api/sessions/s1/preset", json={"preset": "other"})
        self.assertEqual(r.status_code, 200)
        await self.turn("/chat", {"input": "下一句"})
        self.assertIn("另一个开场：", self.rec.inputs[-1][0]["content"])

    async def test_legacy_session_without_head_still_works(self):
        await self.new_session(preset="head")
        key = self.key(None, "s1")
        state = core.load_state(key)
        state.pop("head", None)
        state.pop("head_key", None)
        core.save_state(state)

        await self.turn("/chat", {"input": "第一句"})
        self.assertEqual(self.rec.inputs[-1][0]["role"], "system")
        self.assertIn("head", await self.get_session())


class UserInputContextTest(_ContextTestCase):
    presets = {"tpl": TEMPLATE_PRESET, "plain": PLAIN_PRESET}

    async def test_context_rendered_once_and_replayed_verbatim(self):
        await self.new_session(preset="tpl")
        await self.turn("/start")
        await self.turn("/chat", {"input": "第二句"})
        sent = self.rec.inputs[-1]
        self.assertTrue(sent[-1]["content"].startswith("<q>第二句</q>"))

        history = (await self.get_session())["history"]
        self.assertEqual(history[1]["content"], "第二句", "显示的仍是玩家原文")
        self.assertEqual(history[1]["context"], "<q>第二句</q>", "发送文本渲染一次就落盘")

        await self.turn("/chat", {"input": "第三句"})
        third = self.rec.inputs[-1]
        self.assertEqual(third[:len(sent)], sent, "回放用的就是落盘的 context")

    async def test_regenerate_keeps_stored_context(self):
        await self.new_session(preset="tpl")
        await self.turn("/start")
        await self.turn("/chat", {"input": "第二句"})

        # 改模板：开头会（按文件签名）重渲，但已经落盘的用户块不能被重渲
        changed = TEMPLATE_PRESET.replace("<q>", "<rr>").replace("</q>", "</rr>")
        (self.preset_dir / "tpl.md").write_text(changed, encoding="utf-8")

        await self.turn("/regenerate")
        self.assertTrue(self.rec.inputs[-1][-1]["content"].startswith("<q>第二句</q>"))
        history = (await self.get_session())["history"]
        self.assertEqual(history[1]["context"], "<q>第二句</q>")

    async def test_preset_without_template_has_no_context_field(self):
        await self.new_session(preset="tpl")
        await self.turn("/start")
        await self.turn("/chat", {"input": "第二句"})
        history = (await self.get_session())["history"]
        self.assertIn("context", history[1])

        # 换成没有模板的预设后，新写的块不再带 context，回放仍走原文
        await self.client.post("/api/sessions/s1/preset", json={"preset": "plain"})
        await self.turn("/chat", {"input": "第三句"})
        history = (await self.get_session())["history"]
        self.assertNotIn("context", history[3])
