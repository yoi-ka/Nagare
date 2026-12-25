"""Flow Music SSE 任务消费、渲染轮询与 Lyria song plan 执行。"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from core import ContentPolicyError, FlowApiError

from .client import DEFAULT_MUSIC_MODEL, FlowMusicClient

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
                ("result_clip_id", "operation_id"),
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
    model: str | None = None
    source_clip_id: str | None = None


def uses_song_plan(model: str) -> bool:
    """Lyria 4 及后续模型走 song plan，Lyria 3.x 走 audio__create_song。"""
    return not model.strip().lower().startswith("lyria 3")


def raise_generation_failure(message: str) -> None:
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
                outcome.text = f"{outcome.text}\n\n{part.get('content', '')}".strip()
        elif ev.event == "message" and isinstance(data.get("parts"), list):
            for part in data["parts"]:
                kind = part.get("part_kind")
                if kind == "tool-call":
                    outcome.tool_calls.append(part)
                elif kind == "tool-return":
                    outcome.tool_returns.append(part)
                elif kind == "text":
                    outcome.text = f"{outcome.text}\n\n{part.get('content', '')}".strip()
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
        raise_generation_failure("; ".join(errors))
    if errors and clips:
        clips[0]["_errors"] = errors
    return clips


async def set_titles(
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


async def render_song_plan(
    client: FlowMusicClient,
    plan_args: dict[str, Any],
    *,
    prompt_strength: float = 1.0,
    instruction: str | None = None,
    seed: int | None = None,
    image_id: str | None = None,
    count: int = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    timeout: float = 600.0,
    source_clip_id: str | None = None,
) -> GenerationResult:
    """调用 lyria__write_song_plan 并按 count 次渲染歌曲。"""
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
        raise_generation_failure(f"lyria__write_song_plan returned no song plan: {detail}")

    gen_args: dict[str, Any] = {
        "song_plan_id": plan_id,
        "prompt_strength": prompt_strength,
    }
    if instruction:
        gen_args["instruction"] = instruction
    if seed is not None:
        gen_args["seed"] = seed
    if image_id:
        gen_args["image_id"] = image_id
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
        source_clip_id=source_clip_id,
    )
