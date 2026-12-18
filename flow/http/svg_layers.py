"""分层 SVG（NY6MHc、IeYTke）与图像拆层（b7qELb、as29s）的统一 RPC 执行层。"""

from dataclasses import replace
from typing import Any

from playwright.async_api import Page

from core import FlowApiError, WireFormatError, get_logger

from ..browser import get_signed_media, is_allowed_download_host
from ..protocol import (
    DECOMPOSE_LAYERS_RPC,
    GENERATE_SVG_RPC,
    GET_LAYERED_SVG_RPC,
    RECAPTCHA_ACTION,
    DecomposedLayer,
    DecomposeLayersResult,
    LayeredSvgResult,
    Tokens,
    build_decompose_layers_payload,
    build_generate_svg_payload,
    build_get_layered_svg_payload,
    parse_decompose_layers_response,
    parse_generate_svg_response,
    parse_get_layered_svg_response,
)
from ..schemas import ImageAspect
from .rpc import (
    fetch_media_record,
    mint_recaptcha,
    page_rpc,
    scrape_page_tokens,
)

log = get_logger(__name__)

_FLOW_ORIGIN = "https://flow.google.com"


async def _svg_rpc(
    page: Page,
    rpcid: str,
    payload: list[Any],
    *,
    source_path: str,
    tokens: Tokens,
    billed: bool,
) -> Any:
    try:
        return await page_rpc(
            page,
            rpcid,
            payload,
            source_path=source_path,
            tokens=tokens,
            billed=billed,
        )
    except FlowApiError as exc:
        if exc.code == 11:
            raise FlowApiError(
                f"Flow Pro Tools RPC {rpcid} requires a paid Google AI plan (code=11)",
                status=403,
                code=11,
                route=f"batchexecute:{rpcid}",
                charged="no",
                remediation_hint="Upgrade to a paid Google AI plan in Google Flow.",
            ) from exc
        raise


async def _fetch_asset_bytes(
    page: Page, url: str, *, media_id: str
) -> tuple[bytes, str]:
    if not is_allowed_download_host(url):
        raise WireFormatError(
            detail=f"Refusing download from disallowed host for {media_id!r}",
            route="flow_content_fetch",
        )
    resp = await get_signed_media(
        page,
        url,
        media_id=media_id,
        route="flow_content_fetch",
        max_redirects=2,
        remediation="Re-run the command to fetch a fresh signed URL.",
        retryable=False,
    )
    if resp.url and not is_allowed_download_host(resp.url):
        raise WireFormatError(
            detail=f"Refusing redirected download from disallowed host for {media_id!r}",
            route="flow_content_fetch",
        )
    if resp.status != 200:
        raise FlowApiError(
            f"Failed to download layer asset (HTTP {resp.status})",
            status=resp.status,
            route="flow_content_fetch",
            charged="no",
        )
    content_type = resp.headers.get("content-type", "").split(";", 1)[0].strip()
    return await resp.body(), content_type


async def _fetch_svg_layer_bytes(
    page: Page, result: LayeredSvgResult
) -> dict[str, tuple[bytes, str]]:
    fetched: dict[str, tuple[bytes, str]] = {}
    for layer in result.layers:
        raw, content_type = await _fetch_asset_bytes(
            page, layer.image_uri, media_id=layer.media_id or layer.display_name
        )
        fetched[layer.display_name] = (raw, content_type or layer.mime_type)
    return fetched


async def page_generate_svg(
    page: Page,
    *,
    project_id: str,
    prompt: str,
    aspect: ImageAspect = ImageAspect.SQUARE,
    base_media_id: str | None = None,
    reference_media_ids: tuple[str, ...] = (),
) -> tuple[LayeredSvgResult, dict[str, tuple[bytes, str]]]:
    """经 ``NY6MHc`` 生成分层 SVG 并下载全部引用图层资源。"""
    source_path = f"/project/{project_id}"
    recaptcha_token = await mint_recaptcha(page, project_id, RECAPTCHA_ACTION)
    tokens = await scrape_page_tokens(
        page, ensure_url=f"{_FLOW_ORIGIN}{source_path}", at="svg_layers.generate"
    )
    payload = build_generate_svg_payload(
        prompt=prompt,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        aspect=aspect,
        base_media_id=base_media_id,
        reference_media_ids=reference_media_ids,
    )
    frame = await _svg_rpc(
        page,
        GENERATE_SVG_RPC,
        payload,
        source_path=source_path,
        tokens=tokens,
        billed=True,
    )
    result = parse_generate_svg_response(frame)
    layer_bytes = await _fetch_svg_layer_bytes(page, result)
    log.info(
        "svg.generated",
        media_id=result.media_id,
        layers=len(result.layers),
        svg_chars=len(result.svg_code),
    )
    return result, layer_bytes


async def page_get_layered_svg(
    page: Page,
    *,
    media_id: str,
    project_id: str | None = None,
) -> tuple[LayeredSvgResult, dict[str, tuple[bytes, str]]]:
    """经 ``IeYTke`` 获取已有分层 SVG 并下载全部引用图层资源。"""
    source_path = f"/project/{project_id}" if project_id else "/"
    tokens = await scrape_page_tokens(
        page, ensure_url=f"{_FLOW_ORIGIN}{source_path}", at="svg_layers.get"
    )
    payload = build_get_layered_svg_payload(media_id)
    frame = await _svg_rpc(
        page,
        GET_LAYERED_SVG_RPC,
        payload,
        source_path=source_path,
        tokens=tokens,
        billed=False,
    )
    result = parse_get_layered_svg_response(frame, fallback_media_id=media_id)
    layer_bytes = await _fetch_svg_layer_bytes(page, result)
    log.info(
        "svg.fetched",
        media_id=result.media_id,
        layers=len(result.layers),
        svg_chars=len(result.svg_code),
    )
    return result, layer_bytes


async def page_decompose_layers(
    page: Page,
    *,
    project_id: str,
    media_id: str,
    prompt: str | None = None,
) -> tuple[DecomposeLayersResult, list[tuple[DecomposedLayer, bytes]]]:
    """经 ``b7qELb`` 拆解图像图层并下载各层资源（缺失直链时经 ``as29s`` 补查）。"""
    source_path = f"/project/{project_id}"
    recaptcha_token = await mint_recaptcha(page, project_id, RECAPTCHA_ACTION)
    tokens = await scrape_page_tokens(
        page, ensure_url=f"{_FLOW_ORIGIN}{source_path}", at="svg_layers.decompose"
    )
    payload = build_decompose_layers_payload(
        media_id=media_id,
        project_id=project_id,
        recaptcha_token=recaptcha_token,
        prompt=prompt,
    )
    frame = await _svg_rpc(
        page,
        DECOMPOSE_LAYERS_RPC,
        payload,
        source_path=source_path,
        tokens=tokens,
        billed=True,
    )
    result = parse_decompose_layers_response(
        frame, source_media_id=media_id, project_id=project_id
    )

    updated_layers: list[DecomposedLayer] = []
    downloaded: list[tuple[DecomposedLayer, bytes]] = []
    for layer in result.layers:
        url = layer.image_url
        if not url:
            info = await fetch_media_record(
                page, project_id, layer.media_id, tokens=tokens
            )
            url = info.image_url
        if not url:
            raise WireFormatError(
                detail=f"as29s returned no download URL for layer {layer.media_id}",
                route="batchexecute:as29s",
            )
        raw_bytes, fetched_mime = await _fetch_asset_bytes(
            page, url, media_id=layer.media_id
        )
        updated = replace(
            layer,
            image_url=url,
            mime_type=fetched_mime or layer.mime_type,
        )
        updated_layers.append(updated)
        downloaded.append((updated, raw_bytes))

    log.info(
        "svg.layers_decomposed",
        source_media_id=media_id,
        layers=len(downloaded),
    )
    return replace(result, layers=tuple(updated_layers)), downloaded
