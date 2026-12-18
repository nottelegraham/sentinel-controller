"""Sensor: number of switch channels currently ON (attributes list every assigned channel)."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity

from .entity import SentinelEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ChannelsSensor(entry.entry_id), NaohDoseSensor(entry.entry_id)])


class ChannelsSensor(SentinelEntity, SensorEntity):
    _attr_icon = "mdi:power-socket-us"
    _attr_native_unit_of_measurement = "on"

    def __init__(self, entry_id):
        super().__init__(entry_id, "channels_on", "Channels on")

    def _assigned(self):
        chans = self.status.get("channels") or {}
        cfg = self.rt.ctl.config["channels"] if self.rt.ctl else []
        return {c["n"]: (c, chans.get(c["n"])) for c in cfg if c.get("entity") and chans.get(c["n"])}

    @property
    def native_value(self):
        return sum(1 for c, s in self._assigned().values() if s["out"])

    @property
    def extra_state_attributes(self):
        return {f"channel_{n}": {"name": c.get("name"), "entity": c.get("entity"), "out": s["out"],
                                 "actual": s.get("actual"), "reason": s["reason"], "hours": s.get("hours")}
                for n, (c, s) in self._assigned().items()}


class NaohDoseSensor(SentinelEntity, SensorEntity):
    """The NaOH dose the controller has commanded (simulated until it is connected to the doser)."""
    _attr_icon = "mdi:beaker-plus-outline"
    _attr_native_unit_of_measurement = "mL/d"

    def __init__(self, entry_id):
        super().__init__(entry_id, "naoh_dose_control", "NaOH dose control")

    @property
    def _ctl(self) -> dict:
        return self.status.get("alk_control") or {}

    @property
    def native_value(self):
        d = self._ctl.get("dose") or {}
        return round(d["ml_day"], 1) if self._ctl.get("mode", "off") != "off" and d else None

    @property
    def extra_state_attributes(self):
        c, d = self._ctl, (self._ctl.get("decision") or {})
        dose = c.get("dose") or {}
        return {"mode": c.get("mode", "off"), "doses_per_day": dose.get("doses_per_day"), "ml_per_dose": dose.get("ml_per_dose"),
                "last_change": dose.get("last_change"), "state": d.get("state"), "text": d.get("text"),
                "target_dkh": d.get("target"), "average_dkh": d.get("kh_avg"), "estimated_true_dkh": d.get("kh_now"),
                "net_loss_dkh_per_day": d.get("loss_dkh_day")}
