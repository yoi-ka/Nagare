"""Flow workspace surface: projects and media uploads."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import cast

from core import get_logger, validate_image_file

from ..http import (
    DirectHttpTransport,
    VisibilitySetting,
    create_project_direct,
    delete_project_direct,
    list_projects_direct,
    rename_project_direct,
)
from ..schemas import ImageRef, ProjectInfo
from ._retry_flow import (
    DirectUploads,
    RetryHost,
    run_with_retry,
)
from ._session import (
    FlowSession,
    JsonObject,
)

logger = get_logger(__name__)


def _default_project_title() -> str:
    return datetime.now().strftime("nagare %b %d, %I:%M %p")


class WorkspaceSurface(FlowSession):
    async def create_project(self, title: str | None = None) -> ProjectInfo:
        """Create a new Flow project on flow.google.com."""
        title = title or _default_project_title()
        page = await self._checkout_page()
        try:
            return await create_project_direct(page, title)
        finally:
            self._checkin_page(page)

    async def rename_project(self, project_id: str, new_title: str) -> JsonObject:
        """Rename an existing Flow project on flow.google.com."""
        page = await self._checkout_page()
        try:
            await rename_project_direct(page, project_id, new_title)
        finally:
            self._checkin_page(page)
        return {}

    async def list_projects(self, *, limit: int = 21) -> list[ProjectInfo]:
        """List Flow projects on flow.google.com."""
        page = await self._checkout_page()
        try:
            return await list_projects_direct(page, limit=limit)
        finally:
            self._checkin_page(page)

    async def delete_project(self, project_id: str) -> None:
        """Delete an existing Flow project on flow.google.com."""
        page = await self._checkout_page()
        try:
            await delete_project_direct(page, project_id)
        finally:
            self._checkin_page(page)

    async def upload_reference(self, project_id: str, path: Path) -> ImageRef:
        """Upload a local image into ``project_id`` once and return an ``ImageRef``."""
        ref = await self.upload_reference_in_place(project_id, path)
        if ref is None:
            msg = "Active transport does not support upload_reference"
            raise RuntimeError(msg)
        return ref

    async def upload_reference_in_place(
        self, project_id: str, path: Path
    ) -> ImageRef | None:
        """Upload a reference in place via transport, or return ``None`` if unsupported."""
        await validate_image_file(path)
        if isinstance(self.transport, DirectHttpTransport):
            return await self._upload_through_retry(project_id, path)
        uploader = cast(
            "Callable[..., Awaitable[ImageRef | None]] | None",
            getattr(self.transport, "upload_reference", None),
        )
        return (
            None
            if uploader is None
            else await uploader(project_id=project_id, path=path)
        )

    async def _upload_through_retry(
        self, project_id: str, path: Path
    ) -> ImageRef | None:
        """Run direct-capable reference upload through the refusal retry loop."""

        def transport() -> DirectUploads:
            return cast("DirectUploads", self.transport)  # relaunch 会替换 transport

        return await run_with_retry(
            cast("RetryHost", self),
            direct=lambda _before: transport().upload_reference(
                project_id=project_id, path=path
            ),
            setting=VisibilitySetting(self.settings.browser_visibility),
        )
