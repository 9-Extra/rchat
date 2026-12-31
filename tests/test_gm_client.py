"""gm_client.py 的并行任务规范化与线程池执行（离线单测，不打真实 HTTP）。"""
import pathlib
import sys
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gm_client


class FakeWorkerClient:
    active = 0
    peak = 0
    lock = threading.Lock()

    def get_json(self, path):
        return []

    def spawn(self):
        return self

    def close(self):
        pass

    def run_turn(self, session, mode, user_input=None):
        with FakeWorkerClient.lock:
            FakeWorkerClient.active += 1
            FakeWorkerClient.peak = max(FakeWorkerClient.peak, FakeWorkerClient.active)
        try:
            if session == "bad":
                raise RuntimeError("HTTP 400 测试错误")
            time.sleep(0.15 if session == "slow" else 0.05)
            return {"session": session, "mode": mode, "content": user_input or "ok"}
        finally:
            with FakeWorkerClient.lock:
                FakeWorkerClient.active -= 1


class GmClientParallelTests(unittest.TestCase):
    def setUp(self):
        FakeWorkerClient.active = 0
        FakeWorkerClient.peak = 0
        self.main_c = FakeWorkerClient()

    def test_parallel_runs_concurrently_and_keeps_order(self):
        jobs = [
            {"session": "slow", "mode": "send", "input": "A"},
            {"session": "b", "mode": "send", "input": "B"},
            {"session": "c", "mode": "chat", "input": "C"},
        ]
        started = time.monotonic()
        out = gm_client.run_parallel(self.main_c, jobs, workers=3)
        elapsed = time.monotonic() - started
        self.assertEqual(out["ok"], 3)
        self.assertEqual(out["failed"], 0)
        self.assertEqual([r["session"] for r in out["results"]], ["slow", "b", "c"])
        self.assertEqual([r["content"] for r in out["results"]], ["A", "B", "C"])
        self.assertGreaterEqual(FakeWorkerClient.peak, 3)
        self.assertLess(elapsed, 0.4)

    def test_parallel_isolates_failures(self):
        out = gm_client.run_parallel(self.main_c, [
            {"session": "bad", "mode": "send", "input": "x"},
            {"session": "good", "mode": "regenerate"},
        ], workers=2)
        self.assertEqual(out["ok"], 1)
        self.assertEqual(out["failed"], 1)
        self.assertTrue(out["results"][0]["failed"])
        self.assertIn("测试错误", out["results"][0]["error"])
        self.assertEqual(out["results"][1]["session"], "good")

    def test_rejects_duplicate_session_and_bad_jobs(self):
        with self.assertRaises(ValueError):
            gm_client.run_parallel(self.main_c, [
                {"session": "same", "mode": "send", "input": "1"},
                {"session": "same", "mode": "send", "input": "2"},
            ], workers=2)
        with self.assertRaises(ValueError):
            gm_client.normalize_job({"session": "s1", "mode": "send", "input": "  "})
        with self.assertRaises(ValueError):
            gm_client.normalize_job({"session": "s1", "mode": "explode"})


def _saved(index, content):
    return {"index": index, "entry": {"role": "assistant", "content": content, "rounds": []}}


class _FakeResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class StubClient(gm_client.Client):
    def __init__(self, timeout=5.0):
        self.timeout = timeout
        self.token = "tok"
        self.user = "u"
        self.password = "p"

    def login(self):
        pass


class GmClientSyncTests(unittest.TestCase):
    def test_waits_for_existing_user_generation_before_running(self):
        c = StubClient()
        state = {"busy": True}

        def fake_get(path):
            if path.endswith("?history_from=0"):
                raise AssertionError("不该走到断流兜底")
            return {"generating": {"mode": "chat", "user_input": "网页端的话"} if state["busy"] else None,
                    "history_total": 2}

        attach_calls = []
        def fake_attach(session, deadline):
            attach_calls.append(1)
            state["busy"] = False
            return _saved(1, "网页端的回复"), []

        c.get_json = fake_get
        c._attach = fake_attach
        c._post_stream = lambda path, body: (_saved(3, "agent的新回复"), [])

        out = c.run_turn("s1", "chat", "agent的话")
        self.assertEqual(out["content"], "agent的新回复")
        self.assertEqual(out["index"], 3)
        self.assertNotIn("generating", out)
        self.assertTrue(attach_calls)

    def test_busy_race_retries_without_stealing_user_saved(self):
        c = StubClient()
        state = {"gen": None, "post_calls": 0}

        def fake_get(path):
            return {"generating": state["gen"], "history_total": 2, "last_error": None}

        def fake_post(path, body):
            state["post_calls"] += 1
            if state["post_calls"] == 1:
                state["gen"] = {"mode": "chat", "user_input": "网页端的话"}
                return None, ["该会话已有生成在进行中"]
            return _saved(4, "我的回复"), []

        def fake_attach(session, deadline):
            state["gen"] = None
            return _saved(2, "网页端的回复"), []

        c.get_json = fake_get
        c._post_stream = fake_post
        c._attach = fake_attach

        out = c.run_turn("s1", "chat", "我的输入")
        self.assertEqual(state["post_calls"], 2)
        self.assertEqual(out["content"], "我的回复")
        self.assertEqual(out["index"], 4)
        self.assertNotIn("generating", out)

    def test_validation_error_returns_error_dict_without_generating(self):
        c = StubClient()
        c.get_json = lambda path: {"generating": None, "history_total": 0,
                                   "last_error": {"message": "预设宏渲染失败"}}
        c._post_stream = lambda path, body: (None, ["预设宏渲染失败"])
        out = c.run_turn("s1", "chat", "你好")
        self.assertIn("预设宏渲染失败", out["error"])
        self.assertNotIn("generating", out)
        self.assertNotIn("saved", out)

    def test_wait_idle_times_out_and_request_when_idle_retries_409(self):
        c = StubClient(timeout=0.2)
        c.get_json = lambda path: {"generating": {"mode": "chat"}, "history_total": 1}
        c._attach = lambda session, deadline: (None, [])
        started = time.monotonic()
        with self.assertRaises(SystemExit) as ctx:
            c.wait_idle("s1")
        self.assertIn("等待会话空闲超时", str(ctx.exception))
        self.assertLess(time.monotonic() - started, 1.0)

        c2 = StubClient(timeout=5.0)
        c2.get_json = lambda path: {"generating": None, "history_total": 2}
        calls = []
        def raw(method, path, **kw):
            calls.append(1)
            return _FakeResp(409) if len(calls) == 1 else _FakeResp(200, {"ok": True})
        c2._raw_request = raw
        self.assertEqual(c2.request_when_idle("s1", "POST", "/x"), {"ok": True})
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
