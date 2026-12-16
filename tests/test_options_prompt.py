"""选项生成器：<preset_options> 的解析、选择、渲染与拼装。

不连模型、不碰真 sessions：预设/卡目录指向临时目录，`build_options_input` 用假的
preset/card/config。重点守这些事：

1. 预设与角色卡都能定义多个带 name 的 `<preset_options>`，重名/缺名直接报错；
2. 默认优先级是角色卡 > 预设 > 内置，显式选择失效时回退到默认项；
3. 渲染失败（空块/宏错误）带来源和 name，选项阶段由 server 降级成 options_error；
4. 选项请求末尾追加的是选中生成器的渲染结果。
"""
import pathlib
import tempfile
import unittest
from unittest import mock

import tests.support  # noqa: F401  （把仓库根加进 sys.path）

from app import core


class PresetOptionsInstructionTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rchat-options-")
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.preset_dir = root / "preset"
        self.games_dir = root / "games"
        self.preset_dir.mkdir()
        self.games_dir.mkdir()
        for attr, value in (("PRESET_DIR", self.preset_dir), ("GAMES_DIR", self.games_dir)):
            patch = mock.patch.object(core, attr, value)
            patch.start()
            self.addCleanup(patch.stop)
        for key in ("presets", "cards"):
            core._CACHE.pop(key, None)
            self.addCleanup(core._CACHE.pop, key, None)

    def write_preset(self, stem: str, body: str) -> None:
        (self.preset_dir / f"{stem}.md").write_text(
            f"---\nname: {stem}\n---\n{body}", encoding="utf-8"
        )
        core._CACHE.pop("presets", None)

    def write_card(self, stem: str, body: str) -> None:
        (self.games_dir / f"{stem}.md").write_text(
            f"---\nname: {stem}\n---\n{body}", encoding="utf-8"
        )
        core._CACHE.pop("cards", None)

    def test_load_presets_extracts_named_options_blocks(self):
        self.write_preset(
            "with-options",
            """\
<preset_section role="system">
系统正文
</preset_section>

<preset_options name="简洁">
为 {{user_setting}} 生成选项
- 甲
- 乙
</preset_options>

<preset_options name="详细">
详细指令
</preset_options>
""",
        )
        preset = core.load_presets()["with-options"]
        # 块本身不进入正文 section，正文照旧只有 preset_section 的内容
        self.assertEqual([s["content"] for s in preset["sections"]], ["系统正文"])
        self.assertEqual(
            [g["name"] for g in preset["options_generators"]], ["简洁", "详细"]
        )
        self.assertEqual(
            preset["options_generators"][0]["text"],
            "为 {{user_setting}} 生成选项\n- 甲\n- 乙",
        )

    def test_options_block_requires_name(self):
        self.write_preset(
            "unnamed", "<preset_options>没有名字</preset_options>\n"
        )
        with self.assertRaises(ValueError) as ctx:
            core.load_presets()
        self.assertIn("name", str(ctx.exception))
        self.assertIn("unnamed", str(ctx.exception))

    def test_duplicate_names_raise(self):
        self.write_preset(
            "duplicate",
            """\
<preset_options name="同名">甲</preset_options>
<preset_options name="同名">乙</preset_options>
""",
        )
        with self.assertRaises(ValueError) as ctx:
            core.load_presets()
        self.assertIn("重复", str(ctx.exception))
        self.assertIn("同名", str(ctx.exception))

    def test_load_cards_extracts_options_blocks(self):
        self.write_card(
            "card-with-options",
            """\
<game_setting>世界</game_setting>
<preset_options name="卡内选项">
为 {{user_setting}} 生成选项
</preset_options>
""",
        )
        card = core.load_cards()["card-with-options"]
        self.assertEqual(
            [g["name"] for g in card["options_generators"]], ["卡内选项"]
        )
        self.assertIn("{{user_setting}}", card["options_generators"][0]["text"])

    def test_default_priority_card_then_preset_then_builtin(self):
        preset = {
            "id": "p",
            "options_generators": [{"name": "预设项", "text": "预设"}],
        }
        card = {
            "id": "c",
            "options_generators": [{"name": "卡项", "text": "卡"}],
        }
        self.assertEqual(
            [g["id"] for g in core.option_generators(preset, card)],
            ["card:卡项", "preset:预设项", "builtin"],
        )
        self.assertEqual(
            [g["id"] for g in core.option_generators({}, {})], ["builtin"]
        )

    def test_resolve_falls_back_to_default(self):
        preset = {
            "id": "p",
            "options_generators": [{"name": "预设项", "text": "预设"}],
        }
        card = {
            "id": "c",
            "options_generators": [{"name": "卡项", "text": "卡"}],
        }
        with (
            mock.patch.object(core, "load_presets", return_value={"p": preset}),
            mock.patch.object(core, "load_cards", return_value={"c": card}),
        ):
            state = {"preset": "p", "card": "c", "options_generator": "preset:不存在"}
            self.assertEqual(core.resolve_option_generator(state)["id"], "card:卡项")
            state["options_generator"] = "preset:预设项"
            self.assertEqual(core.resolve_option_generator(state)["id"], "preset:预设项")

    def test_render_option_generator_uses_session_macros(self):
        preset = {
            "id": "p",
            "options_generators": [{"name": "预设项", "text": "为 {{user_setting}} 生成选项"}],
        }
        card = {
            "id": "c",
            "setting": "世界",
            "user_setting": "勇者",
            "beginnings": [],
        }
        state = {"preset": "p", "card": "c", "opening_input": ""}
        with (
            mock.patch.object(core, "load_presets", return_value={"p": preset}),
            mock.patch.object(core, "load_cards", return_value={"c": card}),
        ):
            generator = core.option_generators(preset, card)[0]
            self.assertEqual(
                core.render_option_generator(state, generator),
                "为 勇者 生成选项",
            )

    def test_empty_or_broken_block_names_source_and_generator(self):
        state = {"preset": "p", "card": "c"}
        empty = {"id": "card:空", "source": "card", "name": "空", "text": "  "}
        broken = {"id": "preset:坏", "source": "preset", "name": "坏",
                  "text": "{{不存在的变量}}"}
        with self.assertRaises(ValueError) as ctx:
            core.options_instruction(state, empty, {})
        self.assertIn("角色卡 c", str(ctx.exception))
        self.assertIn('name="空"', str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            core.options_instruction(state, broken, {})
        self.assertIn("预设 p", str(ctx.exception))
        self.assertIn('name="坏"', str(ctx.exception))
        self.assertIn("不存在的变量", str(ctx.exception))

    def test_build_options_input_appends_selected_generator(self):
        """两种 api_type 下，最后一条都是选中生成器渲染出的 user 消息。"""
        preset = {
            "id": "p",
            "sections": [],
            "options_generators": [
                {"name": "甲", "text": "请给甲选项\n- 甲"},
                {"name": "乙", "text": "请给 {{user_setting}} 选项\n- 乙"},
            ],
        }
        card = {"id": "c", "setting": "世界", "user_setting": "勇者", "beginnings": []}
        state = {
            "preset": "p",
            "card": "c",
            "opening_input": "",
            "head": [],
            "options_generator": "preset:乙",
        }
        expected = "请给 勇者 选项\n- 乙"
        reply = {"role": "assistant", "content": "正文",
                 "rounds": [{"reasoning": "思考", "calls": []}]}
        for api_type in ("chat_completions", "responses"):
            with self.subTest(api_type=api_type):
                with (
                    mock.patch.object(core, "load_presets", return_value={"p": preset}),
                    mock.patch.object(core, "load_cards", return_value={"c": card}),
                ):
                    items = core.build_options_input(
                        state, [], reply, tests.support.make_turn(api_type)
                    )
                self.assertEqual(items[-2]["role"], "assistant")
                if api_type == "chat_completions":
                    self.assertEqual(items[-1], {"role": "user", "content": expected})
                else:
                    self.assertEqual(
                        items[-1],
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": expected}],
                        },
                    )

    def test_build_options_input_uses_builtin_when_nothing_defined(self):
        preset = {"id": "p", "sections": []}
        card = {"id": "c", "setting": "世界", "user_setting": "勇者", "beginnings": []}
        state = {"preset": "p", "card": "c", "opening_input": "", "head": []}
        with (
            mock.patch.object(core, "load_presets", return_value={"p": preset}),
            mock.patch.object(core, "load_cards", return_value={"c": card}),
        ):
            items = core.build_options_input(
                state, [],
                {"role": "assistant", "content": "正文",
                 "rounds": [{"reasoning": "思考", "calls": []}]},
                tests.support.make_turn("chat_completions"),
            )
        self.assertEqual(items[-1], {"role": "user", "content": core.OPTIONS_INSTRUCTION})


if __name__ == "__main__":
    unittest.main()
