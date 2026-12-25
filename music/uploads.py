"""Flow Music 参考音频与参考图片上传编排。"""

import asyncio
import mimetypes
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core import AuthMissingError, ContentPolicyError, FlowApiError

from .client import UPLOAD_AUDIO_INSTRUCTIONS, FlowMusicClient
from .clips import clip_duration


def upload_parts(clip: dict[str, Any], *, name: str | None = None) -> list[dict[str, Any]]:
    call_id = str(uuid.uuid4())
    args: dict[str, Any] = {
        "id": clip["id"],
        "url": clip.get("audio_url") or clip.get("url") or clip.get("wav_url"),
        "name": name or clip.get("title") or "upload",
        "instructions": UPLOAD_AUDIO_INSTRUCTIONS,
    }
    dur = clip_duration(clip)
    if dur:
        args["duration_s"] = dur
    return [
        {
            "tool_name": "synthetic__upload_audio",
            "args": args,
            "tool_call_id": call_id,
            "part_kind": "tool-call",
        },
        {
            "tool_name": "synthetic__upload_audio",
            "content": None,
            "tool_call_id": call_id,
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "part_kind": "tool-return",
        },
    ]


async def upload_reference_image(
    client: FlowMusicClient, path: Path
) -> dict[str, Any]:
    """上传对话参考图并返回附件描述。"""
    res = await client.upload_producer_file(path)
    upload_id = res.get("id")
    url = res.get("url")
    if not upload_id or not url:
        raise FlowApiError(
            f"Unexpected image upload response: {res}",
            charged="no",
            route="flowmusic:producer/upload",
        )
    return {
        "id": str(upload_id),
        "url": str(url),
        "media_type": mimetypes.guess_type(path.name)[0] or "image/png",
        "name": path.name,
    }


async def upload_reference_audio(
    client: FlowMusicClient,
    path: Path,
    *,
    remove_vocals: bool = False,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """上传本地参考音频并等待版权/人声校验通过。"""
    up = await client.upload_audio(path)
    clip_id = up.get("clip_id")
    op_id = up.get("operation_id")
    if not clip_id or not op_id:
        raise FlowApiError(
            f"Unexpected upload response: {up}",
            charged="no",
            route="flowmusic:upload-audio",
        )
    deadline = time.monotonic() + timeout
    status_data: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status_data = await client.upload_check_status(str(clip_id), str(op_id))
        if status_data.get("status") != "pending":
            break
        await asyncio.sleep(2.0)
    if status_data.get("status") != "complete":
        raise FlowApiError(
            f"Upload check did not complete: {status_data or 'timeout'}",
            charged="no",
            route="flowmusic:upload-check",
        )

    decision = status_data.get("decision") or "allowed"
    reason = status_data.get("reason")
    has_vocals = status_data.get("has_vocals")
    if decision == "requires_vocal_removal":
        if not remove_vocals:
            raise ContentPolicyError(
                f"Upload requires vocal removal ({reason or 'vocals detected'}).",
                charged="no",
                remediation_hint="Re-run with remove_vocals=True or upload an instrumental.",
            )
        try:
            res = await client.remove_vocals(str(clip_id), str(op_id))
        except (AuthMissingError, FlowApiError) as exc:
            raise ContentPolicyError(
                f"Vocal removal refused: {exc.detail}",
                charged="no",
                remediation_hint="Upload an instrumental audio file instead.",
            ) from exc
    elif decision == "allowed":
        if remove_vocals and has_vocals is not False:
            try:
                res = await client.remove_vocals(str(clip_id), str(op_id))
            except (AuthMissingError, FlowApiError) as exc:
                raise ContentPolicyError(
                    f"Vocal removal refused: {exc.detail}",
                    charged="no",
                    remediation_hint="Upload an instrumental audio file instead.",
                ) from exc
        else:
            res = await client.confirm_upload(str(clip_id), str(op_id))
    else:
        raise ContentPolicyError(
            f"Upload rejected: {reason or decision}",
            charged="no",
        )
    return {
        "id": res.get("clip_id") or clip_id,
        "url": res.get("url") or res.get("audio_url"),
        "title": path.stem,
        "check": status_data,
    }
