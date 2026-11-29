"""shell 解释器探测、环境描述与命令执行。

工具契约只暴露 shell；具体解释器按平台选择，解释器与工作目录由预设宏
{{shell_environment}} 在上下文开头渲染一次。会话中途换解释器属于 UB（前缀缓存会失配），
这里不做跟踪。本模块不依赖 core，避免 core 在拼装上下文时反向依赖工具分发。
"""
import html
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.text import truncate_middle

SHELL_TIMEOUT = 60
SHELL_MAX_TIMEOUT = 600
SHELL_MAX_CHARS = 20000
SHELL_PROBE_TIMEOUT = 5
SHELL_KILL_GRACE = 2
# 没找到解释器时负缓存一小段时间；PATH 或候选列表变化仍会立即重试。
SHELL_UNAVAILABLE_RETRY = 30

_CURRENT: dict | None = None
_CANDIDATE_KEY: tuple = ()
_CHECKED_AT = 0.0
_PROBE_LOCK = threading.RLock()


def _public(info: dict) -> dict:
    return {
        "available": info["available"],
        "platform": info["platform"],
        "name": info["name"],
        "version": info["version"],
        "syntax": info["syntax"],
    }


def _reset_cache() -> None:
    global _CURRENT, _CANDIDATE_KEY, _CHECKED_AT
    with _PROBE_LOCK:
        _CURRENT = None
        _CANDIDATE_KEY = ()
        _CHECKED_AT = 0.0


def _candidate(name: str, path: str, syntax: str) -> dict:
    return {"name": name, "path": path, "syntax": syntax}


def _candidates(configured_path: str | None = None) -> list[dict]:
    if configured_path:
        path = os.path.expandvars(configured_path)
        path = shutil.which(path) or path
        stem = Path(path).stem.lower()
        syntax = {
            "pwsh": "powershell",
            "powershell": "powershell",
            "bash": "bash",
            "sh": "sh",
        }.get(stem, "")
        return [_candidate(stem or path, path, syntax)]
    names = (
        (("pwsh", "powershell"), ("powershell", "powershell"))
        if sys.platform == "win32"
        else (("bash", "bash"), ("sh", "sh"))
    )
    candidates = []
    for name, syntax in names:
        found = shutil.which(name)
        if found:
            candidates.append(_candidate(name, found, syntax))
    return candidates


def _command_argv(info: dict, command: str) -> list[str]:
    if info["syntax"] == "powershell":
        return [
            info["path"], "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + command,
        ]
    return [info["path"], "-c", command]


def _probe(candidate: dict) -> dict | None:
    syntax = candidate["syntax"]
    if not syntax:
        return None
    if syntax == "powershell":
        command = (
            "[Console]::Out.Write('rchat-ok'); [Console]::Out.Write(\"`n\"); "
            "[Console]::Out.Write($PSVersionTable.PSVersion.ToString())"
        )
    elif syntax == "bash":
        command = "printf 'rchat-ok\\n%s' \"$BASH_VERSION\""
    else:
        command = "printf rchat-ok"
    try:
        proc = subprocess.run(
            _command_argv(candidate, command),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SHELL_PROBE_TIMEOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = proc.stdout or ""
    if proc.returncode != 0 or "rchat-ok" not in output:
        return None
    lines = output.splitlines()
    version = "unknown"
    if len(lines) > 1 and lines[1].strip():
        version = lines[1].strip()[:120]
    return {
        "available": True,
        "platform": sys.platform,
        "name": candidate["name"],
        "version": version,
        "syntax": syntax,
        "path": candidate["path"],
    }


def _signature(path: str) -> tuple[int, int] | None:
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def environment(configured_path: str | None = None, refresh: bool = False) -> dict:
    """返回当前解释器；候选列表或磁盘文件签名变化时重新探测。"""
    global _CURRENT, _CANDIDATE_KEY, _CHECKED_AT
    candidates = _candidates(configured_path)
    key = tuple((c["name"], os.path.normcase(os.path.abspath(c["path"])), c["syntax"])
                for c in candidates)
    with _PROBE_LOCK:
        if not refresh and _CURRENT is not None and key == _CANDIDATE_KEY:
            if _CURRENT["available"]:
                if _signature(_CURRENT["path"]) == _CURRENT.get("signature"):
                    return dict(_CURRENT)
            elif time.monotonic() - _CHECKED_AT < SHELL_UNAVAILABLE_RETRY:
                return dict(_CURRENT)
        tried = []
        current = None
        for candidate in candidates:
            tried.append(candidate["path"])
            current = _probe(candidate)
            if current is not None:
                current["signature"] = _signature(current["path"])
                break
        if current is None:
            current = {
                "available": False,
                "platform": sys.platform,
                "name": "",
                "version": "",
                "syntax": "",
                "path": "",
                "signature": None,
                "tried": tuple(tried),
            }
        _CURRENT = current
        _CANDIDATE_KEY = key
        _CHECKED_AT = time.monotonic()
        return dict(current)


def current_public(configured_path: str | None = None, refresh: bool = False) -> dict:
    return _public(environment(configured_path, refresh))


def describe(configured_path: str | None = None, cwd: str | Path | None = None) -> str:
    """预设宏 {{shell_environment}} 的文本：单行、稳定，探测日志不进上下文。

    cwd 是命令的工作目录（也是文件工具相对路径的基准），由调用方按会话算好后传进来：
    它一个会话内不变，写进开头一次就够，不必每次工具结果都重述。

    这是「会话开头是什么环境」的快照，不做变更跟踪：中途换了解释器，
    预设里的这段文本就会跟着变（UB，前缀缓存失配，重新开会话即可）。
    """
    info = current_public(configured_path)
    values = [("platform", info["platform"]), ("available", str(info["available"]).lower())]
    if info["available"]:
        values.extend((
            ("name", info["name"]),
            ("version", info["version"]),
            ("syntax", info["syntax"]),
        ))
    if cwd:
        values.append(("cwd", str(cwd)))
    attrs = " ".join(f'{key}="{html.escape(str(value), quote=True)}"' for key, value in values)
    return f"<shell_environment {attrs} />"


def _kill_tree(proc: subprocess.Popen) -> None:
    """超时后杀掉整棵进程树，再收尾管道。"""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _timeout_text(chunk) -> str:
    # CPython 的超时异常即使 text=True 也可能带 bytes，统一解码后再拼输出。
    if not chunk:
        return ""
    if isinstance(chunk, bytes):
        return chunk.decode("utf-8", "replace")
    return chunk


def run(command: str, timeout: int = SHELL_TIMEOUT, cwd: str | Path | None = None,
        configured_path: str | None = None) -> str:
    """用当前解释器执行非交互命令；启动失败后只刷新环境，不自动重跑命令。"""
    if not isinstance(command, str) or not command.strip():
        return "错误：command 不能为空"
    if (
        not isinstance(timeout, int)
        or isinstance(timeout, bool)
        or not 1 <= timeout <= SHELL_MAX_TIMEOUT
    ):
        return f"错误：timeout 必须是 1..{SHELL_MAX_TIMEOUT} 之间的整数"
    info = environment(configured_path)
    if not info["available"]:
        tried = f"；已尝试：{', '.join(info['tried'])}" if info.get("tried") else ""
        return (
            "错误：找不到可用的 shell（Windows 自动选择 pwsh/powershell，"
            f"其它平台选择 bash/sh；也可用 config.yaml 的 shell.path 指定）{tried}"
        )
    workdir = Path(cwd) if cwd else Path.cwd()
    workdir.mkdir(parents=True, exist_ok=True)

    def render(output: str, exit_code) -> str:
        # 工作目录与解释器由开头的 {{shell_environment}} 说明，这里只回结果本身。
        # 超长输出保留头尾两半：命令的结论、报错通常在末尾。
        return (
            f"<exit_code>{exit_code}</exit_code>\n"
            f"<output>\n{truncate_middle(output, SHELL_MAX_CHARS)}</output>"
        )

    try:
        proc = subprocess.Popen(
            _command_argv(info, command),
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=sys.platform != "win32",
        )
    except Exception as e:
        environment(configured_path, refresh=True)
        return f"错误：{type(e).__name__}: {e}"

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        partial_out = _timeout_text(e.stdout)
        partial_err = _timeout_text(e.stderr)
        _kill_tree(proc)
        try:
            rest_out, rest_err = proc.communicate(timeout=SHELL_KILL_GRACE)
        except subprocess.TimeoutExpired:
            rest_out, rest_err = "", ""
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        partial = (partial_out + _timeout_text(rest_out)) + (
            partial_err + _timeout_text(rest_err)
        )
        return (
            f"错误：命令超过 {timeout}s 未结束，已被终止。\n<output>\n"
            f"{truncate_middle(partial, SHELL_MAX_CHARS)}</output>"
        )
    return render((stdout or "") + (stderr or ""), proc.returncode)
