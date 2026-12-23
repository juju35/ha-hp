"""Download of the last scan's files.

Home Assistant's media view only serves audio, video and images: a PDF in the media folder is
answered 404. This view serves the files of a printer's last scan (and only those) to the user who
scanned and to the administrators, signed in or through a link signed for them, then deletes each
file once it is fully sent: a scan downloaded leaves nothing behind, and an interrupted download
keeps its file.
"""

from __future__ import annotations

import mimetypes
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aiohttp import web
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS

from .const import DOMAIN, LOGGER

DOWNLOAD_URL = "/api/hp/scans/{entry_id}/{index}"


def download_path(entry_id: str, index: int) -> str:
    """Return the path that downloads one file of a printer's last scan."""
    return DOWNLOAD_URL.format(entry_id=entry_id, index=index)


def media_ids(hass: HomeAssistant, files: list[str]) -> list[str]:
    """Media source IDs of the files in a media folder (to show or download them), in the files' order."""
    ids = []
    for file in files:
        path = Path(file)
        for key, root in hass.config.media_dirs.items():
            if path.is_relative_to(root):
                ids.append(f"media-source://media_source/{key}/{path.relative_to(root).as_posix()}")
                break
    return ids


async def async_may_read(hass: HomeAssistant, last_scan: dict[str, Any], user_id: str | None) -> bool:
    """Whether a user may read the last scan: an administrator, or who scanned it. Automations have no user."""
    if user_id is None or user_id == last_scan.get("user_id"):
        return True
    user = await hass.auth.async_get_user(user_id)
    return user is not None and user.is_admin


class HpScanView(HomeAssistantView):
    """Serves a file of a printer's last scan as an attachment."""

    url = DOWNLOAD_URL
    name = "api:hp:scans"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str, index: str) -> web.StreamResponse:
        """Return the file, or 404 for anything that is not a file of the last scan."""
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or not hasattr(entry, "runtime_data"):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        last_scan = entry.runtime_data.data.get("last_scan") or {}
        if not await async_may_read(hass, last_scan, request[KEY_HASS_USER].id):
            return web.Response(status=HTTPStatus.FORBIDDEN)
        files = last_scan.get("files", [])
        if not index.isdigit() or int(index) >= len(files):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path = Path(files[int(index)])
        try:
            body = await hass.async_add_executor_job(path.read_bytes)
        except OSError:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        response = web.StreamResponse(
            headers={
                "Content-Type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                "Content-Disposition": f'attachment; filename="{path.name}"',
                "Cache-Control": "no-store",
            }
        )
        response.content_length = len(body)
        await response.prepare(request)
        await response.write(body)
        await response.write_eof()
        # Fully sent (a client that went away raised above): the file is not kept.
        await hass.async_add_executor_job(path.unlink, True)
        LOGGER.info("%s downloaded and deleted", path)
        entry.runtime_data.async_forget_files({str(path)})
        return response
