"""预设/角色卡解析、session 存储、上下文拼装。"""
import datetime
import json
import math
import os
import random
import re
import shutil
import secrets
import threading
import time
import uuid
from pathlib import Path

import yaml

from app import config, shell
from app.config import EFFORT_LEVELS, ROOT, Settings, TurnConfig

PRESET_DIR = ROOT / "preset"
GAMES_DIR = ROOT / "games"
SESSIONS_DIR = ROOT / "sessions"

# 内置选项生成器：当前角色卡与预设都没有 <preset_options> 时使用，也是选择列表的兜底项。
# 自定义块整段替换它（见 options_instruction），所以这里同时是格式规范的参考实现。
# 必须与正文请求共用同一份 config，保证缓存命中。
OPTIONS_INSTRUCTION = """\
<system>
为玩家提供接下来的剧情推进选项。不要续写正文或者调用任何工具。
需给出4条有趣的选项，一条延续当前场景，其它导向不同故事发展方向的、有创造力，支持出乎意料的展开。
每条选项一句话、不透露玩家角色未知的信息。
只输出选项本身，一行一条，每行以「-」开头：
- 选项一
- 选项二
除这些选项行以外不要输出任何文字：不要前言与说明、不要额外建议。
没有合适的选项时输出一个字：无
</system>
"""


# 上下文压缩（/compact）的指令：作为最后一条 user 消息追加在完整历史之后，让模型把此前
# 全部内容压成一份前情摘要。与选项指令同构——都是「正文之后的又一次请求」，共用同一份
# TurnConfig 与同一个输入前缀，所以压缩本身几乎只付输出的钱。
# 摘要是要写回 history、以后每轮都发回去的正文，所以格式要求写死在这里而不是交给预设：
# 代码只认三类预设标记，多一类就是协议变更，不值得为它开个口子。
COMPACT_INSTRUCTION = """\
<system>
把以上全部对话压缩成一份前情摘要，作为在新上下文中继续故事的前情依据。要求：
1. 上帝视角总结玩家的历史交互：大致的时间线、已经发生的关键事件与后果、NPC及其关系与态度、
   尚未解决的线索与承诺、当前场景与时间地点等等对接下来的故事发展重要的信息。
2. 最开始的世界观和人设是永远完整可见的，不需要写入摘要。只写在故事发展中发生变化和增加的新信息。
3. state和world_run内定义的函数会保留并且由系统在摘要之后自动附上，因此也不用写。
4. 新会话中只有当前摘要可见，如果本次会话已经以一份旧摘要开头，则需要筛选必要信息整合到当前摘要中。
5. 直接输出摘要正文：不要标题/前言，不要调用任何工具。
</system>
"""


# api_type 无关的基础工具定义（只含 name/description/parameters）

_WORLD_RUN_TOOL_DEF = {
    "name": "world_run",
    "description": (
        "你的计算器兼笔记本，在持久的 Python 环境中执行代码。对叙事正文没有直接影响，自主决定如何使用，也可以完全不使用。"
        "跨调用保留：全局对象 state: dict、顶层 def 函数、全大写全局变量（常量）三者自动持久化，跨 turn 不丢失。state只记当前状态，避免无限增长的日志。无效信息堆积时积极清理。"
        "约定：会变的游戏数据放进 state；固定不变的常量表/魔法数字用全大写变量定义（如 TIERS = [...]、MAX_HP = 100）。可复用的流程用顶层 def 函数定义（函数内部的 def 是局部的，调用结束即消失）。"
        "随机性：口头编的随机数随机性很糟糕，应该使用代码生成随机数。"
        "字符串写法：双引号嵌套需要多层转义、极易出错。含引号的文本一律用单引号或三引号的 Python 字符串包裹，让双引号原样出现在字符串里。"
        "读取值：每回合state的变化部分会自动返回，如需获取其他信息，print(...值) 以追加到当次日志返回。"
        "自动钩子：如果你定义了 normalize() 函数，每次代码成功执行后框架会自动调用它一次，可用于阈值提醒（函数里 print 即提醒）、派生量自动更新。注意 normalize 之外的 print 返回 normalize 执行前的值，normalize 执行后的结果会在 state diff 中自动返回。"
        "每次执行返回：日志、state 的变化 diff、代码错误（如有）。代码出错时状态会自动回滚。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "program": {
                "type": "string",
                "description": "要执行的 Python 代码。读取/修改 state，或在顶层定义函数供后续调用使用",
            },
            "dry": {
                "type": "boolean",
                "description": "试运行：照常执行并返回完整结果（含 normalize 效果与 state diff），但不提交任何变化（state、函数定义全部还原）。",
            },
        },
        "required": ["program"],
    },
}

_READ_FILE_TOOL_DEF = {
    "name": "read_file",
    "description": (
        "读取一个 UTF-8 文本文件并返回其内容。"
        "大文件可用 offset/limit 分页继续读取（分页信息在返回末尾）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "要读取的文件路径（相对角色卡所在目录，或绝对路径）。",
            },
            "offset": {"type": "number", "description": "起始行号（1 起），默认 1。"},
            "limit": {"type": "number", "description": "最多返回行数，默认 2000，最大 2000。"},
        },
        "required": ["file_path"],
    },
}

_WRITE_FILE_TOOL_DEF = {
    "name": "write_file",
    "description": (
        "写一个 UTF-8 文本文件并返回写入结果。"
        "默认整篇覆盖（文件不存在就新建，父目录自动创建），mode=\"append\" 时追加到末尾（换行统一为 LF）。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "要写的文件路径（相对角色卡所在目录，或绝对路径）。"},
            "content": {"type": "string", "description": "文件内容（整篇，或 mode=append 时要追加的部分）。"},
            "mode": {
                "type": "string",
                "enum": ["overwrite", "append"],
                "description": "overwrite=整篇覆盖（默认），append=追加到末尾。",
            },
        },
        "required": ["file_path", "content"],
    },
}

_EDIT_FILE_TOOL_DEF = {
    "name": "edit_file",
    "description": (
        "把文件里的一段文本精确替换成另一段（比整篇重写安全，不会动到其它部分）。"
        "old_string 必须与文件内容逐字一致（含缩进与空行），且默认必须唯一，"
        "不唯一时报错并要求给出更长的上下文；replace_all=true 时替换全部匹配。"
        "不确定文件当前内容时先用 read_file 看一眼。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "要修改的文件路径（相对角色卡所在目录，或绝对路径）。"},
            "old_string": {"type": "string", "description": "要被替换掉的原文，必须与文件内容逐字一致。"},
            "new_string": {"type": "string", "description": "替换成的新文本。"},
            "replace_all": {
                "type": "boolean",
                "description": "old_string 出现多次时是否全部替换（默认 false，此时要求唯一）。",
            },
        },
        "required": ["file_path", "old_string", "new_string"],
    },
}

_SHELL_TOOL_DEF = {
    "name": "shell",
    "description": (
        "执行一段 shell 命令，返回退出码与合并后的输出（stdout 在前、stderr 在后）。"
        "解释器、版本与语法由具体的系统环境决定。"
        "命令有超时上限（默认 60 秒，最多 600 秒），超时会被终止。不要用它跑需要交互输入的命令。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "要执行的 shell 命令。"},
            "timeout": {"type": "number", "description": "超时秒数，默认 60，最大 600。"},
        },
        "required": ["command"],
    },
}

_WEB_SEARCH_TOOL_DEF = {
    "name": "web_search",
    "description": (
        "联网搜索网页，返回标题、链接、摘要与发布时间等结果，用于获取实时信息"
        "（新闻、版本、价格、事实核查）。一般先用默认参数看摘要，需要正文时再 need_content=True 或用 "
        "web_fetch 抓具体那一页。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索词（1~128 字符），支持 site:/-site:/-关键词/\"精确短语\"/lang:zh,en/after:2025-01-01/before:2026 等搜索语法。"},
            "count": {"type": "number", "description": "返回条数，1~50。"}, # 默认是 config.yaml 的 web_tools.count
            "need_content": {"type": "boolean", "description": "是否一并返回网页正文（默认 false，只给摘要，省上下文）。"},
            "ori_question": {"type": "string", "description": "触发这次搜索的用户原始问题（1~128 字符），有助于理解搜索意图。"},
        },
        "required": ["query"],
    },
}

_WEB_FETCH_TOOL_DEF = {
    "name": "web_fetch",
    "description": (
        "抓取单个网页并以 Markdown 文本返回正文。"
        "最相关的那一页，不要凭猜测拼 URL。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要抓取的网页地址（http/https，含主机名且不能携带用户名或密码）。"},
        },
        "required": ["url"],
    },
}

# 可以直接调用的工具（选项不是工具：正文落盘后由独立请求生成）
TOOL_NAMES = ("world_run", "read_file", "write_file", "edit_file", "shell", "web_search", "web_fetch")
# 预设未声明 tools 字段时的默认工具集
DEFAULT_TOOLS = ("world_run", "read_file")
_TOOL_DEFS = {
    "world_run": _WORLD_RUN_TOOL_DEF,
    "read_file": _READ_FILE_TOOL_DEF,
    "write_file": _WRITE_FILE_TOOL_DEF,
    "edit_file": _EDIT_FILE_TOOL_DEF,
    "shell": _SHELL_TOOL_DEF,
    "web_search": _WEB_SEARCH_TOOL_DEF,
    "web_fetch": _WEB_FETCH_TOOL_DEF,
}


def preset_tools(preset: dict) -> tuple:
    """解析预设启用的工具，返回 (直接工具名单, world_run 内的绑定名)。

    白名单语义：tools 列什么就只有什么（顺序即 schema 顺序），未声明时用 DEFAULT_TOOLS。
    PTC 模式的 schema 只能有 world_run（它是该模式的唯一直接工具），tools 列表决定它程序
    内可用的绑定函数。
    """
    raw = preset.get("tools")
    if raw is None:
        names = list(DEFAULT_TOOLS)
    else:
        if not isinstance(raw, list):
            raise ValueError(f"预设 {preset.get('id')} 的 tools 必须是工具名列表: {raw!r}")
        names = []
        for n in raw:
            if n not in TOOL_NAMES:
                raise ValueError(
                    f"预设 {preset.get('id')} 的 tools 含未知工具 {n!r}（可选: {', '.join(TOOL_NAMES)}）"
                )
            if n not in names:
                names.append(n)
    bindings = [n for n in names if n != "world_run"]
    if preset.get("ptc"):
        return ["world_run"], bindings
    return names, bindings


def session_tools(state: dict) -> tuple:
    """按会话预设解析 (直接工具名单, 绑定名)。预设不存在时 KeyError（交由调用方处理）。"""
    return preset_tools(load_presets()[state["preset"]])


def _world_run_ptc_def(bindings: list) -> dict:
    """PTC 模式 world_run 的 schema（唯一直接工具）：描述里的绑定清单按启用情况生成。"""
    sigs = {
        "read_file": "read_file(file_path, ...)",
        "write_file": "write_file(file_path, content, ...)",
        "edit_file": "edit_file(file_path, old_string, new_string, ...)",
        "shell": "shell(command, timeout, ...)",
        "web_search": "web_search(query, ...)",
        "web_fetch": "web_fetch(url)",
    }
    named = [sigs[n] for n in bindings if n in sigs]
    joined = ("、".join(named[:-1]) + " 与 " + named[-1]) if len(named) > 1 else (named[0] if named else "")
    reserved = "、".join(["state", "print", *bindings])
    bind_line = f"{joined} 是代码内的绑定函数，直接在程序里调用。" if joined else ""
    return {
        "name": "world_run",
        "description": (
            "唯一能直接调用的工具：在持久的 Python 环境中执行一段代码。调用任何其它工具名都会失败。"
            + bind_line +
            "只有你 print 的内容会作为执行结果返回给你（用户看不到 print 输出），正文必须作为普通文本输出。"
            "跨调用保留：全局对象 state、顶层 def 函数、全大写全局变量（常量）三者自动持久化，跨 turn 不丢失"
            f"（{reserved} 是内置绑定名，同名定义不会被保留）。"
            "原子执行：代码出错时自动回滚到执行前（state、函数、常量全部还原），不会留下半更新的状态。"
            "自动钩子：如果你定义了 normalize() 函数，每次代码成功执行后、生成 state diff 之前框架会自动调用它一次；"
            "normalize 出错只回滚它自己的改动并记录，不影响本次代码的成果。"
            "每次执行返回：日志、state 的变化 diff、normalize 错误（如有）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "program": {
                    "type": "string",
                    "description": "要执行的 Python 代码。读取/修改 state，或在顶层定义函数供后续调用使用",
                },
                "description": {
                    "type": "string",
                    "description": "这段程序在做什么的简短摘要（5-10 词，展示在界面上）",
                },
                "dry": {
                    "type": "boolean",
                    "description": "试运行：照常执行并返回完整结果（含 normalize 效果与 state diff），但不提交任何变化（state、函数定义全部还原）。",
                },
            },
            "required": ["program"],
        },
    }


def _to_responses_format(tool: dict) -> dict:
    """把基础定义转为 Responses API 工具格式。"""
    return {"type": "function", **tool}


def _to_chat_completions_format(tool: dict) -> dict:
    """把基础定义转为 Chat Completions API 工具格式。"""
    return {"type": "function", "function": tool}


def get_tools(api_type: str, ptc: bool, direct: list, bindings: list) -> list:
    """按 api_type 返回工具 schema（顺序同预设白名单；白名单为空时返回空列表）。

    ptc 模式的 schema 只含 world_run（该模式的唯一直接工具，bindings 决定它程序内的绑定）；
    普通模式是白名单里的直接工具。
    """
    if ptc:
        base = [_world_run_ptc_def(bindings)]
    else:
        base = [_TOOL_DEFS[n] for n in direct]
    if api_type == "chat_completions":
        return [_to_chat_completions_format(t) for t in base]
    return [_to_responses_format(t) for t in base]


SECTION_RE = re.compile(
    r'<preset_section\s+role="(system|user|assistant)"\s*>(.*?)</preset_section>', re.S
)
USER_INPUT_RE = re.compile(r"<preset_user_input>(.*?)</preset_user_input>", re.S)
# 选项生成器块：正文落盘后追加到请求末尾的 user 消息。它不进入正文上下文。
# 预设与角色卡都可以定义多个，每个必须带 name；输出格式是解析器固定协议。
OPTIONS_RE = re.compile(r"<preset_options\b([^>]*)>(.*?)</preset_options>", re.S)
OPTIONS_NAME_RE = re.compile(r'(?:^|\s)name\s*=\s*"([^"]*)"')
SETTING_RE = re.compile(r"<game_setting>(.*?)</game_setting>", re.S)
USER_SETTING_RE = re.compile(r"<user_setting>(.*?)</user_setting>", re.S)
BEGINNING_RE = re.compile(r"<game_beginning>(.*?)</game_beginning>", re.S)
# 宏: {{表达式}}。所有预设文本统一按 Python 表达式求值
MACRO_RE = re.compile(r"\{\{(.*?)\}\}")
# 宏求值环境中预置的模块;另有上下文变量 game_setting / user_setting (固定宏)
# 和 user_input(开场输入;preset_user_input 块里则是本次输入)
MACRO_MODULES = {"random": random, "time": time, "math": math, "datetime": datetime}


def render_template(text: str, env: dict) -> str:
    """把 text 中的 {{表达式}} 逐个 eval 求值并替换为结果的 str。

    严格模式: 未知变量或执行出错直接抛 ValueError,不做静默兜底。
    预设是本机可信文件,eval 保留完整 builtins,不构成安全边界。
    """
    def repl(m: re.Match) -> str:
        expr = m.group(1).strip()
        # 允许空表达式和"注释"
        if len(expr) == 0 or expr[0] == "#":
            return ""
        try:
            return str(eval(expr, dict(env)))
        except Exception as e:
            raise ValueError(f"预设宏执行失败 {expr!r}: {e}")
    return MACRO_RE.sub(repl, text)


def _preset_env(state: dict, preset: dict, card: dict) -> dict:
    """预设正文与 <preset_options> 共用的宏求值环境。

    user_input 是**开场输入**，也就是玩家在会话开始前发的那句话（state["opening_input"]，
    没发过就是空串）。它每轮都一样，所以放进 section 不会破坏前缀缓存。逐轮输入的同名
    变量由 <preset_user_input> 模板自己覆盖（见 build_input）。

    角色卡里的 `<game_beginning>` 只是前端「选择开局」候选，不再有同名宏：开局通过
    `user_input` 进入上下文。

    `shell_environment` 是解释器 + 工作目录的单行快照（见 shell.describe）。它每次渲染都
    重新取值，所以在正常使用中逐字稳定；会话中途换解释器会让它变（UB，会破坏前缀缓存）。
    """
    return {
        **MACRO_MODULES,
        "game_setting": card["setting"],
        "user_setting": card["user_setting"],
        "user_input": state.get("opening_input", ""),
        # shell 环境：解释器 + 工作目录，只在这里取一次并渲染成文本。预设把它写进开头的
        # section 即可，不跟踪后续变化（会话中途换解释器 = UB，见 app/shell.py）。
        "shell_environment": shell.describe(
            load_settings().shell.path,
            str(Path(card["path"]).parent) if card.get("path") else str(ROOT),
        ),
    }


OPTIONS_SOURCE_LABELS = {"card": "角色卡", "preset": "预设", "builtin": "内置"}


def parse_options_generators(body: str, owner: str) -> list[dict]:
    """解析一个预设/角色卡文件里的全部 <preset_options> 块。

    每个块必须带非空且唯一的 name（`<preset_options name="...">`）。缺失或重名都是
    作者错误，直接抛 ValueError，不做静默兜底——否则前端按 id 选择时无法确定是哪一块。
    """
    generators = []
    names = set()
    for match in OPTIONS_RE.finditer(body):
        attrs, text = match.group(1), match.group(2).strip()
        name_match = OPTIONS_NAME_RE.search(attrs)
        if name_match is None or not name_match.group(1).strip():
            raise ValueError(
                f'{owner} 的 <preset_options> 缺少或为空的 name 属性'
                '（必须写成 <preset_options name="...">）'
            )
        name = name_match.group(1).strip()
        if name in names:
            raise ValueError(f"{owner} 的 <preset_options> name 重复: {name}")
        names.add(name)
        generators.append({"name": name, "text": text})
    return generators


def option_generators(preset: dict, card: dict) -> list[dict]:
    """当前角色卡与预设可用的选项生成器，按默认优先级排列。

    顺序即默认选择：角色卡 > 预设 > 内置。每项带稳定 id（`card:<name>` /
    `preset:<name>` / `builtin`）、来源与原始块文本。
    """
    generators = []
    for entry in card.get("options_generators", []):
        generators.append({
            "id": f"card:{entry['name']}",
            "source": "card",
            "name": entry["name"],
            "text": entry["text"],
        })
    for entry in preset.get("options_generators", []):
        generators.append({
            "id": f"preset:{entry['name']}",
            "source": "preset",
            "name": entry["name"],
            "text": entry["text"],
        })
    generators.append({
        "id": "builtin",
        "source": "builtin",
        "name": "内置",
        "text": OPTIONS_INSTRUCTION,
    })
    return generators


def list_option_generators(state: dict) -> list[dict]:
    """会话当前可选的选项生成器列表（只读）。

    卡/预设文件被删掉时仍返回内置项：会话快照（GET）不该因为选项列表而 500；
    真正生成时若环境缺失，会在更早的 build_turn / 开头渲染处报错。
    """
    preset = load_presets().get(state.get("preset"), {})
    card = load_cards().get(state.get("card"), {})
    return option_generators(preset, card)


def resolve_option_generator(state: dict) -> dict:
    """会话实际生效的生成器：选中的那一项，id 失效时回退到默认项（列表第一项）。"""
    generators = list_option_generators(state)
    wanted = state.get("options_generator")
    for generator in generators:
        if generator["id"] == wanted:
            return generator
    return generators[0]


def option_generator_label(generator: dict) -> str:
    """前端展示用名称，如「角色卡 · 简洁」「内置」。"""
    if generator["source"] == "builtin":
        return "内置"
    return f"{OPTIONS_SOURCE_LABELS[generator['source']]} · {generator['name']}"


def _options_owner(state: dict, generator: dict) -> str:
    if generator["source"] == "card":
        return f"角色卡 {state['card']}"
    if generator["source"] == "preset":
        return f"预设 {state['preset']}"
    return "内置"


def options_instruction(state: dict, generator: dict, env: dict) -> str:
    """渲染某个选项生成器的完整指令。

    块为空、宏求值失败都直接抛 ValueError，不静默兜底——选项阶段会把它记成
    options_error，正文照常落盘。输出格式（每行「- 」开头、无合适选项输出「无」）由
    parse_options 固定，作者必须在自己的指令里写清楚。
    """
    raw = generator["text"]
    owner = _options_owner(state, generator)
    label = f'{owner} 的 <preset_options name="{generator["name"]}">'
    if not raw.strip():
        raise ValueError(f"{label} 块为空")
    try:
        text = render_template(raw, env)
    except ValueError as e:
        raise ValueError(f"{label} 渲染失败: {e}") from e
    if not text.strip():
        raise ValueError(f"{label} 渲染后为空")
    return text


def render_option_generator(state: dict, generator: dict) -> str:
    """按当前会话的角色卡/预设宏环境渲染一个生成器；不存在时由调用方负责。"""
    preset = load_presets()[state["preset"]]
    card = load_cards()[state["card"]]
    return options_instruction(state, generator, _preset_env(state, preset, card))


# 文件系统明确不允许的字符（Windows 保留字符 + 控制字符）
INVALID_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows 保留设备名
RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def safe_dir_name(name: str) -> str:
    """把任意 session 名映射为可正常创建的文件夹名。幂等：对结果再次调用结果不变。

    只影响磁盘上的目录名；session 的原始名不做任何修改，保存在 state.json 中。
    """
    safe = INVALID_NAME_RE.sub("_", name).rstrip(". ")
    if not safe:
        safe = "session"
    if safe.split(".")[0].lower() in RESERVED_NAMES:
        safe = "_" + safe
    return safe


# ---------- 会话作用域（多用户） ----------
# 内部「会话键」是 "<用户名>/<会话名>"；本地模式（未启用鉴权）下没有用户名，键就是裸会话名，
# 行为与改造前完全一致。作用域只体现在磁盘路径与进程内字典的 key 上：API 路径始终只暴露
# 裸会话名（当前用户从 cookie 取），这样前端 URL 不用变，也避开 %2F 被路由解码成 / 的坑。


def session_key(user: str | None, name: str) -> str:
    """把用户名与会话名拼成内部会话键。user 为空（本地模式）时就是裸名。"""
    return f"{user}/{name}" if user else name


def split_scope(key: str) -> tuple:
    """把会话键拆成 (用户名, 会话名)；裸名（本地模式）的用户名为 None。"""
    if "/" in key:
        user, name = key.split("/", 1)
        return user, name
    return None, key


def bare_session_name(name: str) -> str:
    """把任意来源（角色卡 id、用户手输）的名字变成合法的「裸会话名」。

    内部会话键是 "<用户名>/<会话名>"，裸名里混进 "/" 会被 split_scope 当成作用域前缀：
    本地模式下会话落进 sessions/<前半截>/，前端拿裸 id 去 GET 就找不到它（创建目录与
    访问目录错位）。角色卡 id 是相对路径，games/<世界包>/<角色卡>.md 天生带 "/"。
    """
    return name.replace("/", "-")


# 解析结果缓存：值为 (文件签名, 解析结果)。签名 = 各文件的 (路径, mtime_ns, 大小)，
# 文件新增/删除/改动都会变，因此改完预设/角色卡/配置无需重启。
_CACHE: dict = {}


def _file_signature(paths) -> tuple:
    sig = []
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        sig.append((str(p), st.st_mtime_ns, st.st_size))
    return tuple(sig)


# 同一文件的写入串行化。FastAPI 的同步端点跑在工作线程池里，所以「同一个文件被两个
# 线程同时写」是真会发生的（典型：两个人同时登录写 auth_sessions.json）。
# 实测 40 线程 × 25 次并发写同一文件（临时名只带 pid 的旧实现）：
#   Linux  → 每 1000 次约 39 次 FileNotFoundError（后写者把临时文件搬走了，先写者 os.replace 找不到它）
#   Windows→ 每 1000 次约 39 次 PermissionError/WinError 32（同一个临时文件被占用）
# 两者都会让一次落盘直接失败（在应用里就是那一轮 history 没保存）。锁按路径分，
# 不同会话互不阻塞；跨进程仍由「写临时文件 + os.replace」保证。
_WRITE_LOCKS: dict = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _write_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = _WRITE_LOCKS[key] = threading.Lock()
        return lock


def _atomic_write_text(path: Path, text: str) -> None:
    """先写同目录临时文件再 os.replace 顶替：崩溃/并发读不会看到半截文件。

    临时名带 pid + 线程 id + 随机后缀（不能只用 pid：同进程多线程会撞名），
    同进程内同一路径再加一把锁串行化。
    """
    with _write_lock(path):
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        )
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
        except BaseException:
            # 写失败/被打断时别把临时文件留在会话目录里
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """二进制版的 _atomic_write_text（图片快照用）。同样是临时名 + os.replace + 进程内锁。"""
    with _write_lock(path):
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        )
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _split_frontmatter(text: str):
    if text.startswith("---"):
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
        if m:
            return (yaml.safe_load(m.group(1)) or {}), text[m.end():]
    return {}, text


def _preset_paths() -> list:
    return sorted(PRESET_DIR.glob("*.md"))


def _card_paths() -> list:
    # id 用相对路径（去 .md），天然唯一
    return sorted(GAMES_DIR.glob("*.md")) + sorted(GAMES_DIR.glob("*/*.md"))


def preset_signature() -> tuple:
    """预设文件签名；会话开头快照用它判断预设有没有被编辑过。"""
    return _file_signature(_preset_paths())


def cards_signature() -> tuple:
    """角色卡文件签名；同上。"""
    return _file_signature(_card_paths())


def load_presets() -> dict:
    """加载全部预设。解析结果按文件签名缓存（工具循环里每次调用都要读，别每轮重解析）。

    返回顶层浅拷贝：调用方只读，不要改嵌套结构（tools/user_input_template 等）。
    """
    paths = _preset_paths()
    sig = _file_signature(paths)
    hit = _CACHE.get("presets")
    if hit is not None and hit[0] == sig:
        return dict(hit[1])
    presets = {}
    for p in paths:
        meta, body = _split_frontmatter(p.read_text(encoding="utf-8"))
        sections = [
            {"role": m.group(1), "content": m.group(2).strip()}
            for m in SECTION_RE.finditer(body)
        ]
        uim = USER_INPUT_RE.search(body)
        presets[p.stem] = {
            "id": p.stem,
            "name": meta.get("name") or p.stem,
            "description": meta.get("description") or "",
            "sections": sections,
            # PTC 实验模式：schema 只含 world_run，其它工具是代码内绑定
            "ptc": bool(meta.get("ptc")),
            # 启用的工具白名单（frontmatter 的 tools 列表）；缺省/None = world_run + read_file。
            # 合法性在 preset_tools 里校验，非法直接报错（不静默兜底）
            "tools": meta.get("tools"),
            # 用户输入后处理模板,渲染时提供 user_input 变量;缺省 None 表示原样透传
            "user_input_template": uim.group(1).strip() if uim else None,
            # 选项生成器块；不在这里渲染，宏依赖角色卡与会话状态，每次请求时再算。
            "options_generators": parse_options_generators(body, f"预设 {p.stem}"),
        }
    _CACHE["presets"] = (sig, presets)
    return dict(presets)


def load_cards() -> dict:
    """加载全部角色卡。按文件签名缓存，返回顶层浅拷贝（调用方只读）。"""
    paths = _card_paths()
    sig = _file_signature(paths)
    hit = _CACHE.get("cards")
    if hit is not None and hit[0] == sig:
        return dict(hit[1])
    cards = {}
    for p in paths:
        meta, body = _split_frontmatter(p.read_text(encoding="utf-8"))
        m = SETTING_RE.search(body)
        um = USER_SETTING_RE.search(body)
        cid = p.relative_to(GAMES_DIR).with_suffix("").as_posix()
        cards[cid] = {
            "id": cid,
            "name": meta.get("name") or p.stem,
            "description": meta.get("description") or "",
            "path": str(p),
            "setting": m.group(1).strip() if m else "",
            "user_setting": um.group(1).strip() if um else "",
            "beginnings": [b.group(1).strip() for b in BEGINNING_RE.finditer(body)],
            "options_generators": parse_options_generators(body, f"角色卡 {cid}"),
        }
    _CACHE["cards"] = (sig, cards)
    return dict(cards)


def load_settings() -> Settings:
    """config.yaml 的唯一读取入口（薄封装：测试替换这一个点即可，不必碰磁盘）。

    解析与校验都在 app/config.py 里，这里只保证调用方拿到的是不可变的 Settings 快照。
    """
    return config.Settings.load()


# ---------- 联网工具（web_search / web_fetch）----------
# 这两个工具打的是 DeepSeek 的 Search / Fetch 接口（/v1/tools/search、/v1/tools/fetch），
# 与模型端点彼此独立：config.yaml 里单独一段 web_tools 配它们的 api_base / api_key。
# 解析与校验在 app/config.py（Settings.web_tools()，用到才校验）。


# ---------- 多端点与生成参数 ----------

# 端点、web_tools、auth、server 的解析与校验都在 app/config.py 里（默认值也只有那一处）：
# 这里只负责把「会话状态 + 预设」叠到 Settings 上，产出一个 TurnConfig。


def resolve_endpoint_index(state_value, settings: Settings) -> int:
    """解析会话实际使用的端点下标：会话值合法直接用，非法/缺失回退 0。"""
    if isinstance(state_value, int) and not isinstance(state_value, bool) \
            and 0 <= state_value < len(settings.endpoints):
        return state_value
    return 0


def resolve_temperature(state_value, settings: Settings):
    """会话覆盖优先，否则用全局；None = 请求不带该参数。"""
    if isinstance(state_value, (int, float)) and not isinstance(state_value, bool):
        return state_value
    return settings.temperature


def resolve_max_tokens(state_value, settings: Settings):
    if isinstance(state_value, int) and not isinstance(state_value, bool) and state_value >= 1:
        return state_value
    return settings.max_tokens


def build_turn(state: dict) -> TurnConfig:
    """把 Settings + 会话状态 + 预设派生的工具白名单合成一次请求实际生效的配置。

    唯一的构造点：`server` 的三个入口、`build_input`、`llm` 都只认这里产出的 TurnConfig，
    不再各自拼 dict、也不再各自兜默认值（默认值全在 app/config.py）。
    """
    settings = load_settings()
    endpoint = settings.endpoints[resolve_endpoint_index(state.get("endpoint"), settings)]
    preset = load_presets()[state["preset"]]
    direct, bindings = preset_tools(preset)
    return TurnConfig(
        endpoint=endpoint,
        temperature=resolve_temperature(state.get("temperature"), settings),
        max_tokens=resolve_max_tokens(state.get("max_tokens"), settings),
        reasoning_effort=resolve_reasoning_effort(state.get("reasoning_effort"), settings),
        chat_id=state.get("chat_id", ""),
        user_agent=settings.user_agent,
        ptc=bool(preset.get("ptc")),
        tools=tuple(direct),
        bindings=tuple(bindings),
        options_enabled=resolve_options_enabled(state.get("options_enabled"), settings),
        compact_keep_turns=resolve_compact_keep_turns(state.get("compact_keep_turns"), settings),
    )


def resolve_reasoning_effort(state_value, settings: Settings) -> str:
    """解析实际生效的思考强度：会话值合法直接用，否则用全局默认（config 里写错在解析时就报错）。"""
    if state_value in EFFORT_LEVELS:
        return state_value
    return settings.reasoning_effort


def resolve_options_enabled(state_value, settings: Settings) -> bool:
    """解析是否生成选项：会话值合法直接用，否则用全局默认（缺省开启）。"""
    if isinstance(state_value, bool):
        return state_value
    return settings.options_enabled


def resolve_compact_keep_turns(state_value, settings: Settings) -> int:
    """解析压缩时保留的原文轮数：会话值合法直接用，否则用全局默认。

    0 是合法值（全部压成摘要），所以不能用 `state_value or 默认` 这种写法。
    """
    if (
        isinstance(state_value, int)
        and not isinstance(state_value, bool)
        and 0 <= state_value <= config.COMPACT_KEEP_TURNS_MAX
    ):
        return state_value
    return settings.compact_keep_turns


# ---------- session 存储 ----------


_USER_CONFIG_FILENAME = "user_config.json"
_USER_CONFIG_LOCK = threading.RLock()


def _user_config_path(user: str | None) -> Path:
    root = SESSIONS_DIR / safe_dir_name(user) if user else SESSIONS_DIR
    return root / _USER_CONFIG_FILENAME


def load_user_config(user: str | None) -> dict:
    """读用户级默认偏好；文件不存在或内容不是对象时返回空 dict。"""
    with _USER_CONFIG_LOCK:
        path = _user_config_path(user)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def update_user_config(user: str | None, update) -> dict:
    """在同一把进程内锁里完成读-改-原子写，避免同用户跨会话并发改丢字段。"""
    with _USER_CONFIG_LOCK:
        data = load_user_config(user)
        update(data)
        path = _user_config_path(user)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
        return data


def _user_temperatures(prefs: dict) -> dict:
    raw = prefs.get("temperatures")
    return raw if isinstance(raw, dict) else {}


def user_temperature_from(prefs: dict, endpoint: int, settings: Settings):
    value = _user_temperatures(prefs).get(str(endpoint))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 2:
        return value
    return settings.temperature


def _user_default_option_generator(prefs: dict, card_id: str, generators: list[dict]) -> str:
    mapping = prefs.get("options_generators")
    wanted = mapping.get(card_id) if isinstance(mapping, dict) else None
    ids = {g["id"] for g in generators}
    if isinstance(wanted, str) and wanted in ids:
        return wanted
    return generators[0]["id"]


def _session_dir(name: str) -> Path:
    """会话键 -> 目录。带作用域的键落 sessions/<用户名>/<会话名>/，裸名仍落 sessions/<会话名>/。"""
    user, bare = split_scope(name)
    if user is None:
        return SESSIONS_DIR / safe_dir_name(bare)
    return SESSIONS_DIR / safe_dir_name(user) / safe_dir_name(bare)


def list_sessions(user: str | None = None) -> list:
    """会话 state 列表。给了 user 只列该用户的目录；本地模式（user=None）列 sessions/ 根目录。"""
    root = SESSIONS_DIR / safe_dir_name(user) if user else SESSIONS_DIR
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if (d / "state.json").exists():
            out.append(load_state(session_key(user, d.name)))
    return out


def create_session(user: str | None, name: str, preset: str, card: str,
                   save_user_config: bool = True):
    """新建会话并返回 state。user 是归属用户（本地模式 None），name 是裸会话名。

    名字的作用域拼装、归一化与「留空自动命名」都在这儿做：其余端点都按「带作用域的
    会话键」定位已有会话，只有创建这一条路要造名字，格式规则就只在这一个地方维护。

    开局不再在创建时选定：新会话的 opening_input 为空，由玩家在对话区选/改第一句后
    才进入预设。角色卡里的 `<game_beginning>` 只是前端的候选文本。

    save_user_config=False（外部 agent 测试用）时初始值仍读用户配置，但不回写用户配置，
    后续该会话的偏好类端点也只改会话、不写 user_config（见 server._remember_user_config）。
    """
    cards = load_cards()
    presets = load_presets()
    if preset not in presets:
        raise ValueError(f"预设不存在: {preset}")
    if card not in cards:
        raise ValueError(f"角色卡不存在: {card}")
    preset_obj = presets[preset]
    card_obj = cards[card]
    # 裸名里不能有 "/"：会话键用 "/" 分隔用户名与裸会话名（见 bare_session_name），
    # 混进来会被 split_scope 当成作用域前缀，会话落进 sessions/<前半截>/ 后就找不回来了
    bare = bare_session_name(name.strip())
    if not bare:
        # 留空则自动命名：角色卡文件名 + 时间戳（卡 id 是相对路径 games/<世界包>/<卡>.md）
        bare = f"{card_obj['id'].rsplit('/', 1)[-1]}-{time.strftime('%Y%m%d-%H%M%S')}"
    key = session_key(user, bare)
    d = _session_dir(key)
    if d.exists():
        raise ValueError(f"session 已存在: {bare}")
    settings = load_settings()
    prefs = load_user_config(user)
    endpoint = resolve_endpoint_index(prefs.get("endpoint"), settings)
    temperature = user_temperature_from(prefs, endpoint, settings)
    generators = option_generators(preset_obj, card_obj)
    state = {
        # id 是用户作用域内的目录名（前端 URL 用它）；owner 是归属用户（本地模式为 None）
        "id": d.name,
        "name": bare,
        "owner": user,
        "preset": preset,
        "card": card_obj["id"],
        "card_name": card_obj["name"],
        # 玩家的第一句（也是「开局」）。由预设 section 的 {{user_input}} 决定插到哪；
        # 它不进 history（见 server._prepare），所以没写这个宏的预设就当玩家没说过。
        "opening_input": "",
        "created_at": time.time(),
        # 每会话固定的 UUID v4,作为 X-Opencode-Session 请求头发送(opencode-go 风控)
        "chat_id": str(uuid.uuid4()),
        "endpoint": endpoint,
        "temperature": temperature,
        "max_tokens": resolve_max_tokens(prefs.get("max_tokens"), settings),
        "reasoning_effort": resolve_reasoning_effort(prefs.get("reasoning_effort"), settings),
        "options_enabled": resolve_options_enabled(prefs.get("options_enabled"), settings),
        # 该卡手动选过的生成器仍适用于当前预设/卡时优先用，否则回退卡 > 预设 > 内置
        "options_generator": _user_default_option_generator(prefs, card_obj["id"], generators),
    }

    if save_user_config:
        def remember(p: dict) -> None:
            p["preset"] = preset
            p["endpoint"] = endpoint

        update_user_config(user, remember)
    else:
        state["save_user_config"] = False
    d.mkdir(parents=True)
    (d / "history.jsonl").touch()
    save_state(state)
    return state


def fork_session(name: str, index: int, suffix: str = "fork") -> dict:
    """在 index 处分叉：复制会话状态与 history[:index] 为新会话，原会话不动。

    index 只校验范围，不校验块类型 —— 「只能从用户块分支」是面向用户那条路径的约束，
    由 /fork 端点自己检查；内部调用（压缩前留一份完整副本）需要 index == len(history)
    这种任意位置。世界状态由 world.fork 按同一 index 复制（_snapshot_at 会回退到不晚于
    它的最近一条，所以任意位置都取得到对应状态）。
    """
    user, _bare = split_scope(name)
    state = load_state(name)
    history = load_history(name)
    if not 0 <= index <= len(history):
        raise ValueError(f"fork 位置越界: {index}（history 共 {len(history)} 项）")
    base = f"{state['name']}-{suffix}-{time.strftime('%Y%m%d-%H%M%S')}"
    new_name, n = base, 2
    while _session_dir(session_key(user, new_name)).exists():
        new_name, n = f"{base}-{n}", n + 1
    new_state = {
        **state,
        "id": safe_dir_name(new_name),
        "name": new_name,
        "owner": user,
        "created_at": time.time(),
        # fork 是新对话,重新生成 chat_id,不与原会话共用
        "chat_id": str(uuid.uuid4()),
    }
    new_dir = _session_dir(session_key(user, new_name))
    new_dir.mkdir(parents=True)
    # 图片快照按内容寻址、跨轮共享：历史复制过去就得把 assets 一起复制，
    # 否则分支（以及压缩前的 archive）里旧回合的图片会指向空目录。
    src_assets = _session_dir(name) / "assets"
    if src_assets.is_dir():
        shutil.copytree(src_assets, new_dir / "assets", dirs_exist_ok=True)
    save_state(new_state)
    save_history(session_key(user, new_name), history[:index])
    return new_state


def load_state(name: str) -> dict:
    state = json.loads((_session_dir(name) / "state.json").read_text(encoding="utf-8"))
    # owner 一律以读取时的作用域为准：把旧会话（没有 owner 字段）手动挪进 sessions/<用户名>/
    # 后，之后的 save_state 才会写回同一目录；反过来，错位目录（sessions/<包名>/<会话名>/）
    # 被挪到根目录后 owner 也会清成 None，不会又把后面的每一次落盘写回错位目录。
    owner, _bare = split_scope(name)
    if state.get("owner") != owner:
        state["owner"] = owner
    return state


def save_state(state: dict) -> None:
    # 落盘位置由 owner + name 决定（owner 缺失 = 改造前的旧 state，仍按裸名落根目录）
    _atomic_write_text(
        _session_dir(session_key(state.get("owner"), state["name"])) / "state.json",
        json.dumps(state, ensure_ascii=False, indent=2),
    )


# history.jsonl 的解析缓存。解析一份长历史不便宜（实测 2.2 MB / 600 条 ≈ 8.5 ms），
# 而侧栏每 5 秒轮询一次都要为每个会话重算轮数、每轮收尾还要整份读一次；会话多、历史长
# 时这些重复解析是纯浪费。按「文件身份」(mtime_ns, size) 缓存解析结果：所有写入都走
# save_history，写后立即失效，所以应用自己改的 history 不会读到旧值。
#
# 只读路径（count_turns）直接用缓存里那份；load_history 返回浅拷贝（list + 每项 dict），
# 调用方 append / pop / 改顶层键都不会污染缓存——本项目的 history 改动都只动顶层键。
# 新增改 history 的代码必须保持这个约定：别原地改嵌套的 options / rounds 列表，也别绕过
# save_history 直接写文件——那样要等文件时间/长度变化才失效。
_HISTORY_CACHE: dict[Path, tuple[tuple[int, int], list, int]] = {}
_HISTORY_CACHE_GUARD = threading.Lock()
_HISTORY_CACHE_BYTES = 0
# 缓存的文件字节总量上限；超出按插入顺序淘汰最旧的条目（侧栏轮询本来就按目录顺序读，
# 淘汰顺序接近轮转，够用；维护真 LRU 不值）
_HISTORY_CACHE_MAX_BYTES = 32 * 1024 * 1024
# 单份历史超过这个大小就不缓存：别为一个极端长会话把内存吃满，这类会话本来就该压缩
_HISTORY_CACHE_MAX_FILE = 16 * 1024 * 1024


def _drop_history_cache(path: Path) -> None:
    global _HISTORY_CACHE_BYTES
    with _HISTORY_CACHE_GUARD:
        old = _HISTORY_CACHE.pop(path, None)
        if old is not None:
            _HISTORY_CACHE_BYTES -= old[2]


def _history_entries(name: str) -> list:
    """解析缓存里的内部视图，调用方**不得**修改返回的 list 或其中的 dict。"""
    global _HISTORY_CACHE_BYTES
    path = _session_dir(name) / "history.jsonl"
    try:
        st = path.stat()
    except FileNotFoundError:
        # 会话被删/还没落过盘：顺手把缓存里的旧条目清掉，别让它一直占着内存
        _drop_history_cache(path)
        return []
    stamp = (st.st_mtime_ns, st.st_size)
    with _HISTORY_CACHE_GUARD:
        hit = _HISTORY_CACHE.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    entries = [json.loads(line) for line in text.splitlines() if line.strip()]
    if st.st_size > _HISTORY_CACHE_MAX_FILE:
        return entries
    with _HISTORY_CACHE_GUARD:
        old = _HISTORY_CACHE.pop(path, None)
        if old is not None:
            _HISTORY_CACHE_BYTES -= old[2]
        if _HISTORY_CACHE_BYTES + st.st_size > _HISTORY_CACHE_MAX_BYTES:
            # 超预算：从最旧的开始淘汰，直到放得下这份新的
            while _HISTORY_CACHE_BYTES + st.st_size > _HISTORY_CACHE_MAX_BYTES:
                oldest = next(iter(_HISTORY_CACHE), None)
                if oldest is None:
                    break
                _HISTORY_CACHE_BYTES -= _HISTORY_CACHE.pop(oldest)[2]
        _HISTORY_CACHE[path] = (stamp, entries, st.st_size)
        _HISTORY_CACHE_BYTES += st.st_size
    return entries


def load_history(name: str) -> list:
    # 浅拷贝：调用方拿到的是自己的副本，缓存那份始终保持「磁盘上刚解析出来的样子」。
    # dict 里的嵌套值（options / rounds）也是共用的，所以那些列表只能整体替换、不能原地改。
    return [dict(entry) for entry in _history_entries(name)]


def save_history(name: str, history: list) -> None:
    path = _session_dir(name) / "history.jsonl"
    _atomic_write_text(
        path,
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in history),
    )
    # 写后失效：下一次 load_history 重新解析（也因此不需要维护「保存时把新列表塞进缓存」
    # 这条容易和异常分支对不上的路径）。
    _drop_history_cache(path)


def count_turns(name: str) -> int:
    """已运行的轮数 = history 里模型回复（assistant 块）的条数。

    压缩生成的摘要块也是 assistant，但它不是一轮回复，不能算进去。
    """
    return sum(
        1
        for e in _history_entries(name)
        if e.get("role") == "assistant" and not e.get("compacted")
    )


# ---------- 上下文拼装 ----------

def _message_item(role: str, content: str) -> dict:
    """一条消息对应的 Responses message 项。assistant 用 output_text,其余用 input_text。"""
    part_type = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": part_type, "text": content}]}


def _user_text(entry: dict) -> str:
    """用户块实际发送的文本：有 <preset_user_input> 时是渲染并落盘的 context，否则就是原文。"""
    return entry.get("context", entry["content"])


def head_key(state: dict) -> list:
    """开头快照的失效键：这些变了才重渲，其余一律沿用已存的文本。

    故意不含 shell 探测结果：解释器在会话开头取一次，之后换掉按 UB 处理（见 app/shell.py）。
    """
    return [
        state["preset"],
        [list(item) for item in preset_signature()],
        state["card"],
        [list(item) for item in cards_signature()],
        state.get("opening_input", ""),
        load_settings().shell.path,
    ]


def render_head(state: dict) -> list:
    """把预设 section 渲染成 [{role, content}]：这就是会话开头那段上下文。"""
    preset = load_presets()[state["preset"]]
    card = load_cards()[state["card"]]
    env = _preset_env(state, preset, card)
    return [
        {"role": sec["role"], "content": render_template(sec["content"], env)}
        for sec in preset["sections"]
    ]


def ensure_head(state: dict) -> bool:
    """保证 state["head"] 与当前输入一致；返回是否改动了 state（落盘由调用方决定）。

    改预设 / 角色卡 / 开场输入 / 解释器配置才重渲，其余情况直接用存下来的文本：
    宏（含 {{shell_environment}}）只在开头渲染一次，之后不可能再漂移。
    """
    key = head_key(state)
    if state.get("head") is not None and state.get("head_key") == key:
        return False
    state["head"] = render_head(state)
    state["head_key"] = key
    return True


def render_user_context(state: dict, content: str) -> str | None:
    """按预设的 <preset_user_input> 渲染一句用户输入；预设没定义这个块时返回 None。"""
    preset = load_presets()[state["preset"]]
    template = preset.get("user_input_template")
    if template is None:
        return None
    card = load_cards()[state["card"]]
    env = _preset_env(state, preset, card)
    return render_template(template, {**env, "user_input": content})


def apply_user_context(state: dict, entry: dict) -> dict:
    """给用户块补上实际发送的文本（`context`），只在有模板且尚未存过时渲染。

    渲染一次就落盘，之后回放 / 重掷都用存下来的文本——发送 = 存储 = 回放。
    """
    if entry.get("role") == "user" and "context" not in entry:
        rendered = render_user_context(state, entry["content"])
        if rendered is not None:
            entry["context"] = rendered
    return entry


# 空字符串的 reasoning_content 不合法（Responses 的 reasoning_text 也一样），而「这一轮
# 没思考」又必须占一个位置，统一用单空格占位。模型的真实思考绝不复制到第二个调用前。
REASONING_PLACEHOLDER = " "

# 一个「回合」(round) 的形状，history 里 assistant 块的 rounds 就是它的序列：
#   {"reasoning": "这一轮模型产生的思考（可能为空串）",
#    "text": "这一轮模型说的正文（可能为空串）",
#    "calls": [{"id": "调用 id", "name": ..., "arguments": ..., "result": ...}, ...]}
# 最后一个回合一定是收尾轮（calls 为空），它的正文不单独存：整个块的 entry["content"]
# 是各轮正文的拼接，减去前面几轮的 text 就是收尾轮那段（见 _append_entry）。
#
# 为什么按回合存、而不是按调用存：线上工具循环里「一轮 = 一次模型响应」，多个
# function_call 是同时产出的，而 Responses 要求每个调用前各有一份 reasoning_text。
# 只有回合边界能同时表达这两件事；按调用存就只能靠「思考文本相等」猜哪些调用属于同一轮，
# 猜错就会重复回放整段思考（或漏掉必须的那份 reasoning）。


def reply_only_rounds(reasoning: str = "") -> list:
    """只有收尾轮（没有工具调用）的回合序列：纯正文块与摘要块都是这个形状。"""
    return [{"reasoning": reasoning, "text": "", "calls": []}]


def _reasoning_item(text: str) -> dict:
    return {"type": "reasoning", "content": [{"type": "reasoning_text", "text": text}]}


def append_round(input_items: list, api_type: str, rnd: dict, text: str | None = None) -> None:
    """把一回合的助手侧内容连同工具结果追加进请求项。

    线上工具循环（llm）和 history 回放（build_input）共用这一份形状，这是前缀缓存的前提：
    这一轮刚发出去的消息，下一轮从 history 重建时必须逐字相同。Responses 的硬约束是
    「每个 function_call 前各有一份 reasoning_text」（deepseek-flash 缺了直接 400），
    所以真实思考放在第一个调用前，其余调用前一律单空格占位。

    text 默认取回合里那一段（模型在这一轮说的话）；回放时如果整块正文被人改过、轮内
    分布已经不可信，调用方传空串（见 _append_entry）。
    """
    calls = rnd.get("calls") or []
    if not calls:
        return  # 收尾轮只有正文，见 append_reply
    reasoning = rnd.get("reasoning") or ""
    speech = (rnd.get("text") or "") if text is None else text
    if api_type == "chat_completions":
        # 一次模型响应 = 一条 assistant 消息（全部 tool_calls 在它上面）+ 每条结果一条 tool
        # 消息。拆分是必然的，但绝不能给每个调用各复制一份整轮思考。
        input_items.append({
            "role": "assistant",
            "content": speech,
            "reasoning_content": reasoning if reasoning.strip() else REASONING_PLACEHOLDER,
            "tool_calls": [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in calls
            ],
        })
        for c in calls:
            input_items.append({"role": "tool", "tool_call_id": c["id"], "content": c["result"]})
        return
    for i, c in enumerate(calls):
        # 每个调用前一份 reasoning：第一份放真实思考（有的话），其余用占位
        reason = reasoning if i == 0 and reasoning.strip() else REASONING_PLACEHOLDER
        input_items.append(_reasoning_item(reason))
        if i == 0 and speech:
            # 这一轮说的话放在它的第一个调用前（模型真实顺序：先说话，后调工具）
            input_items.append(_message_item("assistant", speech))
        input_items.append({
            "type": "function_call",
            "call_id": c["id"],
            "name": c["name"],
            "arguments": c["arguments"],
        })
        input_items.append({
            "type": "function_call_output",
            "call_id": c["id"],
            "output": c["result"],
        })


def append_reply(input_items: list, api_type: str, content: str, rnd: dict) -> None:
    """追加收尾轮的正文。

    生成时它不会发出去（它就是模型的输出）；只在下一轮从 history 回放时出现，所以它的
    reasoning 用收尾轮自己的那份（没有就占位），不能拿上一轮的思考兜底。
    """
    if not content:
        return
    if api_type == "chat_completions":
        reasoning = rnd.get("reasoning") or ""
        input_items.append({
            "role": "assistant",
            "content": content,
            "reasoning_content": reasoning if reasoning.strip() else REASONING_PLACEHOLDER,
        })
        return
    # Responses 的 reasoning 项只是 function_call 的前置条件，普通正文消息不需要
    input_items.append(_message_item("assistant", content))


def _append_entry(input_items: list, api_type: str, entry: dict) -> None:
    """回放一块 assistant：按回合拼工具轮，最后拼收尾轮的正文。

    轮内正文只在「整块正文仍以它们开头」时才是可信的（edit_ai 改过正文就对不上了）：
    对得上就把各轮的 text 放回各自的回合、剩下的那段当收尾轮；对不上则判整块正文都属
    收尾轮，各轮只回放思考与调用——宁可丢一次轮内排版，也不能把同一段正文喂两遍。
    """
    rounds = entry["rounds"]
    content = entry.get("content") or ""
    middle = "".join(r.get("text") or "" for r in rounds[:-1])
    trusted = content.startswith(middle)
    for rnd in rounds:
        append_round(input_items, api_type, rnd, text=(rnd.get("text") or "") if trusted else "")
    reply = content[len(middle):] if trusted else content
    append_reply(input_items, api_type, reply, rounds[-1] if rounds else {})


def build_input(state: dict, history: list, turn: TurnConfig) -> list:
    """拼装发送给模型的完整输入：state["head"]（会话开头）+ history（按回合回放）。

    这里不再有任何宏渲染：开头的宏在会话开始时渲一次存进 state["head"]，用户输入的
    <preset_user_input> 在块创建时渲一次存进 entry["context"]。所以同一份上下文每次
    拼出来的字节完全一致（前缀缓存友好），也不会因为 random / time / 换解释器而漂移。

    turn 只用来选 api_type，保证「上下文形状」与「请求形状」一致。
    """
    api_type = turn.endpoint.api_type
    head = state.get("head")
    if api_type == "chat_completions":
        items = [{"role": sec["role"], "content": sec["content"]} for sec in head]
    else:
        items = [_message_item(sec["role"], sec["content"]) for sec in head]
    for entry in history:
        if entry["role"] == "assistant":
            _append_entry(items, api_type, entry)
        elif api_type == "chat_completions":
            items.append({"role": "user", "content": _user_text(entry)})
        else:
            items.append(_message_item("user", _user_text(entry)))
    return items


def build_options_input(state: dict, history: list, entry: dict, turn: TurnConfig) -> list:
    """拼装「选项请求」的输入：正文请求的输入 + 本轮的助手回复 + 当前生效的选项指令。

    history 是不含本轮的那段历史，本轮回复就是即将落盘的那一块（content + rounds）。
    直接用它拼，等于让选项请求成为正文请求的严格续写：正文循环最后一次请求的前缀能整段
    命中，每轮只多付末尾那条回复加几十个 token。

    选项指令来自当前生效的选项生成器（角色卡或预设的 <preset_options> 块，缺省内置；
    宏按本会话的角色卡渲染）。它作为最后一条 user 消息追加，所以换生成器只影响末尾、
    不碰前缀。

    必须与正文请求共用同一份 config（同 model / 同 tools / 同 thinking 配置、不加
    response_format），否则前缀整体失配——这是硬约束，不是优化。
    """
    items = list(build_input(state, history + [entry], turn))
    preset = load_presets()[state["preset"]]
    card = load_cards()[state["card"]]
    generator = resolve_option_generator(state)
    instruction = options_instruction(state, generator, _preset_env(state, preset, card))
    if turn.endpoint.api_type == "chat_completions":
        items.append({"role": "user", "content": instruction})
    else:
        items.append(_message_item("user", instruction))
    return items


def compact_cut(history: list, keep_turns: int) -> int:
    """压缩切点：history[:cut] 被摘要替换，history[cut:] 保留原文。

    从末尾往回数到「第 keep_turns 个 assistant 块」之前，切点落在它所属那一轮的 user
    块上——这样插入摘要后仍是 user/assistant 交替，保留部分也从完整的一轮开始。
    keep_turns=0 时 cut == len(history)（全部压缩，历史只剩摘要块）。

    没有可压缩的内容时返回 0，由调用方拒绝（历史太短）。
    """
    seen = 0
    i = len(history) - 1
    while i >= 0:
        if history[i].get("role") == "assistant":
            seen += 1
            if seen > keep_turns:
                break
        i -= 1
    cut = i + 1
    # 正常历史是 user/assistant 严格交替，切点必然落在 user 块上。万一有连续 assistant
    # 块（手工改过 history），往前挪到下一个 user 块，别让保留段以 assistant 开头。
    while 0 < cut < len(history) and history[cut].get("role") != "user":
        cut += 1
    return cut if 0 <= cut <= len(history) else 0


def build_compact_input(state: dict, history: list, turn: TurnConfig, extra: str = "") -> list:
    """拼装压缩请求的输入：完整历史的输入 + 末尾的压缩指令。

    与 build_options_input 同构：history 是完整历史（最后一块必须是 assistant，调用方
    已校验），所以这次请求是上一次正文请求的严格续写，端点侧的前缀缓存能整段命中——
    压缩只付输出的钱，而不是把整段上下文再买一遍。
    """
    items = build_input(state, history, turn)
    instruction = ""
    if extra.strip():
        # 用户的额外要求放在指令**前面**：末尾必须是「直接输出摘要正文」那句，否则模型
        # 容易把补充要求当成新任务去回答
        instruction = f"本次压缩的额外要求（来自玩家，优先满足）：\n{extra.strip()}\n\n"
    instruction += COMPACT_INSTRUCTION
    if turn.endpoint.api_type == "chat_completions":
        items.append({"role": "user", "content": instruction})
    else:
        items.append(_message_item("user", instruction))
    return items


# 选项行：行首是短横线/星号/圆点，或「1.」「2、」「3)」这类编号；后面要有内容。
# 只认这一类行，是为了把模型顺手写的前言、后记、代码围栏、空行全部丢掉——逐行格式没有
# JSON 那种天然的起止边界，边界只能靠行首标记来定（见 <preset_options> / OPTIONS_INSTRUCTION）。
_OPTION_LINE_RE = re.compile(r"^(?:[-*•·]\s*|\d{1,2}\s*[.、)．）]\s*)(.+)$")

# 没有合适选项时的哨兵行：模型偶尔会在「无」后面带个句号
_NO_OPTIONS_RE = re.compile(r"^无[。.！!]*$")


def parse_options(text: str) -> list:
    """从选项请求的回复里解析出选项；一条选项行都找不到时抛 ValueError。

    一行一条（行首带「- 」，见 <preset_options> / OPTIONS_INSTRUCTION），选项原文里的引号、
    括号一律不用转义，也就没有 JSON 那类「引号没转义 / 括号配错」的语法失败面。不在规定格式里的行直接丢弃，
    所以别对它们做宽松兜底——前言、后记一旦被当成选项，就成了页面上的假按钮。
    单独一行「无」表示这轮没有合适选项，返回空列表。
    """
    lines = (text or "").splitlines()
    options = []
    sentinel = False  # 出现过「无」：表示这轮没有合适选项，而不是解析失败
    for line in lines:
        stripped = line.strip()
        if _NO_OPTIONS_RE.match(stripped):
            sentinel = True
            continue
        m = _OPTION_LINE_RE.match(stripped)
        if not m:
            continue
        item = m.group(1).strip()
        if not item:
            continue
        if _NO_OPTIONS_RE.match(item):
            # 模型给哨兵行也加了个前缀，同样表示没有合适选项
            sentinel = True
            continue
        options.append(item)
    if options:
        return options
    if sentinel:
        return []
    raise ValueError("模型输出里没有以「- 」开头的选项行")
