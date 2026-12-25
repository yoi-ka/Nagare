"""Flow Music 时间解析与歌曲编辑（cover / extend / replace）。"""

from typing import Any

from core import ConfigurationError, FlowApiError

from .client import DEFAULT_MUSIC_MODEL, FlowMusicClient
from .clips import clip_duration
from .jobs import (
    GenerationResult,
    raise_generation_failure,
    render_song_plan,
    run_job,
    set_titles,
    uses_song_plan,
    wait_for_clips,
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
        if duration_s is not None and start > duration_s:
            raise ConfigurationError(
                f"extend_from ({start:.1f}s) exceeds clip duration ({duration_s:.1f}s)."
            )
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

    if kind == "extend" and clean_instruction and "extend" not in clean_instruction.lower():
        user_intent = f"Extend audio: {clean_instruction}"
    else:
        user_intent = clean_instruction or EDIT_LABELS[kind]
    args: dict[str, Any] = {
        "user_intent": user_intent,
        "reference_clip_ids": [clip_id],
        "region_edits": regions,
    }
    if title and title.strip():
        args["title"] = title.strip()
    return args, strength_out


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
    orig_clip_id = str(clip["id"])
    orig_dur = clip_duration(clip)
    effective_title = (title or "").strip() or str(clip.get("title") or "").strip() or None
    conv = conversation_id or (clip.get("operation") or {}).get("conversation_id")
    if (
        kind == "extend"
        and extend_from_s is not None
        and orig_dur is not None
        and extend_from_s < orig_dur - EXTEND_OVERLAP_S
    ):
        if extend_from_s <= 0:
            raise ConfigurationError(
                "extend_from must be > 0 when earlier than clip end."
            )
        if extend_from_s > orig_dur:
            raise ConfigurationError(
                f"extend_from ({extend_from_s:.1f}s) exceeds clip duration ({orig_dur:.1f}s)."
            )
        # 上游仅在 region_edits 越过曲尾时续写，先裁到 extend_from 再续写
        trimmed = await trim_song(
            client,
            clip,
            0.0,
            extend_from_s,
            conversation_id=conv,
            model=model,
            timeout=timeout,
        )
        work_clip = trimmed.clips[0]
        temp_clip_id = str(work_clip["id"])
        work_dur = clip_duration(work_clip) or extend_from_s
        try:
            plan_args, prompt_strength = edit_plan(
                "extend",
                temp_clip_id,
                duration_s=work_dur,
                instruction=instruction,
                extend_s=extend_s,
                extend_from_s=None,
                title=effective_title,
            )
            res = await render_song_plan(
                client,
                plan_args,
                prompt_strength=prompt_strength,
                instruction=(instruction or "").strip() or None,
                count=count,
                title=effective_title,
                conversation_id=trimmed.conversation_id or conv,
                model=model,
                timeout=timeout,
                source_clip_id=orig_clip_id,
            )
            res.job_ids = [*trimmed.job_ids, *res.job_ids]
            return res
        finally:
            try:
                await client.delete_clips([temp_clip_id])
            except FlowApiError:
                pass

    plan_args, prompt_strength = edit_plan(
        kind,
        orig_clip_id,
        duration_s=orig_dur,
        instruction=instruction,
        strength=strength,
        extend_s=extend_s,
        extend_from_s=extend_from_s,
        sections=sections,
        title=effective_title,
    )
    return await render_song_plan(
        client,
        plan_args,
        prompt_strength=prompt_strength,
        instruction=(instruction or "").strip() or None,
        count=count,
        title=effective_title,
        conversation_id=conv,
        model=model,
        timeout=timeout,
        source_clip_id=orig_clip_id,
    )


async def trim_song(
    client: FlowMusicClient,
    clip: dict[str, Any],
    start_s: float,
    end_s: float,
    *,
    title: str | None = None,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
) -> GenerationResult:
    """使用 audio__apply_effect 节点图裁剪歌曲指定区间，生成新版本。"""
    if start_s < 0 or end_s <= start_s:
        raise ConfigurationError(
            f"Invalid trim range {start_s}-{end_s}: start must be >= 0 and before end."
        )
    dur = clip_duration(clip)
    if dur is not None and start_s >= dur:
        raise ConfigurationError(
            f"Trim start ({start_s:.1f}s) is past clip end ({dur:.1f}s)."
        )
    if dur is not None and end_s > dur:
        raise ConfigurationError(
            f"Trim end ({end_s:.1f}s) exceeds clip duration ({dur:.1f}s)."
        )
    output_title = (title or "").strip() or f"{clip.get('title') or 'Untitled'} (Trim)"
    conv = conversation_id or (clip.get("operation") or {}).get("conversation_id")
    args: dict[str, Any] = {
        "graph": [
            {"node_type": "Input", "node_id": "input", "track_id": str(clip["id"])},
            {
                "node_type": "Trim",
                "node_id": "trim",
                "input_ids": ["input"],
                "start_s": float(start_s),
                "end_s": float(end_s),
            },
            {"node_type": "Output", "input_ids": ["trim"]},
        ],
        "output_title": output_title,
    }
    job_id = await client.send_tool_call(
        "audio__apply_effect",
        args,
        conversation_id=conv,
        model=model,
    )
    outcome = await run_job(client, job_id)
    refs = outcome.clip_refs
    if not refs:
        detail = (
            "; ".join(str(f) for f in outcome.failures)
            or str(outcome.tool_returns)
            or outcome.text
            or "no clip returned"
        )
        raise_generation_failure(f"audio__apply_effect trim returned no clip: {detail}")
    clips = await wait_for_clips(client, refs, timeout=timeout)
    if title and title.strip():
        await set_titles(client, clips, title.strip())
    return GenerationResult(
        conversation_id=outcome.conversation_id or conv,
        job_ids=[job_id],
        clips=clips,
        title=(clips[0].get("title") if clips else None) or output_title,
        model=model,
        source_clip_id=str(clip["id"]),
    )
