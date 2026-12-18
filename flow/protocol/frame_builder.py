"""Pure builders for Flow ``batchexecute`` write request bodies (images, uploads, videos)."""

import base64
import json
from urllib.parse import urlencode

from ..schemas import ImageAspect, ImageResolution, TargetResolution, ThinkingLevel

ASPECT_WIRE: dict[ImageAspect, int] = {
    ImageAspect.SQUARE: 1,
    ImageAspect.PORTRAIT: 2,
    ImageAspect.LANDSCAPE: 3,
    ImageAspect.PORTRAIT_THREE_FOUR: 4,
    ImageAspect.LANDSCAPE_FOUR_THREE: 5,
}
_RESOLUTION_WIRE: dict[ImageResolution, int] = {
    ImageResolution.RES_1K: 1,
    ImageResolution.RES_2K: 2,
}
_THINKING_WIRE: dict[ThinkingLevel, int] = {
    ThinkingLevel.LOW: 2,
    ThinkingLevel.MEDIUM: 3,
    ThinkingLevel.HIGH: 4,
}
_IMAGE_UPSCALE_WIRE: dict[TargetResolution, int] = {
    TargetResolution.RES_2K: 1,
    TargetResolution.RES_4K: 2,
}
_VIDEO_RESOLUTION_WIRE: dict[str, int] = {"720p": 1, "360p": 4}


def _trim_trailing_none(items: list[object], min_len: int) -> list[object]:
    while len(items) > min_len and items[-1] is None:
        items.pop()
    return items


def _video_res_cfg(resolution_enum: int | None) -> list[int] | None:
    return (
        [resolution_enum]
        if resolution_enum is not None and resolution_enum != 1
        else None
    )


def _frame_ref(media_id: str, crop: list[float | int | None] | None) -> list[object]:
    return (
        [None, media_id, None, None, None, crop]
        if crop is not None
        else [None, media_id]
    )


def build_image_generation_body(
    *,
    prompt: str,
    model: str,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    batch_id: str,
    entry_seeds: tuple[int, ...],
    aspect: ImageAspect = ImageAspect.PORTRAIT,
    references: tuple[tuple[str, str], ...] = (),
    characters: tuple[tuple[str, str], ...] = (),
    resolution: ImageResolution | None = None,
    thinking_level: ThinkingLevel | None = None,
) -> str:
    """Build form-encoded ``ogiZ0b`` POST body for image generation."""
    if not entry_seeds:
        msg = "entry_seeds must name at least one image"
        raise ValueError(msg)
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    media = [[media_id, None, None, None, 1] for media_id, _ in references] or None
    entities = [[entity_id] for entity_id, _ in characters] or None
    document = _prompt_document(prompt, references, characters)
    thinking_wire = (
        _THINKING_WIRE[thinking_level] if thinking_level is not None else None
    )
    resolution_wire = _RESOLUTION_WIRE[resolution] if resolution is not None else None
    entries: list[list[object]] = []
    for seed in entry_seeds:
        entry: list[object] = [
            None,
            None,
            media,
            seed,
            ASPECT_WIRE[aspect],
            model,
            None,
            ctx.copy(),
            document,
            None,
            entities,
            None,
            None,
            None,
            thinking_wire,
            None,
            None,
            resolution_wire,
        ]
        while len(entry) > 12 and entry[-1] is None:
            entry.pop()
        entries.append(entry)
    inner = [None, entries, 1, ctx, [batch_id]]
    return build_rpc_body("ogiZ0b", inner, at_token)


def build_image_upload_body(
    *,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    image_bytes: bytes,
    mime: str,
    display_name: str,
    request_ids: tuple[str, str],
    entity_slot: tuple[str, int] | None = None,
) -> str:
    """Build form-encoded ``maseQ`` POST body for image upload."""
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    data = base64.b64encode(image_bytes).decode("ascii")
    destination: list[object] | None = (
        [None, None, [entity_slot[0], [entity_slot[1]]]]
        if entity_slot is not None
        else None
    )
    frame = [
        ctx,
        data,
        mime,
        1,
        None,
        None,
        None,
        None,
        display_name,
        destination,
        *request_ids,
    ]
    return build_rpc_body("maseQ", frame, at_token)


def build_rpc_body(rpcid: str, payload: object, at_token: str) -> str:
    """Build form-encoded ``batchexecute`` body wrapping ``payload``."""
    f_req = json.dumps(
        [[[rpcid, json.dumps(payload, separators=(",", ":")), None, "generic"]]]
    )
    return urlencode({"f.req": f_req, "at": at_token})


def _video_body(
    rpcid: str,
    items: list[list[object]],
    *,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    batch_id: str,
) -> str:
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    return build_rpc_body(rpcid, [items, ctx, [batch_id, 1]], at_token)


def build_text_to_video_body(
    *,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    request_id_pairs: tuple[tuple[str, str], ...],
    batch_id: str,
    resolution_enum: int | None = None,
) -> str:
    """Build ``YhhmEf`` POST body for text-to-video generation."""
    prompt_doc = _prompt_document(prompt, (), ())
    res_cfg = _video_res_cfg(resolution_enum)
    items = [
        _trim_trailing_none(
            [
                [None, None, prompt_doc],
                wire_key,
                aspect_slot,
                None,
                [None, None, None, None, eo_id, gr_id],
                None,
                None,
                res_cfg,
            ],
            5,
        )
        for eo_id, gr_id in request_id_pairs
    ]
    return _video_body(
        "YhhmEf",
        items,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        at_token=at_token,
        batch_id=batch_id,
    )


def build_image_to_video_body(
    *,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    start_media_id: str,
    crop: list[float | int | None] | None,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    request_id_pairs: tuple[tuple[str, str], ...],
    batch_id: str,
    resolution_enum: int | None = None,
) -> str:
    """Build ``eb1hJf`` POST body for image-to-video generation."""
    prompt_doc = _prompt_document(prompt, (), ())
    start = _frame_ref(start_media_id, crop)
    res_cfg = _video_res_cfg(resolution_enum)
    items = [
        _trim_trailing_none(
            [
                [None, None, prompt_doc],
                wire_key,
                aspect_slot,
                None,
                start,
                [None, None, None, None, eo_id, gr_id],
                None,
                None,
                None,
                res_cfg,
            ],
            6,
        )
        for eo_id, gr_id in request_id_pairs
    ]
    return _video_body(
        "eb1hJf",
        items,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        at_token=at_token,
        batch_id=batch_id,
    )


def build_interpolation_video_body(
    *,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    start_media_id: str,
    start_crop: list[float | int | None] | None,
    end_media_id: str,
    end_crop: list[float | int | None] | None,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    request_id_pairs: tuple[tuple[str, str], ...],
    batch_id: str,
    resolution_enum: int | None = None,
) -> str:
    """Build ``nprQif`` POST body for start+end interpolation video generation."""
    prompt_doc = _prompt_document(prompt, (), ())
    start = _frame_ref(start_media_id, start_crop)
    end = _frame_ref(end_media_id, end_crop)
    res_cfg = _video_res_cfg(resolution_enum)
    items = [
        _trim_trailing_none(
            [
                [None, None, prompt_doc],
                wire_key,
                aspect_slot,
                None,
                start,
                end,
                [None, None, None, None, eo_id, gr_id],
                None,
                None,
                res_cfg,
            ],
            7,
        )
        for eo_id, gr_id in request_id_pairs
    ]
    return _video_body(
        "nprQif",
        items,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        at_token=at_token,
        batch_id=batch_id,
    )


def build_reference_video_body(
    *,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    request_id_pairs: tuple[tuple[str, str], ...],
    batch_id: str,
    references: tuple[tuple[str, str], ...] = (),
    characters: tuple[tuple[str, str], ...] = (),
    audios: tuple[tuple[str, str], ...] = (),
    resolution_enum: int | None = None,
) -> str:
    """Build ``MZZa6b`` POST body for reference-to-video generation."""
    prompt_doc = _prompt_document(prompt, references, characters, audios)
    ref_images = [[None, media_id] for media_id, _ in references] or None
    ref_audios = [[audio_id] for audio_id, _ in audios] or None
    ref_entities = [[entity_id] for entity_id, _ in characters] or None
    res_cfg = _video_res_cfg(resolution_enum)
    items = [
        _trim_trailing_none(
            [
                [None, None, prompt_doc],
                ref_images,
                wire_key,
                aspect_slot,
                None,
                [None, None, None, None, eo_id, gr_id],
                None,
                ref_audios,
                None,
                ref_entities,
                None,
                res_cfg,
            ],
            6,
        )
        for eo_id, gr_id in request_id_pairs
    ]
    return _video_body(
        "MZZa6b",
        items,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        at_token=at_token,
        batch_id=batch_id,
    )


def centred_crop(
    width: int, height: int, *, aspect_slot: int
) -> list[float | int | None]:
    """Compute centred ``[top, left, bottom, right]`` crop fractions (1=9:16, 2=16:9)."""
    target = 9 / 16 if aspect_slot == 1 else 16 / 9
    source = width / height
    if source > target:
        f = target / source
        box = [0.0, (1 - f) / 2, 1.0, (1 + f) / 2]
    else:
        f = source / target
        box = [(1 - f) / 2, 0.0, (1 + f) / 2, 1.0]
    rounded = [round(v, 6) for v in box]  # 先四舍五入再将 0 转为 null
    return [None if v == 0 else (1 if v == 1 else v) for v in rounded]


def _prompt_document(
    prompt: str,
    references: tuple[tuple[str, str], ...],
    characters: tuple[tuple[str, str], ...],
    audios: tuple[tuple[str, str], ...] = (),
) -> list[object]:
    """Serialise ``entry[8]`` prompt document with optional reference/character/audio chips."""
    if not references and not characters and not audios:
        return [[[prompt]]]
    parts: list[object] = [
        *[[None, [[media_id, name]]] for media_id, name in references],
        *[[None, [None, None, [entity_id, name]]] for entity_id, name in characters],
        *[[None, [None, [audio_id, name]]] for audio_id, name in audios],
        [f" {prompt}"],
    ]
    return [parts]


def build_image_upscale_body(
    *,
    media_id: str,
    target_resolution: TargetResolution,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
) -> str:
    """Build form-encoded ``SPrCad`` POST body for image upscaling."""
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    return build_rpc_body(
        "SPrCad",
        [media_id, _IMAGE_UPSCALE_WIRE[target_resolution], ctx],
        at_token,
    )


def build_video_upscale_body(
    *,
    media_id: str,
    workflow_id: str | None,
    wire_key: str,
    aspect_slot: int,
    resolution_enum: int,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    eo_id: str,
    batch_id: str,
) -> str:
    """Build form-encoded ``p0UkFb`` POST body for video upscaling."""
    item: list[object] = [None] * 32
    item[0] = [None, media_id]
    item[2] = aspect_slot
    item[4] = [None, workflow_id or media_id, None, None, eo_id]
    item[6] = resolution_enum
    item[31] = wire_key
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    return build_rpc_body("p0UkFb", [[item], ctx, [batch_id]], at_token)


def _duration_proto(seconds: float) -> list[int | None]:
    """Serialise seconds as protobuf Duration tuple ``[seconds, nanos]``."""
    if seconds <= 0:
        return []
    sec = int(seconds)
    nanos = round((seconds - sec) * 1_000_000_000)
    if nanos >= 1_000_000_000:
        sec += 1
        nanos -= 1_000_000_000
    if nanos <= 0:
        return [sec]
    return [None if sec == 0 else sec, nanos]


def build_video_extend_body(
    *,
    source_media_id: str,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    eo_id: str,
    gr_id: str,
    batch_id: str,
    scene_id: str | None = None,
    scene_position: int = 1,
    references: tuple[tuple[str, str], ...] = (),
    resolution_enum: int | None = None,
) -> str:
    """Build ``fZytfe`` POST body for single-segment video extend."""
    prompt_doc = _prompt_document(prompt, references, ())
    ref_images = [[None, media_id] for media_id, _ in references] or None
    res_cfg = _video_res_cfg(resolution_enum)
    # fZytfe (_.$Ta) 写入 metadata 在槽位 5
    item = _trim_trailing_none(
        [
            [None, source_media_id],
            [None, None, prompt_doc],
            wire_key,
            aspect_slot,
            None,
            [scene_id, None, None, None, eo_id, gr_id],
            None,
            None,
            ref_images,
            None,
            None,
            None,
            res_cfg,
        ],
        6,
    )
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    batch_meta: list[object] = (
        [batch_id, 1, None, [scene_id, scene_position]] if scene_id else [batch_id, 1]
    )
    return build_rpc_body("fZytfe", [[item], ctx, batch_meta], at_token)


def build_video_edit_body(
    *,
    source_media_id: str,
    prompt: str,
    wire_key: str,
    aspect_slot: int,
    project_id: str,
    recaptcha_token: str,
    at_token: str,
    eo_id: str,
    gr_id: str,
    batch_id: str,
    source_duration_sec: float | None = None,
    max_duration_s: int = 15,
    fps: int = 24,
    references: tuple[tuple[str, str], ...] = (),
    resolution_enum: int | None = None,
) -> str:
    """Build ``jIps6`` POST body for video-to-video editing."""
    prompt_doc = _prompt_document(prompt, references, ())
    ref_images = [[None, media_id] for media_id, _ in references] or None
    res_cfg = _video_res_cfg(resolution_enum)
    end_sec = (
        min(source_duration_sec, float(max_duration_s))
        if source_duration_sec is not None and source_duration_sec > 0
        else float(max_duration_s)
    )
    end_frame = round(end_sec * fps)
    source_video = [
        None,
        source_media_id,
        0,
        end_frame,
        None,
        [],
        _duration_proto(end_sec),
    ]
    # jIps6 (_.XTa) 写入 metadata 在槽位 4，与 fZytfe 的槽位 5 不同
    item = _trim_trailing_none(
        [
            source_video,
            [None, None, prompt_doc],
            wire_key,
            aspect_slot,
            [None, None, None, None, eo_id, gr_id],
            None,
            None,
            None,
            ref_images,
            None,
            None,
            None,
            res_cfg,
        ],
        5,
    )
    ctx: list[object] = [None, 22, None, None, None, project_id, None, None, None, None]
    ctx.append([recaptcha_token, 1])
    return build_rpc_body("jIps6", [[item], ctx, [batch_id, 1]], at_token)
