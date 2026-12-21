"""Flow Music 生成、编辑、参考音频上传与落盘编排。"""

import asyncio
import base64
import json
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core import (
    AuthMissingError,
    ConfigurationError,
    ContentPolicyError,
    FlowApiError,
)

from .client import UPLOAD_AUDIO_INSTRUCTIONS, FlowMusicClient
from .session import DEFAULT_MUSIC_MODEL

AUDIO_TOOLS = frozenset(
    {
        "audio__create_song",
        "lyria__generate_song",
        "audio__modify_song",
        "audio__render_edit",
        "audio__apply_effect",
        "audio__convert_format",
        "audio__split_stems",
    }
)
EDIT_KINDS = ("cover", "extend", "replace")
EDIT_LABELS = {
    "cover": "Cover song",
    "extend": "Extend audio",
    "replace": "Replace section",
}
DEFAULT_COVER_STRENGTH = 0.5
MIN_COVER_STRENGTH = 0.01
DEFAULT_EXTEND_S = 30.0
EXTEND_OVERLAP_S = 2.0
_FORMATS = {"wav": "wav_url", "m4a": "audio_url"}


@dataclass
class JobOutcome:
    job_id: str
    conversation_id: str | None = None
    title: str | None = None
    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_returns: list[dict[str, Any]] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    completed: bool = False

    @property
    def clip_refs(self) -> list[dict[str, Any]]:
        refs: list[dict[str, Any]] = []
        for tr in self.tool_returns:
            content = tr.get("content")
            if not isinstance(content, dict):
                continue
            for item in content.get("clip_outputs") or []:
                if isinstance(item, dict) and item.get("clip_id"):
                    refs.append(
                        {
                            "clip_id": item["clip_id"],
                            "operation_id": content.get("operation_id"),
                            "title": item.get("title"),
                            "tool": tr.get("tool_name"),
                        }
                    )
            for cid_key, op_key in (
                ("clip_id", "operation_id"),
                ("clip_id_b", "operation_id_b"),
            ):
                if content.get(cid_key):
                    refs.append(
                        {
                            "clip_id": content[cid_key],
                            "operation_id": content.get(op_key),
                            "title": content.get("title"),
                            "tool": tr.get("tool_name"),
                        }
                    )
        return refs

    @property
    def failures(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for tr in self.tool_returns:
            content = tr.get("content")
            if isinstance(content, dict) and content.get("status") not in (
                None,
                "success",
                "complete",
                "completed",
            ):
                out.append({"tool": tr.get("tool_name"), **content})
            elif (
                isinstance(content, str)
                and tr.get("tool_name") in AUDIO_TOOLS
                and "error" in content.lower()
            ):
                out.append(
                    {
                        "tool": tr.get("tool_name"),
                        "status": "error",
                        "message": content,
                    }
                )
        return out


@dataclass
class GenerationResult:
    conversation_id: str | None
    job_ids: list[str]
    clips: list[dict[str, Any]]
    message: str = ""
    title: str | None = None
    suggestions: list[str] = field(default_factory=list)


def _raise_generation_failure(message: str) -> None:
    low = message.lower()
    if any(
        word in low
        for word in ("moderat", "policy", "blocked", "safety", "copyright", "flag")
    ):
        raise ContentPolicyError(message, charged="no", route="flowmusic:generate")
    raise FlowApiError(
        message,
        charged="maybe",
        next_action="reconcile",
        route="flowmusic:generate",
    )


def uses_song_plan(model: str) -> bool:
    """Lyria 4 及后续模型走 song plan，Lyria 3.x 走 audio__create_song。"""
    return not model.strip().lower().startswith("lyria 3")


def clip_duration(clip: dict[str, Any]) -> float | None:
    raw = clip.get("duration")
    val = raw.get("value") if isinstance(raw, dict) else raw
    try:
        return float(val) if val is not None else None
    except TypeError, ValueError:
        return None


def build_prompt(
    prompt: str,
    *,
    lyrics: str | None = None,
    instrumental: bool = False,
) -> str:
    text = prompt.strip()
    if instrumental:
        text += "\n\nMake it instrumental (no vocals)."
    if lyrics:
        text += f"\n\nUse exactly these lyrics, unchanged:\n\n{lyrics.strip()}"
    return text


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


def song_plan_args(
    sound_prompt: str,
    *,
    lyrics: str | None = None,
    instrumental: bool = False,
    title: str | None = None,
) -> dict[str, Any]:
    intent = ", ".join(
        p
        for p in (
            sound_prompt.strip(),
            "instrumental, no vocals" if instrumental else "",
        )
        if p
    )
    has_lyrics = bool(lyrics and lyrics.strip()) and not instrumental
    args: dict[str, Any] = {
        "user_intent": intent
        or ("A song with these lyrics" if has_lyrics else "A new song"),
        "reference_clip_ids": [],
        "region_edits": [],
    }
    if has_lyrics:
        args["lyrics"] = lyrics
    if title and title.strip():
        args["title"] = title.strip()
    return args


def parse_time(value: str) -> float:
    """将 75、75.5、1:15 或 1:02:03 解析为秒数。"""
    text = str(value).strip()
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        msg = f"Invalid time {value!r}; use seconds (75) or m:ss (1:15)."
        raise ConfigurationError(msg) from None
    if not parts or len(parts) > 3 or any(p < 0 for p in parts):
        msg = f"Invalid time {value!r}; use seconds (75) or m:ss (1:15)."
        raise ConfigurationError(msg)
    secs = 0.0
    for part in parts:
        secs = secs * 60 + part
    return secs


def parse_section(value: str) -> tuple[float, float]:
    """将 1:00-1:15 或 60-75 解析为 (start_s, end_s)。"""
    start, sep, end = str(value).partition("-")
    if not sep:
        msg = f"Invalid section {value!r}; use START-END, e.g. 1:00-1:15."
        raise ConfigurationError(msg)
    return parse_time(start), parse_time(end)


def edit_plan(
    kind: str,
    clip_id: str,
    *,
    duration_s: float | None = None,
    instruction: str | None = None,
    strength: float | None = None,
    extend_s: float | None = None,
    extend_from_s: float | None = None,
    sections: list[tuple[float, float]] | None = None,
    title: str | None = None,
) -> tuple[dict[str, Any], float]:
    """构建 Lyria 4 编辑任务所需的 (song_plan_args, prompt_strength)。"""
    if kind not in EDIT_KINDS:
        msg = f"Unknown edit action {kind!r}; expected one of {', '.join(EDIT_KINDS)}."
        raise ConfigurationError(msg)
    clean_instruction = (instruction or "").strip() or None
    strength_out = 1.0
    if kind == "cover":
        raw_strength = DEFAULT_COVER_STRENGTH if strength is None else float(strength)
        if not 0 <= raw_strength <= 1:
            raise ConfigurationError("strength must be between 0 and 1.")
        strength_out = max(raw_strength, MIN_COVER_STRENGTH)
        regions: list[dict[str, float]] = []
    elif kind == "extend":
        length = DEFAULT_EXTEND_S if extend_s is None else float(extend_s)
        if length <= 0:
            raise ConfigurationError("extend_seconds must be > 0.")
        start = extend_from_s
        if start is None:
            if duration_s is None:
                raise ConfigurationError(
                    "Clip duration is unknown; pass extend_from explicitly."
                )
            start = max(0.0, duration_s - EXTEND_OVERLAP_S)
        if start < 0:
            raise ConfigurationError("extend_from must be >= 0.")
        regions = [{"start_s": float(start), "end_s": float(start) + length}]
    else:
        if not sections:
            raise ConfigurationError("action='replace' requires at least one section.")
        regions = []
        for start, end in sorted(sections):
            if start < 0 or end <= start:
                raise ConfigurationError(
                    f"Invalid section {start}-{end}: start must be >= 0 and before end."
                )
            if duration_s is not None and start >= duration_s:
                raise ConfigurationError(
                    f"Section {start}-{end} starts after clip end ({duration_s:.1f}s)."
                )
            regions.append({"start_s": float(start), "end_s": float(end)})

    args: dict[str, Any] = {
        "user_intent": clean_instruction or EDIT_LABELS[kind],
        "reference_clip_ids": [clip_id],
        "region_edits": regions,
    }
    if title and title.strip():
        args["title"] = title.strip()
    return args, strength_out


async def run_job(client: FlowMusicClient, job_id: str) -> JobOutcome:
    """消费任务 SSE 流直到完成或服务端报错。"""
    outcome = JobOutcome(job_id=job_id)
    async for ev in client.stream_job(job_id):
        data = ev.data if isinstance(ev.data, dict) else {}
        if ev.event == "conversation_id":
            outcome.conversation_id = data.get("id")
        elif ev.event == "part":
            part = data.get("part") or {}
            kind = part.get("part_kind")
            status = data.get("status")
            if kind == "tool-call" and status == "final":
                outcome.tool_calls.append(part)
            elif kind == "tool-return":
                outcome.tool_returns.append(part)
            elif kind == "text" and status == "final":
                outcome.text = (
                    f"{outcome.text}\n\n{part.get('content', '')}".strip()
                )
        elif ev.event == "message" and isinstance(data.get("parts"), list):
            for part in data["parts"]:
                kind = part.get("part_kind")
                if kind == "tool-call":
                    outcome.tool_calls.append(part)
                elif kind == "tool-return":
                    outcome.tool_returns.append(part)
                elif kind == "text":
                    outcome.text = (
                        f"{outcome.text}\n\n{part.get('content', '')}".strip()
                    )
        elif ev.event == "complete":
            outcome.completed = True
        elif ev.event == "generated-title":
            outcome.title = data.get("title")
        elif ev.event == "suggestion":
            for part in data.get("parts", []):
                if part.get("tool_name") == "synthetic__suggest_actions" and isinstance(
                    part.get("args"), dict
                ):
                    outcome.suggestions = [
                        v for v in part["args"].values() if isinstance(v, str)
                    ]
        elif ev.event == "error":
            msg = data.get("message") or data.get("detail") or str(ev.data)
            raise FlowApiError(
                f"Producer error: {msg}",
                charged="maybe",
                next_action="reconcile",
                route="flowmusic:stream",
            )
    return outcome


async def wait_for_clips(
    client: FlowMusicClient,
    refs: list[dict[str, Any]],
    *,
    timeout: float = 600.0,
    interval: float = 3.0,
) -> list[dict[str, Any]]:
    """轮询音频渲染状态并返回完整 clip 记录。"""
    pending = {str(r["clip_id"]): r for r in refs}
    errors: list[str] = []
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for cid, ref in list(pending.items()):
            op = ref.get("operation_id")
            if op and ref.get("tool") in (
                None,
                "audio__create_song",
                "lyria__generate_song",
            ):
                try:
                    st = await client.song_status(str(op))
                except FlowApiError:
                    st = None
                if st:
                    status = str(st.get("status") or "").lower()
                    if status in ("complete", "completed", "success"):
                        pending.pop(cid)
                    elif status in ("error", "failed", "failure", "cancelled"):
                        pending.pop(cid)
                        errors.append(
                            f"{ref.get('title') or cid}: {st.get('error_type')} {st.get('error_message')}"
                        )
                    continue
            clip = (await client.get_clips([cid])).get(cid) or {}
            if clip.get("wav_url") or clip.get("audio_url"):
                pending.pop(cid)
        if pending:
            await asyncio.sleep(interval)

    if pending:
        errors.append(f"timed out waiting for {', '.join(pending)}")
    ids = [str(r["clip_id"]) for r in refs]
    by_id = await client.get_clips(ids)
    clips = [by_id[i] for i in ids if i in by_id]
    if errors and not clips:
        _raise_generation_failure("; ".join(errors))
    if errors and clips:
        clips[0]["_errors"] = errors
    return clips


async def _set_titles(
    client: FlowMusicClient, clips: list[dict[str, Any]], title: str | None
) -> None:
    if not title:
        return
    for idx, clip in enumerate(clips):
        target = title if len(clips) == 1 else f"{title} ({idx + 1})"
        if clip.get("title") == target:
            continue
        try:
            await client.update_clip(str(clip["id"]), title=target)
            clip["title"] = target
        except FlowApiError:
            continue


async def _render_song_plan(
    client: FlowMusicClient,
    plan_args: dict[str, Any],
    *,
    prompt_strength: float = 1.0,
    instruction: str | None = None,
    count: int = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
) -> GenerationResult:
    job = await client.send_tool_call(
        "lyria__write_song_plan",
        plan_args,
        conversation_id=conversation_id,
        model=model,
    )
    job_ids = [job]
    outcome = await run_job(client, job)
    conversation_id = outcome.conversation_id or conversation_id
    plan_id: str | None = None
    for tr in outcome.tool_returns:
        content = tr.get("content")
        if isinstance(content, dict) and isinstance(content.get("song_plan_id"), str):
            plan_id = content["song_plan_id"]
    if not plan_id:
        detail = (
            "; ".join(str(f) for f in outcome.failures)
            or outcome.text
            or "no details"
        )
        _raise_generation_failure(f"lyria__write_song_plan returned no song plan: {detail}")

    gen_args: dict[str, Any] = {
        "song_plan_id": plan_id,
        "prompt_strength": prompt_strength,
    }
    if instruction:
        gen_args["instruction"] = instruction
    refs: list[dict[str, Any]] = []
    for _ in range(count):
        job = await client.send_tool_call(
            "lyria__generate_song",
            dict(gen_args),
            conversation_id=conversation_id,
            model=model,
        )
        job_ids.append(job)
        outcome = await run_job(client, job)
        conversation_id = outcome.conversation_id or conversation_id
        if not outcome.clip_refs and outcome.failures:
            _raise_generation_failure("; ".join(str(f) for f in outcome.failures))
        refs.extend(outcome.clip_refs)
    clips = await wait_for_clips(client, refs, timeout=timeout) if refs else []
    await _set_titles(client, clips, title)
    return GenerationResult(
        conversation_id=conversation_id,
        job_ids=job_ids,
        clips=clips,
    )


async def generate_chat(
    client: FlowMusicClient,
    prompt: str,
    *,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    lyrics: str | None = None,
    instrumental: bool = False,
    attachments: list[dict[str, Any]] | None = None,
    timeout: float = 600.0,
) -> GenerationResult:
    """AI 制作人模式生歌，传 conversation_id 可继续多轮改歌。"""
    parts: list[dict[str, Any]] = []
    for clip in attachments or []:
        parts.extend(upload_parts(clip))
    parts.append(
        {
            "content": build_prompt(prompt, lyrics=lyrics, instrumental=instrumental),
            "part_kind": "user-prompt",
        }
    )
    job_id = await client.send_message(
        parts, conversation_id=conversation_id, model=model
    )
    outcome = await run_job(client, job_id)
    refs = outcome.clip_refs
    if not refs and outcome.failures:
        detail = "; ".join(
            str(f.get("message") or f.get("error_message") or f)
            for f in outcome.failures
        )
        _raise_generation_failure(detail)
    clips = await wait_for_clips(client, refs, timeout=timeout) if refs else []
    return GenerationResult(
        conversation_id=outcome.conversation_id or conversation_id,
        job_ids=[job_id],
        clips=clips,
        message=outcome.text,
        title=outcome.title,
        suggestions=outcome.suggestions,
    )


async def generate_direct(
    client: FlowMusicClient,
    sound_prompt: str,
    *,
    count: int = 1,
    title: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
) -> GenerationResult:
    """跳过对话制作人直接调用生成工具（兼容 Lyria 4 与 Lyria 3.x）。"""
    if count < 1:
        raise ConfigurationError("count must be >= 1.")
    if uses_song_plan(model):
        plan_args = song_plan_args(
            sound_prompt, lyrics=lyrics, instrumental=instrumental, title=title
        )
        return await _render_song_plan(
            client,
            plan_args,
            count=count,
            title=title,
            conversation_id=conversation_id,
            model=model,
            timeout=timeout,
        )

    lyrics_id: str | None = None
    effective_lyrics = "[Instrumental]" if instrumental and not lyrics else lyrics
    if effective_lyrics:
        job = await client.send_tool_call(
            "lyrics__register",
            {"lyrics": effective_lyrics},
            conversation_id=conversation_id,
            model=model,
        )
        outcome = await run_job(client, job)
        conversation_id = outcome.conversation_id or conversation_id
        for tr in outcome.tool_returns:
            content = tr.get("content")
            if isinstance(content, dict) and isinstance(content.get("lyrics_id"), str):
                lyrics_id = content["lyrics_id"]
        if not lyrics_id:
            raise FlowApiError(
                "lyrics__register returned no lyrics_id",
                charged="no",
                route="flowmusic:lyrics__register",
            )

    job_ids: list[str] = []
    refs: list[dict[str, Any]] = []
    for _ in range(count):
        args: dict[str, Any] = {"sound_prompt": sound_prompt}
        if lyrics_id:
            args["lyrics_id"] = lyrics_id
        job = await client.send_tool_call(
            "audio__create_song",
            args,
            conversation_id=conversation_id,
            model=model,
        )
        job_ids.append(job)
        outcome = await run_job(client, job)
        conversation_id = outcome.conversation_id or conversation_id
        if not outcome.clip_refs and outcome.failures:
            _raise_generation_failure("; ".join(str(f) for f in outcome.failures))
        refs.extend(outcome.clip_refs)
    clips = await wait_for_clips(client, refs, timeout=timeout) if refs else []
    await _set_titles(client, clips, title)
    return GenerationResult(
        conversation_id=conversation_id,
        job_ids=job_ids,
        clips=clips,
    )


async def edit_song(
    client: FlowMusicClient,
    clip: dict[str, Any],
    kind: str,
    *,
    instruction: str | None = None,
    strength: float | None = None,
    extend_s: float | None = None,
    extend_from_s: float | None = None,
    sections: list[tuple[float, float]] | None = None,
    title: str | None = None,
    count: int = 1,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
) -> GenerationResult:
    """使用 Lyria 4 对已有歌曲执行 cover / extend / replace。"""
    if count < 1:
        raise ConfigurationError("count must be >= 1.")
    if not uses_song_plan(model):
        raise ConfigurationError(
            f"Cover/extend/replace require Lyria 4 or later, not {model!r}."
        )
    plan_args, prompt_strength = edit_plan(
        kind,
        str(clip["id"]),
        duration_s=clip_duration(clip),
        instruction=instruction,
        strength=strength,
        extend_s=extend_s,
        extend_from_s=extend_from_s,
        sections=sections,
        title=title,
    )
    conv = conversation_id or (clip.get("operation") or {}).get("conversation_id")
    return await _render_song_plan(
        client,
        plan_args,
        prompt_strength=prompt_strength,
        instruction=(instruction or "").strip() or None,
        count=count,
        title=title,
        conversation_id=conv,
        model=model,
        timeout=timeout,
    )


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
    if decision == "allowed":
        res = await client.confirm_upload(str(clip_id), str(op_id))
    elif decision == "requires_vocal_removal" or (
        status_data.get("has_vocals") and remove_vocals
    ):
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
    else:
        raise ContentPolicyError(
            f"Upload rejected: {reason or decision}",
            charged="no",
        )
    return {
        "id": res.get("clip_id") or clip_id,
        "url": res.get("url"),
        "title": path.stem,
        "check": status_data,
    }


def _slugify(text: str | None, fallback: str = "untitled") -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    )
    ascii_text = re.sub(r"[^\w\s-]", "", ascii_text).strip().lower()
    ascii_text = re.sub(r"[-\s]+", "-", ascii_text)
    return ascii_text[:60] or fallback


def _clip_basename(clip: dict[str, Any]) -> str:
    return f"{_slugify(clip.get('title'))}_{str(clip['id'])[:8]}"


def clip_metadata(clip: dict[str, Any]) -> dict[str, Any]:
    op = clip.get("operation") or {}
    lyrics = clip.get("lyrics") or {}
    return {
        "id": clip.get("id"),
        "title": clip.get("title"),
        "duration_s": clip_duration(clip),
        "sound_prompt": op.get("sound_prompt"),
        "lyrics": (lyrics.get("value") or {}).get("text")
        if isinstance(lyrics, dict)
        else None,
        "op_type": clip.get("op_type"),
        "conversation_id": op.get("conversation_id"),
        "source_clip_id": op.get("source_clip_id"),
        "created_at": clip.get("created_at"),
        "privacy": clip.get("privacy"),
        "wav_url": clip.get("wav_url"),
        "audio_url": clip.get("audio_url"),
        "image_url": clip.get("image_url"),
        "web_url": f"https://www.flowmusic.app/song/{clip.get('id')}",
    }


async def download_clip(
    client: FlowMusicClient,
    clip: dict[str, Any],
    out_dir: Path,
    *,
    audio_format: str = "wav",
    cover: bool = False,
    sidecar: bool = True,
) -> dict[str, Any]:
    """下载歌曲音频（wav 缺失时回退 m4a）、可选封面及元数据 JSON。"""
    base = _clip_basename(clip)
    formats = ("wav", "m4a") if audio_format == "both" else (audio_format,)
    files: list[str] = []
    for fmt in formats:
        url = clip.get(_FORMATS[fmt])
        if not url and fmt == "wav" and clip.get("audio_url"):
            fmt, url = "m4a", clip["audio_url"]
        if not url:
            raise FlowApiError(
                f"Clip {clip.get('id')} has no {fmt} audio URL yet.",
                charged="yes",
                next_action="none",
            )
        dest = out_dir / f"{base}.{fmt}"
        files.append(str(await client.download_url_to(str(url), dest)))
    if cover and clip.get("image_url"):
        files.append(
            str(await client.download_url_to(str(clip["image_url"]), out_dir / f"{base}.jpg"))
        )
    meta = clip_metadata(clip)
    if sidecar:
        out_dir.mkdir(parents=True, exist_ok=True)
        sidecar_path = out_dir / f"{base}.json"
        sidecar_path.write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        files.append(str(sidecar_path))
    return {"files": files, "metadata": meta}


def _sniff_ext(data: bytes) -> str:
    if data[4:8] == b"ftyp":
        return "m4a"
    if data[:4] == b"RIFF":
        return "wav"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
        return "mp3"
    if data[:4] == b"fLaC":
        return "flac"
    return "bin"


def save_stems(
    clip: dict[str, Any], stems: dict[str, str], out_dir: Path
) -> list[str]:
    """将 base64 分轨音频嗅探格式后写入目标目录。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = _clip_basename(clip)
    files: list[str] = []
    for name, b64 in stems.items():
        data = base64.b64decode(b64)
        target = out_dir / f"{base}_{_slugify(name)}.{_sniff_ext(data)}"
        target.write_bytes(data)
        files.append(str(target))
    return files
