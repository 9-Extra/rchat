"""shell 探测、命令执行与 {{shell_environment}} 宏的渲染。"""
import copy
import json
import pathlib
import tempfile
import time
import unittest
from unittest import mock

import tests.support  # noqa: F401

from app import core, server, shell
from tests.support import AppTestCase, FakeLLM, make_settings, TEST_CARD, TEST_CONFIG


def env(name="pwsh", version="7.5.2", platform="win32"):
    syntax = "powershell" if name in ("pwsh", "powershell") else name
    return {
        "available": True,
        "platform": platform,
        "name": name,
        "version": version,
        "syntax": syntax,
    }


class ShellDetectionTest(unittest.TestCase):
    def setUp(self):
        shell._reset_cache()
        self.addCleanup(shell._reset_cache)

    def test_auto_candidates_follow_platform_priority(self):
        with (
            mock.patch.object(shell.sys, "platform", "win32"),
            mock.patch.object(shell.shutil, "which", side_effect=lambda n: f"C:/tools/{n}.exe"),
        ):
            self.assertEqual(
                [c["name"] for c in shell._candidates()], ["pwsh", "powershell"]
            )
        with (
            mock.patch.object(shell.sys, "platform", "linux"),
            mock.patch.object(shell.shutil, "which", side_effect=lambda n: f"/bin/{n}"),
        ):
            self.assertEqual([c["name"] for c in shell._candidates()], ["bash", "sh"])

    def test_explicit_path_overrides_platform_candidates(self):
        with mock.patch.object(shell.shutil, "which", return_value="/bin/bash"):
            candidates = shell._candidates("bash")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["path"], "/bin/bash")
        self.assertEqual(candidates[0]["syntax"], "bash")

    def test_describe_is_stable_and_escaped(self):
        info = env(name='pwsh"x', version='7<5')
        with mock.patch.object(shell, "current_public", return_value=info):
            first = shell.describe(cwd='/tmp/card"x')
            self.assertEqual(first, shell.describe(cwd='/tmp/card"x'))
        self.assertIn('name="pwsh&quot;x"', first)
        self.assertIn('version="7&lt;5"', first)
        self.assertIn('available="true"', first)
        self.assertIn('cwd="/tmp/card&quot;x"', first)

    def test_describe_marks_unavailable_shell(self):
        info = {"available": False, "platform": "linux", "name": "", "version": "", "syntax": ""}
        with mock.patch.object(shell, "current_public", return_value=info):
            text = shell.describe(cwd="/tmp/card")
        self.assertIn('available="false"', text)
        self.assertIn('cwd="/tmp/card"', text)
        self.assertNotIn("name=", text)

    def test_executable_change_triggers_reprobe(self):
        tmp = tempfile.TemporaryDirectory(prefix="rchat-shell-probe-")
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name) / "bash"
        path.write_text("a", encoding="utf-8")
        candidate = shell._candidate("bash", str(path), "bash")
        first = {**env("bash", "5.2", "linux"), "path": str(path)}
        second = {**env("bash", "5.3", "linux"), "path": str(path)}
        with (
            mock.patch.object(shell, "_candidates", return_value=[candidate]),
            mock.patch.object(shell, "_probe", side_effect=[first, second]) as probe,
        ):
            self.assertEqual(shell.current_public()["version"], "5.2")
            self.assertEqual(shell.current_public()["version"], "5.2")
            self.assertEqual(probe.call_count, 1)
            path.write_text("changed", encoding="utf-8")
            self.assertEqual(shell.current_public()["version"], "5.3")
            self.assertEqual(probe.call_count, 2)

    def test_settings_accept_and_validate_explicit_path(self):
        settings = make_settings(shell={"path": "  /bin/bash  "})
        self.assertEqual(settings.shell.path, "/bin/bash")
        with self.assertRaises(ValueError):
            make_settings(shell={"path": "  "})


class ShellToolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shell._reset_cache()
        cls.info = shell.current_public()
        if not cls.info["available"]:
            raise unittest.SkipTest("本机没有可用的 shell")

    def command(self, bash, powershell):
        return powershell if self.info["syntax"] == "powershell" else bash

    def test_echo_and_exit_code(self):
        result = shell.run(self.command("echo hi", "[Console]::WriteLine('hi')"))
        self.assertIn("<exit_code>0</exit_code>", result)
        self.assertIn("hi", result)
        # 解释器与工作目录在开头由宏说明一次，结果里不再重述
        self.assertNotIn("<shell>", result)
        self.assertNotIn("<cwd>", result)

    def test_long_output_keeps_head_and_tail(self):
        result = shell.run(self.command(
            "printf 'a%.0s' {1..25000}; printf 'TAIL_END'",
            "[Console]::Write(('a' * 25000) + 'TAIL_END')",
        ))
        self.assertIn("中间已截断", result)
        self.assertIn("TAIL_END", result, "命令结尾的输出不能因为截断丢掉")
        self.assertRegex(result, r"省略 \d+ 字符")

    def test_exit_code_is_reported(self):
        self.assertIn("<exit_code>3</exit_code>", shell.run("exit 3"))

    def test_stdout_before_stderr(self):
        result = shell.run(self.command(
            "echo out; echo err >&2",
            "[Console]::WriteLine('out'); [Console]::Error.WriteLine('err')",
        ))
        self.assertLess(result.index("out"), result.index("err"))

    def test_stdin_is_closed(self):
        started = time.perf_counter()
        result = shell.run(self.command("cat", "[Console]::In.ReadToEnd() | Out-Null"), timeout=2)
        self.assertLess(time.perf_counter() - started, 1.5)
        self.assertIn("<exit_code>0</exit_code>", result)
        self.assertNotIn("超过", result)

    def test_timeout_returns_quickly(self):
        started = time.perf_counter()
        result = shell.run(self.command("sleep 30", "Start-Sleep -Seconds 30"), timeout=1)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 4, f"超时没有及时返回，用了 {elapsed:.1f}s")
        self.assertIn("超过 1s", result)

    def test_timeout_keeps_partial_output(self):
        result = shell.run(self.command(
            "echo before; sleep 30",
            "[Console]::WriteLine('before'); Start-Sleep -Seconds 30",
        ), timeout=1)
        self.assertIn("before", result)
        self.assertIn("超过 1s", result)

    def test_argument_validation(self):
        self.assertIn("timeout 必须是", shell.run("echo hi", timeout=0))
        self.assertIn("timeout 必须是", shell.run("echo hi", timeout="3"))
        self.assertIn("command 不能为空", shell.run("  "))


SHELL_PRESET = """\
---
name: shell-test
tools: [shell]
---
<preset_section role="system">
你是测试主持。
执行环境：{{shell_environment}}
</preset_section>
<preset_section role="user">
<start_scene>{{user_input}}</start_scene>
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


class ShellCallingLLM:
    def __init__(self, command="probe"):
        self.command = command
        self.inputs = []

    async def __call__(self, input_items, turn, run_tool):
        self.inputs.append(copy.deepcopy(input_items))
        arguments = json.dumps({"command": self.command})
        result = await run_tool("shell", arguments)
        yield {"type": "tool", "id": "call_shell", "name": "shell", "arguments": arguments,
               "result": result, "reasoning": ""}
        yield {"type": "round", "round": {
            "reasoning": "",
            "calls": [{"id": "call_shell", "name": "shell", "arguments": arguments,
                       "result": result}],
        }}
        yield {"type": "round", "round": {"reasoning": "", "calls": []}}
        yield {"type": "done", "content": "执行完了。", "reasoning": ""}


class ShellEnvironmentTest(AppTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        tmp = tempfile.TemporaryDirectory(prefix="rchat-shell-preset-")
        self.addCleanup(tmp.cleanup)
        preset_dir = pathlib.Path(tmp.name)
        (preset_dir / "shell.md").write_text(SHELL_PRESET, encoding="utf-8")
        (preset_dir / "shell-ptc.md").write_text(
            SHELL_PRESET.replace("tools: [shell]", "tools: [shell]\nptc: true"), encoding="utf-8"
        )
        patch = mock.patch.object(core, "PRESET_DIR", preset_dir)
        patch.start()
        self.addCleanup(patch.stop)
        core._CACHE.pop("presets", None)
        self.addCleanup(core._CACHE.pop, "presets", None)

        self.environment = env()
        patch = mock.patch.object(
            shell, "current_public", side_effect=lambda *a, **k: copy.deepcopy(self.environment)
        )
        patch.start()
        self.addCleanup(patch.stop)
        self.rec = RecordingLLM()
        patch = mock.patch.object(server, "stream_body", self.rec)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_macro_renders_environment_into_static_prefix(self):
        card_dir = pathlib.Path(core.load_cards()[TEST_CARD]["path"]).parent
        await self.new_session(preset="shell")
        await self.turn("/start")
        first = self.rec.inputs[-1]
        self.assertIn('name="pwsh"', first[0]["content"])
        self.assertIn(f'cwd="{card_dir}"', first[0]["content"])
        self.assertEqual(first[0]["role"], "system")
        history = (await self.get_session())["history"]
        self.assertNotIn("shell_environment", history[0], "环境只从宏来，不往历史块上挂元数据")

        await self.turn("/chat", {"input": "第二句"})
        second = self.rec.inputs[-1]
        self.assertEqual(second[:len(first)], first, "宏没变，前缀必须逐字一致")
        history = (await self.get_session())["history"]
        self.assertNotIn("shell_environment", history[1])
        self.assertEqual(second[-1]["content"], "第二句")

    async def test_environment_change_after_start_keeps_head_frozen(self):
        await self.new_session(preset="shell")
        await self.turn("/start")
        first = self.rec.inputs[-1]
        self.assertIn('name="pwsh"', first[0]["content"])

        # 换了解释器：已开始的会话继续用开头的快照（前缀不动）
        self.environment = env("bash", "5.2.21", "linux")
        await self.turn("/chat", {"input": "第二句"})
        second = self.rec.inputs[-1]
        self.assertEqual(second[:len(first)], first, "开头只在会话开始时渲一次")
        self.assertNotIn('name="bash"', second[0]["content"])

    async def test_macro_is_used_by_responses_api(self):
        self.settings = make_settings(
            endpoints=[{**TEST_CONFIG["endpoints"][0], "api_type": "responses"}]
        )
        await self.new_session(preset="shell")
        await self.turn("/start")
        first = self.rec.inputs[-1][0]
        self.assertEqual(first["role"], "system")
        self.assertIn('name="pwsh"', first["content"][0]["text"])

    def real_probe_command(self):
        info = shell.current_public()
        if not info["available"]:
            self.skipTest("本机没有可用的 shell")
        if info["syntax"] == "powershell":
            return "[Console]::WriteLine('rchat-shell-e2e')"
        return "printf rchat-shell-e2e"

    async def test_direct_dispatch_really_executes_shell(self):
        await self.new_session(preset="shell")
        with mock.patch.object(server, "stream_body", ShellCallingLLM(self.real_probe_command())):
            code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        event = next(e for e in events if e["type"] == "tool")
        self.assertIn("rchat-shell-e2e", event["result"])
        self.assertIn("<exit_code>0</exit_code>", event["result"])

    async def test_ptc_binding_really_executes_shell(self):
        await self.new_session(preset="shell-ptc")
        self.rec.tool_programs = [f"print(shell({self.real_probe_command()!r}))"]
        code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        event = next(e for e in events if e["type"] == "tool")
        self.assertEqual(event["name"], "world_run")
        self.assertIn("rchat-shell-e2e", event["result"])
        self.assertIn("<exit_code>0</exit_code>", event["result"])


if __name__ == "__main__":
    unittest.main()
