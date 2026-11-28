"""模型输出图片快照：strict 尖括号语法、同路径不同内容、fork、编辑不重快照、resolver、鉴权与降级。"""
import struct
import unittest
import zlib
from unittest import mock
from urllib.parse import quote

from app import core, media, server
from tests.support import AppTestCase, make_settings


def _png(rgb: bytes) -> bytes:
    """造一张合法的 1x1 RGB PNG，免得测试依赖网上的 base64 样板。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + rgb))
            + chunk(b"IEND", b""))


PNG_A = _png(b"\xff\x00\x00")
PNG_B = _png(b"\x00\x00\xff")


def img(ref: str) -> str:
    return f"![图](<{ref}>)"


def resolver_url(name: str, index: int, ref: str) -> str:
    return f"/api/sessions/{name}/turns/{index}/image?ref={quote(ref, safe='')}"


class ImageSnapshotTest(AppTestCase):
    async def _resolve(self, name, index, ref):
        r = await self.client.get(resolver_url(name, index, ref))
        self.assertEqual(r.status_code, 302, r.text)
        return await self.client.get(r.headers["location"])

    async def test_same_path_then_overwrite_keeps_both(self):
        await self.new_session()
        path = self.sessions_dir.parent / "pic.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [img(path.as_posix())]

        status, events = await self.turn("/start")
        self.assertEqual(status, 200, events)
        entry = core.load_history(self.key(None))[-1]
        first = entry["images"][0]["asset"]
        self.assertNotIn("display", entry)
        saved = [e for e in events if e["type"] == "saved"]
        self.assertEqual(saved[0]["entry"]["images"][0]["asset"], first)
        self.assertNotIn("display", saved[0]["entry"])
        self.assertEqual((await self._resolve("s1", 0, entry["images"][0]["ref"])).content, PNG_A)

        path.write_bytes(PNG_B)
        self.llm.chunks = [img(path.as_posix())]
        status, _events = await self.turn("/chat", {"input": "继续"})
        self.assertEqual(status, 200)
        history = core.load_history(self.key(None))
        second_entry = history[-1]
        second = second_entry["images"][0]["asset"]
        self.assertNotEqual(first, second)
        self.assertEqual(history[0]["images"][0]["asset"], first)
        index = len(history) - 1
        self.assertEqual((await self._resolve("s1", index, second_entry["images"][0]["ref"])).content, PNG_B)
        self.assertEqual((await self._resolve("s1", 0, history[0]["images"][0]["ref"])).content, PNG_A)

        r1 = await self.client.get(f"/api/sessions/s1/assets/{first}")
        r2 = await self.client.get(f"/api/sessions/s1/assets/{second}")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.content, PNG_A)
        self.assertEqual(r2.content, PNG_B)
        self.assertEqual(r1.headers["content-type"], "image/png")
        self.assertIn("immutable", r1.headers["cache-control"])

    async def test_code_fences_and_inline_code_are_not_snapshotted(self):
        await self.new_session()
        self.llm.chunks = [
            "```md\n![fenced](<a.png>)\n```\n行内 `![inline](<b.png>)`"
        ]
        await self.turn("/start")
        entry = core.load_history(self.key(None))[-1]
        self.assertNotIn("images", entry)
        self.assertNotIn("display", entry)

    async def test_angle_space_and_unicode_paths(self):
        await self.new_session()
        path = self.sessions_dir.parent / "图片 测试.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [img(str(path))]
        status, events = await self.turn("/start")
        self.assertEqual(status, 200, events)
        entry = core.load_history(self.key(None))[-1]
        self.assertEqual(entry["images"][0]["ref"], str(path))
        self.assertNotIn("error", entry["images"][0])
        got = await self._resolve("s1", 0, entry["images"][0]["ref"])
        self.assertEqual(got.content, PNG_A)

    async def test_missing_file_does_not_fail_turn(self):
        await self.new_session()
        self.llm.chunks = [img("不存在的图片.png")]
        status, events = await self.turn("/start")
        self.assertEqual(status, 200, events)
        entry = core.load_history(self.key(None))[-1]
        self.assertEqual(entry["images"][0]["ref"], "不存在的图片.png")
        self.assertIn("error", entry["images"][0])
        self.assertNotIn("asset", entry["images"][0])
        r = await self.client.get(resolver_url("s1", 0, "不存在的图片.png"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertIn("不存在的图片.png", r.text)

    async def test_remote_image_is_passed_through(self):
        await self.new_session()
        url = "https://upload.wikimedia.org/wikipedia/commons/thumb/3/3a/Cat03.jpg/1200px-Cat03.jpg"
        self.llm.chunks = [f"![网络猫猫图](<{url}>)"]
        status, events = await self.turn("/start")
        self.assertEqual(status, 200, events)
        expected = [{"ref": url, "external": True}]
        self.assertEqual(core.load_history(self.key(None))[-1]["images"], expected)
        saved = [e for e in events if e["type"] == "saved"]
        self.assertEqual(saved[0]["entry"]["images"], expected)

    async def test_data_image_is_passed_through(self):
        await self.new_session()
        ref = "data:image/png;base64,AAAA"
        self.llm.chunks = [f"![内联](<{ref}>)"]
        status, _events = await self.turn("/start")
        self.assertEqual(status, 200)
        self.assertEqual(
            core.load_history(self.key(None))[-1]["images"],
            [{"ref": ref, "external": True}],
        )

    async def test_fork_copies_assets_and_resolver(self):
        await self.new_session()
        path = self.sessions_dir.parent / "fork.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [img(path.as_posix())]
        await self.turn("/start")
        self.llm.chunks = ["继续"]
        await self.turn("/chat", {"input": "继续"})
        asset = core.load_history(self.key(None))[0]["images"][0]["asset"]
        ref = core.load_history(self.key(None))[0]["images"][0]["ref"]

        r = await self.client.post("/api/sessions/s1/fork", json={"index": 1})
        self.assertEqual(r.status_code, 200, r.text)
        new_id = r.json()["id"]
        got = await self.client.get(f"/api/sessions/{new_id}/assets/{asset}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.content, PNG_A)
        forked = await self.get_session(new_id)
        self.assertIn("images", forked["history"][0])
        resolved = await self.client.get(resolver_url(new_id, 0, ref))
        self.assertEqual(resolved.status_code, 302)
        self.assertEqual((await self.client.get(resolved.headers["location"])).content, PNG_A)

    async def test_edit_ai_keeps_snapshot_when_source_changes(self):
        await self.new_session()
        path = self.sessions_dir.parent / "edit.png"
        path.write_bytes(PNG_A)
        content = img(path.as_posix())
        self.llm.chunks = [content]
        await self.turn("/start")
        entry = core.load_history(self.key(None))[0]
        old = entry["images"][0]["asset"]
        ref = entry["images"][0]["ref"]

        # 源文件被覆盖；编辑只改正文，不重新快照，图片应还是 PNG_A。
        path.write_bytes(PNG_B)
        edited = content + "\n补一句。"
        r = await self.client.post("/api/sessions/s1/edit_ai", json={
            "index": 0, "content": edited, "options": [],
        })
        self.assertEqual(r.status_code, 200, r.text)
        entry = core.load_history(self.key(None))[0]
        self.assertEqual(entry["content"], edited)
        self.assertEqual(entry["images"][0]["asset"], old)
        got = await self._resolve("s1", 0, ref)
        self.assertEqual(got.content, PNG_A)

    async def test_edit_ai_changed_local_ref_shows_error_without_snapshot(self):
        await self.new_session()
        path = self.sessions_dir.parent / "edit.png"
        path.write_bytes(PNG_A)
        content = img(path.as_posix())
        self.llm.chunks = [content]
        await self.turn("/start")
        entry = core.load_history(self.key(None))[0]
        old_images = entry["images"]
        old_ref = entry["images"][0]["ref"]
        new_path = (self.sessions_dir.parent / "new.png").as_posix()

        # 编辑路径不读文件：_read_local 一旦被调用就说明又走了快照。
        with mock.patch.object(media, "_read_local", side_effect=AssertionError("编辑不应读文件")):
            r = await self.client.post("/api/sessions/s1/edit_ai", json={
                "index": 0, "content": img(new_path), "options": [],
            })
        self.assertEqual(r.status_code, 200, r.text)
        entry = core.load_history(self.key(None))[0]
        self.assertEqual(entry["images"], old_images)
        self.assertEqual(entry["content"], img(new_path))
        self.assertEqual(len(list((self.sessions_dir / "s1" / "assets").glob("*"))), 1)

        # 旧 ref 仍能命中；新 ref 查不到，返回错误图。
        self.assertEqual((await self._resolve("s1", 0, old_ref)).content, PNG_A)
        r = await self.client.get(resolver_url("s1", 0, new_path))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")
        self.assertIn(new_path, r.text)

    async def test_edit_ai_removing_image_keeps_snapshot(self):
        await self.new_session()
        path = self.sessions_dir.parent / "edit.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [img(path.as_posix())]
        await self.turn("/start")
        entry = core.load_history(self.key(None))[0]
        old = entry["images"][0]["asset"]
        ref = entry["images"][0]["ref"]

        r = await self.client.post("/api/sessions/s1/edit_ai", json={
            "index": 0, "content": "没有图片了", "options": [],
        })
        self.assertEqual(r.status_code, 200, r.text)
        entry = core.load_history(self.key(None))[0]
        self.assertEqual(entry["images"][0]["asset"], old)
        # 内容里没有 ref 了，但旧映射还在；按旧 ref 仍能取到旧图。
        self.assertEqual((await self._resolve("s1", 0, ref)).content, PNG_A)

    async def test_edit_ai_alt_only_reuses_asset(self):
        await self.new_session()
        path = self.sessions_dir.parent / "edit.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [f"![旧名](<{path.as_posix()}>)"]
        await self.turn("/start")
        entry = core.load_history(self.key(None))[0]
        old = entry["images"][0]["asset"]
        ref = entry["images"][0]["ref"]

        r = await self.client.post("/api/sessions/s1/edit_ai", json={
            "index": 0, "content": f"![新名](<{path.as_posix()}>)", "options": [],
        })
        self.assertEqual(r.status_code, 200, r.text)
        entry = core.load_history(self.key(None))[0]
        self.assertEqual(entry["images"][0]["asset"], old)
        self.assertIn("新名", entry["content"])
        self.assertEqual((await self._resolve("s1", 0, ref)).content, PNG_A)

    async def test_compact_summary_snapshots_images(self):
        await self.new_session()
        for i in range(4):
            self.llm.chunks = [f"正文 {i}"]
            await self.turn("/start" if i == 0 else "/chat",
                            None if i == 0 else {"input": f"输入 {i}"})
        path = self.sessions_dir.parent / "summary.png"
        path.write_bytes(PNG_A)

        async def fake_summary(_input_items, _turn):
            return f"前情摘要 {img(path.as_posix())}", ""

        with mock.patch.object(server, "generate_summary", fake_summary):
            r = await self.client.post("/api/sessions/s1/compact", json={})
        self.assertEqual(r.status_code, 200, r.text)
        history = core.load_history(self.key(None))
        entry = next(e for e in history if e.get("compacted"))
        asset = entry["images"][0]["asset"]
        index = history.index(entry)
        self.assertEqual((await self._resolve("s1", index, entry["images"][0]["ref"])).content, PNG_A)
        got = await self.client.get(f"/api/sessions/s1/assets/{asset}")
        self.assertEqual(got.content, PNG_A)

    async def test_bad_asset_id_and_svg(self):
        await self.new_session()
        self.assertFalse(media.valid_asset_id("../../etc/passwd"))
        self.assertEqual(
            (await self.client.get("/api/sessions/s1/assets/not-a-hash.png")).status_code, 400
        )
        self.assertEqual(
            (await self.client.get("/api/sessions/s1/assets/" + "a" * 64 + ".png")).status_code, 404
        )

        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
        self.llm.chunks = [img("bad.svg")]
        with mock.patch.object(media, "_read_local", return_value=(svg, "svg")):
            await self.turn("/start")
        asset = core.load_history(self.key(None))[-1]["images"][0]["asset"]
        self.assertTrue(asset.endswith(".svg"))
        r = await self.client.get(f"/api/sessions/s1/assets/{asset}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")
        self.assertIn("sandbox", r.headers["content-security-policy"])

    async def test_turn_image_resolver_missing_turn_and_ref(self):
        await self.new_session()
        self.assertEqual(
            (await self.client.get("/api/sessions/s1/turns/0/image?ref=x")).status_code, 404
        )
        self.llm.chunks = ["没有图片"]
        await self.turn("/start")
        self.assertEqual(
            (await self.client.get("/api/sessions/s1/turns/1/image?ref=x")).status_code, 404
        )
        r = await self.client.get("/api/sessions/s1/turns/0/image?ref=x")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")

    async def test_turn_image_error_escapes_and_truncates_ref(self):
        await self.new_session()
        self.llm.chunks = ["没有图片"]
        await self.turn("/start")

        ref = "<a&b>.png"
        r = await self.client.get(resolver_url("s1", 0, ref))
        self.assertEqual(r.status_code, 200)
        self.assertIn("&lt;a&amp;b&gt;.png", r.text)
        self.assertNotIn("<a&b>.png", r.text)

        r = await self.client.get(resolver_url("s1", 0, "a" * 200 + ".png"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("…", r.text)


class ImageRefTest(unittest.TestCase):
    def test_only_standard_angle_brackets_count(self):
        refs = media.image_refs(
            '![a](<my pic.png>)\n'
            '![b](<my pic.png> "标题 有空格")\n'
            '![c](my pic.png)\n'
            '`![d](<code pic.png>)`\n'
            '```\n![e](<fenced pic.png>)\n```'
        )
        self.assertEqual(refs, ["my pic.png"])

    def test_duplicate_refs_are_deduped(self):
        self.assertEqual(media.image_refs(img("a.png") + " " + img("a.png")), ["a.png"])

    def test_external_ref_is_kept_verbatim(self):
        url = "https://example.com/a b.png"
        self.assertEqual(media.image_refs(f"![图](<{url}>)"), [url])


class ImageAuthTest(AppTestCase):
    auth_enabled = True

    async def test_asset_and_resolver_are_scoped_to_owner(self):
        await self.login("alice")
        await self.new_session()
        path = self.sessions_dir.parent / "private.png"
        path.write_bytes(PNG_A)
        self.llm.chunks = [img(path.as_posix())]
        await self.turn("/start")
        entry = core.load_history(self.key("alice"))[-1]
        asset = entry["images"][0]["asset"]
        ref = entry["images"][0]["ref"]

        self.assertEqual(
            (await self.client.get(f"/api/sessions/s1/assets/{asset}")).status_code, 200
        )
        self.assertEqual(
            (await self.client.get(resolver_url("s1", 0, ref))).status_code, 302
        )
        await self.login("bob")
        self.assertEqual(
            (await self.client.get(f"/api/sessions/s1/assets/{asset}")).status_code, 404
        )
        self.assertEqual(
            (await self.client.get(resolver_url("s1", 0, ref))).status_code, 404
        )


class ImageConfigTest(unittest.TestCase):
    def test_defaults_and_validation(self):
        settings = make_settings()
        self.assertEqual(settings.images.max_bytes, 10 * 1024 * 1024)
        with self.assertRaises(ValueError):
            make_settings(images={"max_bytes": 0})
        with self.assertRaises(ValueError):
            make_settings(images={"max_bytes": 51 * 1024 * 1024})


if __name__ == "__main__":
    unittest.main()
