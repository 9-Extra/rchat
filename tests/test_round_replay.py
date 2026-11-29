"""回放与线上请求必须逐字一致：「回合」是上下文唯一的形状。

踩过的坑（本文件钉住的就是它们）：
  1. 一轮里多个 function_call 时，历史按「每个调用各存一份思考」落盘，回放逐个挂上去，
     同一段长思考被重复喂回去好几遍；Responses 侧又反过来只回放一份，线上却要求每个
     调用前各有一份（缺了 400）。
  2. 某一轮没给新思考时用上一轮的顶上（`round_reasoning or last_reasoning`），同一份
     请求里那段思考出现两次。
  3. 回放形状和线上发出去的不一样：拆分方式、调用 id、正文位置任一不同，就从这里断开，
     后续整段前缀缓存白丢。

现在的形状：history 的 assistant 块 = rounds（每轮一段思考 + 带结果的调用），线上工具
循环和回放共用 core.append_round。所以「线上最后那次请求」必须是「回放」的逐字前缀。
"""
import copy
import json
import unittest
from unittest import mock

import tests.support
from app import core, server
from tests.support import AppTestCase, FakeLLM, make_turn
from tests.test_stream_tools import (
    USER_ITEM,
    USER_INPUT_ITEM,
    _Collect,
    _Replay,
    _call,
    _chunk,
    _ev,
)

USER = {"role": "user", "content": "看看"}


def _responses_two_calls(reasoning="要查两处。"):
    """一轮 responses 流：一段思考 + 两个 function_call（参数分片 + done 补全）。"""
    return [
        _ev("response.output_item.added", item={"id": "rs_1", "type": "reasoning"}),
        _ev("response.reasoning_text.delta", item_id="rs_1", delta=reasoning),
        _ev("response.output_item.added",
            item={"id": "fc_1", "type": "function_call", "call_id": "c1", "name": "read_file"}),
        _ev("response.output_item.added",
            item={"id": "fc_2", "type": "function_call", "call_id": "c2", "name": "read_file"}),
        _ev("response.function_call_arguments.delta", item_id="fc_1", delta='{"file_path": "a'),
        _ev("response.function_call_arguments.delta", item_id="fc_2", delta='{"file_path": "b'),
        _ev("response.function_call_arguments.delta", item_id="fc_1", delta='.py"}'),
        _ev("response.function_call_arguments.delta", item_id="fc_2", delta='.py"}'),
        _ev("response.output_item.done", item={"id": "fc_1", "arguments": '{"file_path": "a.py"}'}),
        _ev("response.output_item.done", item={"id": "fc_2", "arguments": '{"file_path": "b.py"}'}),
    ]


def _chat_two_calls(reasoning="先看两处。", text=""):
    """一轮 chat_completions 流：一段思考 + 两个完整 tool_call。"""
    chunks = []
    if reasoning:
        chunks.append(_chunk({"reasoning_content": reasoning}))
    if text:
        chunks.append(_chunk({"content": text}))
    chunks += [
        _chunk({"tool_calls": [_call(0, id="call_a", name="read_file", arguments='{"file_path": "a.py"}')]}),
        _chunk({"tool_calls": [_call(1, id="call_b", name="read_file", arguments='{"file_path": "b.py"}')]}),
        _chunk({}, finish_reason="tool_calls"),
    ]
    return chunks


def _chat_reply(text, reasoning=""):
    chunks = []
    if reasoning:
        chunks.append(_chunk({"reasoning_content": reasoning}))
    chunks.append(_chunk({"content": text}, finish_reason="stop"))
    return chunks


class RoundReplayTest(unittest.IsolatedAsyncioTestCase):
    async def _drive(self, api_type, *rounds, input_items=None):
        replay = _Replay(*rounds)
        col = _Collect()
        items = copy.deepcopy(USER_INPUT_ITEM if api_type == "responses" else USER_ITEM) \
            if input_items is None else input_items
        await col.drive(make_turn(api_type), replay, input_items=items)
        return replay, col, items

    @staticmethod
    def _rounds_of(col):
        return [e["round"] for e in col.events if e["type"] == "round"]

    # ---------------- chat_completions ----------------

    async def test_chat_live_request_is_the_replay_prefix(self):
        """线上最后那次请求 == 下一轮回放的开头（逐字），这是前缀缓存的全部前提。"""
        replay, col, items = await self._drive(
            "chat_completions", _chat_two_calls(), _chat_reply("看完了。")
        )
        live = copy.deepcopy(replay.last_request)
        rounds = self._rounds_of(col)
        self.assertEqual([len(r["calls"]) for r in rounds], [2, 0])
        self.assertEqual(rounds[0]["reasoning"], "先看两处。")
        self.assertEqual(rounds[1]["reasoning"], "")

        entry = {"role": "assistant", "content": col.done["content"], "rounds": rounds}
        replayed = core.build_input({"head": []}, [USER, entry], make_turn("chat_completions"))

        self.assertEqual(replayed[:len(live)], live, "回放的前缀必须就是线上那次请求")
        self.assertEqual(len(replayed), len(live) + 1, "只多一条收尾正文")

    async def test_thinking_is_not_repeated_when_a_round_has_none(self):
        """某一轮没给新思考时不许拿上一轮的顶上：同一份请求里那段只该出现一次。"""
        replay, col, _ = await self._drive(
            "chat_completions", _chat_two_calls(), _chat_reply("看完了。")
        )
        live = replay.last_request
        seen = [m.get("reasoning_content") for m in live]
        self.assertEqual(seen.count("先看两处。"), 1, seen)

        rounds = self._rounds_of(col)
        entry = {"role": "assistant", "content": col.done["content"], "rounds": rounds}
        replayed = core.build_input({"head": []}, [USER, entry], make_turn("chat_completions"))
        # 收尾消息带收尾轮自己的思考（这一轮没思考 → 占位），不是上一轮那段
        self.assertEqual(replayed[-1]["content"], "看完了。")
        self.assertEqual(replayed[-1]["reasoning_content"], core.REASONING_PLACEHOLDER)
        self.assertEqual(json.dumps(replayed, ensure_ascii=False).count("先看两处。"), 1)

    async def test_one_round_is_one_assistant_message(self):
        """一轮多个调用只回放一条 assistant（全部 tool_calls），不是每个调用一条。"""
        _, col, _ = await self._drive("chat_completions", _chat_two_calls(), _chat_reply("看完了。"))
        entry = {"role": "assistant", "content": col.done["content"], "rounds": self._rounds_of(col)}
        items = core.build_input({"head": []}, [USER, entry], make_turn("chat_completions"))
        assistants = [m for m in items if m.get("tool_calls")]
        self.assertEqual(len(assistants), 1)
        self.assertEqual([c["id"] for c in assistants[0]["tool_calls"]], ["call_a", "call_b"])
        # 调用 id 是落盘时存下来的，回放必须沿用（线上请求里就是它）
        self.assertEqual(assistants[0]["reasoning_content"], "先看两处。")

    # ---------------- responses ----------------

    async def test_responses_live_request_is_the_replay_prefix(self):
        reply_round = [
            _ev("response.output_item.added", item={"id": "msg_1", "type": "message"}),
            _ev("response.output_text.delta", item_id="msg_1", delta="看完了。"),
        ]
        replay, col, _ = await self._drive(
            "responses", _responses_two_calls(), reply_round
        )
        live = copy.deepcopy(replay.last_request)
        rounds = self._rounds_of(col)
        entry = {"role": "assistant", "content": col.done["content"], "rounds": rounds}
        replayed = core.build_input({"head": []}, [USER, entry], make_turn("responses"))

        self.assertEqual(replayed[:len(live)], live, "回放的前缀必须就是线上那次请求")
        # 每个 function_call 前各有一份 reasoning：第一份真文本，其余占位
        kinds = [i["type"] for i in live]
        self.assertEqual(kinds.count("function_call"), 2)
        self.assertEqual(kinds.count("reasoning"), 2)
        calls = [n for n, k in enumerate(kinds) if k == "function_call"]
        for n in calls:
            self.assertEqual(kinds[n - 1], "reasoning")
        self.assertEqual(live[calls[0] - 1]["content"][0]["text"], "要查两处。")
        self.assertEqual(live[calls[1] - 1]["content"][0]["text"], core.REASONING_PLACEHOLDER)
        self.assertEqual(json.dumps(live, ensure_ascii=False).count("要查两处。"), 1)

    async def test_mid_turn_text_stays_in_its_own_round(self):
        """一轮里先说一句话再调工具：那句话留在这一轮的 assistant 消息上，不搬到收尾。"""
        speech = "我去翻两页。"
        replay, col, _ = await self._drive(
            "chat_completions", _chat_two_calls(text=speech), _chat_reply("看完了。")
        )
        live = replay.last_request
        assistant = next(m for m in live if m.get("tool_calls"))
        self.assertEqual(assistant["content"], speech)

        entry = {"role": "assistant", "content": col.done["content"], "rounds": self._rounds_of(col)}
        replayed = core.build_input({"head": []}, [USER, entry], make_turn("chat_completions"))
        self.assertEqual(replayed[:len(live)], live)
        self.assertEqual(replayed[-1]["content"], "看完了。", "收尾轮只取剩下的那段")
        self.assertEqual(json.dumps(replayed, ensure_ascii=False).count(speech), 1)

    def test_edited_block_is_not_replayed_twice(self):
        """正文被 edit_ai 改过 → 轮内分布不可信：整段算收尾轮，旧的前半段不能再喂一遍。"""
        entry = {
            "role": "assistant",
            "content": "改过的整段正文",
            "rounds": [
                {"reasoning": "想过", "text": "原来的前半段",
                 "calls": [{"id": "c1", "name": "read_file", "arguments": "{}", "result": "A"}]},
                {"reasoning": "", "text": "", "calls": []},
            ],
        }
        msgs = core.build_input({"head": []}, [entry], make_turn("chat_completions"))
        tool_msg = next(m for m in msgs if m.get("tool_calls"))
        self.assertEqual(tool_msg["content"], "")
        self.assertEqual(msgs[-1]["content"], "改过的整段正文")
        self.assertNotIn("原来的前半段", json.dumps(msgs, ensure_ascii=False))

    # ---------------- 选项请求 ----------------

    async def test_options_input_is_strict_continuation(self):
        """选项请求 = 线上正文请求 + 收尾正文 + 指令：正文那一段能整段命中缓存。"""
        replay, col, _ = await self._drive(
            "chat_completions", _chat_two_calls(), _chat_reply("看完了。")
        )
        live = copy.deepcopy(replay.last_request)
        entry = {"role": "assistant", "content": col.done["content"], "rounds": self._rounds_of(col)}
        preset = {"id": "p", "sections": []}
        card = {"id": "c", "setting": "", "user_setting": "", "beginnings": []}
        with (
            mock.patch.object(core, "load_presets", return_value={"p": preset}),
            mock.patch.object(core, "load_cards", return_value={"c": card}),
        ):
            items = core.build_options_input(
                {"preset": "p", "card": "c", "head": []}, [USER], entry,
                make_turn("chat_completions"),
            )
        reply = {"role": "assistant", "content": "看完了。",
                 "reasoning_content": core.REASONING_PLACEHOLDER}
        self.assertEqual(items[:len(live)], live)
        self.assertEqual(items[len(live)], reply)
        self.assertEqual(items[-1], {"role": "user", "content": core.OPTIONS_INSTRUCTION})

    # ---------------- 纯正文块 ----------------

    def test_plain_block_keeps_its_own_reasoning(self):
        """纯正文块没有第二个消费者，思考照旧挂在它自己那条消息上（不算重复）。"""
        entry = {
            "role": "assistant",
            "content": "回复",
            "rounds": [{"reasoning": "想过", "text": "", "calls": []}],
        }
        msgs = core.build_input({"head": []}, [entry], make_turn("chat_completions"))
        self.assertEqual(msgs[-1]["reasoning_content"], "想过")


class TwoCallFake:
    """一轮两个调用（共用一段思考）+ 一个不给新思考的收尾轮。"""

    def __init__(self, reasoning="先翻两页。"):
        self.reasoning = reasoning

    async def __call__(self, input_items, turn, run_tool):
        calls = []
        for path in ("../app/llm.py", "../app/tools.py"):
            args = json.dumps({"file_path": path, "limit": 1})
            result = await run_tool("read_file", args)
            calls.append({"id": f"call_{len(calls)}", "name": "read_file",
                          "arguments": args, "result": result})
            yield {"type": "tool", "id": calls[-1]["id"], "name": "read_file",
                   "arguments": args, "result": result, "reasoning": self.reasoning}
        yield {"type": "round", "round": {"reasoning": self.reasoning, "calls": calls}}
        yield {"type": "content", "delta": "看完了。"}
        yield {"type": "round", "round": {"reasoning": "", "calls": []}}
        yield {"type": "done", "content": "看完了。", "reasoning": self.reasoning}


class RecordingLLM(FakeLLM):
    def __init__(self):
        super().__init__()
        self.inputs = []

    async def __call__(self, input_items, turn, run_tool):
        self.inputs.append(copy.deepcopy(input_items))
        async for event in super().__call__(input_items, turn, run_tool):
            yield event


class PartialRoundTest(unittest.TestCase):
    def test_partial_round_keeps_executed_calls(self):
        """打断/出错时，已执行的调用要补成最后一个回合（世界状态已经按它们提交了）。"""
        calls = [{"id": "c1", "name": "read_file", "arguments": "{}", "result": "x"}]
        rounds: list = []
        tail = server._close_partial_round(rounds, calls, "这一轮的思考")
        self.assertEqual(rounds, [{"reasoning": "这一轮的思考", "text": "", "calls": calls}])
        self.assertEqual(tail, "", "思考已经归到那个回合里，收尾轮不该再挂一次")
        self.assertEqual(server._close_partial_round(rounds, [], "什么也没有"), "什么也没有")


class RoundReplayIntegrationTest(AppTestCase):
    async def test_next_turn_does_not_replay_the_tool_round_thinking_twice(self):
        """真实两轮：第二轮请求里上一轮的思考只出现在它自己那条消息上。"""
        await self.new_session()
        with mock.patch.object(server, "stream_body", TwoCallFake("先翻两页。")):
            code, events = await self.turn("/start")
        self.assertEqual(code, 200)
        entry = (await self.get_session())["history"][0]
        self.assertEqual([len(r["calls"]) for r in entry["rounds"]], [2, 0])
        self.assertNotIn("tool_calls", entry, "落盘的形状只有 rounds")

        rec = RecordingLLM()
        with mock.patch.object(server, "stream_body", rec):
            await self.turn("/chat", {"input": "继续"})
        sent = json.dumps(rec.inputs[-1], ensure_ascii=False)
        self.assertEqual(sent.count("先翻两页。"), 1, "上一轮的思考被重复喂回去了")
        tool_msgs = [m for m in rec.inputs[-1] if m.get("tool_calls")]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["reasoning_content"], "先翻两页。")


if __name__ == "__main__":
    unittest.main()
