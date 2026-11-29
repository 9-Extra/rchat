"""world_run 的持久 Python 执行环境（移植自 AIRP 预设的 node:vm 版）。

每个会话一个 exec 命名空间：预置全局对象 state（dict）与 print，以及工具绑定
（read_file/write_file/edit_file/shell，启用哪些由会话预设 frontmatter 的 tools 白名单
决定，见 core.preset_tools，工具结果进当次日志）。绑定是命名空间内的普通函数，不是工具；
预设可在会话中途切换，启用的工具集变化时按 _reconcile_bindings 原地重建命名空间。
持久化到 sessions/<name>/world/：
- state.json   当前 state（JSON）
- lib.py       模型定义的顶层函数与全大写常量源码（重放恢复）
- snapshots.json  按历史长度存档的 {state, lib} 快照，会话回滚/重生成时
  状态跟着回到对应位置（server 在截断 history 后调用 sync）。只有改动过
  world 的轮次结束时会记一条，所以取状态时按 _snapshot_at 回退到不晚于
  目标长度的最近快照，早于所有快照（世界状态还没建立）则是空状态。

语义（与原 JS 版对齐）：
- 原子执行：代码出错自动回滚（state、本次新增/覆盖的函数与常量），不留半更新；
- dry=True 试运行：返回完整结果但一切变化不生效；
- 约定式整理：定义了全局函数 normalize() 时，每次成功执行后、生成 diff 前
  自动调用一次；normalize 出错只回滚它自己的改动；
- 每次返回 state 的变化 diff；查看具体值用 print(...)。
- 无超时保护：预设可信，假设模型不会写出死循环。
"""
import ast
import copy
import json
import logging
import re
from pathlib import Path

from app.core import _atomic_write_text, _session_dir, load_history
from app.text import truncate_middle

logger = logging.getLogger("airp.world")

DIFF_ENTRY_CAP = 60
LOG_LINE_CAP = 2000
LOG_COUNT_CAP = 100

# 命名空间恒定内置名：不允许模型的顶层 def/常量覆盖（否则 lib 重放会遮蔽内置绑定）。
# 启用的工具绑定名另由会话预设动态加入（见 _refresh_bindings）。
BASE_RESERVED_NAMES = {"state", "print"}

# session 目录名 -> runtime: {"ns": dict, "lib": {name: source},
#   "committed": {"state": ..., "lib": ...}, "turn_len": int, "logs": list|None,
#   "bindings": set[str]（命名空间里已挂的工具绑定名）, "reserved": set[str]（含绑定的保留名）}
_runtimes: dict = {}


def _world_dir(name: str):
    # 目录解析统一走 core：会话键带用户名作用域（多用户时是 sessions/<用户>/<会话>/world）
    return _session_dir(name) / "world"


def _json_copy(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


def _json_safe(value) -> bool:
    try:
        json.dumps(value, ensure_ascii=False)
        return True
    except (TypeError, ValueError):
        return False


def _diff(before, after, base="", out=None):
    """递归比较两个 JSON 值,产出有界 diff 条目。"""
    if out is None:
        out = []
    if len(out) >= DIFF_ENTRY_CAP or before == after:
        return out
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            if len(out) >= DIFF_ENTRY_CAP:
                break
            p = f"{base}.{key}" if base else key
            if key not in before:
                out.append({"path": p, "kind": "added", "to": after[key]})
            elif key not in after:
                out.append({"path": p, "kind": "removed", "from": before[key]})
            else:
                _diff(before[key], after[key], p, out)
    elif isinstance(before, list) and isinstance(after, list):
        out.append({"path": base or "(root)", "kind": "changed", "from": before, "to": after})
    else:
        out.append({"path": base or "(root)", "kind": "changed", "from": before, "to": after})
    return out


# 全大写变量 = 常量(Python 约定)。排除 _ 开头的私有名与 __dunder__。
CONST_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _is_const_name(name: str) -> bool:
    return bool(CONST_NAME_RE.match(name))


def _extract_defs(program: str) -> dict:
    """提取程序中顶层 def 与全大写常量赋值的 {name: 源码}。

    全大写全局变量(如 TIERS = [...])按常量持久化,跨 turn 恢复;
    语法错误返回 None(由 exec 报错)。
    """
    try:
        tree = ast.parse(program)
    except SyntaxError:
        return None
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            src = ast.get_source_segment(program, node)
            if src:
                out[node.name] = src
        elif isinstance(node, ast.Assign):
            # 顶层单目标赋值: TIERS = [...](多目标 A=B=1 忽略,避免依赖顺序歧义)
            if len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and _is_const_name(target.id):
                    src = ast.get_source_segment(program, node)
                    if src:
                        out[target.id] = src
        elif isinstance(node, ast.AnnAssign):
            # 带类型注解的赋值: TIERS: list = [...]
            target = node.target
            if isinstance(target, ast.Name) and _is_const_name(target.id) and node.value is not None:
                src = ast.get_source_segment(program, node)
                if src:
                    out[target.id] = src
    return out


def _push_log(rt, text, line_cap=LOG_LINE_CAP):
    logs = rt["logs"]
    if logs is None:
        return
    if len(logs) >= LOG_COUNT_CAP:
        if len(logs) == LOG_COUNT_CAP:
            logs.append("（日志过多，后续输出已省略）")
        return
    if line_cap is not None and len(text) > line_cap:
        text = truncate_middle(text, line_cap)
    logs.append(text)


def _print_part(p):
    return p if isinstance(p, str) else repr(p)


def _card_dir(rt):
    """会话角色卡所在目录：工具绑定里相对路径的基准与工作目录（取不到时为 None）。"""
    from app import core
    state = core.load_state(rt["name"])
    card = core.load_cards().get(state.get("card", ""))
    return str(Path(card["path"]).parent) if card and card.get("path") else None


def _log_binding_call(rt, result):
    """工具绑定的返回值：写进当次日志（内容本身已由 tools 限长，不再截断）。"""
    _push_log(rt, result, line_cap=None)
    return result


def _read_file_binding(rt, file_path, offset=1, limit=2000):
    """命名空间内的 read_file 绑定。"""
    from app import tools  # 惰性 import：tools 依赖本模块，避免循环
    try:
        result = tools.read_file(str(file_path), offset, limit, base_dir=_card_dir(rt))
    except Exception as e:
        result = f"错误：read_file 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _write_file_binding(rt, file_path, content="", mode="overwrite"):
    """命名空间内的 write_file 绑定：相对路径以角色卡所在目录为基准。"""
    from app import tools
    try:
        result = tools.write_file(file_path, content, mode, base_dir=_card_dir(rt))
    except Exception as e:
        result = f"错误：write_file 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _edit_file_binding(rt, file_path, old_string, new_string, replace_all=False):
    """命名空间内的 edit_file 绑定：相对路径以角色卡所在目录为基准。"""
    from app import tools
    try:
        result = tools.edit_file(
            file_path, old_string, new_string, replace_all is True, base_dir=_card_dir(rt)
        )
    except Exception as e:
        result = f"错误：edit_file 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _shell_binding(rt, command, timeout=60):
    """命名空间内的同步 shell 绑定，随 world_run 在线程中执行。"""
    from app import core, shell
    try:
        result = shell.run(
            command, timeout, _card_dir(rt) or core.ROOT, core.load_settings().shell.path
        )
    except Exception as e:
        result = f"错误：shell 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _web_search_binding(rt, query, count=None, need_content=False, ori_question=None):
    """命名空间内的 web_search 绑定：联网搜索，返回格式化后的结果文本。"""
    from app import tools
    try:
        result = tools.web_search(query, count, need_content is True, ori_question)
    except Exception as e:
        result = f"错误：web_search 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _web_fetch_binding(rt, url):
    """命名空间内的 web_fetch 绑定：抓单个网页的 Markdown 正文。"""
    from app import tools
    try:
        result = tools.web_fetch(url)
    except Exception as e:
        result = f"错误：web_fetch 调用失败：{type(e).__name__}: {e}"
    return _log_binding_call(rt, result)


def _bindings_for(rt, name):
    """按会话预设启用的工具构造绑定函数字典。

    绑定是 world_run 程序内直接调用的普通函数，不是工具；启用哪些由预设 frontmatter
    的 tools 白名单决定（core.preset_tools）。预设不存在或白名单非法时直接抛错，由
    tools.execute_tool 以工具错误文本回传给模型。
    """
    from app import core
    _direct, bindings = core.session_tools(core.load_state(name))
    out = {}
    for tool_name in bindings:
        if tool_name == "read_file":
            out["read_file"] = lambda file_path, offset=1, limit=2000: _read_file_binding(
                rt, file_path, offset, limit
            )
        elif tool_name == "write_file":
            out["write_file"] = lambda file_path, content="", mode="overwrite": _write_file_binding(
                rt, file_path, content, mode
            )
        elif tool_name == "edit_file":
            out["edit_file"] = lambda file_path, old_string, new_string, replace_all=False: (
                _edit_file_binding(rt, file_path, old_string, new_string, replace_all)
            )
        elif tool_name == "shell":
            out["shell"] = lambda command, timeout=60: _shell_binding(rt, command, timeout)
        elif tool_name == "web_search":
            out["web_search"] = lambda query, count=None, need_content=False, ori_question=None: (
                _web_search_binding(rt, query, count, need_content, ori_question)
            )
        elif tool_name == "web_fetch":
            out["web_fetch"] = lambda url: _web_fetch_binding(rt, url)
    return out


def _refresh_bindings(rt, name, state, lib, bindings=None):
    """重建命名空间：可按调用方给的绑定集构造（否则按当前预设解析），并重放 lib 源码。"""
    bindings = _bindings_for(rt, name) if bindings is None else bindings
    rt["bindings"] = set(bindings)
    rt["reserved"] = BASE_RESERVED_NAMES | set(bindings)
    ns = {
        "state": state,
        "print": lambda *parts: _push_log(rt, " ".join(_print_part(p) for p in parts)),
    }
    ns.update(bindings)
    for fname, src in lib.items():
        if fname in rt["reserved"]:
            continue  # 保留名不进 lib（收集时已拦截，这里防旧会话遗留）
        try:
            exec(src, ns)
        except Exception:
            logger.warning("world lib 重放失败 %s: %s", fname, src[:80])
    return ns


def _fresh_ns(rt, name):
    """回到 committed 重建命名空间：预置绑定，重放 lib 函数与常量源码，恢复 state。"""
    rt["lib"] = dict(rt["committed"]["lib"])
    return _refresh_bindings(rt, name, copy.deepcopy(rt["committed"]["state"]), rt["lib"])


def _reconcile_bindings(rt, name):
    """会话中途切换预设时对齐命名空间：启用的工具集变化则原地重建（保留当前 state 与 lib）。"""
    bindings = _bindings_for(rt, name)
    if rt.get("bindings") == set(bindings):
        return
    logger.info("会话 %s 启用的工具集变化，重建 world 命名空间: %s", name, "、".join(bindings))
    rt["ns"] = _refresh_bindings(rt, name, rt["ns"]["state"], rt["lib"], bindings)


def _load_committed(name: str):
    """从磁盘读 committed 状态（lib.py 源码 + state.json）。"""
    d = _world_dir(name)
    lib = {}
    lib_file = d / "lib.py"
    if lib_file.exists():
        src = lib_file.read_text(encoding="utf-8")
        defs = _extract_defs(src)
        if defs:
            lib = defs
    state = {}
    state_file = d / "state.json"
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            logger.warning("world state.json 损坏,按空状态恢复: %s", state_file)
    return {"state": state, "lib": lib}


def runtime_for(name: str):
    rt = _runtimes.get(name)
    if rt is None:
        rt = {"name": name, "committed": _load_committed(name), "turn_len": None, "logs": None}
        rt["turn_len"] = _current_len(name)
        rt["ns"] = _fresh_ns(rt, name)
        _runtimes[name] = rt
    else:
        # 预设可在会话中途切换：启用的工具集变了就换掉命名空间里的绑定
        _reconcile_bindings(rt, name)
    return rt


def _current_len(name: str) -> int:
    return len(load_history(name))


def _snapshots(name: str) -> dict:
    f = _world_dir(name) / "snapshots.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _snapshot_at(snaps: dict, turn_len: int):
    """取历史长度 turn_len 处的世界状态快照。

    恰好有该长度的快照就用它；没有时取不晚于它的最近快照——改动世界状态必须
    经过 world_run，成功的一轮结束时都会按落盘长度记一条快照，所以两条快照
    之间状态不变，可以这样回退。早于所有快照（含一条都没有）说明那时世界状态
    还没建立，为空。
    """
    exact = snaps.get(str(turn_len))
    if exact is not None:
        return exact
    earlier = [int(k) for k in snaps if int(k) < turn_len]
    return snaps[str(max(earlier))] if earlier else {"state": {}, "lib": {}}


def _write_disk(name: str, committed: dict, turn_len: int):
    d = _world_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        d / "state.json",
        json.dumps(committed["state"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(d / "lib.py", "\n\n".join(committed["lib"].values()))
    snaps = {k: v for k, v in _snapshots(name).items() if int(k) <= turn_len}
    snaps[str(turn_len)] = committed
    _atomic_write_text(d / "snapshots.json", json.dumps(snaps, ensure_ascii=False))


def sync(name: str, turn_len: int):
    """把运行时对齐到指定历史长度（回滚/重生成/打断后调用）。

    历史被截断时按 _snapshot_at 取该长度处的状态并剪掉更晚的快照;长度未变但
    内存中有未提交改动(上一轮被打断/失败)时回到 committed;没用过 world_run
    的会话没有世界状态要对齐。
    """
    rt = _runtimes.get(name)
    if rt is not None and turn_len == rt["turn_len"]:
        rt["ns"] = _fresh_ns(rt, name)
        return
    snaps = _snapshots(name)
    if rt is None and not snaps:
        return  # 会话还没用过 world_run,首次调用时按磁盘现状加载
    committed = _snapshot_at(snaps, turn_len)
    _write_disk(name, committed, turn_len)
    if rt is None:
        rt = {"name": name, "committed": committed, "turn_len": turn_len, "logs": None}
        _runtimes[name] = rt
    else:
        rt["committed"] = committed
        rt["turn_len"] = turn_len
    rt["ns"] = _fresh_ns(rt, name)


def abort_turn(name: str):
    """本轮生成被打断/失败：丢弃内存中未提交的改动,回到 committed。"""
    rt = _runtimes.get(name)
    if rt is not None:
        rt["ns"] = _fresh_ns(rt, name)


def commit_turn(name: str, turn_len: int):
    """本轮生成成功落盘：把当前状态作为 committed 写入磁盘与快照。"""
    rt = _runtimes.get(name)
    if rt is None:
        return
    if not _json_safe(rt["ns"]["state"]):
        logger.warning("会话 %s 的 state 不可 JSON 序列化,本次不提交", name)
        return
    rt["committed"] = {"state": _json_copy(rt["ns"]["state"]), "lib": dict(rt["lib"])}
    rt["turn_len"] = turn_len
    _write_disk(name, rt["committed"], turn_len)


# 压缩时附在摘要后的世界状态原文上限（state 与 lib 各自单独算）。全量 dump 会永久钉在
# 上下文前缀里、每一轮都要发一遍，所以超过上限就降级成结构概览——比被压掉的内容还大就
# 得不偿失了。
DUMP_MAX_CHARS = 24000


def _state_overview(state: dict) -> str:
    """state 过大时的降级表示：键名 + 值的开头，剩下的靠模型自己 print 看。"""
    lines = []
    for key, value in state.items():
        text = json.dumps(value, ensure_ascii=False)
        if len(text) > 300:
            kind = f"{len(value)} 项" if isinstance(value, (list, dict)) else f"{len(text)} 字符"
            text = f"{text[:300]}…（{kind}，已省略）"
        lines.append(f"  {key}: {text}")
    body = "（state 过大，以下为结构概览；完整值用 print(state[...]) 查看）\n" + "\n".join(lines)
    return body[:DUMP_MAX_CHARS] + ("…（概览也已截断）" if len(body) > DUMP_MAX_CHARS else "")


def dump_text(name: str) -> str:
    """压缩时附在摘要后的世界状态全貌：state 全量 + 已定义的函数与常量源码。

    只读磁盘上的 committed，不碰运行时（压缩发生在轮次边界，磁盘即最新）。
    会话从没用过 world_run 时返回一句说明，不凭空造 world 目录。
    两段的标题行是模型认出「这是系统自动附加的快照、不是正文」的唯一依据，改标题时顺带
    确认 core.COMPACT_INSTRUCTION 里没有按名字提到它们。
    """
    d = _world_dir(name)
    if not d.exists():
        # 标题必须与下面那段逐字一致：模型靠标题认出「这是自动附加的快照，不是正文」
        return "【本轮state快照】\n（此会话尚未使用 world_run，没有世界状态。）"
    committed = _load_committed(name)
    state_json = json.dumps(committed["state"], ensure_ascii=False, indent=1)
    if len(state_json) > DUMP_MAX_CHARS:
        state_json = _state_overview(committed["state"])
    lib_file = d / "lib.py"
    code = lib_file.read_text(encoding="utf-8").strip() if lib_file.exists() else ""
    if len(code) > DUMP_MAX_CHARS:
        code = code[:DUMP_MAX_CHARS] + "\n# …（代码过长，已截断）"
    parts = [
        "【本轮state快照】\n"
        f"```json\n{state_json}\n```"
    ]
    parts.append(
        "【world_run 内已定义的函数与常量】\n"
        f"```python\n{code or '# （尚未定义任何函数或常量）'}\n```"
    )
    return "\n\n".join(parts)


def remap_after_compact(name: str, cut: int, new_len: int) -> None:
    """历史被压缩改写后，把按历史长度做的快照搬到新坐标系。

    快照 key 是「落盘时的历史长度」。压缩把 history[:cut] 换成一个摘要块后长度变短，
    key 必须平移成 new = old - cut + 1（摘要块占掉新历史的 1 格）。不平移的后果是实打
    实的：下一轮 _prepare 的 world.sync(name, len(history)) 会查到一条很早的快照，把
    世界状态静默回滚到开局；再下一轮 commit_turn 的 prune 还会把之后的快照全删掉。

    平移是单调的，所以 _snapshot_at 的「回退到不晚于目标的最近一条」语义保持不变；
    落在被压掉区间里的快照（old < cut）已经没有对应的历史位置，直接丢弃。
    """
    d = _world_dir(name)
    snaps = _snapshots(name)
    if not snaps:
        rt = _runtimes.get(name)
        if rt is None:
            return  # 没有任何世界状态要搬
        # 有运行时却没有快照（理论上不该发生）：把当前 committed 当作切点边界
        snaps = {str(cut): rt["committed"]}
    out = {}
    for key, value in snaps.items():
        old = int(key)
        if old >= cut:
            out[str(old - cut + 1)] = value
    # 切点本身必须有一条：压缩后的 index 1 是保留下来的第一个块，回滚到那里应当拿到
    # 压缩前的状态
    if "1" not in out:
        out["1"] = _snapshot_at(snaps, cut)
    d.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(d / "snapshots.json", json.dumps(out, ensure_ascii=False))
    # 让运行时按新长度重新对齐（写盘时会把 > new_len 的快照剪掉，此时已不存在）
    sync(name, new_len)


def fork(src: str, dst: str, turn_len: int):
    """fork：把 src 在 turn_len 处的世界状态（及更早的快照）复制到新会话 dst。

    状态与 sync 用同一规则取（没有完全对应的快照就取不晚于它的最近一个，早于
    所有快照则为空）。只读 src，不影响其运行时。
    """
    src_dir = _world_dir(src)
    if not src_dir.exists():
        return  # 源会话从未使用过 world_run，没有世界状态可复制
    snaps = _snapshots(src)
    committed = _snapshot_at(snaps, turn_len)
    d = _world_dir(dst)
    d.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        d / "state.json",
        json.dumps(committed["state"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(d / "lib.py", "\n\n".join(committed["lib"].values()))
    # 保留 fork 点及更早的快照，新会话内继续回滚/重生成时状态仍能对齐
    dst_snaps = {k: v for k, v in snaps.items() if int(k) <= turn_len}
    dst_snaps[str(turn_len)] = committed
    _atomic_write_text(d / "snapshots.json", json.dumps(dst_snaps, ensure_ascii=False))


def drop(name: str):
    _runtimes.pop(name, None)


def run(name: str, program: str, dry: bool = False) -> str:
    """在指定会话的持久环境中执行 program，返回模型可见的结果文本。"""
    rt = runtime_for(name)
    ns = rt["ns"]
    # 快照:浅拷贝命名空间(函数等)+ state 深拷贝 + lib 副本,供回滚
    ns_backup = dict(ns)
    state_backup = _json_copy(ns["state"]) if _json_safe(ns["state"]) else None
    lib_backup = dict(rt["lib"])
    logs = []
    rt["logs"] = logs
    error = None
    hook_errors = []
    skipped_defs = []
    try:
        exec(program, ns)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        if isinstance(e, SyntaxError) and any(
            k in str(e)
            for k in ("unterminated string", "line continuation character", "part of the string")
        ):
            error += (
                "（疑似引号转义层级错误：含引号的文本请改用单引号或三引号的 Python 字符串包裹，"
                "让双引号原样出现在字符串里，避免在双引号字符串内再转义双引号。）"
            )
    if error is None:
        # 用户代码成功:收集顶层 def 与全大写常量进 lib(保留名除外,防止遮蔽内置绑定)
        defs = _extract_defs(program)
        if defs:
            skipped_defs = [n for n in defs if n in rt["reserved"]]
            rt["lib"].update({n: s for n, s in defs.items() if n not in rt["reserved"]})
    if error is None and callable(ns.get("normalize")):
        # 约定式整理:normalize 出错只回滚它自己的改动
        hook_ns = dict(ns)
        hook_state = _json_copy(ns["state"]) if _json_safe(ns["state"]) else None
        try:
            ns["normalize"]()
        except Exception as e:
            hook_errors.append(f"{type(e).__name__}: {e}（normalize 的改动已回滚）")
            kept_state = ns["state"]
            ns.clear()
            ns.update(hook_ns)
            ns["state"] = hook_state if hook_state is not None else kept_state
    rt["logs"] = None
    if error is not None or dry:
        # 出错回滚 / 试运行不提交:还原命名空间、state、lib
        ns.clear()
        ns.update(ns_backup)
        if state_backup is not None:
            ns["state"] = state_backup
        rt["lib"] = lib_backup
    # diff 在恢复之后仍按「假如提交」计算
    after = _json_copy(ns_backup["state"]) if (error is not None or dry) else None
    if error is None and not dry:
        after = _json_copy(ns["state"]) if _json_safe(ns["state"]) else None
    diff = _diff(state_backup, after) if state_backup is not None and after is not None else []
    parts = []
    if error:
        parts.append(f"执行出错：{error}")
    if logs:
        parts.append("日志：\n" + "\n".join(logs))
    if diff:
        lines = []
        for d in diff:
            if d["kind"] == "added":
                lines.append(f"  + {d['path']} = {json.dumps(d['to'], ensure_ascii=False)}")
            elif d["kind"] == "removed":
                lines.append(f"  - {d['path']}（原 {json.dumps(d['from'], ensure_ascii=False)}）")
            else:
                lines.append(
                    f"  ~ {d['path']}: {json.dumps(d['from'], ensure_ascii=False)}"
                    f" → {json.dumps(d['to'], ensure_ascii=False)}"
                )
        parts.append("state 变化：\n" + "\n".join(lines))
    elif not error:
        parts.append("state 无变化。")
    if hook_errors:
        parts.append("normalize 错误：\n" + "\n".join(f"  - {e}" for e in hook_errors))
    if skipped_defs:
        parts.append(
            "保留名不会被持久化（它们是内置绑定）：" + "、".join(skipped_defs)
        )
    if error and state_backup is not None:
        parts.append("已回滚：执行出错，state 与函数定义均已恢复到执行前，未留下半更新。")
    if state_backup is None:
        parts.append("（注意：执行前 state 含不可 JSON 序列化的内容，变化无法追踪，出错也无法回滚。）")
    if dry:
        parts.append("（试运行：以上变化与函数定义均未生效。）")
    return "\n\n".join(parts)
