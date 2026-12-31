#!/usr/bin/env python3
"""外部 agent 测试 rchat GM 的命令行客户端（走线上 HTTP/SSE 接口）。

用法（在仓库根目录）：uv run python gm_client.py <子命令> --help
"""
import argparse
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from pathlib import Path

import httpx

COOKIE_NAME = "airp_session"
COOKIE_CACHE = Path(tempfile.gettempdir()) / "rchat-gm-client-cookies.json"


def clip(text, limit):
    if text is None:
        return text
    text = str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n…（中间省略 {len(text) - 2 * half} 字符，共 {len(text)} 字符）…\n{text[-half:]}"


def summarize_entry(index, entry, full=False):
    limit = 0 if full else 8000
    tool_limit = 0 if full else 2000
    out = {"index": index, "role": entry.get("role")}
    if entry.get("content"):
        out["content"] = clip(entry["content"], limit)
    if entry.get("context") is not None and entry.get("context") != entry.get("content"):
        out["context"] = clip(entry["context"], limit)
    if entry.get("compacted"):
        out["compacted"] = True
    rounds = []
    for r in entry.get("rounds") or []:
        item = {}
        if r.get("reasoning"):
            item["reasoning"] = clip(r["reasoning"], 0 if full else 4000)
        calls = [
            {
                "name": c.get("name"),
                "arguments": clip(c.get("arguments"), tool_limit),
                "result": clip(c.get("result"), tool_limit),
            }
            for c in (r.get("calls") or [])
        ]
        if calls:
            item["calls"] = calls
        if item.get("reasoning") or calls:
            rounds.append(item)
    if rounds:
        out["rounds"] = rounds
    if entry.get("options"):
        out["options"] = entry["options"]
    for key in ("error", "options_error", "interrupted"):
        if entry.get(key):
            out[key] = entry[key]
    return out


class Client:
    def __init__(self, base_url, user, password, timeout, token=None):
        self.base_url = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.timeout = timeout
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=15.0, read=timeout, write=60.0, pool=30.0),
        )
        self.cache_key = f"{self.base_url}|{user or ''}"
        self.token = token if token is not None else (self._read_cache().get(self.cache_key) or "")

    def spawn(self):
        return Client(self.base_url, self.user, self.password, self.timeout, token=self.token)

    def close(self):
        self.http.close()

    @staticmethod
    def _read_cache():
        try:
            return json.loads(COOKIE_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _headers(self):
        return {"Cookie": f"{COOKIE_NAME}={self.token}"} if self.token else {}

    def login(self):
        if not self.user or not self.password:
            raise SystemExit("需要登录（HTTP 401）：请传 --user/--password 或设 RCHAT_USER/RCHAT_PASSWORD")
        self.http.cookies.clear()
        r = self.http.post("/api/login", json={"username": self.user, "password": self.password})
        self.http.cookies.clear()
        if r.status_code != 200:
            raise SystemExit(f"登录失败（HTTP {r.status_code}）：{r.text}")
        jar = SimpleCookie()
        for raw in r.headers.get_list("set-cookie"):
            jar.load(raw)
        morsel = jar.get(COOKIE_NAME)
        self.token = morsel.value if morsel else ""
        if self.token:
            cache = self._read_cache()
            cache[self.cache_key] = self.token
            try:
                COOKIE_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    def _raw_request(self, method, path, **kwargs):
        self.http.cookies.clear()
        r = self.http.request(method, path, headers=self._headers(), **kwargs)
        self.http.cookies.clear()
        if r.status_code == 401 and self.user and self.password:
            self.login()
            self.http.cookies.clear()
            r = self.http.request(method, path, headers=self._headers(), **kwargs)
            self.http.cookies.clear()
        return r

    @staticmethod
    def _check_status(r, method, path):
        if r.status_code >= 400:
            raise SystemExit(f"HTTP {r.status_code} {method} {path}: {r.text[:2000]}")

    def request(self, method, path, **kwargs):
        r = self._raw_request(method, path, **kwargs)
        self._check_status(r, method, path)
        return r

    def get_json(self, path):
        return self.request("GET", path).json()

    def post_json(self, path, body=None):
        return self.request("POST", path, json=body or {}).json()

    def wait_idle(self, session, deadline=None):
        """透明等待会话正在进行的生成结束，返回空闲时的会话快照。"""
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        while True:
            snap = self.get_json(f"/api/sessions/{session}")
            if not snap.get("generating"):
                return snap
            if time.monotonic() >= deadline:
                raise SystemExit(
                    f"等待会话空闲超时（{self.timeout:g} 秒）：{session} 仍在生成中，可能正在网页端使用"
                )
            self._attach(session, deadline)
            time.sleep(0.05)

    def request_when_idle(self, session, method, path, body=None):
        """等会话空闲后执行请求；若撞上别人抢先开始生成（409）则继续等并重试。"""
        deadline = time.monotonic() + self.timeout
        while True:
            self.wait_idle(session, deadline)
            r = self._raw_request(method, path, json=body)
            if r.status_code == 409:
                if time.monotonic() >= deadline:
                    raise SystemExit(f"等待会话空闲超时：{session} 持续有生成任务")
                continue
            self._check_status(r, method, path)
            return r.json()

    def post_when_idle(self, session, path, body=None):
        return self.request_when_idle(session, "POST", path, body=body)

    def run_turn(self, session, mode, user_input=None):
        path = f"/api/sessions/{session}/{mode}"
        body = {"input": user_input} if mode == "chat" else {}
        gen_mode = "options" if mode == "regenerate_options" else mode
        deadline = time.monotonic() + self.timeout

        def finish(saved, extra):
            out = summarize_entry(saved["index"], saved["entry"], full=False)
            out["session"] = session
            extra = [w for w in extra if w and w != out.get("error")]
            if extra:
                out["warnings"] = extra
            return out

        while True:
            snap = self.wait_idle(session, deadline)
            prev_total = snap.get("history_total", len(snap.get("history", [])))
            try:
                saved, post_errs = self._post_stream(path, body)
                transport_notes = []
            except (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
                saved, post_errs = None, []
                transport_notes = [f"连接中断，正在等待后台生成收尾：{e}"]
            if saved is not None:
                return finish(saved, post_errs + transport_notes)

            turn_deadline = time.monotonic() + self.timeout
            while True:
                cur = self.get_json(f"/api/sessions/{session}")
                gen = cur.get("generating")
                mine_running = bool(
                    gen and gen.get("mode") == gen_mode
                    and (gen_mode != "chat" or gen.get("user_input") == user_input)
                )
                if not mine_running:
                    break
                if time.monotonic() >= turn_deadline:
                    raise SystemExit(f"生成超时：{session} 后台仍未完成，可稍后用 show 查看结果")
                s, attach_errs = self._attach(session, turn_deadline)
                transport_notes.extend(attach_errs)
                if s is not None:
                    return finish(s, post_errs + transport_notes)

            if any("生成在进行中" in e for e in post_errs):
                if time.monotonic() >= deadline:
                    raise SystemExit(f"等待会话空闲超时：{session} 持续有生成任务")
                continue
            if post_errs:
                return {
                    "session": session,
                    "error": "；".join(post_errs),
                    "last_error": (cur.get("last_error") or {}).get("message"),
                }

            expected_idx = (
                (prev_total if prev_total == 0 else prev_total + 1) if mode == "chat"
                else prev_total - 1 if mode in ("regenerate", "regenerate_options")
                else prev_total
            )
            if expected_idx >= 0:
                tail = self.get_json(f"/api/sessions/{session}?history_from={expected_idx}")
                entries = tail.get("history", [])
                if (tail.get("history_total") == expected_idx + 1 and entries
                        and entries[-1].get("role") == "assistant"):
                    out = summarize_entry(expected_idx, entries[-1], full=False)
                    out["session"] = session
                    if transport_notes:
                        out["warnings"] = transport_notes
                    return out
            raise SystemExit(f"{session} 本轮未拿到落盘结果：{transport_notes[-1] if transport_notes else '生成结果位置对不上'}")

    def _attach(self, session, deadline):
        """接一次 /stream 到当前这轮结束；空流或断流都返回 (saved|None, 错误列表)。"""
        remaining = max(1.0, deadline - time.monotonic())
        self.http.cookies.clear()
        try:
            with self.http.stream("GET", f"/api/sessions/{session}/stream",
                                  headers=self._headers(), timeout=remaining) as r:
                self.http.cookies.clear()
                if r.status_code == 401 and self.user and self.password:
                    r.read()
                    self.login()
                    return None, []
                if r.status_code >= 400:
                    return None, []
                return self._consume(r)
        except (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
            return None, [f"stream 连接中断：{e}"]

    def _post_stream(self, path, body):
        self.http.cookies.clear()
        with self.http.stream("POST", path, json=body, headers=self._headers()) as r:
            self.http.cookies.clear()
            if r.status_code == 401 and self.user and self.password:
                r.read()
                self.login()
                self.http.cookies.clear()
                with self.http.stream("POST", path, json=body, headers=self._headers()) as r2:
                    self.http.cookies.clear()
                    if r2.status_code >= 400:
                        raise SystemExit(f"HTTP {r2.status_code} {path}: {r2.read()[:2000]!r}")
                    return self._consume(r2)
            if r.status_code >= 400:
                raise SystemExit(f"HTTP {r.status_code} {path}: {r.read()[:2000]!r}")
            return self._consume(r)

    @staticmethod
    def _consume(response):
        saved = None
        errors = []
        for line in response.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            ev = json.loads(data)
            kind = ev.get("type")
            if kind == "saved":
                saved = ev
            elif kind == "error":
                errors.append(ev.get("message", str(ev)))
        return saved, errors


def read_text_arg(args):
    text = getattr(args, "input", None)
    file_path = getattr(args, "file", None)
    if file_path:
        if file_path == "-":
            return sys.stdin.read()
        return Path(file_path).read_text(encoding="utf-8")
    return text


def emit(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def normalize_job(raw):
    if not isinstance(raw, dict):
        raise ValueError(f"任务必须是对象: {raw!r}")
    session = str(raw.get("session") or "").strip()
    if not session:
        raise ValueError(f"任务缺少 session: {raw!r}")
    mode = raw.get("mode", "send")
    if mode == "chat":
        mode = "send"
    if mode not in ("send", "start", "regenerate", "regenerate_options"):
        raise ValueError(f"不支持的并行 mode {mode!r}（可选 send/start/regenerate/regenerate_options）: {session}")
    text = raw.get("input")
    if mode == "send" and not str(text or "").strip():
        raise ValueError(f"send 任务需要非空 input: {session}")
    return {"session": session, "mode": mode, "input": text}


def run_parallel(c, jobs, workers):
    jobs = [normalize_job(j) for j in jobs]
    sessions = [j["session"] for j in jobs]
    if len(sessions) != len(set(sessions)):
        raise ValueError("parallel 任务里有重复的 session：同一会话不能并行跑两轮，请先 fork 成不同分支")
    if not jobs:
        return {"elapsed": 0.0, "ok": 0, "failed": 0, "results": []}

    c.get_json("/api/endpoints")

    def run_one(job):
        w = c.spawn()
        started = time.monotonic()
        try:
            mode = "chat" if job["mode"] == "send" else job["mode"]
            out = w.run_turn(job["session"], mode, job["input"])
            out["elapsed"] = round(time.monotonic() - started, 2)
            return out
        except BaseException as e:
            return {
                "session": job["session"],
                "failed": True,
                "error": str(e) or type(e).__name__,
                "elapsed": round(time.monotonic() - started, 2),
            }
        finally:
            w.close()

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(run_one, jobs))
    failed = sum(1 for r in results if r.get("failed") or r.get("error"))
    return {
        "elapsed": round(time.monotonic() - started, 2),
        "ok": len(results) - failed,
        "failed": failed,
        "results": results,
    }


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", default=os.environ.get("RCHAT_BASE_URL", "http://127.0.0.1:25530"))
    common.add_argument("--user", default=os.environ.get("RCHAT_USER", ""))
    common.add_argument("--password", default=os.environ.get("RCHAT_PASSWORD", ""))
    common.add_argument("--timeout", type=float, default=900.0,
                        help="单次生成与等待会话空闲的超时秒数（默认 900）")

    p = argparse.ArgumentParser(description="rchat GM 外部测试客户端（测试会话一律不写用户默认配置）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("catalog", parents=[common], help="列出预设、角色卡、端点与现有会话")

    c = sub.add_parser("create", parents=[common], help="创建测试会话（默认关闭选项生成）")
    c.add_argument("--card", required=True)
    c.add_argument("--preset", required=True)
    c.add_argument("--name", default="")
    c.add_argument("--endpoint", type=int)
    c.add_argument("--temperature", type=float)
    c.add_argument("--max-tokens", type=int)
    c.add_argument("--reasoning-effort")
    c.add_argument("--options", action="store_true", help="开启选项生成（默认关闭）")

    st = sub.add_parser("start", parents=[common], help="不带开局让模型自己起头（/start）")
    st.add_argument("session")

    for name in ("send", "preview"):
        s = sub.add_parser(name, parents=[common])
        s.add_argument("session")
        s.add_argument("--input", help="输入文本；不传则空串")
        s.add_argument("--file", help="从文件读输入文本，'-' 表示 stdin")

    rg = sub.add_parser("regenerate", parents=[common])
    rg.add_argument("session")
    rg.add_argument("--options-only", action="store_true")

    sh = sub.add_parser("show", parents=[common], help="查看会话元数据与历史（含工具调用）")
    sh.add_argument("session")
    sh.add_argument("--history-from", type=int, default=0)
    sh.add_argument("--full", action="store_true", help="不截断正文与工具结果")

    w = sub.add_parser("world", parents=[common], help="打印已提交的 world state 与函数源码")
    w.add_argument("session")

    f = sub.add_parser("fork", parents=[common], help="在指定 history 下标处分叉")
    f.add_argument("session")
    f.add_argument("--index", type=int, required=True, help="history 下标（API 限制为 user 块）")

    fan = sub.add_parser("fanout", parents=[common],
                        help="从某 user 块一次分叉多份并并行发送各自输入，汇总返回")
    fan.add_argument("session")
    fan.add_argument("--index", type=int, required=True,
                     help="在该 user 块之前分叉（不含该块，分支用新输入替代它），下标对应 history")
    fan.add_argument("--input", action="append", default=[],
                     help="一个分支的输入，重复传多次；也可用 --file 传 JSON 字符串数组")
    fan.add_argument("--file", help="JSON 文件路径（数组，元素为输入字符串），'-' 表示 stdin")
    fan.add_argument("--workers", type=int, default=4, help="本地并发线程数（默认 4；上游并发仍受服务端上限约束）")

    par = sub.add_parser("parallel", parents=[common],
                        help="把多个已存在会话的任务并行跑完（--jobs 或 --file 传 JSON 数组）")
    par.add_argument("--jobs", help='JSON 数组，如 [{"session":"s1","mode":"send","input":"..."}]')
    par.add_argument("--file", help="JSON 任务数组文件路径，'-' 表示 stdin")
    par.add_argument("--workers", type=int, default=4, help="本地并发线程数（默认 4）")

    rb = sub.add_parser("rollback", parents=[common], help="回滚到某个 user 块之前并返回原文")
    rb.add_argument("session")
    rb.add_argument("--index", type=int, required=True)

    prm = sub.add_parser("params", parents=[common], help="修改测试会话参数（不写用户配置）")
    prm.add_argument("session")
    prm.add_argument("--preset")
    prm.add_argument("--endpoint", type=int)
    prm.add_argument("--temperature", type=float)
    prm.add_argument("--max-tokens", type=int)
    prm.add_argument("--reasoning-effort")
    prm.add_argument("--options", action=argparse.BooleanOptionalAction, default=None)
    prm.add_argument("--options-generator")

    dl = sub.add_parser("delete", parents=[common], help="删除指定会话（默认不删，留给你在前端查看）")
    dl.add_argument("sessions", nargs="+")
    return p


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stdin.encoding and sys.stdin.encoding.lower() != "utf-8":
        sys.stdin.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    c = Client(args.base_url, args.user, args.password, args.timeout)
    try:
        base = "/api/sessions"
        if args.cmd == "catalog":
            raw_sessions = c.get_json(base)
            sessions = sorted(raw_sessions, key=lambda s: s.get("created_at", 0), reverse=True)
            emit({
                "presets": c.get_json("/api/presets"),
                "cards": c.get_json("/api/cards"),
                "endpoints": c.get_json("/api/endpoints"),
                "sessions": [
                    {
                        k: v for k, v in {
                            "id": s.get("id"),
                            "card": s.get("card"),
                            "card_name": s.get("card_name"),
                            "preset": s.get("preset"),
                            "turns": s.get("turns"),
                            "endpoint": s.get("endpoint"),
                            "temperature": s.get("temperature"),
                            "options_enabled": s.get("options_enabled"),
                            "save_user_config": s.get("save_user_config", True),
                            "opening_input": clip(s.get("opening_input"), 120) if s.get("opening_input") else "",
                            "last_error": clip((s.get("last_error") or {}).get("message"), 200) if s.get("last_error") else "",
                        }.items() if v != ""
                    }
                    for s in sessions
                ],
            })
        elif args.cmd == "create":
            card_part = args.card.rstrip("/").rsplit("/", 1)[-1]
            name = args.name or f"test-{card_part}-{time.strftime('%H%M%S')}-{os.urandom(2).hex()}"
            state = c.post_json(base, {
                "name": name, "preset": args.preset, "card": args.card,
                "save_user_config": False,
            })
            sid = state["id"]
            if args.endpoint is not None:
                c.post_json(f"{base}/{sid}/endpoint", {"index": args.endpoint})
            pbody = {}
            if args.temperature is not None:
                pbody["temperature"] = args.temperature
            if args.max_tokens is not None:
                pbody["max_tokens"] = args.max_tokens
            if pbody:
                c.post_json(f"{base}/{sid}/params", pbody)
            if args.reasoning_effort:
                c.post_json(f"{base}/{sid}/reasoning_effort", {"effort": args.reasoning_effort})
            c.post_json(f"{base}/{sid}/options", {"enabled": bool(args.options)})
            snap = c.get_json(f"{base}/{sid}")
            emit({
                "session": snap["id"],
                "preset": snap["preset"],
                "card": snap["card"],
                "endpoint": snap["endpoint"],
                "temperature": snap["temperature"],
                "max_tokens": snap["max_tokens"],
                "reasoning_effort": snap["reasoning_effort"],
                "options_enabled": snap["options_enabled"],
            })
        elif args.cmd == "start":
            emit(c.run_turn(args.session, "start"))
        elif args.cmd == "send":
            text = read_text_arg(args)
            if not (text or "").strip():
                raise SystemExit("send 需要非空输入（--input 或 --file）")
            emit(c.run_turn(args.session, "chat", text))
        elif args.cmd == "preview":
            emit(c.post_json("/api/preview", {
                "session": args.session, "input": read_text_arg(args) or "",
            }))
        elif args.cmd == "regenerate":
            mode = "regenerate_options" if args.options_only else "regenerate"
            emit(c.run_turn(args.session, mode))
        elif args.cmd == "show":
            snap = c.get_json(f"{base}/{args.session}?history_from={args.history_from}")
            start = snap.get("history_from", 0)
            emit({
                "session": snap["id"],
                "preset": snap["preset"],
                "card": snap["card"],
                "opening_input": snap.get("opening_input", ""),
                "last_error": snap.get("last_error"),
                "history_total": snap.get("history_total"),
                "options_enabled": snap.get("options_enabled"),
                "history": [
                    summarize_entry(start + i, e, full=args.full)
                    for i, e in enumerate(snap.get("history", []))
                ],
            })
        elif args.cmd == "world":
            print(c.get_json(f"{base}/{args.session}/world")["text"])
        elif args.cmd == "fork":
            st = c.post_when_idle(args.session, f"{base}/{args.session}/fork", {"index": args.index})
            emit({"session": st["id"], "forked_from": args.session, "save_user_config": st.get("save_user_config", True)})
        elif args.cmd == "fanout":
            inputs = list(args.input)
            if args.file:
                raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
                loaded = json.loads(raw)
                if not isinstance(loaded, list) or not all(isinstance(x, str) for x in loaded):
                    raise SystemExit("--file 内容必须是输入字符串组成的 JSON 数组")
                inputs.extend(loaded)
            if not inputs or any(not x.strip() for x in inputs):
                raise SystemExit("fanout 至少需要一条非空输入（重复 --input 或用 --file）")
            branches = []
            try:
                for text in inputs:
                    st = c.post_when_idle(args.session, f"{base}/{args.session}/fork", {"index": args.index})
                    branches.append((st["id"], text))
            except BaseException:
                for bid, _ in branches:
                    try:
                        c.request_when_idle(bid, "DELETE", f"{base}/{bid}")
                    except BaseException:
                        pass
                raise
            out = run_parallel(c, [
                {"session": bid, "mode": "send", "input": text} for bid, text in branches
            ], args.workers)
            out["base_session"] = args.session
            out["fork_index"] = args.index
            emit(out)
        elif args.cmd == "parallel":
            raw = None
            if args.jobs is not None:
                raw = args.jobs
            elif args.file:
                raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            if raw is None:
                raise SystemExit("parallel 需要 --jobs '<JSON数组>' 或 --file PATH（'-' 为 stdin）")
            try:
                loaded = json.loads(raw)
                if not isinstance(loaded, list):
                    raise ValueError("顶层必须是数组")
                emit(run_parallel(c, loaded, args.workers))
            except ValueError as e:
                raise SystemExit(f"任务 JSON 不合法：{e}")
        elif args.cmd == "rollback":
            emit(c.post_when_idle(args.session, f"{base}/{args.session}/rollback", {"index": args.index}))
        elif args.cmd == "params":
            sid = args.session
            if args.preset:
                c.post_when_idle(sid, f"{base}/{sid}/preset", {"preset": args.preset})
            if args.endpoint is not None:
                c.post_when_idle(sid, f"{base}/{sid}/endpoint", {"index": args.endpoint})
            pbody = {}
            if args.temperature is not None:
                pbody["temperature"] = args.temperature
            if args.max_tokens is not None:
                pbody["max_tokens"] = args.max_tokens
            if pbody:
                c.post_when_idle(sid, f"{base}/{sid}/params", pbody)
            if args.reasoning_effort:
                c.post_when_idle(sid, f"{base}/{sid}/reasoning_effort", {"effort": args.reasoning_effort})
            if args.options is not None:
                c.post_when_idle(sid, f"{base}/{sid}/options", {"enabled": args.options})
            if args.options_generator:
                c.post_when_idle(sid, f"{base}/{sid}/options_generator", {"id": args.options_generator})
            snap = c.get_json(f"{base}/{sid}")
            emit({
                "session": sid, "preset": snap["preset"], "endpoint": snap["endpoint"],
                "temperature": snap["temperature"], "max_tokens": snap["max_tokens"],
                "reasoning_effort": snap["reasoning_effort"],
                "options_enabled": snap["options_enabled"],
            })
        elif args.cmd == "delete":
            for sid in args.sessions:
                c.request_when_idle(sid, "DELETE", f"{base}/{sid}")
            emit({"deleted": args.sessions})
    finally:
        c.close()


if __name__ == "__main__":
    main()
