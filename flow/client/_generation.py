"""Generation surface: images and videos, status polling, downloads, credits."""

from collections.abc import Awaitable
from dataclasses import replace as _dataclass_replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast
from urllib.parse import urlsplit, urlunsplit

import httpx

from auth import context_http_get
from core import (
    ContentPolicyError,
    NetworkError,
    WireFormatError,
    adjust_key_extension,
    get_logger,
    looks_like_video,
    write_asset_async,
)

from ..browser import is_allowed_download_host
from ..http import DirectHttpTransport, VisibilitySetting, page_rpc
from ..protocol import parse_model_catalog
from ..schemas import (
    IMAGES_MISSING_HINT,
    CreditsInfo,
    EditVideoRequest,
    FlowTransportStrategy,
    GeneratedImage,
    GenerateImageRequest,
    GenerateVideoRequest,
    GenerationCheckpoint,
    GenerationCheckpointObserver,
    ModelCatalog,
    VideoCapableTransport,
    VideoEditCapableTransport,
    VideoResult,
    VideoStarted,
    VideoStartedCallback,
)
from ._retry_flow import (
    DirectImages,
    RetryHost,
    run_with_retry,
)
from ._session import (
    make_instance,
    raise_for_non_retryable,
)
from ._workspace import (
    WorkspaceSurface,
)

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

logger = get_logger(__name__)


# 视频状态轮询最小间隔（秒）
_MIN_VIDEO_POLL_INTERVAL_S = 5.0

_ObservedT = TypeVar("_ObservedT")


def _dc_replace[DataclassT: "DataclassInstance"](
    obj: DataclassT, /, **changes: Any
) -> DataclassT:
    """Typed wrapper over ``dataclasses.replace`` preserving the input type."""
    return _dataclass_replace(obj, **changes)


def _note_submit_attempted(
    on_checkpoint: GenerationCheckpointObserver | None, *, through_retry: bool
) -> None:
    """Write ``submit_attempted``, unless the retry loop will write it itself."""
    if on_checkpoint is not None and not through_retry:
        on_checkpoint(GenerationCheckpoint(phase="submit_attempted"))


def _relay_remote_started(
    on_started: VideoStartedCallback | None,
    on_checkpoint: GenerationCheckpointObserver | None,
) -> VideoStartedCallback | None:
    """``on_started``, preceded by a ``remote_started`` checkpoint when there is an observer."""
    if on_checkpoint is None:
        return on_started
    observer: GenerationCheckpointObserver = on_checkpoint

    def _relay(started: VideoStarted) -> Awaitable[None] | None:
        observer(
            GenerationCheckpoint(
                phase="remote_started",
                operation_id=started.flow_operation_id,
                media_ids=(started.media_id,),
            ),
        )
        return on_started(started) if on_started is not None else None

    return _relay


def _strip_query(url: str) -> str:
    """Return ``url`` with its query string and fragment removed."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _validate_fife_url(url: str) -> None:
    """Reject non-HTTPS URLs and hosts outside Google's CDN namespace (SSRF guard)."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        msg = f"Refusing non-HTTPS download URL: scheme={parts.scheme!r}"
        raise ValueError(msg)
    host = (parts.hostname or "").lower()
    if not (is_allowed_download_host(url) or host.endswith(".google")):
        msg = f"Refusing download from unexpected host: {host!r}"
        raise ValueError(msg)


def _validate_fife_final_url(url: str) -> None:
    """Refuse a download whose redirects ended off Google's hosts."""
    try:
        _validate_fife_url(url)
    except ValueError:
        parts = urlsplit(url)
        msg = (
            f"Refusing image download redirected to {parts.scheme}://{parts.hostname!r}"
        )
        raise ValueError(msg) from None


class GenerationSurface(WorkspaceSurface):
    async def get_credits(self) -> CreditsInfo:
        """Return the profile's current Flow credit balance."""
        page = await self._checkout_page()
        try:
            payload = await page_rpc(page, "nzlxg")
            return CreditsInfo.from_wire(payload)
        finally:
            self._checkin_page(page)

    async def get_model_catalog(self) -> ModelCatalog:
        """Return the profile's live Flow model catalog via ``HTrJv``."""
        page = await self._checkout_page()
        try:
            payload = await page_rpc(page, "HTrJv")
            return parse_model_catalog(payload)
        finally:
            self._checkin_page(page)

    async def download_image(self, image: GeneratedImage, out_path: Path) -> Path:
        """Download a generated image's signed ``fifeUrl`` to local disk or cloud storage."""
        _validate_fife_url(image.fife_url)
        route = _strip_query(image.fife_url)

        async def attempt() -> Any:
            page = await self._checkout_page()
            try:
                return await context_http_get(
                    page.context,
                    image.fife_url,
                    max_redirects=2,
                    max_retries=2,
                    timeout_s=120.0,
                )
            except httpx.HTTPError as exc:
                raise NetworkError(
                    detail=f"Image download failed ({type(exc).__name__})",
                    route=route,
                    retryable=False,
                ) from exc
            finally:
                self._checkin_page(page)

        try:
            resp = await self._run_with_retry(attempt, route=route)
        except NetworkError as exc:
            # 图像已生成并计费，禁止自动重跑
            exc.retryable = False
            raise
        _validate_fife_final_url(str(resp.url))
        if resp.status >= 400:
            raise_for_non_retryable(resp, await resp.text(), route=route)
        body = await resp.body()

        # 防止对话式生成误出视频字节被当作图片保存
        if looks_like_video(body):
            raise WireFormatError(
                detail=(
                    "image download returned video content (ISO-BMFF/WebM magic bytes) — "
                    "rephrase the prompt so Flow generates an image instead of a video."
                ),
                route=route,
            )

        target = adjust_key_extension(out_path, body)
        await write_asset_async(target, body)
        return target

    async def _drive_images_generation(
        self,
        *,
        project_id: str,
        req: GenerateImageRequest,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> list[GeneratedImage]:
        """Submit image generation once and return all generated images."""
        if self.transport is None:
            msg = "FlowApiClient.transport is None — call generate_image inside 'async with client'"
            raise RuntimeError(
                msg,
            )
        images = await self._submit_images(
            project_id=project_id,
            request=req,
            on_checkpoint=on_checkpoint,
        )
        if not images:
            raise ContentPolicyError(
                detail="empty media[]",
                instance=make_instance(),
                route="batchexecute:ogiZ0b",
            )
        if len(images) < req.count:
            # 部分图片已生成并可能计费，保留结果并记录告警
            logger.warning(
                "client.images_missing",
                requested=req.count,
                returned=len(images),
                hint=IMAGES_MISSING_HINT,
            )
        if on_checkpoint is not None:
            on_checkpoint(
                GenerationCheckpoint(
                    phase="remote_started",
                    media_ids=tuple(img.media_name for img in images),
                    workflow_ids=tuple(img.workflow_id for img in images),
                ),
            )
        return images

    async def _submit_images(
        self,
        *,
        project_id: str,
        request: GenerateImageRequest,
        on_checkpoint: GenerationCheckpointObserver | None,
    ) -> list[GeneratedImage]:
        """Send the image request, routing through the refusal retry loop when supported."""
        if isinstance(self.transport, DirectHttpTransport):
            return await self._images_through_retry(
                project_id=project_id,
                request=request,
                on_checkpoint=on_checkpoint,
            )
        if on_checkpoint is not None:
            on_checkpoint(GenerationCheckpoint(phase="submit_attempted"))
        images = await cast("FlowTransportStrategy", self.transport).generate_images(
            project_id=project_id,
            request=request,
        )
        return [self._observed(i, retried=False) for i in images]

    async def _images_through_retry(
        self,
        *,
        project_id: str,
        request: GenerateImageRequest,
        on_checkpoint: GenerationCheckpointObserver | None,
    ) -> list[GeneratedImage]:
        """Run direct-capable image generation through the refusal retry loop."""

        def transport() -> DirectImages:
            return cast("DirectImages", self.transport)  # relaunch 会替换 transport

        return await run_with_retry(
            cast("RetryHost", self),
            direct=lambda before: transport().generate_images(
                project_id=project_id,
                request=request,
                on_before_submit=before,
            ),
            setting=VisibilitySetting(self.settings.browser_visibility),
            on_checkpoint=on_checkpoint,
            observe=lambda images, retried: [
                self._observed(i, retried) for i in images
            ],
        )

    async def _drive_image_generation(
        self,
        *,
        project_id: str,
        req: GenerateImageRequest,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> GeneratedImage:
        """Single-image shortcut forcing ``count=1`` and warning if extra images are returned."""
        req_one: GenerateImageRequest = _dc_replace(req, count=1)
        images = await self._drive_images_generation(
            project_id=project_id,
            req=req_one,
            on_checkpoint=on_checkpoint,
        )
        if len(images) > 1:
            logger.warning(
                "client.generate_image_extra_returned",
                requested=1,
                returned=len(images),
                extra_media_ids=[img.media_name for img in images[1:]],
                hint=(
                    "Flow generated more images than requested — the "
                    "generation-settings panel selector may have missed and Flow "
                    "used its own default count. The extra image(s) were billed "
                    "to your account but not saved."
                ),
            )
        return images[0]

    async def generate_image(
        self,
        *,
        project_id: str | None = None,
        req: GenerateImageRequest,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> GeneratedImage:
        """Single-shot image generation; creates a project when ``project_id`` is ``None``."""
        try:
            resolved_project_id: str
            if project_id is None:
                project = await self.create_project()
                resolved_project_id = project.project_id
            else:
                resolved_project_id = project_id
            return await self._drive_image_generation(
                project_id=resolved_project_id,
                req=req,
                on_checkpoint=on_checkpoint,
            )
        except Exception as e:
            await self._raise_with_incident(e, phase="image_generation")

    async def generate_images_batch(
        self,
        *,
        project_id: str | None = None,
        req: GenerateImageRequest,
        count: int = 1,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> list[GeneratedImage]:
        """Generate ``count`` (1–4) images in one submission; creates a project if needed."""
        if not 1 <= count <= 4:
            msg = f"count must be between 1 and 4, got {count}"
            raise ValueError(msg)

        try:
            resolved_project_id: str
            if project_id is None:
                project = await self.create_project()
                resolved_project_id = project.project_id
            else:
                resolved_project_id = project_id

            req_with_count: GenerateImageRequest = _dc_replace(req, count=count)
            return await self._drive_images_generation(
                project_id=resolved_project_id,
                req=req_with_count,
                on_checkpoint=on_checkpoint,
            )
        except Exception as e:
            await self._raise_with_incident(e, phase="image_batch")

    async def generate_video(
        self,
        *,
        req: GenerateVideoRequest,
        project_id: str | None = None,
        out_dir: Path | None = None,
        poll_timeout_s: float = 600.0,
        download: bool = True,
        on_started: VideoStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> VideoResult:
        """Generate a video via the transport's ``generate_video`` method."""
        if self.transport is None:
            msg = "FlowApiClient.transport is None - call generate_video inside 'async with client'"
            raise RuntimeError(
                msg,
            )
        if not isinstance(self.transport, VideoCapableTransport):
            msg = f"transport {type(self.transport).__name__} does not support video generation"
            raise RuntimeError(
                msg,
            )

        if project_id is None:
            try:
                project_id = (await self.create_project()).project_id
            except Exception as e:
                await self._raise_with_incident(e, phase="video_generation")

        through_retry = isinstance(self.transport, DirectHttpTransport)
        _note_submit_attempted(on_checkpoint, through_retry=through_retry)
        wrapped_on_started = _relay_remote_started(on_started, on_checkpoint)

        try:
            if through_retry:
                return await self._video_through_retry(
                    request=req,
                    project_id=project_id,
                    out_dir=out_dir,
                    poll_timeout_s=poll_timeout_s,
                    download=download,
                    on_started=wrapped_on_started,
                    on_checkpoint=on_checkpoint,
                )
            video = await self.transport.generate_video(
                request=req,
                project_id=project_id,
                out_dir=out_dir,
                poll_timeout_s=poll_timeout_s,
                download=download,
                on_started=wrapped_on_started,
            )
            return self._observed(video, retried=False)

        except Exception as e:
            await self._raise_with_incident(e, phase="video_generation")

    def _observed(self, result: _ObservedT, retried: bool) -> _ObservedT:
        """Stamp the path a result took (visibility, retried) and log it."""
        if not isinstance(result, (GeneratedImage, VideoResult)):
            return result
        stamped = _dc_replace(result, visibility=self.visibility.value, retried=retried)
        logger.info(
            "generation.path",
            route=stamped.route,
            visibility=stamped.visibility,
            retried=stamped.retried,
        )
        return cast("_ObservedT", stamped)

    async def _video_through_retry(
        self,
        *,
        request: GenerateVideoRequest,
        project_id: str,
        out_dir: Path | None,
        poll_timeout_s: float,
        download: bool,
        on_started: VideoStartedCallback | None,
        on_checkpoint: GenerationCheckpointObserver | None,
    ) -> VideoResult:
        """Run direct-capable video generation through the refusal retry loop.

        ``frame_uploads`` is scoped to this call so retries reuse the uploaded start frame.
        """
        frame_uploads: dict[Path, str] = {}

        def transport() -> DirectHttpTransport:
            return cast(
                "DirectHttpTransport", self.transport
            )  # relaunch 会替换 transport

        return await run_with_retry(
            cast("RetryHost", self),
            direct=lambda before: transport().generate_video(
                request=request,
                project_id=project_id,
                out_dir=out_dir,
                poll_timeout_s=poll_timeout_s,
                download=download,
                on_started=on_started,
                on_before_submit=before,
                frame_uploads=frame_uploads,
            ),
            setting=VisibilitySetting(self.settings.browser_visibility),
            on_checkpoint=on_checkpoint,
            observe=self._observed,
        )

    async def edit_video(  # noqa: PLR0913
        self,
        *,
        req: EditVideoRequest,
        project_id: str,
        out_dir: Path | None = None,
        poll_timeout_s: float = 600.0,
        download: bool = True,
        on_started: VideoStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> VideoResult:
        """Run a video-to-video edit via direct RPC (jIps6)."""
        from ..http import validate_edit_inputs

        if self.transport is None:
            msg = "FlowApiClient.transport is None - call edit_video inside 'async with client'"
            raise RuntimeError(msg)
        if not isinstance(self.transport, VideoEditCapableTransport):
            msg = f"transport {type(self.transport).__name__} does not support video editing"
            raise RuntimeError(msg)
        await validate_edit_inputs(req)
        wrapped_on_started = _relay_remote_started(on_started, on_checkpoint)
        try:
            if isinstance(self.transport, DirectHttpTransport):
                upload_cache: dict[str, Any] = {}

                def transport() -> DirectHttpTransport:
                    return cast("DirectHttpTransport", self.transport)

                return await run_with_retry(
                    cast("RetryHost", self),
                    direct=lambda before: transport().edit_video(
                        request=req,
                        project_id=project_id,
                        out_dir=out_dir,
                        poll_timeout_s=poll_timeout_s,
                        download=download,
                        on_started=wrapped_on_started,
                        on_checkpoint=on_checkpoint,
                        on_before_submit=before,
                        upload_cache=upload_cache,
                    ),
                    setting=VisibilitySetting(self.settings.browser_visibility),
                    on_checkpoint=on_checkpoint,
                    observe=self._observed,
                )

            _note_submit_attempted(on_checkpoint, through_retry=False)
            result = await self.transport.edit_video(
                request=req,
                project_id=project_id,
                out_dir=out_dir,
                poll_timeout_s=poll_timeout_s,
                download=download,
                on_started=wrapped_on_started,
                on_checkpoint=on_checkpoint,
            )
            return self._observed(result, retried=False)
        except Exception as e:
            await self._raise_with_incident(e, phase="video_edit")
