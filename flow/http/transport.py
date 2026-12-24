"""DirectHttpTransport：直连 HTTP/RPC 传输层。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from playwright.async_api import Page

from core import (
    ConfigurationError,
    FlowApiError,
    GFlowError,
    WireFormatError,
    extension_from_magic,
    get_logger,
    get_settings,
    image_dimensions,
    jpeg_exif_orientation,
)

from ..browser import (
    BrowserSessionTransport,
    get_signed_media,
    is_allowed_download_host,
)
from ..protocol import (
    BODY_SLOT,
    CREATE_CHARACTER_RPC,
    PORTRAIT_SLOT,
    UPDATE_CHARACTER_RPC,
    UPLOAD_IMAGE_RPC,
    MediaRecordInfo,
    build_create_character_payload,
    build_update_character_payload,
    centred_crop,
    get_cached_catalog,
    parse_created_character,
    parse_model_catalog,
    set_cached_catalog,
    verify_character_patch,
)
from ..schemas import (
    CreatedCharacter,
    CreditsInfo,
    EditVideoRequest,
    ExtendStartedCallback,
    GeneratedImage,
    GenerateImageRequest,
    GenerateVideoRequest,
    GenerationCheckpointObserver,
    ImageRef,
    ModelCatalog,
    TargetResolution,
    VideoResult,
    VideoStartedCallback,
    resolve_image_model,
)
from ._characters import mark_character_orphan, upload_character_image_direct
from ._gateway import InFlightGate
from ._images import (
    run_direct_images,
    run_direct_upload,
)
from ._mint import (
    PageTokenSource,
    ProjectTokens,
    arm_page,
)
from ._upscale import (
    run_direct_image_upscale,
    run_direct_video_upscale,
)
from ._video import (
    StartFrame,
    VideoJob,
    run_direct_video,
)
from .credit_cap import enforce_credit_cap, resolve_max_credits
from .route import (
    VideoWireTarget,
    resolve_image_upscale_target,
    resolve_image_wire_model,
    resolve_video_edit_target,
    resolve_video_extend_target,
    resolve_video_target,
    resolve_video_upscale_target,
)
from .rpc import fetch_media_record, page_rpc, resolve_project_characters
from .submit_policy import (
    DirectAttemptEnded,
    Indeterminate,
    RefusedNotBilled,
    not_sent,
)
from .video_edit import (
    ExtendOutcome,
    run_direct_video_edit,
    run_direct_video_extend,
    upload_video_scotty,
    wait_video_ingest_ready,
)

log = get_logger(__name__)
_T = TypeVar("_T")


class DirectHttpTransport(BrowserSessionTransport):
    """继承浏览器会话基类并以直连 HTTP/RPC 提交生图、生视频、上传与超分请求。"""

    name = "direct_http"
    _profile_dir: Path | None = None

    def __init__(self) -> None:
        super().__init__()
        self._gate = InFlightGate()
        self._token_source: PageTokenSource | None = None
        self._poll_interval_s = 5.0

    async def setup(self, profile_dir: Path, *, page: Page | None = None) -> None:
        self._profile_dir = profile_dir
        await super().setup(profile_dir, page=page)
        self._token_source = (
            None if self._page is None else self._new_token_source(self._page)
        )

    def quiesce(self) -> AbstractAsyncContextManager[None]:
        """阻塞新直连请求并等待在途请求完成（锁序：必须先 quiesce 再取 _generate_lock）。"""
        return self._gate.quiesce()

    def _new_token_source(self, page: Page) -> PageTokenSource:
        return PageTokenSource(page, lock=self._generate_lock)

    def _source_for(self, page: Page) -> PageTokenSource:
        if self._token_source is None:
            self._token_source = self._new_token_source(page)
        return self._token_source

    async def _run_direct(
        self, tokens: ProjectTokens, run: Callable[[], Awaitable[_T]]
    ) -> _T:
        """在门控槽位内执行直连尝试；被拒时丢弃对应页面。"""
        try:
            async with self._gate.slot():
                if not self._setup_done or self._page is None:
                    raise not_sent("torn_down")
                return await run()
        except DirectAttemptEnded as ended:
            if isinstance(ended.outcome, RefusedNotBilled):
                tokens.discard()
            raise

    async def generate_images(
        self,
        *,
        project_id: str | None,
        request: GenerateImageRequest,
        on_before_submit: Callable[[], None] | None = None,
    ) -> list[GeneratedImage]:
        """直连生图；前置条件不满足时抛出 DirectAttemptEnded(NotSent)。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before generate_images()"
            raise RuntimeError(msg)

        page, profile_dir = self._page, self._profile_dir
        if project_id is None:
            raise not_sent("no_project")
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        effective_request = request
        if effective_request.model is None:
            catalog = await self._load_catalog(source, project_id, profile_dir)
            effective_request = replace(
                effective_request,
                model=resolve_image_model(None, catalog=catalog),
            )
        if not resolve_image_wire_model(effective_request.model):
            raise not_sent("unsupported_shape")
        if effective_request.ref_paths:
            uploaded: list[ImageRef] = []
            for path in effective_request.ref_paths:
                try:
                    ref = await self.upload_reference(project_id=project_id, path=path)
                except DirectAttemptEnded as ended:
                    if (
                        isinstance(ended.outcome, Indeterminate)
                        and ended.error is not None
                    ):
                        ended.error.charged = "no"
                        ended.error.next_action = "none"
                        ended.error.retryable = False
                        raise ended.error from ended
                    raise
                if ref is None:
                    raise not_sent("reference_upload")
                uploaded.append(ref)
            effective_request = replace(
                effective_request,
                refs=(*effective_request.refs, *uploaded),
                ref_paths=(),
            )
        tokens = source.for_project(project_id)
        images = await self._run_direct(
            tokens,
            lambda: run_direct_images(
                tokens=tokens,
                page=page,
                project_id=project_id,
                request=effective_request,
                page_lock=self._generate_lock,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
            ),
        )
        return images

    async def upload_reference(self, *, project_id: str, path: Path) -> ImageRef | None:
        """直连上传参考图 (maseQ)；不满足直连条件时抛出 NotSent。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before upload_reference()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        tokens = source.for_project(project_id)
        return await self._run_direct(
            tokens,
            lambda: run_direct_upload(
                tokens=tokens,
                page=page,
                project_id=project_id,
                path=path,
                armed_page=lambda: source.page,
            ),
        )

    async def generate_video(
        self,
        *,
        request: GenerateVideoRequest,
        project_id: str | None = None,
        out_dir: Path | None = None,
        poll_timeout_s: float = 600.0,
        download: bool = True,
        on_started: VideoStartedCallback | None = None,
        on_before_submit: Callable[[], None] | None = None,
        frame_uploads: dict[Path, str] | None = None,
    ) -> VideoResult:
        """直连生成视频：动态解析 HTrJv 变体、校验预算并提交至对应 RPC。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before generate_video()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if project_id is None:
            raise not_sent("no_project")
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        target, total_credits = await self._resolve_video_and_budget(
            source, project_id, profile_dir, request
        )
        tokens = source.for_project(project_id)
        uploads = {} if frame_uploads is None else frame_uploads
        start: StartFrame | None = None
        end: StartFrame | None = None
        references: tuple[tuple[str, str], ...] = ()
        characters: tuple[tuple[str, str], ...] = ()
        audios: tuple[tuple[str, str], ...] = ()

        if target.rpcid in ("eb1hJf", "nprQif"):
            start = await self._resolve_frame(
                project_id,
                request.start_image,
                request.start_image_ref_id,
                target.aspect_slot,
                uploads,
            )
            if target.rpcid == "nprQif":
                end = await self._resolve_frame(
                    project_id,
                    request.end_image,
                    request.end_image_ref_id,
                    target.aspect_slot,
                    uploads,
                )
        elif target.rpcid == "MZZa6b":
            ref_list: list[tuple[str, str]] = []
            for path in request.reference_images:
                media_id = await self._upload_cached(project_id, path, uploads)
                ref_list.append((media_id, path.name))
            for uid in request.ref_names:
                ref_list.append((uid, uid))
            references = tuple(ref_list)
            if request.reference_entities or request.reference_entity_names:
                async with self._generate_lock:
                    characters = await resolve_project_characters(
                        source.page,
                        project_id,
                        request.reference_entities,
                        request.reference_entity_names,
                    )
            if request.reference_audio is not None:
                audios = ((request.reference_audio, request.reference_audio),)

        job = VideoJob(
            request=request,
            target=target,
            save=partial(self._save_clip, out_dir=out_dir),
            download=download,
            poll_timeout_s=poll_timeout_s,
            poll_interval_s=self._poll_interval_s,
            start=start,
            end=end,
            references=references,
            characters=characters,
            audios=audios,
            quoted_credits=total_credits,
            on_started=on_started,
        )
        return await self._run_direct(
            tokens,
            lambda: run_direct_video(
                tokens=tokens,
                page=page,
                project_id=project_id,
                job=job,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
            ),
        )

    async def upscale_image_direct(
        self,
        *,
        project_id: str,
        media_id: str,
        target_resolution: TargetResolution,
        on_before_submit: Callable[[], None] | None = None,
    ) -> bytes:
        """直连图片超分 (SPrCad)，返回 PNG/JPEG 字节。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before upscale_image_direct()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        catalog, credits_info = await self._load_catalog_and_credits(
            source, project_id, profile_dir
        )
        target = resolve_image_upscale_target(
            target_resolution, catalog, tier=credits_info.tier_code
        )
        if target.unit_credits and credits_info.credits < target.unit_credits:
            raise FlowApiError(
                detail=(
                    f"Insufficient Flow credits: need {target.unit_credits}, "
                    f"balance is {credits_info.credits}."
                ),
                route="batchexecute:SPrCad",
                charged="no",
            )
        async with self._generate_lock:
            info = await fetch_media_record(source.page, project_id, media_id)
        tokens = source.for_project(project_id)
        return await self._run_direct(
            tokens,
            lambda: run_direct_image_upscale(
                tokens=tokens,
                page=page,
                project_id=project_id,
                media_id=info.media_id,
                target_resolution=target_resolution,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
            ),
        )

    async def upscale_video_direct(
        self,
        *,
        project_id: str,
        media_id: str,
        scale: str = "1080p",
        max_credits: int | None = None,
        on_before_submit: Callable[[], None] | None = None,
    ) -> bytes:
        """直连视频超分/导出 (p0UkFb / QZasKb / as29s)，返回 MP4 或 GIF 字节。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before upscale_video_direct()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        catalog, credits_info = await self._load_catalog_and_credits(
            source, project_id, profile_dir
        )
        async with self._generate_lock:
            info = await fetch_media_record(source.page, project_id, media_id)
        if info.kind != "video":
            raise FlowApiError(
                detail=f"Media {media_id!r} is not a video record (kind={info.kind}).",
                route="batchexecute:as29s",
                charged="no",
                remediation_hint="Pass a video media_id to upscale_video.",
            )
        target = resolve_video_upscale_target(
            scale, info=info, catalog=catalog, tier=credits_info.tier_code
        )
        cap = resolve_max_credits(max_credits, self._configured_max_credits())
        if target.action == "upsample" and cap is not None:
            enforce_credit_cap(
                quoted=target.unit_credits,
                max_credits=cap,
                route="batchexecute:p0UkFb",
            )
        if target.unit_credits and credits_info.credits < target.unit_credits:
            raise FlowApiError(
                detail=(
                    f"Insufficient Flow credits: need {target.unit_credits}, "
                    f"balance is {credits_info.credits}."
                ),
                route="batchexecute:p0UkFb",
                charged="no",
            )
        tokens = source.for_project(project_id)
        return await self._run_direct(
            tokens,
            lambda: run_direct_video_upscale(
                tokens=tokens,
                page=page,
                project_id=project_id,
                info=info,
                target=target,
                poll_interval_s=self._poll_interval_s,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
            ),
        )

    async def extend_video_direct(  # noqa: PLR0913
        self,
        *,
        project_id: str,
        media_id: str | None = None,
        source_video: Path | None = None,
        prompt: str,
        aspect: str | None = None,
        duration: int | None = None,
        reference_images: tuple[Path, ...] = (),
        max_credits: int | None = None,
        poll_timeout_s: float = 900.0,
        on_started: ExtendStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
        on_before_submit: Callable[[], None] | None = None,
        upload_cache: dict[str, Any] | None = None,
    ) -> ExtendOutcome:
        """直连视频续写 (rqZuUc + fZytfe)，支持项目内片段与本地视频上传。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before extend_video_direct()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        catalog, credits_info = await self._load_catalog_and_credits(
            source, project_id, profile_dir
        )
        cap = resolve_max_credits(max_credits, self._configured_max_credits())
        if source_video is not None and (
            upload_cache is None or "source" not in upload_cache
        ):
            slot = 1 if (aspect or "").strip().lower() in ("9:16", "portrait") else 2
            probe = MediaRecordInfo(
                media_id="",
                project_id=project_id,
                workflow_id="",
                kind="video",
                aspect_slot=slot,
            )
            pre = resolve_video_extend_target(
                info=probe,
                catalog=catalog,
                duration=duration,
                aspect=aspect,
                tier=credits_info.tier_code,
            )
            self._check_budget(
                quoted=pre.unit_credits,
                cap=cap,
                credits=credits_info.credits,
                route="batchexecute:fZytfe",
            )

        info = await self._resolve_video_source(
            source,
            project_id,
            media_id=media_id,
            source_video=source_video,
            cache=upload_cache,
        )
        target = resolve_video_extend_target(
            info=info,
            catalog=catalog,
            duration=duration,
            aspect=aspect,
            tier=credits_info.tier_code,
        )
        self._check_budget(
            quoted=target.unit_credits,
            cap=cap,
            credits=credits_info.credits,
            route="batchexecute:fZytfe",
        )
        ref_uploads: dict[Path, str] = (
            upload_cache.setdefault("refs", {}) if upload_cache is not None else {}
        )
        references = tuple(
            [
                (await self._upload_cached(project_id, path, ref_uploads), path.name)
                for path in reference_images
            ]
        )
        tokens = source.for_project(project_id)
        return await self._run_direct(
            tokens,
            lambda: run_direct_video_extend(
                tokens=tokens,
                page=page,
                project_id=project_id,
                info=info,
                target=target,
                prompt=prompt,
                references=references,
                poll_timeout_s=poll_timeout_s,
                poll_interval_s=self._poll_interval_s,
                quoted_credits=target.unit_credits,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
                on_started=on_started,
                on_checkpoint=on_checkpoint,
            ),
        )

    async def edit_video(  # noqa: PLR0913
        self,
        request: EditVideoRequest,
        *,
        project_id: str,
        out_dir: Path | None = None,
        poll_timeout_s: float = 600.0,
        download: bool = True,
        on_started: VideoStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
        on_before_submit: Callable[[], None] | None = None,
        upload_cache: dict[str, Any] | None = None,
    ) -> VideoResult:
        """直连视频 V2V 编辑 (jIps6)，支持本地视频上传与项目内片段。"""
        del on_checkpoint
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before edit_video()"
            raise RuntimeError(msg)
        page, profile_dir = self._page, self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")
        source = self._source_for(page)
        catalog, credits_info = await self._load_catalog_and_credits(
            source, project_id, profile_dir
        )
        cap = resolve_max_credits(request.max_credits, self._configured_max_credits())
        if request.source_video is not None and (
            upload_cache is None or "source" not in upload_cache
        ):
            probe = MediaRecordInfo(
                media_id="",
                project_id=project_id,
                workflow_id="",
                kind="video",
                duration_s=3,
            )
            pre = resolve_video_edit_target(
                request, info=probe, catalog=catalog, tier=credits_info.tier_code
            )
            self._check_budget(
                quoted=pre.unit_credits,
                cap=cap,
                credits=credits_info.credits,
                route="batchexecute:jIps6",
            )

        info = await self._resolve_video_source(
            source,
            project_id,
            media_id=request.source_media_id,
            source_video=request.source_video,
            cache=upload_cache,
        )
        target = resolve_video_edit_target(
            request, info=info, catalog=catalog, tier=credits_info.tier_code
        )
        self._check_budget(
            quoted=target.unit_credits,
            cap=cap,
            credits=credits_info.credits,
            route="batchexecute:jIps6",
        )
        ref_uploads: dict[Path, str] = (
            upload_cache.setdefault("refs", {}) if upload_cache is not None else {}
        )
        references = tuple(
            [
                (await self._upload_cached(project_id, path, ref_uploads), path.name)
                for path in request.reference_images
            ]
        )
        tokens = source.for_project(project_id)
        return await self._run_direct(
            tokens,
            lambda: run_direct_video_edit(
                tokens=tokens,
                page=page,
                project_id=project_id,
                request=request,
                info=info,
                target=target,
                references=references,
                save=partial(self._save_clip, out_dir=out_dir),
                download=download,
                poll_timeout_s=poll_timeout_s,
                poll_interval_s=self._poll_interval_s,
                quoted_credits=target.unit_credits,
                armed_page=lambda: source.page,
                on_before_submit=on_before_submit,
                on_started=on_started,
            ),
        )

    def _configured_max_credits(self) -> int | None:
        profile_name = (
            self._profile_dir.name.removeprefix("profile_")
            if self._profile_dir is not None
            and self._profile_dir.name.startswith("profile_")
            else None
        )
        return get_settings().max_credits_for(profile_name)

    def _check_budget(
        self, *, quoted: int | None, cap: int | None, credits: int, route: str
    ) -> None:
        if cap is not None:
            enforce_credit_cap(quoted=quoted, max_credits=cap, route=route)
        if quoted is not None and credits < quoted:
            raise FlowApiError(
                detail=f"Insufficient Flow credits: need {quoted}, balance is {credits}.",
                route=route,
                charged="no",
            )

    async def _resolve_video_source(
        self,
        source: PageTokenSource,
        project_id: str,
        *,
        media_id: str | None,
        source_video: Path | None,
        cache: dict[str, Any] | None,
    ) -> MediaRecordInfo:
        if cache is not None and "source" in cache:
            return cache["source"]
        async with self._generate_lock:
            if media_id is not None:
                info = await fetch_media_record(source.page, project_id, media_id)
                if info.kind != "video":
                    raise ConfigurationError(
                        detail=f"Media {media_id} is {info.kind}, not a video.",
                        remediation_hint="Pass a video media_id or local video file.",
                    )
            else:
                assert source_video is not None
                uploaded_id, _ = await upload_video_scotty(
                    source.page, project_id, source_video
                )
                info = await wait_video_ingest_ready(
                    source.page, project_id, uploaded_id
                )
        if cache is not None:
            cache["source"] = info
        return info

    async def _upload_cached(
        self, project_id: str, path: Path, uploads: dict[Path, str]
    ) -> str:
        if path not in uploads:
            try:
                ref = await self.upload_reference(project_id=project_id, path=path)
            except DirectAttemptEnded as ended:
                # 仅上传阶段失败，尚未发起视频计费请求
                if isinstance(ended.outcome, Indeterminate) and ended.error is not None:
                    ended.error.charged = "no"
                    ended.error.next_action = "none"
                    ended.error.retryable = False
                    raise ended.error from ended
                raise
            if ref is None:  # pragma: no cover
                raise not_sent("start_frame_upload")
            uploads[path] = ref.name
        return uploads[path]

    async def _resolve_frame(
        self,
        project_id: str,
        path: Path | None,
        ref_id: str | None,
        aspect_slot: int,
        uploads: dict[Path, str],
    ) -> StartFrame:
        if ref_id is not None:
            return (ref_id, None)
        if path is None:  # pragma: no cover
            raise not_sent("frame_not_local")
        data = await asyncio.to_thread(path.read_bytes)
        size = image_dimensions(data)
        if size is None:
            raise not_sent("frame_dimensions")
        w, h = size
        if jpeg_exif_orientation(data) >= 5:
            w, h = h, w
        media_id = await self._upload_cached(project_id, path, uploads)
        return (media_id, centred_crop(w, h, aspect_slot=aspect_slot))

    async def _fetch_catalog_locked(
        self, page: Page, source_path: str, profile_dir: Path
    ) -> ModelCatalog:
        profile_name = profile_dir.name
        catalog = get_cached_catalog(profile_name)
        if catalog is None:
            raw_cat = await page_rpc(page, "HTrJv", source_path=source_path)
            catalog = parse_model_catalog(raw_cat)
            set_cached_catalog(profile_name, catalog)
        return catalog

    async def _load_catalog(
        self,
        source: PageTokenSource,
        project_id: str,
        profile_dir: Path,
    ) -> ModelCatalog:
        source_path = f"/project/{project_id}"
        async with self._generate_lock:
            page = source.page
            await arm_page(page, project_id)
            return await self._fetch_catalog_locked(page, source_path, profile_dir)

    async def _load_catalog_and_credits(
        self,
        source: PageTokenSource,
        project_id: str,
        profile_dir: Path,
    ) -> tuple[ModelCatalog, CreditsInfo]:
        source_path = f"/project/{project_id}"
        async with self._generate_lock:
            page = source.page
            await arm_page(page, project_id)
            catalog = await self._fetch_catalog_locked(page, source_path, profile_dir)
            raw_cred = await page_rpc(page, "nzlxg", source_path=source_path)
            credits_info = CreditsInfo.from_wire(raw_cred)
        return catalog, credits_info

    async def _resolve_video_and_budget(
        self,
        source: PageTokenSource,
        project_id: str,
        profile_dir: Path,
        request: GenerateVideoRequest,
    ) -> tuple[VideoWireTarget, int | None]:
        catalog, credits_info = await self._load_catalog_and_credits(
            source, project_id, profile_dir
        )

        target = resolve_video_target(request, catalog, tier=credits_info.tier_code)
        total_credits = (
            target.unit_credits * request.count
            if target.unit_credits is not None
            else None
        )
        cap = resolve_max_credits(request.max_credits, self._configured_max_credits())
        if cap is not None:
            enforce_credit_cap(
                quoted=total_credits,
                max_credits=cap,
                route=f"batchexecute:{target.rpcid}",
            )
        if total_credits is not None and credits_info.credits < total_credits:
            raise FlowApiError(
                detail=(
                    f"Insufficient Flow credits: need {total_credits}, "
                    f"balance is {credits_info.credits}."
                ),
                route=f"batchexecute:{target.rpcid}",
                charged="no",
            )
        return target, total_credits

    async def _fetch_character_image_bytes(
        self,
        source: PageTokenSource,
        project_id: str,
        media_id: str,
    ) -> bytes:
        async with self._generate_lock:
            info = await fetch_media_record(source.page, project_id, media_id)
            if info.kind != "image" or not info.image_url:
                raise ConfigurationError(
                    detail=(
                        f"Media {media_id!r} in project {project_id!r} is not a downloadable image "
                        f"(kind={info.kind})."
                    ),
                    remediation_hint=(
                        "Pass an image media_id from the same project or a local image path."
                    ),
                )
            if not is_allowed_download_host(info.image_url):
                raise WireFormatError(
                    detail=f"Refusing to download image from disallowed host for {media_id!r}.",
                    route="batchexecute:as29s",
                )
            resp = await get_signed_media(
                source.page,
                info.image_url,
                media_id=media_id,
                route="flow-content.google",
                max_redirects=2,
                remediation=(
                    "Pass a local image path or verify the media_id exists in this project."
                ),
            )
            if resp.status >= 300:
                raise WireFormatError(
                    detail=f"Signed image URL returned HTTP {resp.status}",
                    status=resp.status,
                    route="flow-content.google",
                )
            body = await resp.body()
            if extension_from_magic(body[:12]) is None:
                raise WireFormatError(
                    detail=f"Media {media_id!r} bytes did not match a supported image format",
                    route="flow-content.google",
                )
            return body

    async def _upload_character_slot(
        self,
        source: PageTokenSource,
        profile_dir: Path,
        project_id: str,
        entity_id: str,
        slot: int,
        image: Path | tuple[bytes, str],
    ) -> tuple[str, str]:
        assert self._page is not None
        page = self._page
        kwargs: dict[str, Any] = (
            {"path": image}
            if isinstance(image, Path)
            else {"image_bytes": image[0], "filename": image[1]}
        )
        label = image.name if isinstance(image, Path) else image[1]
        for attempt in (1, 2):
            tokens = source.for_project(project_id)
            try:
                return await self._run_direct(
                    tokens,
                    lambda tok=tokens: upload_character_image_direct(
                        tokens=tok,
                        page=page,
                        project_id=project_id,
                        entity_id=entity_id,
                        slot=slot,
                        armed_page=lambda: source.page,
                        **kwargs,
                    ),
                )
            except DirectAttemptEnded as ended:
                if isinstance(ended.outcome, RefusedNotBilled) and attempt == 1:
                    continue
                if ended.error is not None:
                    raise ended.error from ended
                raise FlowApiError(
                    detail=f"Character image upload failed ({ended.outcome}).",
                    route=f"batchexecute:{UPLOAD_IMAGE_RPC}",
                    charged="no",
                ) from ended
        raise FlowApiError(
            detail=f"Character image upload failed after 2 attempts for {label}.",
            route=f"batchexecute:{UPLOAD_IMAGE_RPC}",
            charged="no",
        )

    async def create_character_direct(  # noqa: PLR0913
        self,
        *,
        project_id: str,
        name: str,
        portrait: Path | str,
        body: Path | str | None = None,
        voice: str | None = None,
        personality: str | None = None,
    ) -> CreatedCharacter:
        """直连创建角色并上传头像/全身像、更新名称/性格/音色。"""
        if not self._setup_done or self._page is None:
            msg = "DirectHttpTransport.setup() must be called before create_character_direct()"
            raise RuntimeError(msg)
        profile_dir = self._profile_dir
        if profile_dir is None:
            raise not_sent("no_profile_dir")

        source = self._source_for(self._page)
        # 创建实体前先取回并校验图片字节，避免 media_id 无效留下孤儿角色
        portrait_input: Path | tuple[bytes, str] = (
            (
                await self._fetch_character_image_bytes(source, project_id, portrait),
                portrait,
            )
            if isinstance(portrait, str)
            else portrait
        )
        body_input: Path | tuple[bytes, str] | None = None
        if body is not None:
            body_input = (
                (
                    await self._fetch_character_image_bytes(source, project_id, body),
                    body,
                )
                if isinstance(body, str)
                else body
            )

        source_path = f"/project/{project_id}"
        async with self._generate_lock:
            create_frame = await page_rpc(
                source.page,
                CREATE_CHARACTER_RPC,
                build_create_character_payload(project_id, display_name=name),
                source_path=source_path,
            )
        created = parse_created_character(create_frame, project_id=project_id)
        entity_id = created.entity_id

        workflows: list[str] = []
        media_ids: list[str] = []
        try:
            p_wf, p_mid = await self._upload_character_slot(
                source,
                profile_dir,
                project_id,
                entity_id,
                PORTRAIT_SLOT,
                portrait_input,
            )
            workflows.append(p_wf)
            media_ids.append(p_mid)

            if body_input is not None:
                b_wf, b_mid = await self._upload_character_slot(
                    source, profile_dir, project_id, entity_id, BODY_SLOT, body_input
                )
                workflows.append(b_wf)
                media_ids.append(b_mid)

            need_name = created.display_name != name
            if need_name or personality is not None or voice is not None:
                patch_name = name if need_name else None
                patch_payload = build_update_character_payload(
                    project_id,
                    entity_id,
                    name=patch_name,
                    personality=personality,
                    voice=voice,
                )
                async with self._generate_lock:
                    patch_frame = await page_rpc(
                        source.page,
                        UPDATE_CHARACTER_RPC,
                        patch_payload,
                        source_path=source_path,
                    )
                verify_character_patch(
                    patch_frame,
                    entity_id=entity_id,
                    name=patch_name,
                    personality=personality,
                    voice=voice,
                )
        except GFlowError as exc:
            raise mark_character_orphan(
                exc, entity_id=entity_id, project_id=project_id
            ) from exc

        return CreatedCharacter(
            entity_id=entity_id,
            workflow_ids=tuple(workflows),
            media_ids=tuple(media_ids),
        )
