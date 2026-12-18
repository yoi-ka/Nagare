"""Payload encoding and response parsing for media trash/restore (pGCYOe)."""

from typing import Any

from core import WireFormatError

from ._json import as_list

TRASH_RPC = "pGCYOe"
TRASH_FIELD_MASK = "metadata.archived"
RESTORE_FIELD_MASKS = ("metadata.archived", "collection_id")

SCRAPE_WIZ_JS = """
() => {
    return {
        at: window.WIZ_global_data?.SNlM0e || '',
        fsid: window.WIZ_global_data?.FdrFJe || '',
        bl: window.WIZ_global_data?.cfb2h || '',
    };
}
"""

EVAL_FETCH_JS = """
async ({ url, body }) => {
    const resp = await fetch(url, {
        method: 'POST',
        headers: {
            'content-type': 'application/x-www-form-urlencoded;charset=UTF-8',
            'x-same-domain': '1',
        },
        body: body,
    });
    return { status: resp.status, text: await resp.text() };
}
"""


def build_mutation_payload(
    media_id: str, project_id: str, *, archived: bool
) -> list[Any]:
    """Return inner batchexecute JSON payload for pGCYOe trash/restore mutation."""
    if archived:
        return [
            [[media_id, None, None, [None, None, 1], project_id]],
            [[TRASH_FIELD_MASK]],
        ]
    return [
        [[media_id, "", None, [], project_id]],
        [list(RESTORE_FIELD_MASKS)],
    ]


def parse_mutation_response(
    frame: object, expected_media_id: str | None = None, *, archived: bool
) -> dict[str, Any]:
    """Validate and extract trash/restore response from pGCYOe frame."""
    rows = as_list(frame)
    if not rows or not rows[0]:
        raise WireFormatError(
            f"Unexpected pGCYOe response frame: {frame!r}", charged="no"
        )
    first_row = as_list(rows[0])
    if not first_row or not first_row[0]:
        raise WireFormatError(
            f"Unexpected pGCYOe response frame: {frame!r}", charged="no"
        )
    item = as_list(first_row[0])
    if not item or len(item) < 1:
        raise WireFormatError(
            f"Unexpected pGCYOe item structure: {first_row[0]!r}", charged="no"
        )

    media_id = str(item[0]) if item[0] is not None else ""
    if expected_media_id and media_id != expected_media_id:
        raise WireFormatError(
            f"pGCYOe response media ID mismatch: expected {expected_media_id}, got {media_id}",
            charged="no",
        )

    metadata: list[object] | None = as_list(item[3]) if len(item) > 3 else None
    is_archived: object = (
        metadata[2] if (metadata is not None and len(metadata) > 2) else None
    )

    if archived:
        if is_archived not in (True, 1):
            raise WireFormatError(
                f"pGCYOe response did not set archived flag to True: {is_archived!r}",
                charged="no",
            )
    else:
        if is_archived not in (None, False, 0):
            raise WireFormatError(
                f"pGCYOe response did not clear archived flag: {is_archived!r}",
                charged="no",
            )

    project_id = str(item[4]) if len(item) > 4 and item[4] is not None else ""
    workflow_id = (
        str(metadata[4])
        if (metadata is not None and len(metadata) > 4 and metadata[4] is not None)
        else ""
    )
    return {
        "media_id": media_id,
        "project_id": project_id,
        "workflow_id": workflow_id,
        "archived": True if is_archived in (True, 1) else False,
        "status": "trashed" if archived else "restored",
    }
