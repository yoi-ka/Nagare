"""同项目参考图就地上传与本地 SQLite 哈希复用。"""

import dataclasses
import hashlib
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path

from core import MAX_IMAGE_BYTES, ReferenceNotFoundError, get_logger, get_settings
from flow.client import FlowApiClient
from flow.schemas import GenerateImageRequest, ImageRef

log = get_logger("reference_uploads")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_cache (
    project_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    media_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, sha256)
)
"""


def _open_db() -> sqlite3.Connection:
    db_path = get_settings().home / "cache.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_SCHEMA)
    return conn


def _lookup_upload(project_id: str, sha256: str) -> ImageRef | None:
    with closing(_open_db()) as conn, conn:
        row = conn.execute(
            "SELECT media_id, display_name FROM upload_cache "
            "WHERE project_id = ? AND sha256 = ?",
            (project_id, sha256),
        ).fetchone()
    if row is None:
        return None
    return ImageRef(name=row[0], display_name=row[1], in_project=True)


def _save_upload(project_id: str, sha256: str, ref: ImageRef) -> None:
    with closing(_open_db()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO upload_cache "
            "(project_id, sha256, media_id, display_name, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (project_id, sha256, ref.name, ref.display_name, time.time()),
        )


def _delete_upload(project_id: str, sha256: str) -> None:
    with closing(_open_db()) as conn, conn:
        conn.execute(
            "DELETE FROM upload_cache WHERE project_id = ? AND sha256 = ?",
            (project_id, sha256),
        )


def _file_sha256(path: Path) -> str | None:
    try:
        resolved = path.resolve()
        if resolved.stat().st_size > MAX_IMAGE_BYTES:
            return None
        return hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError:
        return None


async def generate_reusing_uploads[T](
    client: FlowApiClient,
    request: GenerateImageRequest,
    *,
    project_id: str,
    generate: Callable[[GenerateImageRequest], Awaitable[T]],
) -> tuple[T, GenerateImageRequest]:
    """上传本地参考图并在同项目内按文件哈希复用，失效时自动重传重试一次。"""
    if not request.ref_paths:
        return await generate(request), request

    async def upload(path: Path, digest: str | None) -> ImageRef | None:
        try:
            ref = await client.upload_reference_in_place(project_id, path)
        except ValueError, FileNotFoundError:
            return None
        if ref is not None and digest is not None:
            _save_upload(project_id, digest, ref)
        return ref

    reused: dict[str, tuple[Path, str]] = {}
    refs: list[ImageRef] = []
    paths: list[Path] = []
    for path in request.ref_paths:
        digest = _file_sha256(path)
        cached = _lookup_upload(project_id, digest) if digest is not None else None
        if cached is not None:
            reused[cached.name] = (path, digest or "")
            refs.append(cached)
            continue
        ref = await upload(path, digest)
        if ref is None:
            paths.append(path)
        else:
            refs.append(ref)

    request = dataclasses.replace(
        request, refs=(*request.refs, *refs), ref_paths=tuple(paths)
    )
    try:
        return await generate(request), request
    except ReferenceNotFoundError as exc:
        if not any(media_id in str(exc.detail) for media_id in reused):
            raise

    log.info("reference_uploads.cached_image_gone", count=len(reused))
    fresh: list[ImageRef] = []
    for ref in request.refs:
        hit = reused.get(ref.name)
        if hit is not None:
            path, digest = hit
            if digest:
                _delete_upload(project_id, digest)
            new_ref = await upload(path, digest or None)
            fresh.append(new_ref or ref)
        else:
            fresh.append(ref)
    request = dataclasses.replace(request, refs=tuple(fresh))
    return await generate(request), request
