"""直连图片生成 (ogiZ0b) 与图片上传 (maseQ)。"""

import asyncio
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from playwright.async_api import Page

from core import WireFormatError, extension_from_magic, get_logger

from ..protocol import (
    build_image_generation_body,
    build_image_upload_body,
    extract_upload_media_id,
    parse_image_generation_reply,
)
from ..schemas import (
    GeneratedImage,
    GenerateImageRequest,
    ImageRef,
)
from ._gateway import SubmitAttempt
from .route import resolve_image_wire_model
from .rpc import page_tokens, resolve_project_characters
from .submit_policy import RecaptchaTokenSource

log = get_logger(__name__)

_RECONCILE_HINT = (
    "Flow may have accepted this image request before the error, so Nagare did not resend "
    "it. Check the project in Flow for the new image before running the command again."
)
_UPLOAD_RECONCILE_HINT = (
    "Flow may have stored this upload before the error, so Nagare did not resend it. Check "
    "the project in Flow for the uploaded image before running the command again."
)
_SUBMIT = ("ogiZ0b", "IMAGE_GENERATION", "image submit", _RECONCILE_HINT)
_UPLOAD = ("maseQ", "UPLOAD_IMAGE", "image upload", _UPLOAD_RECONCILE_HINT)
# 按文件头字节决定上传 MIME，避免扩展名不符
_UPLOAD_MIME = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


async def run_direct_images(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    request: GenerateImageRequest,
    page_lock: asyncio.Lock,
    armed_page: Callable[[], Page],
    on_before_submit: Callable[[], None] | None = None,
) -> list[GeneratedImage]:
    """执行单次直连生图：读取会话、签发 token、构建并发送 ogiZ0b、解析结果。"""
    del page
    started = time.perf_counter()
    characters: tuple[tuple[str, str], ...] = ()
    if request.reference_entities or request.reference_entity_names:
        ids, names = request.reference_entities, request.reference_entity_names
        if len(ids) == len(names) > 0 and all(ids) and all(names):
            characters = tuple(zip(ids, names, strict=True))
        else:
            async with page_lock:
                characters = await resolve_project_characters(
                    armed_page(), project_id, ids, names
                )

    attempt = SubmitAttempt(_SUBMIT, tokens, on_before_submit=on_before_submit)
    wire_model = resolve_image_wire_model(request.model)
    batch_id = str(uuid.uuid4()).upper()
    entry_seeds = tuple(1 + secrets.randbelow(2**31 - 1) for _ in range(request.count))
    references = tuple((ref.name, ref.display_name) for ref in request.refs)

    async with attempt:
        mint_started = time.perf_counter()
        token = await attempt.mint()
        mint_ms = int((time.perf_counter() - mint_started) * 1000)
        target_page = armed_page()
        shell = await page_tokens(target_page, project_id, at="direct.ogiZ0b")
        body = build_image_generation_body(
            prompt=request.prompt,
            model=wire_model,
            project_id=project_id,
            recaptcha_token=token,
            at_token=shell.at,
            batch_id=batch_id,
            entry_seeds=entry_seeds,
            aspect=request.aspect,
            references=references,
            characters=characters,
            resolution=request.resolution,
            thinking_level=request.thinking_level,
        )
        log.info(
            "direct.frame_built",
            model=wire_model,
            prompt_length=len(request.prompt),
            count=request.count,
        )
        post_started = time.perf_counter()
        status, response_text = await attempt.send_page(
            target_page, "ogiZ0b", f"/project/{project_id}", shell, body
        )
        log.info(
            "direct.image_post",
            status=status,
            mint_ms=mint_ms,
            post_ms=int((time.perf_counter() - post_started) * 1000),
            total_ms=int((time.perf_counter() - started) * 1000),
        )
        images = parse_image_generation_reply(response_text, request)
    return [replace(img, transport="direct_http") for img in images]


async def send_image_upload(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    path: Path | None = None,
    image_bytes: bytes | None = None,
    filename: str | None = None,
    entity_slot: tuple[str, int] | None = None,
    armed_page: Callable[[], Page] | None = None,
) -> tuple[str, str]:
    """执行单次直连图片上传 (maseQ) 并返回 ``(display_name, response_text)``。"""
    attempt = SubmitAttempt(_UPLOAD, tokens)
    if image_bytes is not None:
        image = image_bytes
        ext = extension_from_magic(image[:12]) or ".png"
        stem = Path(filename).stem if filename else "media"
        display_name = f"{stem}-{secrets.token_hex(4)}{ext}"
    else:
        assert path is not None
        image = await asyncio.to_thread(path.read_bytes)
        display_name = f"{path.stem}-{secrets.token_hex(4)}{path.suffix}"
    mime = _UPLOAD_MIME[extension_from_magic(image[:12]) or ".png"]
    request_ids = (str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper())

    async with attempt:
        token = await attempt.mint()
        target_page = armed_page() if armed_page is not None else page
        shell = await page_tokens(target_page, project_id, at="direct.maseQ")
        body = build_image_upload_body(
            project_id=project_id,
            recaptcha_token=token,
            at_token=shell.at,
            image_bytes=image,
            mime=mime,
            display_name=display_name,
            request_ids=request_ids,
            entity_slot=entity_slot,
        )
        _, response_text = await attempt.send_page(
            target_page, "maseQ", f"/project/{project_id}", shell, body
        )
    return display_name, response_text


async def run_direct_upload(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    path: Path,
    armed_page: Callable[[], Page] | None = None,
) -> ImageRef:
    """执行单次直连图片上传 (maseQ)。"""
    started = time.perf_counter()
    display_name, response_text = await send_image_upload(
        tokens=tokens,
        page=page,
        project_id=project_id,
        path=path,
        armed_page=armed_page,
    )
    media_id = extract_upload_media_id(response_text)
    if media_id is None:
        raise WireFormatError(
            detail="direct maseQ upload returned no media id",
            route="batchexecute:maseQ",
        )
    log.info("direct.upload", total_ms=int((time.perf_counter() - started) * 1000))
    return ImageRef(name=media_id, display_name=display_name, in_project=True)
