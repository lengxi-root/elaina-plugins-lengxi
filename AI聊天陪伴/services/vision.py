"""将 QQ 临时图片转为各视觉接口均可接收的内联数据。"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from urllib.parse import urljoin

import aiohttp

from .network_tools import NetworkToolError, SafeResolver, validate_url

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 32_000_000
MAX_EDGE = 1536
MAX_INLINE_BYTES = 1024 * 1024
_resize_slots = asyncio.Semaphore(2)


class ImageInputError(ValueError):
    """下载或解码图片失败。异常信息不包含 QQ 临时链接。"""


def _compact(data: bytes) -> tuple[str, bytes]:
    from PIL import Image, ImageOps

    with Image.open(BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as src:
        if src.width * src.height > MAX_PIXELS:
            raise ImageInputError("图片像素数过大")
        # 动图只解码首帧；缩小后再转换颜色空间，避免原图的多份内存副本。
        original_size = src.size
        src.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        src.load()
        if (
            src.format in ("JPEG", "PNG")
            and not getattr(src, "is_animated", False)
            and src.size == original_size
            and len(data) <= 384 * 1024
            and not src.getexif()
            and not src.info.get("exif")
        ):
            return "image/" + src.format.lower(), data
        image = ImageOps.exif_transpose(src)
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")
        for edge, quality in ((MAX_EDGE, 86), (1280, 76), (960, 70)):
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            buf = BytesIO()
            image.save(buf, format="JPEG", quality=quality)
            if buf.tell() <= MAX_INLINE_BYTES:
                return "image/jpeg", buf.getvalue()
    raise ImageInputError("图片压缩后仍过大")


def image_data_url(data: bytes) -> str:
    try:
        mime, compact = _compact(data)
    except ImageInputError:
        raise
    except Exception as exc:
        raise ImageInputError(f"图片解码失败 ({type(exc).__name__})") from exc
    return f"data:{mime};base64," + base64.b64encode(compact).decode("ascii")


async def download_images(urls: list[str]) -> list[str]:
    if not urls:
        return []
    try:
        async with asyncio.timeout(25):
            return await _download(urls)
    except ImageInputError:
        raise
    except (aiohttp.ClientError, OSError, ValueError, NetworkToolError) as exc:
        raise ImageInputError(f"图片下载失败 ({type(exc).__name__})") from exc


async def _download(urls: list[str]) -> list[str]:
    connector = aiohttp.TCPConnector(resolver=SafeResolver(), ttl_dns_cache=0)
    timeout = aiohttp.ClientTimeout(total=15, connect=6)
    result = []
    total_bytes = 0
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        for url in urls:
            current = validate_url(url)
            for _ in range(4):
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            raise ValueError("图片重定向缺少目标地址")
                        current = validate_url(urljoin(current, location))
                        continue
                    if response.status != 200:
                        raise ImageInputError(f"图片下载失败: HTTP {response.status}")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        total_bytes += len(chunk)
                        if len(data) > MAX_IMAGE_BYTES or total_bytes > MAX_TOTAL_BYTES:
                            raise ImageInputError(
                                "图片超过单张 10MB 或本轮总计 15MB 限制"
                            )
                    async with _resize_slots:
                        result.append(
                            await asyncio.to_thread(image_data_url, bytes(data))
                        )
                    break
            else:
                raise ValueError("图片重定向次数过多")
    return result
