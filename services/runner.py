"""生成任务执行器（图片、视频、续写、编辑），直接调用 FlowApiClient。"""

import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from core import (
    FlowApiError,
    extend_output_path,
    get_logger,
    get_settings,
    image_output_path,
    numbered_path,
    video_output_dir,
)
from flow.client import FlowApiClient
from flow.http import (
    plan_visibility,
    resolve_max_credits,
    validate_edit_inputs,
    validate_extend_inputs,
)
from flow.schemas import (
    EditVideoRequest,
    ExtendStarted,
    GeneratedImage,
    GenerateImageRequest,
    GenerateVideoRequest,
    GenerationCheckpoint,
    MigratedExtendRequest,
    VideoResult,
    VideoStarted,
    images_missing_warning,
    resolution_downgraded_warning,
)

from .credits import read_credit_balance, record_spend
from .mentions import resolve_and_apply
from .projects import resolve_project
from .reference_uploads import generate_reusing_uploads
from .tasks import TaskRecord

log = get_logger(__name__)


def _relocate_video_output_file(
    result: VideoResult, output_file: Path | None
) -> VideoResult:
    paths = (
        list(result.local_paths)
        if result.local_paths
        else ([result.local_path] if result.local_path else [])
    )
    if not output_file or not paths:
        return result
    moved: list[Path] = []
    for idx, src in enumerate(paths, start=1):
        dst = output_file if len(paths) == 1 else numbered_path(output_file, idx)
        if src.exists() and src != dst:
            dst.parent.mkdir(parents=True, exist_ok=True)
            # 跨盘符移动不能用 Path.replace
            shutil.move(src, dst)
            moved.append(dst)
        else:
            moved.append(src)
    return replace(
        result,
        local_path=moved[0] if moved else result.local_path,
        local_paths=tuple(moved),
    )


def _assert_video_succeeded(result: VideoResult, flow_media_id: str | None) -> None:
    if result.status.succeeded:
        return
    reasons = (
        ", ".join(result.status.failure_reasons)
        if result.status.failure_reasons
        else result.status.error_message or "Unknown reason"
    )
    raise FlowApiError(
        f"Video generation failed: {reasons}",
        next_action="reconcile",
        operation_id=flow_media_id or None,
        remediation_hint=(
            "Flow accepted the job and reported failure (may have billed). "
            "Check the project on Flow before retrying."
        ),
    )


async def execute_image_generation(
    task: TaskRecord,
    on_checkpoint: Callable[[GenerationCheckpoint], None],
    *,
    profile_name: str,
    req: GenerateImageRequest,
    project: str | None,
    output_file: Path | None,
) -> dict[str, Any]:
    """执行生图与批量下载，返回统一任务结果字典。"""
    settings = get_settings()
    profile_dir = settings.profile_subdir(profile_name)
    out_dir = output_file.parent if output_file is not None else settings.output_dir

    async with FlowApiClient(
        profile_dir=profile_dir,
        visibility=plan_visibility(settings.browser_visibility),
        out_dir=out_dir,
        settings=settings,
    ) as client:
        credits_before = await read_credit_balance(client)
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=True,
            allow_recent=True,
        )
        project_flow_id = resolved_project.project_id
        task.project_id = project_flow_id

        req = await resolve_and_apply(
            client, req, path="image", project_id=project_flow_id
        )

        async def _generate(request: GenerateImageRequest) -> list[GeneratedImage]:
            if req.count == 1:
                return [
                    await client.generate_image(
                        project_id=project_flow_id,
                        req=request,
                        on_checkpoint=on_checkpoint,
                    )
                ]
            return await client.generate_images_batch(
                project_id=project_flow_id,
                req=request,
                count=req.count,
                on_checkpoint=on_checkpoint,
            )

        images, req = await generate_reusing_uploads(
            client,
            req,
            project_id=project_flow_id,
            generate=_generate,
        )

        saved_paths: list[Path] = []
        for i, img in enumerate(images, start=1):
            if output_file is not None:
                target = (
                    output_file if req.count == 1 else numbered_path(output_file, i)
                )
                target.parent.mkdir(parents=True, exist_ok=True)
            else:
                target = image_output_path(
                    settings.output_dir, job_id=img.media_name, index=i
                )
            saved_paths.append(await client.download_image(img, target))
        credits_after = await read_credit_balance(client)

    task.warnings.extend(images_missing_warning(req.count, len(images)))
    task.warnings.extend(
        resolution_downgraded_warning(
            req.resolution, [img.dimensions for img in images]
        )
    )
    first = images[0] if images else None
    spend = record_spend(
        profile=profile_name,
        operation=f"image_{task.task_type}",
        credits_before=credits_before,
        credits_after=credits_after,
        model=str(req.model) if req.model else None,
        project_id=project_flow_id,
        media_id=first.media_name if first else None,
        prompt=req.prompt,
    )
    return {
        **resolved_project.result_fields(),
        "media_id": first.media_name if first else None,
        "workflow_id": first.workflow_id if first else None,
        "seed": first.seed if first else None,
        "dimensions": [list(img.dimensions) for img in images],
        "files": [str(p) for p in saved_paths],
        "retried": first.retried if first else False,
        **spend,
    }


async def execute_video_generation(
    task: TaskRecord,
    on_checkpoint: Callable[[GenerationCheckpoint], None],
    *,
    profile_name: str,
    req: GenerateVideoRequest,
    project: str | None,
    output_file: Path | None,
) -> dict[str, Any]:
    """执行生视频与下载，返回统一任务结果字典。"""
    settings = get_settings()
    effective_cap = resolve_max_credits(
        req.max_credits, settings.max_credits_for(profile_name)
    )
    if effective_cap != req.max_credits:
        req = replace(req, max_credits=effective_cap)

    profile_dir = settings.profile_subdir(profile_name)
    out_dir = (
        output_file.parent
        if output_file is not None
        else video_output_dir(settings.output_dir)
    )

    def on_started(started: VideoStarted) -> None:
        task.media_id = started.media_id

    async with FlowApiClient(
        profile_dir=profile_dir,
        visibility=plan_visibility(settings.browser_visibility),
        out_dir=out_dir,
        settings=settings,
    ) as client:
        credits_before = await read_credit_balance(client)
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=True,
            allow_recent=True,
        )
        task.project_id = resolved_project.project_id
        req = await resolve_and_apply(
            client, req, path="video", project_id=resolved_project.project_id
        )
        result = await client.generate_video(
            req=req,
            project_id=resolved_project.project_id,
            out_dir=out_dir,
            download=True,
            on_started=on_started,
            on_checkpoint=on_checkpoint,
        )
        result = _relocate_video_output_file(result, output_file)
        _assert_video_succeeded(result, result.status.media_id)
        credits_after = await read_credit_balance(client)

    final_project_id = result.project_id or resolved_project.project_id
    spend = record_spend(
        profile=profile_name,
        operation=f"video_{req.mode.value}",
        credits_before=credits_before,
        credits_after=credits_after,
        quoted_credits=result.quoted_credits,
        model=str(req.model) if req.model else None,
        project_id=final_project_id,
        media_id=result.status.media_id,
        prompt=req.prompt,
    )
    files = (
        [str(p) for p in result.local_paths]
        if result.local_paths
        else ([str(result.local_path)] if result.local_path else [])
    )
    return {
        **resolved_project.result_fields(project_id=final_project_id),
        "media_id": result.status.media_id,
        "workflow_id": result.workflow_id,
        "files": files,
        "retried": result.retried,
        **spend,
    }


async def execute_video_extend(
    task: TaskRecord,
    on_checkpoint: Callable[[GenerationCheckpoint], None],
    *,
    profile_name: str,
    req: MigratedExtendRequest,
    project: str | None,
    output_file: Path | None,
) -> dict[str, Any]:
    """执行视频续写，返回统一任务结果字典。"""
    settings = get_settings()
    profile_dir = settings.profile_subdir(profile_name)
    out_dir = output_file.parent if output_file is not None else settings.output_dir
    effective_cap = resolve_max_credits(
        req.max_credits, settings.max_credits_for(profile_name)
    )

    await validate_extend_inputs(
        media_id=req.source_media_id,
        source_video=req.source_video,
        duration=req.duration,
        reference_images=req.reference_images,
        max_credits=effective_cap,
    )

    path_key = req.source_media_id or (
        req.source_video.stem if req.source_video is not None else "extend"
    )
    out_path = output_file or extend_output_path(out_dir, media_id=path_key)
    if output_file is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    def on_started(started: ExtendStarted, _page_aspect: str | None) -> None:
        task.media_id = started.media_id

    is_remote = req.source_media_id is not None
    async with FlowApiClient(
        profile_dir=profile_dir,
        visibility=plan_visibility(settings.browser_visibility),
        out_dir=out_dir,
        settings=settings,
    ) as client:
        credits_before = await read_credit_balance(client)
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=not is_remote,
            allow_recent=not is_remote,
        )
        task.project_id = resolved_project.project_id

        outcome, target = await client.extend_video_migrated(
            media_id=req.source_media_id,
            source_video=req.source_video,
            project_id=resolved_project.project_id,
            prompt=req.prompt,
            aspect=req.aspect,
            duration=req.duration,
            reference_images=req.reference_images,
            max_credits=effective_cap,
            out_path=out_path,
            on_started=on_started,
            on_checkpoint=on_checkpoint,
        )
        credits_after = await read_credit_balance(client)

    if target is None:
        raise FlowApiError(
            f"Video extend failed: {outcome.record.failure_message}",
            next_action="reconcile",
            operation_id=outcome.record.media_id or None,
            remediation_hint=(
                "Flow accepted the extend job and did not finish downloading it (may have billed). "
                "Check the project on Flow before retrying."
            ),
        )

    spend = record_spend(
        profile=profile_name,
        operation="extend_video",
        credits_before=credits_before,
        credits_after=credits_after,
        quoted_credits=outcome.quoted_credits,
        model=outcome.model_key,
        project_id=resolved_project.project_id,
        media_id=outcome.record.media_id,
        prompt=req.prompt,
    )
    return {
        **resolved_project.result_fields(),
        "media_id": outcome.record.media_id,
        "workflow_id": outcome.record.workflow_id,
        "files": [str(target)],
        "retried": False,
        **spend,
    }


async def execute_video_edit(
    task: TaskRecord,
    on_checkpoint: Callable[[GenerationCheckpoint], None],
    *,
    profile_name: str,
    req: EditVideoRequest,
    project: str | None,
    output_file: Path | None,
) -> dict[str, Any]:
    """执行视频编辑，返回统一任务结果字典。"""
    settings = get_settings()
    effective_cap = resolve_max_credits(
        req.max_credits, settings.max_credits_for(profile_name)
    )
    if effective_cap != req.max_credits:
        req = replace(req, max_credits=effective_cap)

    await validate_edit_inputs(req)

    profile_dir = settings.profile_subdir(profile_name)
    out_dir = (
        output_file.parent
        if output_file is not None
        else video_output_dir(settings.output_dir)
    )

    def on_started(started: VideoStarted) -> None:
        task.media_id = started.media_id

    is_remote = req.source_media_id is not None
    async with FlowApiClient(
        profile_dir=profile_dir,
        visibility=plan_visibility(settings.browser_visibility),
        out_dir=out_dir,
        settings=settings,
    ) as client:
        credits_before = await read_credit_balance(client)
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=not is_remote,
            allow_recent=not is_remote,
        )
        task.project_id = resolved_project.project_id
        result = await client.edit_video(
            req=req,
            project_id=resolved_project.project_id,
            out_dir=out_dir,
            download=True,
            on_started=on_started,
            on_checkpoint=on_checkpoint,
        )
        result = _relocate_video_output_file(result, output_file)
        _assert_video_succeeded(result, result.status.media_id)
        credits_after = await read_credit_balance(client)

    final_project_id = result.project_id or resolved_project.project_id
    spend = record_spend(
        profile=profile_name,
        operation="edit_video",
        credits_before=credits_before,
        credits_after=credits_after,
        quoted_credits=result.quoted_credits,
        model=str(req.model) if req.model else None,
        project_id=final_project_id,
        media_id=result.status.media_id,
        prompt=req.prompt,
    )
    return {
        **resolved_project.result_fields(project_id=final_project_id),
        "media_id": result.status.media_id,
        "workflow_id": result.workflow_id,
        "files": [str(result.local_path)] if result.local_path else [],
        "retried": result.retried,
        **spend,
    }
