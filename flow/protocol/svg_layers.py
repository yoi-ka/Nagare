"""分层 SVG 生成（NY6MHc、IeYTke）与图像拆层（b7qELb）的纯协议编解码。"""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core import WireFormatError

from ..schemas import ImageAspect, is_media_uuid
from ._json import as_list, at, full_size_media_url, https_url
from .frame_builder import ASPECT_WIRE

GENERATE_SVG_RPC = "NY6MHc"
GET_LAYERED_SVG_RPC = "IeYTke"
DECOMPOSE_LAYERS_RPC = "b7qELb"

SVG_EDITOR_APPLET_ID = "73537abf-077c-4a0f-a2bc-780034e741db"
IMAGE_EXTRACT_APPLET_ID = "619edd60-ed09-4302-a567-2acbd7a59006"

MAX_SVG_REFERENCES = 14
RECAPTCHA_ACTION = "IMAGE_GENERATION"

_UUID_IN_TEXT_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_SVG_ROOT_RE = re.compile(r"^<svg(?=[\s/>])(?:\"[^\"<]*\"|'[^'<]*'|[^<>\"'])*>")
_IMAGE_TAG_RE = re.compile(
    r"<(?:[A-Za-z_][\w.-]*:)?(?:image|feImage)(?=[\s/>])(?:\"[^\"<]*\"|'[^'<]*'|[^<>\"'])*>"
)
_ATTR_RE = re.compile(r"""(\s)([^\s=/>'"<]+)(\s*=\s*)(?:"([^"]*)"|'([^']*)')""")


@dataclass(frozen=True)
class SvgLayerAsset:
    display_name: str
    mime_type: str
    image_uri: str
    media_id: str | None = None


@dataclass(frozen=True)
class LayeredSvgResult:
    media_id: str
    workflow_id: str | None
    svg_code: str
    layers: tuple[SvgLayerAsset, ...]
    preview_image_uri: str | None = None


@dataclass(frozen=True)
class DecomposedLayer:
    index: int
    media_id: str
    workflow_id: str | None
    project_id: str
    mime_type: str
    dimensions: tuple[int, int] | None
    image_url: str | None = None


@dataclass(frozen=True)
class DecomposeLayersResult:
    source_media_id: str
    project_id: str
    workflow_id: str | None
    collection_id: str | None
    layers: tuple[DecomposedLayer, ...]


def _client_context(project_id: str, recaptcha_token: str) -> list[object]:
    return [
        None,
        22,
        None,
        None,
        None,
        project_id,
        None,
        None,
        None,
        None,
        [recaptcha_token, 1],
    ]


def _applet_context(applet_id: str) -> list[object]:
    return [None, None, [None, None, None, applet_id]]


def build_generate_svg_payload(
    *,
    prompt: str,
    project_id: str,
    recaptcha_token: str,
    aspect: ImageAspect = ImageAspect.SQUARE,
    base_media_id: str | None = None,
    reference_media_ids: tuple[str, ...] = (),
) -> list[Any]:
    """构建 ``NY6MHc`` 分层 SVG 生成请求体。"""
    clean_prompt = prompt.strip()
    if not clean_prompt:
        msg = "SVG prompt must be non-empty"
        raise ValueError(msg)
    if not is_media_uuid(project_id):
        msg = f"project_id must be a Flow UUID, got {project_id!r}"
        raise ValueError(msg)
    if base_media_id is not None and not is_media_uuid(base_media_id):
        msg = f"base_media_id must be a Flow UUID, got {base_media_id!r}"
        raise ValueError(msg)
    for ref_id in reference_media_ids:
        if not is_media_uuid(ref_id):
            msg = f"reference media id must be a Flow UUID, got {ref_id!r}"
            raise ValueError(msg)

    total_refs = (1 if base_media_id else 0) + len(reference_media_ids)
    if total_refs > MAX_SVG_REFERENCES:
        msg = (
            f"SVG generation allows at most {MAX_SVG_REFERENCES} total image inputs, "
            f"got {total_refs}"
        )
        raise ValueError(msg)

    refs: list[list[object]] = []
    if base_media_id is not None:
        refs.append([base_media_id, None, None, None, 2])
    for ref_id in reference_media_ids:
        refs.append([ref_id, None, None, None, 1])

    payload: list[Any] = [
        clean_prompt,
        ASPECT_WIRE[aspect],
        None,
        None,
        None,
        _client_context(project_id, recaptcha_token),
        _applet_context(SVG_EDITOR_APPLET_ID),
    ]
    if refs:
        payload.extend([None, None, None, refs])
    return payload


def build_get_layered_svg_payload(media_id: str) -> list[Any]:
    """构建 ``IeYTke`` 获取已有分层 SVG 请求体。"""
    if not is_media_uuid(media_id):
        msg = f"media_id must be a Flow UUID, got {media_id!r}"
        raise ValueError(msg)
    return [media_id]


def build_decompose_layers_payload(
    *,
    media_id: str,
    project_id: str,
    recaptcha_token: str,
    prompt: str | None = None,
) -> list[Any]:
    """构建 ``b7qELb`` 图像拆层请求体（固定 4 槽位，不传 int seed）。"""
    if not is_media_uuid(media_id):
        msg = f"media_id must be a Flow UUID, got {media_id!r}"
        raise ValueError(msg)
    if not is_media_uuid(project_id):
        msg = f"project_id must be a Flow UUID, got {project_id!r}"
        raise ValueError(msg)
    clean_prompt = prompt.strip() if prompt and prompt.strip() else None
    return [
        media_id,
        clean_prompt,
        _client_context(project_id, recaptcha_token),
        _applet_context(IMAGE_EXTRACT_APPLET_ID),
    ]


def _parse_svg_layers(raw: object) -> tuple[SvgLayerAsset, ...]:
    items = as_list(raw)
    if not items:
        return ()
    layers: list[SvgLayerAsset] = []
    for entry in items:
        row = as_list(entry)
        if not row or len(row) < 3:
            continue
        display_name = row[0] if isinstance(row[0], str) else ""
        mime_type = row[1] if isinstance(row[1], str) and row[1] else "image/png"
        image_uri = row[2] if isinstance(row[2], str) else ""
        media_id = (
            row[3] if len(row) > 3 and isinstance(row[3], str) and row[3] else None
        )
        if display_name and image_uri:
            layers.append(
                SvgLayerAsset(
                    display_name=display_name,
                    mime_type=mime_type,
                    image_uri=image_uri,
                    media_id=media_id,
                )
            )
    return tuple(layers)


def _uuid_from_uri(uri: str | None) -> str:
    if not uri:
        return ""
    match = _UUID_IN_TEXT_RE.search(uri)
    return match.group(0) if match else ""


def parse_generate_svg_response(frame: object) -> LayeredSvgResult:
    """解析 ``NY6MHc`` 响应帧为 :class:`LayeredSvgResult`。"""
    row = as_list(frame)
    if not row or not isinstance(row[0], str) or not row[0].strip():
        raise WireFormatError(
            detail="NY6MHc response missing SVG markup",
            route=f"batchexecute:{GENERATE_SVG_RPC}",
        )
    svg_code = row[0]
    layers = _parse_svg_layers(row[1] if len(row) > 1 else None)
    preview_uri = row[2] if len(row) > 2 and isinstance(row[2], str) else None
    # 前端 _.Rz.Fd() 读 proto field 9（row[8]），兼容保留 row[3]
    wf_8 = row[8] if len(row) > 8 and isinstance(row[8], str) and row[8] else None
    wf_3 = row[3] if len(row) > 3 and isinstance(row[3], str) and row[3] else None
    workflow_id = wf_8 or wf_3
    media_id = (
        row[7]
        if len(row) > 7 and isinstance(row[7], str) and row[7]
        else _uuid_from_uri(preview_uri)
    )
    return LayeredSvgResult(
        media_id=media_id,
        workflow_id=workflow_id,
        svg_code=svg_code,
        layers=layers,
        preview_image_uri=preview_uri,
    )


def parse_get_layered_svg_response(
    frame: object, *, fallback_media_id: str = ""
) -> LayeredSvgResult:
    """解析 ``IeYTke`` 响应帧为 :class:`LayeredSvgResult`。"""
    row = as_list(frame)
    if not row or len(row) < 3 or not isinstance(row[2], str) or not row[2].strip():
        raise WireFormatError(
            detail="IeYTke response missing SVG markup",
            route=f"batchexecute:{GET_LAYERED_SVG_RPC}",
        )
    media_id = row[0] if isinstance(row[0], str) and row[0] else fallback_media_id
    workflow_id = row[1] if isinstance(row[1], str) and row[1] else None
    svg_code = row[2]
    layers = _parse_svg_layers(row[3] if len(row) > 3 else None)
    preview_uri = row[4] if len(row) > 4 and isinstance(row[4], str) else None
    return LayeredSvgResult(
        media_id=media_id,
        workflow_id=workflow_id,
        svg_code=svg_code,
        layers=layers,
        preview_image_uri=preview_uri,
    )


def _extract_layer_detail(
    item: list[Any],
) -> tuple[str, tuple[int, int] | None, str | None]:
    mime_raw = at(item, 6, 0, 18) or at(item, 6, 1, 6)
    mime_type = mime_raw if isinstance(mime_raw, str) and mime_raw else "image/png"
    dimensions: tuple[int, int] | None = None
    dims = as_list(at(item, 6, 2))
    if (
        dims
        and len(dims) == 2
        and type(dims[0]) is int
        and type(dims[1]) is int
        and dims[0] > 0
        and dims[1] > 0
    ):
        dimensions = (dims[0], dims[1])
    raw_image_url = (
        https_url(at(item, 6, 0, 13))
        or https_url(at(item, 6, 5, 1))
        or https_url(at(item, 6, 1, 3))
    )
    image_url = full_size_media_url(raw_image_url) if raw_image_url else None
    return mime_type, dimensions, image_url


def parse_decompose_layers_response(
    frame: object, *, source_media_id: str, project_id: str
) -> DecomposeLayersResult:
    """解析 ``b7qELb`` 响应帧为 :class:`DecomposeLayersResult`。"""
    row = as_list(frame)
    raw_items = as_list(row[0]) if row else None
    if not row or not raw_items:
        raise WireFormatError(
            detail="b7qELb response returned no decomposed layers",
            route=f"batchexecute:{DECOMPOSE_LAYERS_RPC}",
        )
    layers: list[DecomposedLayer] = []
    for idx, raw_item in enumerate(raw_items):
        item = as_list(raw_item)
        if not item or not isinstance(item[0], str) or not item[0]:
            continue
        item_project = (
            item[1] if len(item) > 1 and isinstance(item[1], str) else project_id
        )
        layer_wf = item[2] if len(item) > 2 and isinstance(item[2], str) else None
        mime_type, dimensions, image_url = _extract_layer_detail(item)
        layers.append(
            DecomposedLayer(
                index=idx,
                media_id=item[0],
                workflow_id=layer_wf,
                project_id=item_project,
                mime_type=mime_type,
                dimensions=dimensions,
                image_url=image_url,
            )
        )
    if not layers:
        raise WireFormatError(
            detail="b7qELb response contained no valid layer media entries",
            route=f"batchexecute:{DECOMPOSE_LAYERS_RPC}",
        )
    workflow_id = row[1] if len(row) > 1 and isinstance(row[1], str) else None
    collection_id = row[2] if len(row) > 2 and isinstance(row[2], str) else None
    return DecomposeLayersResult(
        source_media_id=source_media_id,
        project_id=project_id,
        workflow_id=workflow_id,
        collection_id=collection_id,
        layers=tuple(layers),
    )


def build_data_uri(raw: bytes, mime_type: str) -> str:
    """将图片字节编码为 base64 ``data:`` URI。"""
    clean_mime = mime_type.split(";", 1)[0].strip().lower() or "image/png"
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{clean_mime};base64,{encoded}"


def inline_svg_images(svg_code: str, asset_data_uris: Mapping[str, str]) -> str:
    """将 SVG 中引用的图层图片内联为 data URI，并确保根标签含 ``xmlns``。"""

    def replace_attr(match: re.Match[str]) -> str:
        ws, name, eq, dq_val, sq_val = match.groups()
        if name not in ("href", "xlink:href"):
            return match.group(0)
        raw_val = dq_val if dq_val is not None else (sq_val or "")
        replacement = asset_data_uris.get(raw_val.strip())
        if not replacement:
            return match.group(0)
        quote = '"' if dq_val is not None else "'"
        return f"{ws}{name}{eq}{quote}{replacement}{quote}"

    inlined = _IMAGE_TAG_RE.sub(
        lambda m: _ATTR_RE.sub(replace_attr, m.group(0)), svg_code
    )
    root_match = _SVG_ROOT_RE.match(inlined)
    if root_match is not None:
        has_xmlns = any(
            m.group(2) == "xmlns" for m in _ATTR_RE.finditer(root_match.group(0))
        )
        if not has_xmlns:
            inlined = f'{inlined[:4]} xmlns="http://www.w3.org/2000/svg"{inlined[4:]}'
    return inlined
