"""Flow Music 提示词、Style 参数与歌曲生成入口（对话模式 / 直出模式）。"""

from typing import Any

from core import ConfigurationError, FlowApiError

from .client import DEFAULT_MUSIC_MODEL, FlowMusicClient
from .jobs import (
    GenerationResult,
    raise_generation_failure,
    render_song_plan,
    run_job,
    set_titles,
    uses_song_plan,
    wait_for_clips,
)
from .uploads import upload_parts

MIN_BPM = 50
MAX_BPM = 200
MIN_DURATION_S = 15.0
MAX_DURATION_S = 300.0


def format_duration(seconds: float) -> str:
    """校验时长范围（15s–5min）并格式化为 M:SS。"""
    if not MIN_DURATION_S <= seconds <= MAX_DURATION_S:
        msg = f"duration must be between {int(MIN_DURATION_S)}s and {int(MAX_DURATION_S)}s."
        raise ConfigurationError(msg)
    total = round(seconds)
    return f"{total // 60}:{total % 60:02d}"


def _validate_style_params(
    bpm: int | None,
    duration_s: float | None,
    seed: int | None,
) -> str | None:
    if bpm is not None and not MIN_BPM <= bpm <= MAX_BPM:
        raise ConfigurationError(f"bpm must be between {MIN_BPM} and {MAX_BPM}.")
    if seed is not None and seed < 0:
        raise ConfigurationError("seed must be >= 0.")
    return format_duration(duration_s) if duration_s is not None else None


def build_prompt(
    prompt: str,
    *,
    title: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    bpm: int | None = None,
    duration_s: float | None = None,
    seed: int | None = None,
) -> str:
    dur_str = _validate_style_params(bpm, duration_s, seed)
    text = prompt.strip()
    if title and title.strip():
        text += f"\n\nSong title: {title.strip()}."
    if instrumental:
        text += "\n\nMake it instrumental (no vocals)."
    if bpm is not None:
        text += f"\n\nTarget tempo: {bpm} BPM."
    if dur_str:
        text += f"\n\nTarget duration: {dur_str}."
    if seed is not None:
        text += f"\n\nUse seed: {seed}."
    if lyrics:
        text += f"\n\nUse exactly these lyrics, unchanged:\n\n{lyrics.strip()}"
    return text


def song_plan_args(
    sound_prompt: str,
    *,
    lyrics: str | None = None,
    instrumental: bool = False,
    title: str | None = None,
    bpm: int | None = None,
    duration_s: float | None = None,
    reference_clip_ids: list[str] | None = None,
) -> dict[str, Any]:
    dur_str = _validate_style_params(bpm, duration_s, None)
    intent = ", ".join(
        p
        for p in (
            sound_prompt.strip(),
            f"{bpm} bpm" if bpm is not None else "",
            f"length {dur_str}" if dur_str else "",
            "instrumental, no vocals" if instrumental else "",
        )
        if p
    )
    has_lyrics = bool(lyrics and lyrics.strip()) and not instrumental
    args: dict[str, Any] = {
        "user_intent": intent
        or ("A song with these lyrics" if has_lyrics else "A new song"),
        "reference_clip_ids": list(reference_clip_ids or []),
        "region_edits": [],
    }
    if has_lyrics:
        args["lyrics"] = lyrics
    if title and title.strip():
        args["title"] = title.strip()
    return args


async def generate_chat(
    client: FlowMusicClient,
    prompt: str,
    *,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    title: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    bpm: int | None = None,
    duration_s: float | None = None,
    seed: int | None = None,
    attachments: list[dict[str, Any]] | None = None,
    image_attachments: list[dict[str, Any]] | None = None,
    timeout: float = 600.0,
) -> GenerationResult:
    """AI 制作人模式生歌，传 conversation_id 可继续多轮改歌。"""
    parts: list[dict[str, Any]] = []
    for clip in attachments or []:
        parts.extend(upload_parts(clip))
    clean_title = title.strip() if title and title.strip() else None
    prompt_text = build_prompt(
        prompt,
        title=clean_title,
        lyrics=lyrics,
        instrumental=instrumental,
        bpm=bpm,
        duration_s=duration_s,
        seed=seed,
    )
    if image_attachments:
        content: str | list[Any] = [
            prompt_text,
            *(
                {
                    "kind": "image-url",
                    "url": img["url"],
                    "identifier": img["id"],
                    "media_type": img["media_type"],
                    "force_download": True,
                }
                for img in image_attachments
            ),
        ]
    else:
        content = prompt_text
    parts.append({"content": content, "part_kind": "user-prompt"})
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
        raise_generation_failure(detail)
    clips = await wait_for_clips(client, refs, timeout=timeout) if refs else []
    if clean_title:
        await set_titles(client, clips, clean_title)
    return GenerationResult(
        conversation_id=outcome.conversation_id or conversation_id,
        job_ids=[job_id],
        clips=clips,
        message=outcome.text,
        title=clean_title or outcome.title or (clips[0].get("title") if clips else None),
        suggestions=outcome.suggestions,
        model=model,
    )


async def generate_direct(
    client: FlowMusicClient,
    sound_prompt: str,
    *,
    count: int = 1,
    title: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    bpm: int | None = None,
    duration_s: float | None = None,
    seed: int | None = None,
    reference_clip_ids: list[str] | None = None,
    image_id: str | None = None,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
) -> GenerationResult:
    """跳过对话制作人直接调用生成工具（兼容 Lyria 4 与 Lyria 3.x）。"""
    if count < 1:
        raise ConfigurationError("count must be >= 1.")
    dur_str = _validate_style_params(bpm, duration_s, seed)
    if uses_song_plan(model):
        plan_args = song_plan_args(
            sound_prompt,
            lyrics=lyrics,
            instrumental=instrumental,
            title=title,
            bpm=bpm,
            duration_s=duration_s,
            reference_clip_ids=reference_clip_ids,
        )
        return await render_song_plan(
            client,
            plan_args,
            seed=seed,
            image_id=image_id,
            count=count,
            title=title,
            conversation_id=conversation_id,
            model=model,
            timeout=timeout,
        )

    if reference_clip_ids:
        raise ConfigurationError(
            "Reference audio with direct=True requires Lyria 4 or later."
        )
    effective_prompt = (
        f"{sound_prompt.strip()}, {bpm} bpm" if bpm is not None else sound_prompt
    )
    lyrics_id: str | None = None
    effective_lyrics = "[Instrumental]" if instrumental and not lyrics else lyrics
    if dur_str:
        effective_lyrics = (
            f"{effective_lyrics}\n[End - {dur_str}]"
            if effective_lyrics
            else f"[End - {dur_str}]"
        )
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
        args: dict[str, Any] = {"sound_prompt": effective_prompt}
        if lyrics_id:
            args["lyrics_id"] = lyrics_id
        if seed is not None:
            args["seed"] = seed
        if image_id:
            args["image_id"] = image_id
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
            raise_generation_failure("; ".join(str(f) for f in outcome.failures))
        refs.extend(outcome.clip_refs)
    clips = await wait_for_clips(client, refs, timeout=timeout) if refs else []
    await set_titles(client, clips, title)
    return GenerationResult(
        conversation_id=conversation_id,
        job_ids=job_ids,
        clips=clips,
        title=(
            (title.strip() if title and title.strip() else None)
            or (clips[0].get("title") if clips else None)
        ),
        model=model,
    )
