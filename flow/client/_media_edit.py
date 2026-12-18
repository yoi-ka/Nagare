"""Media edit surface: upscale and extend an existing image or clip."""

import uuid
from pathlib import Path
from typing import Any, cast

from core import (
    ConfigurationError,
    adjust_key_extension,
    extension_from_magic,
    get_logger,
    write_asset_async,
)

from ..http import (
    DirectHttpTransport,
    ExtendOutcome,
    VisibilitySetting,
    page_decompose_layers,
    page_generate_svg,
    page_get_layered_svg,
    validate_extend_inputs,
)
from ..protocol import (
    LayeredSvgResult,
    build_data_uri,
    inline_svg_images,
)
from ..schemas import (
    ExtendStartedCallback,
    GenerationCheckpointObserver,
    ImageAspect,
    TargetResolution,
    UpsampleImageRequest,
    is_media_uuid,
)
from ._generation import (
    GenerationSurface,
)
from ._retry_flow import RetryHost, run_with_retry

logger = get_logger(__name__)


class MediaEditSurface(GenerationSurface):

    async def upsample_image(
        self,
        *,
        media_id: str,
        project_id: str,
        target_resolution: TargetResolution,
        out_path: Path,
    ) -> Path:
        """Upscale a generated image with incident boundary."""
        try:
            return await self._upsample_image_impl(
                media_id=media_id,
                project_id=project_id,
                target_resolution=target_resolution,
                out_path=out_path,
            )
        except Exception as e:
            await self._raise_with_incident(e, phase="image_upscale")

    async def _upsample_image_impl(
        self,
        *,
        media_id: str,
        project_id: str,
        target_resolution: TargetResolution,
        out_path: Path,
    ) -> Path:
        """直连超分图片至 2K/4K 并写入 ``out_path``。"""
        UpsampleImageRequest(
            media_id=media_id,
            project_id=project_id,
            target_resolution=target_resolution,
        )
        logger.info(
            "image.upscale_started",
            media_id=media_id,
            resolution=target_resolution.name,
        )

        def transport() -> DirectHttpTransport:
            return cast("DirectHttpTransport", self.transport)

        image_bytes = await run_with_retry(
            cast("RetryHost", self),
            direct=lambda before: transport().upscale_image_direct(
                project_id=project_id,
                media_id=media_id,
                target_resolution=target_resolution,
                on_before_submit=before,
            ),
            setting=VisibilitySetting(self.settings.browser_visibility),
        )
        target = self._write_target(out_path)
        target = adjust_key_extension(target, image_bytes)
        await write_asset_async(target, image_bytes)
        logger.info(
            "image.upscale_completed",
            media_id=media_id,
            resolution=target_resolution.name,
            bytes=len(image_bytes),
        )
        return target

    async def upsample_video(
        self,
        *,
        media_id: str,
        project_id: str,
        scale: str = "1080p",
        max_credits: int | None = None,
        out_path: Path,
    ) -> Path:
        """直连超分或导出视频至 4k、1080p、720p 或 270p GIF。"""
        logger.info(
            "video.upscale_started",
            media_id=media_id,
            scale=scale,
        )
        try:
            video_bytes = await self._upscale_through_retry(
                project_id, media_id, scale, max_credits=max_credits
            )
            ext = ".gif" if scale.strip().lower() == "270p" else ".mp4"
            if out_path.suffix.lower() != ext:
                out_path = out_path.with_suffix(ext)

            target = self._write_target(out_path)
            await write_asset_async(target, video_bytes)
            logger.info(
                "video.upscale_completed",
                media_id=media_id,
                scale=scale,
                bytes=len(video_bytes),
            )
            return target
        except Exception as exc:
            await self._raise_with_incident(exc, phase="video_upscale")

    async def _upscale_through_retry(
        self,
        project_id: str,
        media_id: str,
        scale: str,
        *,
        max_credits: int | None = None,
    ) -> bytes:
        """经拒绝重试环执行直连视频超分/导出。"""

        def transport() -> DirectHttpTransport:
            return cast("DirectHttpTransport", self.transport)

        return await run_with_retry(
            cast("RetryHost", self),
            direct=lambda before: transport().upscale_video_direct(
                project_id=project_id,
                media_id=media_id,
                scale=scale,
                max_credits=max_credits,
                on_before_submit=before,
            ),
            setting=VisibilitySetting(self.settings.browser_visibility),
        )

    async def extend_video_migrated(  # noqa: PLR0913
        self,
        *,
        media_id: str | None = None,
        source_video: Path | None = None,
        project_id: str,
        prompt: str,
        aspect: str | None = None,
        duration: int | None = None,
        reference_images: tuple[Path, ...] = (),
        out_path: Path,
        on_started: ExtendStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
        poll_timeout_s: float = 900.0,
        max_credits: int | None = None,
    ) -> tuple[ExtendOutcome, Path | None]:
        """Run one video extend segment via direct RPC (rqZuUc + fZytfe).

        Returns ``(outcome, out_path)`` where ``out_path`` is ``None`` if unfinished.
        """
        await validate_extend_inputs(
            media_id=media_id,
            source_video=source_video,
            duration=duration,
            reference_images=reference_images,
            max_credits=max_credits,
        )
        upload_cache: dict[str, Any] = {}

        def transport() -> DirectHttpTransport:
            return cast("DirectHttpTransport", self.transport)

        try:
            outcome = await run_with_retry(
                cast("RetryHost", self),
                direct=lambda before: transport().extend_video_direct(
                    project_id=project_id,
                    media_id=media_id,
                    source_video=source_video,
                    prompt=prompt,
                    aspect=aspect,
                    duration=duration,
                    reference_images=reference_images,
                    max_credits=max_credits,
                    poll_timeout_s=poll_timeout_s,
                    on_started=on_started,
                    on_checkpoint=on_checkpoint,
                    on_before_submit=before,
                    upload_cache=upload_cache,
                ),
                setting=VisibilitySetting(self.settings.browser_visibility),
                on_checkpoint=on_checkpoint,
            )
        except Exception as exc:
            await self._raise_with_incident(exc, phase="video_extend")
        if outcome.video is None:
            return outcome, None
        target = self._write_target(out_path)
        await write_asset_async(target, outcome.video)
        return outcome, target

    async def _resolve_media_input(self, project_id: str, item: str | Path) -> str:
        """Return a Flow media UUID directly, or upload a local image file into *project_id*."""
        if isinstance(item, str) and is_media_uuid(item.strip()):
            return item.strip()
        local_path = Path(item)
        if not local_path.is_file():
            msg = f"Image input must be a Flow media UUID or an existing file: {item!r}"
            raise ConfigurationError(msg)
        ref = await self.upload_reference(project_id, local_path)
        return ref.name

    async def _write_svg_and_layers(
        self,
        *,
        result: LayeredSvgResult,
        layer_bytes: dict[str, tuple[bytes, str]],
        project_id: str | None,
        out_path: Path | None,
        out_dir: Path | None,
        save_layers: bool,
    ) -> dict[str, Any]:

        data_uris = {
            name: build_data_uri(raw, mime) for name, (raw, mime) in layer_bytes.items()
        }
        inlined_svg = inline_svg_images(result.svg_code, data_uris)
        svg_bytes = inlined_svg.encode("utf-8")

        if out_path is not None:
            resolved_out = (
                out_path
                if out_path.suffix.lower() == ".svg"
                else out_path.with_suffix(".svg")
            )
        else:
            stem = result.media_id or result.workflow_id or str(uuid.uuid4())
            base_dir = out_dir or self._out_dir or self.settings.output_dir
            resolved_out = base_dir / f"{stem}.svg"

        target = self._write_target(resolved_out)
        await write_asset_async(target, svg_bytes)

        layer_records: list[dict[str, Any]] = []
        layers_dir = resolved_out.parent / f"{resolved_out.stem}_layers"
        for idx, layer in enumerate(result.layers):
            raw, mime = layer_bytes.get(layer.display_name, (b"", layer.mime_type))
            entry: dict[str, Any] = {
                "display_name": layer.display_name,
                "media_id": layer.media_id,
                "mime_type": mime,
                "size_bytes": len(raw),
            }
            if save_layers and raw:
                ext = extension_from_magic(raw[:12]) or (
                    ".jpg" if "jpeg" in mime.lower() else ".png"
                )
                safe_name = Path(layer.display_name).name or f"layer_{idx:02d}{ext}"
                if not Path(safe_name).suffix:
                    safe_name = f"{safe_name}{ext}"
                layer_target = self._write_target(layers_dir / safe_name)
                await write_asset_async(layer_target, raw)
                entry["path"] = str(layer_target)
            layer_records.append(entry)

        return {
            "status": "ok",
            "media_id": result.media_id,
            "workflow_id": result.workflow_id,
            "project_id": project_id,
            "path": str(target),
            "size_bytes": len(svg_bytes),
            "layer_count": len(layer_records),
            "layers": layer_records,
        }

    async def generate_svg(
        self,
        *,
        project_id: str,
        prompt: str,
        aspect: ImageAspect = ImageAspect.SQUARE,
        base_image: str | Path | None = None,
        reference_images: tuple[str | Path, ...] = (),
        out_path: Path | None = None,
        out_dir: Path | None = None,
        save_layers: bool = False,
    ) -> dict[str, Any]:
        """Generate a layered SVG (``NY6MHc``) and save it with inlined image layers."""
        base_media_id = (
            await self._resolve_media_input(project_id, base_image)
            if base_image is not None
            else None
        )
        ref_media_ids = tuple(
            [
                await self._resolve_media_input(project_id, ref)
                for ref in reference_images
            ]
        )
        try:
            page = await self._checkout_page()
            try:
                result, layer_bytes = await page_generate_svg(
                    page,
                    project_id=project_id,
                    prompt=prompt,
                    aspect=aspect,
                    base_media_id=base_media_id,
                    reference_media_ids=ref_media_ids,
                )
            finally:
                self._checkin_page(page)
            return await self._write_svg_and_layers(
                result=result,
                layer_bytes=layer_bytes,
                project_id=project_id,
                out_path=out_path,
                out_dir=out_dir,
                save_layers=save_layers,
            )
        except Exception as exc:
            await self._raise_with_incident(exc, phase="image_svg_generate")

    async def download_svg(
        self,
        *,
        media_id: str,
        project_id: str | None = None,
        out_path: Path | None = None,
        out_dir: Path | None = None,
        save_layers: bool = False,
    ) -> dict[str, Any]:
        """Fetch an existing layered SVG (``IeYTke``) and save it with inlined layers."""
        try:
            page = await self._checkout_page()
            try:
                result, layer_bytes = await page_get_layered_svg(
                    page,
                    media_id=media_id,
                    project_id=project_id,
                )
            finally:
                self._checkin_page(page)
            return await self._write_svg_and_layers(
                result=result,
                layer_bytes=layer_bytes,
                project_id=project_id,
                out_path=out_path,
                out_dir=out_dir,
                save_layers=save_layers,
            )
        except Exception as exc:
            await self._raise_with_incident(exc, phase="image_svg_download")

    async def decompose_image_layers(
        self,
        *,
        project_id: str,
        source: str | Path,
        prompt: str | None = None,
        out_dir: Path,
    ) -> dict[str, Any]:
        """Decompose an image into separated raster layers (``b7qELb`` + ``as29s``)."""
        source_media_id = await self._resolve_media_input(project_id, source)
        try:
            page = await self._checkout_page()
            try:
                result, downloaded = await page_decompose_layers(
                    page,
                    project_id=project_id,
                    media_id=source_media_id,
                    prompt=prompt,
                )
            finally:
                self._checkin_page(page)

            saved_layers: list[dict[str, Any]] = []
            for layer, raw_bytes in downloaded:
                ext = extension_from_magic(raw_bytes[:12]) or (
                    ".jpg" if "jpeg" in layer.mime_type.lower() else ".png"
                )
                layer_path = self._write_target(
                    out_dir / f"{result.source_media_id}_layer_{layer.index:02d}{ext}"
                )
                await write_asset_async(layer_path, raw_bytes)
                saved_layers.append(
                    {
                        "index": layer.index,
                        "media_id": layer.media_id,
                        "workflow_id": layer.workflow_id,
                        "mime_type": layer.mime_type,
                        "dimensions": (
                            list(layer.dimensions) if layer.dimensions else None
                        ),
                        "path": str(layer_path),
                        "size_bytes": len(raw_bytes),
                    }
                )
            return {
                "status": "ok",
                "source_media_id": result.source_media_id,
                "project_id": result.project_id,
                "workflow_id": result.workflow_id,
                "collection_id": result.collection_id,
                "layer_count": len(saved_layers),
                "layers": saved_layers,
            }
        except Exception as exc:
            await self._raise_with_incident(exc, phase="image_decompose_layers")
