"""支持模型输出 markdown 图片 `![alt](<path>)`。

生成时把本地图片按内容寻址拷成不可变快照；编辑只改正文，不重新快照。
块上的 `images` 是冻结的 ref -> asset 映射，前端通过
`/api/sessions/<name>/turns/<index>/image?ref=...` 让后端按 turn + ref 查快照。
"""

import asyncio
import hashlib
import mimetypes
import re
from pathlib import Path

from app import config, core, tools

# 收到的字节按内容嗅探扩展名；白名单同时决定服务端点的 Content-Type 与允许的格式。
# SVG 收，但按不可信内容处理：服务端点带 CSP sandbox + nosniff，前端只当 <img> 加载。
MIME_BY_EXT = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "avif": "image/avif",
    "svg": "image/svg+xml",
}
EXT_BY_MIME = {"image/svg+xml": "svg", "image/jpeg": "jpg"}
for _ext, _mime in MIME_BY_EXT.items():
    EXT_BY_MIME.setdefault(_mime, _ext)

_ASSET_RE = re.compile(r"^[0-9a-f]{64}\.(" + "|".join(MIME_BY_EXT) + r")$")
_EXTERNAL_RE = re.compile(r"^(?:https?://|data:)", re.I)

# 只认标准 CommonMark 的尖括号目标：![alt](<path> "title")。
# 这样 marked 的 image token 和服务端快照解析对 ref 的认定完全一致；裸空格路径
# marked 本来就不当图片，不再为它做前端兜底。
_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*<([^>\n]+)>(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`+[^`]*`+")
_SVG_RE = re.compile(rb"<svg[\s/>]", re.I)


class MediaError(ValueError):
    """单张图片解析失败：记进映射的 error，不影响本轮正文落盘。"""


def _blank(chars: list[str], start: int, end: int) -> None:
    """把一段字符换成空格，保留长度和换行。"""
    for i in range(max(start, 0), min(end, len(chars))):
        if chars[i] not in "\r\n":
            chars[i] = " "


def _mask_code(content: str) -> str:
    """等长掩掉代码围栏与行内代码，避免把示例代码里的 ![](...) 当成图片。"""
    chars = list(content)
    fence = None
    offset = 0
    for line in content.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        m = _FENCE_RE.match(body)
        if m:
            mark = m.group(1)[0]
            if fence is None:
                fence = mark
            elif mark == fence:
                fence = None
            _blank(chars, offset, offset + len(body))
        elif fence is not None:
            _blank(chars, offset, offset + len(body))
        else:
            for match in _INLINE_CODE_RE.finditer(body):
                _blank(chars, offset + match.start(), offset + match.end())
        offset += len(line)
    return "".join(chars)


def image_refs(content: str) -> list[str]:
    """按出现顺序取出不重复的图片引用（快照落盘用）。"""
    if not content or "![" not in content:
        return []
    text = _mask_code(content)
    out: list[str] = []
    for m in _IMAGE_RE.finditer(text):
        ref = m.group(1).strip()
        if ref and ref not in out:
            out.append(ref)
    return out


def _sniff_ext(data: bytes, content_type: str = "") -> str:
    head = data[:1024]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"BM"):
        return "bmp"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "avif"
    if _SVG_RE.search(head):
        return "svg"
    mime = (content_type or "").split(";")[0].strip().lower()
    ext = EXT_BY_MIME.get(mime)
    if ext:
        return ext
    raise MediaError("不支持的图片格式（仅 png/jpg/gif/webp/bmp/avif/svg）")


def _read_local(
    ref: str, base_dir: str | None, cfg: config.ImageSettings
) -> tuple[bytes, str]:
    """本地引用按文件工具的同一基准（角色卡目录）解析；绝对路径也接受。"""
    path = Path(ref).expanduser()
    if not path.is_absolute():
        path = (Path(base_dir) if base_dir else core.ROOT) / path
    if not path.is_file():
        raise MediaError(f"图片文件不存在: {path}")
    if path.stat().st_size > cfg.max_bytes:
        raise MediaError("图片超过大小上限")
    data = path.read_bytes()
    if not data:
        raise MediaError("图片内容为空")
    mime = mimetypes.guess_type(path.name)[0] or ""
    return data, _sniff_ext(data, mime)


def _store(session: str, data: bytes, ext: str) -> str:
    """内容寻址落盘：同内容复用，不同内容绝不覆盖（源文件怎么改都不影响旧快照）。"""
    name = hashlib.sha256(data).hexdigest() + "." + ext
    directory = core._session_dir(session) / "assets"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if not path.exists():
        core._atomic_write_bytes(path, data)
    return name


async def snapshot(session: str, content: str) -> list[dict]:
    """把一段模型正文里的图片引用解析成映射。只在生成落盘时调用。

    - 本地文件：拷成内容寻址快照，挂 asset；单个引用失败只记 error。
    - http(s) / data: URL：不做快照，只标 external，由前端按原 URL 直接渲染。
    不中断本轮落盘。
    """
    cfg = core.load_settings().images
    refs = image_refs(content)
    if not refs:
        return []
    base_dir, _error = tools._session_card_dir(session)
    out: list[dict] = []
    for ref in refs:
        if _EXTERNAL_RE.match(ref):
            item = {"ref": ref, "external": True}
        else:
            try:
                data, ext = await asyncio.to_thread(_read_local, ref, base_dir, cfg)
                item = {"ref": ref, "asset": _store(session, data, ext)}
            except MediaError as e:
                item = {"ref": ref, "error": str(e)}
            except Exception as e:
                item = {"ref": ref, "error": f"{type(e).__name__}: {e}"}
        out.append(item)
    return out


def valid_asset_id(asset: str) -> bool:
    return bool(_ASSET_RE.fullmatch(asset or ""))


def mime_for(asset: str) -> str:
    return MIME_BY_EXT[asset.rsplit(".", 1)[1]]


def asset_path(session: str, asset: str) -> Path:
    return core._session_dir(session) / "assets" / asset
