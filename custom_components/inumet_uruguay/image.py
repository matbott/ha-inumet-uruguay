"""Image platform for Inumet Uruguay."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from homeassistant.components.image import ImageEntity, ImageEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MANUFACTURER, NAME, VERSION
from .coordinator import InumetDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# Static map template used by Inumet for the alert map (same center/zoom/size).
# The API key is not ours: it is read from the mapaMerge URL Inumet publishes.
_STATIC_MAP_TEMPLATE = (
    "https://maps.googleapis.com/maps/api/staticmap"
    "?center=-32.65925,-55.79090&zoom=7&size=570x630"
)


def _select_alert_payload(data: dict | None) -> dict | None:
    """Return the alert feed whose map is the one currently published.

    ``advGral.mch`` is the general warnings feed and ``avisoGral.mch`` the
    special notices feed. The special feed keeps its last mapaMerge URL even
    when it has no warnings (and that image is deleted from the server: 404),
    so it can only be used when it actually has active notices.
    """
    if not data:
        return None
    adv_gral = data.get("adv_gral") or {}
    avisos = data.get("avisos") or {}

    candidates = [adv_gral] if adv_gral.get("advertencias") else []
    candidates.append(avisos)
    for payload in candidates:
        if payload.get("mapaMerge"):
            return payload
    return adv_gral or avisos or None


def _map_timestamp(payload: dict) -> str | None:
    """Return a stable cache-buster for a map URL.

    Inumet embeds a unique ``mapaMergeNombreImagen`` (e.g.
    ``mapaMerge1798221540777.png``) and a ``fechaActualizacion`` that change on
    every new map. Using them (instead of the coordinator poll timestamp) keeps
    the URL identical between polls of the same map, so the browser cache and
    the HA image proxy can actually reuse it, and only changes when Inumet
    publishes a new map.
    """
    if name := payload.get("mapaMergeNombreImagen"):
        return str(name)
    if updated := payload.get("fechaActualizacion"):
        return str(updated).replace(" ", "").replace(":", "").replace("-", "")
    return None


def _with_cache_buster(base_url: str, buster: str | None) -> str:
    if not buster:
        return base_url
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}v={buster}"


def _clean_alert_map_url(data: dict) -> str | None:
    """Build a clean (no-alert) map URL using Inumet's own staticmap key."""
    from urllib.parse import parse_qs, urlsplit

    for payload in (data.get("adv_gral") or {}, data.get("avisos") or {}):
        base_url = payload.get("mapaMerge") or ""
        query = parse_qs(urlsplit(base_url).query)
        key = (query.get("key") or [None])[0]
        if key:
            sep = "&" if "?" in _STATIC_MAP_TEMPLATE else "?"
            return f"{_STATIC_MAP_TEMPLATE}{sep}key={key}"
    return None


def _get_alert_map_url(data: dict | None) -> str | None:
    """Safely generate the alert map URL with a cache buster."""
    payload = _select_alert_payload(data)
    if not payload or not (base_url := payload.get("mapaMerge")):
        return None

    # When no feed has active warnings Inumet keeps the last mapaMerge URL in
    # avisoGral.mch, but the image itself has been removed from the server
    # (404). Fall back to a clean static map built with the same API key
    # Inumet publishes in mapaMerge, so the entity is not a broken image.
    if not data.get("has_alerts") and not (
        (data.get("adv_gral") or {}).get("advertencias")
        or (data.get("avisos") or {}).get("advertencias")
    ):
        return _clean_alert_map_url(data)

    return _with_cache_buster(base_url, _map_timestamp(payload))


def _get_fwi_url_data() -> tuple[str, datetime]:
    """Generate URL and updated time for the FWI map."""
    now = dt_util.now()
    date_str = now.strftime("%Y_%m_%d")
    url = f"https://www.inumet.gub.uy/reportes/fwi/FWI_{date_str}.png"
    return url, dt_util.start_of_local_day(now)


def _get_uv_url_data(data: dict | None) -> tuple[str | None, datetime | None]:
    """Get URL and updated time for the UV map."""
    if not data or not (url := data.get("latest_uv_url")):
        return None, None
    try:
        parts = url.split("_")
        date_part = parts[-2]
        time_part = parts[-1].split(".")[0]

        utc_dt = datetime.strptime(f"{date_part}{time_part}", "%Y%j%H%M").replace(
            tzinfo=timezone.utc
        )
        local_dt = dt_util.as_local(utc_dt)
        return url, local_dt

    except (IndexError, ValueError):
        return url, None


@dataclass(frozen=True, kw_only=True)
class InumetImageEntityDescription(ImageEntityDescription):
    """Describes a Inumet image entity."""

    key: str
    name: str
    icon: str
    url_fn: Callable[[dict | None], str | None] | None = None
    last_updated_fn: Callable[[dict | None], datetime | None] | None = None


IMAGE_DESCRIPTIONS: tuple[InumetImageEntityDescription, ...] = (
    InumetImageEntityDescription(
        key="alert_map",
        name="Mapa de Alertas",
        icon="mdi:alert-outline",
        url_fn=_get_alert_map_url,
        last_updated_fn=lambda data: (
            dt_util.parse_datetime(
                (_select_alert_payload(data) or {}).get(
                    "fechaActualizacion", ""
                ).replace(" ", "T")
            )
            if data
            and (_select_alert_payload(data) or {}).get("fechaActualizacion")
            else None
        ),
    ),
    InumetImageEntityDescription(
        key="fwi_map",
        name="Mapa de Peligro de Incendio (FWI)",
        icon="mdi:fire",
        url_fn=lambda data: _get_fwi_url_data()[0],
        last_updated_fn=lambda data: _get_fwi_url_data()[1],
    ),
    InumetImageEntityDescription(
        key="uv_map",
        name="Mapa de Índice UV",
        icon="mdi:sun-wireless-outline",
        url_fn=lambda data: _get_uv_url_data(data)[0],
        last_updated_fn=lambda data: _get_uv_url_data(data)[1],
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the image platform."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        InumetImage(hass, coordinator, entry, description)
        for description in IMAGE_DESCRIPTIONS
    )


class InumetImage(CoordinatorEntity[InumetDataUpdateCoordinator], ImageEntity):
    """Inumet Image Entity."""

    entity_description: InumetImageEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: InumetDataUpdateCoordinator,
        entry: ConfigEntry,
        description: InumetImageEntityDescription,
    ) -> None:
        """Initialize the image entity."""
        super().__init__(coordinator)
        ImageEntity.__init__(self, hass)

        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_name = description.name
        self._attr_icon = description.icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"{NAME} ({entry.title})",
            manufacturer=MANUFACTURER,
            sw_version=VERSION,
            model="Estación Meteorológica",
        )

    @property
    def device_class(self) -> str | None:
        """Return the device class of the image."""
        return None

    @property
    def image_url(self) -> str | None:
        """Return the URL of the image."""
        if self.entity_description.url_fn:
            return self.entity_description.url_fn(self.coordinator.data)
        return None

    @property
    def image_last_updated(self) -> datetime | None:
        """Return the last time the image was updated."""
        if self.coordinator.data and self.entity_description.last_updated_fn:
            try:
                return self.entity_description.last_updated_fn(self.coordinator.data)
            except (ValueError, TypeError):
                return None
        return None
