"""批次图片生成与图床上传；同批图片供所有目标复用。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

import httpx

from .rendering import DiffRenderer


def _check_converted_image(data: bytes, size: tuple[int, int]) -> None:
    # 部分图床会把 PNG 转成 JPEG，仍须确认图片能完整解码且未被缩放。
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as image:
        if image.size != size:
            raise ValueError("图床图片尺寸与原图不符")
        image.load()


async def _verify_url(client, url, original, size) -> None:
    if not isinstance(url, str) or any(c in url for c in "\r\n"):
        raise ValueError("图床未返回图片直链")
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
    ):
        raise ValueError("图床直链无效")
    # 上传成功也可能返回 403 或占位页面。和 QQ 一样匿名读取，不带上传凭据。
    client.cookies.clear()
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > max(2 * len(original), 2 * 1024 * 1024):
                raise ValueError("图床返回的文件异常过大")
    if data != original:
        await asyncio.to_thread(_check_converted_image, bytes(data), size)


async def _upload_verified(hosting, client, data, size, filename, bot, target) -> str:
    # status() 与 upload_any() 使用相同的图床顺序，在每次上传后补做匿名回读。
    options = {"filename": filename, "file_name": filename}
    if bot is not None:
        options.update(token_manager=bot.token_manager, sender=bot.sender)
    failures = []
    beds: Iterable[tuple[str, object | None]]
    if hasattr(hosting, "get_bed"):
        beds = (
            (name, hosting.get_bed(name))
            for name, enabled in hosting.status().items()
            if enabled
        )
    else:
        # 旧版模块仅提供统一上传接口。
        beds = [("image_hosting", None)]
    for name, bed in beds:
        try:
            upload = (
                hosting.upload_any
                if bed is None
                else getattr(bed, "upload_url", None) or getattr(bed, "upload", None)
            )
            if not callable(upload):
                failures.append(f"{name} 缺少上传接口")
                continue
            params = inspect.signature(upload).parameters
            kwargs = {k: v for k, v in options.items() if k in params}
            if (
                name == "qq_file"
                and target
                and {"target_id", "target_type"} <= params.keys()
                and not getattr(bed, "_cfg", {}).get("target_id")
            ):
                # 多机器人共用模块时，自动选群可能拿到另一台机器人的群 ID。
                kwargs["target_id"] = target["target_id"]
                kwargs["target_type"] = "group" if target["kind"] == "group" else "user"
            url = await asyncio.wait_for(upload(data, **kwargs), timeout=60)
            if not isinstance(url, str):
                failures.append(f"{name} 上传失败")
                continue
            await _verify_url(client, url, data, size)
            return url
        except httpx.HTTPStatusError as exc:
            failures.append(f"{name} HTTP {exc.response.status_code}")
        except Exception as exc:
            # 签名链接和上传参数不应出现在状态命令里。
            failures.append(f"{name} {type(exc).__name__}")
    detail = "、".join(failures) or "没有已启用的图床"
    raise RuntimeError(f"差异图上传或回读失败（{detail}）")


class ChangeImages:
    def __init__(self, renderer: DiffRenderer, get_module: Callable, get_bot: Callable):
        self.renderer = renderer
        self.get_module = get_module
        self.get_bot = get_bot

    async def prepare(self, batch: dict) -> list[str]:
        hosting = self.get_module("image_hosting")
        if hosting is None:
            raise RuntimeError(
                "请安装并启用 image_hosting 图床模块，链接正常发送，差异图片将自动重试"
            )
        images = await self.renderer.render(batch["image_changes"], batch["created_at"])
        bot, target = next(
            (
                (bot, target)
                for target in batch["targets"].values()
                if (bot := self.get_bot(target["appid"])) is not None
            ),
            (None, None),
        )
        uploaded = batch.setdefault("image_uploads", {})
        messages = []
        async with httpx.AsyncClient(timeout=10) as client:
            for index, (data, width, height) in enumerate(images, 1):
                size = (width, height)
                digest = hashlib.sha256(data).hexdigest()
                url = uploaded.get(digest)
                if url:
                    try:
                        await _verify_url(client, url, data, size)
                    except Exception:
                        uploaded.pop(digest)
                        url = None
                if not url:
                    url = await _upload_verified(
                        hosting,
                        client,
                        data,
                        size,
                        f"qq_docs_{batch['id']}_{index}.png",
                        bot,
                        target,
                    )
                    uploaded[digest] = url
                messages.append(
                    f"QQ 开放平台文档变更（图片 {index}/{len(images)}）\n![文档变更 #{width}px #{height}px]({url})"
                )
        return messages
