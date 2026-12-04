"""File-aware reply extraction before the adapter sends text or attachments."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gateway.platforms.base import BasePlatformAdapter


def _scan(adapter: BasePlatformAdapter, response: str, session_key: str, ephemeral: bool):
    from gateway.platforms.base import _strip_media_directives, logger

    media_files, remainder = adapter.extract_media(response)
    media_files = adapter.filter_media_delivery_paths(media_files, session_key=session_key)
    images, text = adapter.extract_images(remainder)
    # Unknown-extension MEDIA tags remain for the bare-path detector (#34517).
    text = _strip_media_directives(text).strip()
    if images:
        logger.info("[%s] extract_images found %d image(s) in response (%d chars)",
                    adapter.name, len(images), len(remainder))
    local_files = []
    if not ephemeral:
        local_files, text = adapter.extract_local_files(text)
        local_files = adapter.filter_local_delivery_paths(local_files, session_key=session_key)
    return media_files, images, local_files, text, remainder


async def scan_reply_media(adapter: BasePlatformAdapter, response: str, session_key: str, *, ephemeral: bool):
    # The caller has bound the routed home; to_thread carries that context.
    if "/" in response or "\\" in response or "media:" in response.lower():
        return await asyncio.to_thread(_scan, adapter, response, session_key, ephemeral)
    return _scan(adapter, response, session_key, ephemeral)
