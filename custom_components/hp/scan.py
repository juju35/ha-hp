"""Scan to PDF or JPEG files: the hp.scan action and the Scan button."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .api import HpError
from .const import DOMAIN, LOGGER
from .coordinator import HpConfigEntry, HpCoordinator
from .document import DocumentError, build_pdf, jpeg_to_png, page_from_jpeg, read_pdf
from .escl import COLOR_MODES, EXTENSIONS, FORMATS, PAGE_SIZES, SOURCES, ScanError, ScanResult, ScanSettings, async_scan
from .http import async_may_read, download_path, media_ids

EVENT_SCAN_COMPLETED = "hp_scan_completed"
SERVICE_SCAN = "scan"
ATTR_DEVICE_ID = "device_id"
ATTR_DIRECTORY = "directory"
ATTR_FILENAME = "filename"
ATTR_APPEND = "append"

SCAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional("format"): vol.In(list(FORMATS)),
        vol.Optional("source"): vol.In(list(SOURCES)),
        vol.Optional("resolution"): vol.All(vol.Coerce(int), vol.Range(min=50, max=1200)),
        vol.Optional("color_mode"): vol.In(list(COLOR_MODES)),
        vol.Optional("page_size"): vol.In([*PAGE_SIZES, "max"]),
        vol.Optional(ATTR_DIRECTORY): cv.string,
        vol.Optional(ATTR_FILENAME): vol.All(cv.string, vol.Match(r"^[^/\\:*?\"<>|]+$")),
        vol.Optional(ATTR_APPEND, default=False): cv.boolean,
    }
)


def default_directory(hass: HomeAssistant) -> Path:
    """Return where scans are saved by default: the "hp" folder of the local media."""
    media = hass.config.media_dirs.get("local") or hass.config.path("media")
    return Path(media) / "hp"


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register the hp.scan action."""

    async def _scan(call: ServiceCall) -> ServiceResponse:
        # A custom folder writes anywhere in allowlist_external_dirs: admins only (automations and scripts,
        # which run without a user, are allowed). The default folder stays open to every user.
        if ATTR_DIRECTORY in call.data and call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=call.context, permission=POLICY_CONTROL)
        coordinator = _coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        overrides = {
            key: call.data[key]
            for key in ("format", "source", "resolution", "color_mode", "page_size")
            if key in call.data
        }
        settings = replace(coordinator.scan_settings, **overrides)
        result = await async_scan_to_files(
            hass,
            coordinator,
            settings,
            directory=call.data.get(ATTR_DIRECTORY),
            filename=call.data.get(ATTR_FILENAME),
            append=call.data[ATTR_APPEND],
            user_id=call.context.user_id,
        )
        return result if call.return_response else None

    hass.services.async_register(
        DOMAIN, SERVICE_SCAN, _scan, schema=SCAN_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )


def _coordinator(hass: HomeAssistant, device_id: str | None) -> HpCoordinator:
    entries: list[HpConfigEntry] = [
        entry for entry in hass.config_entries.async_loaded_entries(DOMAIN) if hasattr(entry, "runtime_data")
    ]
    if device_id is not None:
        device = dr.async_get(hass).async_get(device_id)
        # By the entry's devices: DeviceEntry.config_entries is deprecated (Home Assistant 2026.10).
        registry = dr.async_get(hass)
        entries = [
            entry
            for entry in entries
            if device is not None
            and any(d.id == device.id for d in dr.async_entries_for_config_entry(registry, entry.entry_id))
        ]
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="device_not_found")
    elif len(entries) != 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="device_required")
    return entries[0].runtime_data


async def async_scan_to_files(
    hass: HomeAssistant,
    coordinator: HpCoordinator,
    settings: ScanSettings,
    *,
    directory: str | None = None,
    filename: str | None = None,
    append: bool = False,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Scan, save the documents and return what was saved.

    The user who asked for the scan is kept with it: its files are theirs to download (and the administrators').
    """
    capabilities = coordinator.data.get("scanner")
    if not capabilities:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_scanner")
    if not coordinator.data.get("online"):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="printer_offline")
    folder = Path(directory) if directory else default_directory(hass)
    # is_allowed_path reads the disk: not in the event loop.
    if not await hass.async_add_executor_job(hass.config.is_allowed_path, str(folder)):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="directory_not_allowed",
            translation_placeholders={"directory": str(folder)},
        )
    if coordinator.scan_lock.locked():
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="scanner_busy")

    async with coordinator.scan_lock:
        try:
            result = await async_scan(coordinator.client, settings, capabilities)
        except ScanError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=err.reason, translation_placeholders={"error": str(err)}
            ) from err
        except HpError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="scan_failed", translation_placeholders={"error": str(err)}
            ) from err

    now = dt_util.now()
    stem = filename or now.strftime("scan_%Y%m%d_%H%M%S")
    last = coordinator.data.get("last_scan") or {}
    # A page is only added to a document of the same user: another one's stays closed to them.
    own = await async_may_read(hass, last, user_id)
    append_to = last["files"][0] if append and own and last.get("format") == "pdf" and last.get("files") else None
    try:
        files, pages = await hass.async_add_executor_job(
            _save, folder, stem, settings.format, result, settings.resolution, append_to
        )
    except (OSError, DocumentError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="scan_failed", translation_placeholders={"error": str(err)}
        ) from err
    LOGGER.info("%s: scan saved to %s", coordinator.client.host, ", ".join(files))

    result_data = {
        "format": settings.format,
        "files": files,
        "media_ids": media_ids(hass, files),
        "download_paths": [download_path(coordinator.config_entry.entry_id, i) for i in range(len(files))],
        "pages": pages,
    }
    owner = last.get("user_id") if append_to is not None and files == [append_to] else user_id
    coordinator.async_set_scan(
        {"time": now.isoformat(), **result_data, "user_id": owner}, {"time": now.isoformat(), "file": files[0]}
    )
    hass.bus.async_fire(EVENT_SCAN_COMPLETED, {"device_id": _device_id(hass, coordinator), **result_data})
    return result_data


def _device_id(hass: HomeAssistant, coordinator: HpCoordinator) -> str | None:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), coordinator.config_entry.entry_id)
    return devices[0].id if devices else None


def _save(
    folder: Path, stem: str, fmt: str, result: ScanResult, resolution: int, append_to: str | None
) -> tuple[list[str], int | None]:
    """Write the scan in the asked format; return the files and the number of pages."""
    documents = result.documents
    if fmt == "pdf" and result.format == "jpeg":
        pages = [page_from_jpeg(jpeg, resolution) for jpeg in documents]
        if append_to is not None and (existing := _read_own_pdf(Path(append_to))) is not None:
            pages = existing + pages
            Path(append_to).write_bytes(build_pdf(pages))
            return [append_to], len(pages)
        return _write(folder, stem, "pdf", [build_pdf(pages)]), len(pages)
    if fmt == "png" and result.format == "jpeg":
        documents = [jpeg_to_png(jpeg) for jpeg in documents]
    files = _write(folder, stem, EXTENSIONS[fmt], documents)
    # A PDF from the scanner itself: its page count is not read.
    return files, len(files) if fmt != "pdf" else None


def _read_own_pdf(path: Path) -> list | None:
    """Pages of a PDF this integration wrote, to add more; None for a missing file or another PDF."""
    try:
        return read_pdf(path.read_bytes())
    except OSError:
        return None


def _write(folder: Path, stem: str, extension: str, documents: list[bytes]) -> list[str]:
    """Write the documents without overwriting anything; return their paths."""
    folder.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    for index, document in enumerate(documents, start=1):
        base = stem if len(documents) == 1 else f"{stem}_{index}"
        path = folder / f"{base}.{extension}"
        counter = 2
        while path.exists():
            path = folder / f"{base}_{counter}.{extension}"
            counter += 1
        path.write_bytes(document)
        files.append(str(path))
    return files
