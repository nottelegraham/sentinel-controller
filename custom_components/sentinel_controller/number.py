"""Number: the full size of each doser pump's container, set by tapping the pump on the dashboard.

One entity per pump that has a size, so automations and other dashboards can read the same setting
(attribute volume_entity names the pump's mL sensor; level_pct is what is in it now / the size).
"""
from __future__ import annotations

import re

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import UnitOfVolume
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .advisor import to_ml
from .const import DOMAIN, SIGNAL_CONTAINERS
from .entity import SentinelEntity

PREFIX = "container_"


def _containers(hass) -> dict:
    rt = hass.data[DOMAIN].get("runtime")
    return dict((rt.ctl.config.get("doser_containers") or {}) if rt and rt.ctl else {})


def _name(hass, vol: str) -> str:
    st = hass.states.get(vol)
    base = str((st.attributes.get("friendly_name") if st else "") or "")
    base = re.sub(r"\s*volume\s*\(?\s*ml\s*\)?\s*$", "", base, flags=re.I).strip()
    if not base:
        base = re.sub(r"_volume_ml$", "", vol.split(".", 1)[-1])
    return f"{base} container"


async def async_setup_entry(hass, entry, async_add_entities):
    have: dict[str, ContainerNumber] = {}
    uid_prefix = f"{entry.entry_id}_{PREFIX}"

    @callback
    def sync() -> None:
        want = set(_containers(hass))
        new = [ContainerNumber(entry.entry_id, v, _name(hass, v)) for v in sorted(want - have.keys())]
        for ent in new:
            have[ent.vol] = ent
        if new:
            async_add_entities(new)
        # A pump whose size was cleared loses its entity (also cleans up after a restart).
        reg = er.async_get(hass)
        for re_ent in er.async_entries_for_config_entry(reg, entry.entry_id):
            if re_ent.domain == "number" and re_ent.unique_id.startswith(uid_prefix) \
                    and re_ent.unique_id[len(uid_prefix):] not in want:
                reg.async_remove(re_ent.entity_id)
        for v in list(have.keys() - want):
            have.pop(v)

    sync()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CONTAINERS, sync))


class ContainerNumber(SentinelEntity, NumberEntity):
    _attr_icon = "mdi:beaker-outline"
    _attr_native_unit_of_measurement = UnitOfVolume.MILLILITERS
    _attr_native_min_value = 1
    _attr_native_max_value = 1_000_000
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, entry_id: str, vol: str, name: str) -> None:
        super().__init__(entry_id, f"{PREFIX}{vol}", name)
        self.vol = vol

    @property
    def native_value(self):
        return _containers(self.hass).get(self.vol)

    @property
    def available(self) -> bool:
        return self.vol in _containers(self.hass)

    @property
    def extra_state_attributes(self):
        size = _containers(self.hass).get(self.vol)
        st = self.hass.states.get(self.vol)
        ml = pct = None
        try:
            ml = round(to_ml(float(st.state), st.attributes.get("unit_of_measurement")), 1)
            pct = round(ml * 100 / float(size), 1) if size else None
        except (AttributeError, TypeError, ValueError):
            pass
        return {"volume_entity": self.vol, "volume_ml": ml, "level_pct": pct}

    async def async_set_native_value(self, value: float) -> None:
        cur = _containers(self.hass)
        cur[self.vol] = value
        await self.hass.data[DOMAIN]["runtime"].async_update_section("doser_containers", cur)
