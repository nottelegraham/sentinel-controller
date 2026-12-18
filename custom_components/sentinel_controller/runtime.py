"""Runs the Sentinel Controller logic inside Home Assistant."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import RESEND_SECONDS, SIGNAL_CONTAINERS, SIGNAL_UPDATE, STORE_CONFIG, STORE_RUNTIME, TICK_SECONDS
from . import logic
from .logic import Controller, Input, merge_config
from . import advisor
from .alk_control import AlkControl

ADVICE_EVERY = timedelta(minutes=10)

_LOGGER = logging.getLogger(__name__)

SWITCHABLE = {"switch", "light", "fan", "input_boolean", "siren", "humidifier", "select"}
CONFIG_SECTIONS = {
    "probes", "level_sensors", "timers", "illumination", "light_reduction", "feed_pauses", "maintenance",
    "level_circuits", "logic", "channels", "reminders", "power_cut", "notify", "data_timeout_min", "data_source", "controllers", "source_kinds", "doser_sections", "doser_names", "doser_containers", "outlet_names", "alk_advisor", "alk_control",
}


def clean_containers(value: dict) -> dict[str, float]:
    """Container sizes in mL keyed by the pump's volume sensor; an empty or zero size is dropped."""
    out: dict[str, float] = {}
    for ent, ml in value.items():
        if ml in (None, ""):
            continue
        try:
            ml = float(ml)
        except (TypeError, ValueError) as err:
            raise ValueError(f"Container size for {ent} must be a number") from err
        if ml < 0:
            raise ValueError("Container size can't be negative")
        if ml > 0 and str(ent).startswith("sensor."):
            out[str(ent)] = round(ml, 1)
    return out


class Runtime:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.cfg_store: Store = Store(hass, 1, STORE_CONFIG)
        self.rt_store: Store = Store(hass, 1, STORE_RUNTIME)
        self.ctl: Controller | None = None
        self.status: dict[str, Any] = {}
        self._unsub: CALLBACK_TYPE | None = None
        self._last_cmd: dict[str, datetime] = {}
        self._hours: dict[str, float] = {}
        self._prev_alarm_keys: set[str] = set()
        self._last_repeat: datetime | None = None
        self._last_daily: str = ""
        self._last_tick: datetime | None = None
        self.advice: dict[str, Any] = {}
        self._last_advice_key: str = ""
        self._unsub_advice: CALLBACK_TYPE | None = None
        self.alk_control: AlkControl | None = None

    async def async_start(self) -> None:
        cfg = await self.cfg_store.async_load()
        rt = await self.rt_store.async_load() or {}
        self._hours = rt.pop("_hours", {}) if isinstance(rt, dict) else {}
        self._last_daily = rt.pop("_last_daily", "") if isinstance(rt, dict) else ""
        self._last_advice_key = rt.pop("_last_advice", "") if isinstance(rt, dict) else ""
        saved_ctl = rt.pop("_alk_control", None) if isinstance(rt, dict) else None
        self.ctl = Controller(cfg, rt, started=dt_util.now())
        self.alk_control = AlkControl(self.hass, self)
        self.alk_control.load(saved_ctl)
        self._tick()
        self._unsub = async_track_time_interval(self.hass, self._interval, timedelta(seconds=TICK_SECONDS))
        self._unsub_advice = async_track_time_interval(self.hass, self._advice_interval, ADVICE_EVERY)
        # Wait for HA to finish starting: before that, doser sensors may not exist yet (no unit -> wrong mL).
        if self.hass.is_running:
            self.hass.async_create_task(self.async_advise())
        else:
            from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._advice_on_started)

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._unsub_advice:
            self._unsub_advice()
            self._unsub_advice = None
        await self.rt_store.async_save(self._rt_data())

    def _rt_data(self) -> dict:
        data = dict(self.ctl.rt) if self.ctl else {}
        data["_hours"] = self._hours
        data["_last_daily"] = self._last_daily
        data["_last_advice"] = self._last_advice_key
        if self.alk_control:
            data["_alk_control"] = self.alk_control.dump()
        return data

    def mark_dirty(self) -> None:
        """Save the runtime state soon (used by the dose controller)."""
        self._save_rt()

    def _save_rt(self) -> None:
        self.rt_store.async_delay_save(self._rt_data, 30)

    async def async_save_config(self) -> None:
        await self.cfg_store.async_save(self.ctl.config)
        self._save_rt()

    # ------------------------------------------------------------------ config
    async def async_update_section(self, section: str, value: Any) -> None:
        if section not in CONFIG_SECTIONS:
            raise ValueError(f"Unknown section {section}")
        cur = self.ctl.config.get(section)
        if isinstance(cur, list) and not isinstance(value, list):
            raise ValueError(f"{section} must be a list")
        if isinstance(cur, dict) and not isinstance(value, dict):
            raise ValueError(f"{section} must be an object")
        if section == "doser_containers":
            value = clean_containers(value)
        new = dict(self.ctl.config)
        new[section] = value
        merged = merge_config(new)
        if section == "probes":
            ids = [p.get("id") for p in merged["probes"]]
            if len(ids) != len(set(ids)) or any(not i for i in ids):
                raise ValueError("Every probe needs a unique id")
            merged["probes"] = value
        self.ctl.config = merged
        await self.async_save_config()
        if section == "alk_advisor":
            await self.async_advise()
        if section == "doser_containers":
            async_dispatcher_send(self.hass, SIGNAL_CONTAINERS)
        if section == "alk_control" and self.alk_control:
            if self.alk_control.mode != "off" and not self.alk_control.state:
                self.alk_control._init_state(dt_util.utcnow())
                self._save_rt()
        self._tick()

    # ------------------------------------------------------------------ inputs
    def _entities_needed(self) -> set[str]:
        cfg = self.ctl.config
        ents = {p.get("entity") for p in cfg["probes"]} | {p.get("status_entity") for p in cfg["probes"]}
        ents |= {s.get("entity") for s in cfg["level_sensors"]}
        ents.add((cfg.get("power_cut") or {}).get("entity"))
        ents.add((cfg.get("data_source") or {}).get("entity"))
        return {e for e in ents if e}

    def _inputs(self) -> dict[str, Input]:
        out = {}
        for ent in self._entities_needed():
            st = self.hass.states.get(ent)
            if st is None:
                out[ent] = Input(None, None)
            else:
                upd = getattr(st, "last_reported", None) or st.last_updated
                out[ent] = Input(st.state, upd)
        return out

    # ------------------------------------------------------------------ loop
    @callback
    def _interval(self, _now) -> None:
        self._tick()

    @callback
    def _tick(self) -> None:
        if not self.ctl:
            return
        now = dt_util.now()
        try:
            status = self.ctl.tick(now, self._inputs())
        except Exception:  # noqa: BLE001 - never let one bad config stop the loop
            _LOGGER.exception("Sentinel Controller tick failed")
            return
        dt = (now - self._last_tick).total_seconds() if self._last_tick else 0
        self._last_tick = now
        self._apply(status, now, dt)
        self._notify(status, now)
        status["alk_advice"] = self.advice
        status["alk_control"] = self.alk_control.public() if self.alk_control else {}
        self.status = status
        self._save_rt()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _outlets_tab_targets(self) -> set[str]:
        """Entities driven by the Reef Ecosystem 'Outlets' tab engine (avoid two controllers on one plug)."""
        used = set()
        for i in range(1, 9):
            if self.hass.states.is_state(f"input_boolean.outlet_{i}_used", "on"):
                st = self.hass.states.get(f"input_select.outlet_{i}_outlet")
                if st and st.state not in ("none", "unknown", "unavailable"):
                    used.add(st.state)
        return used

    @callback
    def _apply(self, status: dict, now: datetime, dt: float) -> None:
        cfg = self.ctl.config
        alarms = status["alarms"]
        other = self._outlets_tab_targets()
        seen: dict[str, int] = {}
        for ch in cfg["channels"]:
            ent = ch.get("entity")
            n = ch["n"]
            res = status["channels"].get(n)
            if not ent or res is None:
                continue
            want = res["out"]
            if ent in seen:
                alarms.append({"key": f"channel_{n}_dup", "text": f"Switch channel {n} and {seen[ent]} both drive {ent}"})
                continue
            seen[ent] = n
            if ent in other:
                alarms.append({"key": f"channel_{n}_conflict",
                               "text": f"Switch channel {n}: {ent} is also controlled by the Reef Ecosystem Outlets tab"})
                res["conflict"] = True
                continue
            st = self.hass.states.get(ent)
            if st is None or st.state in ("unavailable", "unknown"):
                alarms.append({"key": f"channel_{n}_unavailable",
                               "text": f"Switch channel {n} ({ch.get('name') or ent}) is unavailable"})
                res["actual"] = None
                continue
            actual = str(st.state).strip().lower() == "on"  # a select reads "On" / "Auto" / "Off"
            res["actual"] = actual
            if actual and dt > 0:
                self._hours[str(n)] = self._hours.get(str(n), 0.0) + dt / 3600.0
            res["hours"] = round(self._hours.get(str(n), 0.0), 2)
            domain = ent.split(".")[0]
            if domain not in SWITCHABLE or actual == want:
                continue
            key = f"{ent}:{want}"  # only throttle repeats of the same command, never a reversal
            last = self._last_cmd.get(key)
            if last and (now - last).total_seconds() < RESEND_SECONDS:
                continue
            if domain == "select":
                option = logic.select_option(st.attributes.get("options"), want)
                if option is None:
                    alarms.append({"key": f"channel_{n}_select",
                                   "text": f"Switch channel {n}: {ent} has no On/Off option"})
                    continue
                self._last_cmd[key] = now
                self.hass.async_create_task(self.hass.services.async_call(
                    "select", "select_option", {"entity_id": ent, "option": option}, blocking=False))
                continue
            self._last_cmd[key] = now
            self.hass.async_create_task(
                self.hass.services.async_call(domain, "turn_on" if want else "turn_off", {"entity_id": ent},
                                              blocking=False))

    # ------------------------------------------------------------------ alkalinity advice
    @callback
    def _advice_on_started(self, _event) -> None:
        # @callback: runs in the event loop. A plain lambda would run in a worker thread,
        # where hass.async_create_task isn't allowed (the first advice never ran).
        self.hass.async_create_task(self.async_advise())

    @callback
    def _advice_interval(self, _now) -> None:
        self.hass.async_create_task(self.async_advise())
        if self.alk_control:
            self.hass.async_create_task(self.alk_control.async_tick(dt_util.utcnow()))

    async def _history(self, entity_id: str, start: datetime, readings: bool = False) -> list[tuple[datetime, float]]:
        """Numeric history of one entity from the recorder, values converted to mL for volume units.

        readings=True (test results): each point is timed by when the test ran (a test_time/tested
        attribute) or else when the sensor last reported, so two tests with the same result stay two
        points; one point per reading time."""
        if not entity_id:
            return []
        cur = self.hass.states.get(entity_id)
        cur_unit = (cur.attributes.get("unit_of_measurement") if cur else "") or ""
        states = []
        try:
            from homeassistant.components.recorder import get_instance, history
            from functools import partial
            res = await get_instance(self.hass).async_add_executor_job(partial(
                history.state_changes_during_period, self.hass, start, entity_id=entity_id,
                no_attributes=False, include_start_time_state=True))
            states = res.get(entity_id, [])
        except Exception:  # noqa: BLE001 - recorder off or history unavailable: use the current state only
            _LOGGER.debug("No recorder history for %s", entity_id, exc_info=True)
            states = [cur] if cur else []
        out = []
        for st in states:
            try:
                v = float(st.state)
            except (TypeError, ValueError):
                continue
            # Each reading's own unit; a reading stored without one takes the entity's current unit.
            unit = str((st.attributes or {}).get("unit_of_measurement") or cur_unit).strip()
            when = st.last_changed
            if readings:
                when = st.last_updated
                for a in advisor.READING_TIME_ATTRS:
                    t = dt_util.parse_datetime(str((st.attributes or {}).get(a) or ""))
                    if t is not None:
                        when = dt_util.as_utc(t) if t.tzinfo else dt_util.as_utc(t.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE))
                        break
            out.append((when, advisor.to_ml(v, unit) if unit.lower() in advisor.ML_PER_UNIT and unit else v))
        return advisor.dedupe_readings(out) if readings else out

    # ------------------------------------------------------------------ dKH data sources
    def dkh_sources(self) -> list[dict[str, Any]]:
        """Recognised dKH sources on this Home Assistant (Sentinel KH sensors), for the Setup picker."""
        from homeassistant.helpers import entity_registry as er
        reg = er.async_get(self.hass)
        entries = {plat: self.hass.config_entries.async_entries(plat) for plat, _k, _l in advisor.KNOWN_SOURCES}
        out = []
        for plat, key, lbl in advisor.KNOWN_SOURCES:
            if plat == "aquarino_kh" and key not in advisor.PICKER_KEYS:
                continue
            plat_entries = entries.get(plat, [])
            for e in plat_entries:
                ent = reg.async_get_entity_id("sensor", plat, f"{e.entry_id}_{key}")
                if not ent:
                    continue
                st = self.hass.states.get(ent)
                out.append({"id": advisor.source_id(plat, e.entry_id, key), "entity": ent,
                            "label": lbl + (f" ({e.title})" if len(plat_entries) > 1 else ""),
                            "state": st.state if st else None})
        return out

    def resolve_dkh(self, cfg: dict) -> tuple[str, str]:
        """(entity id, label) of the chosen dKH source. A Sentinel KH source that is gone resolves to ''."""
        parsed = advisor.parse_source(cfg.get("dkh_source", ""))
        if parsed is None:
            ent = cfg.get("dkh_entity", "") or ""
            st = self.hass.states.get(ent) if ent else None
            return ent, (st.attributes.get("friendly_name") if st else "") or ent
        from homeassistant.helpers import entity_registry as er
        plat, entry_id, key = parsed
        key = advisor.effective_key(plat, key)
        ent = er.async_get(self.hass).async_get_entity_id("sensor", plat, f"{entry_id}_{key}") or ""
        return ent, advisor.source_label(key)

    async def async_advise(self) -> None:
        if not self.ctl:
            return
        cfg = {**advisor.DEFAULTS, **(self.ctl.config.get("alk_advisor") or {})}
        if not cfg.get("enabled"):
            self.advice = {}
            return
        start = dt_util.now() - timedelta(days=max(1, float(cfg.get("window_days") or 7)))
        try:
            parsed = advisor.parse_source(cfg.get("dkh_source", ""))
            if parsed and advisor.effective_key(parsed[0], parsed[2]) != parsed[2]:   # an older choice: move it to the default KH
                new_id = advisor.source_id(parsed[0], parsed[1], advisor.effective_key(parsed[0], parsed[2]))
                self.ctl.config.setdefault("alk_advisor", {})["dkh_source"] = new_id
                cfg = {**cfg, "dkh_source": new_id}
            dkh_ent, dkh_label = self.resolve_dkh(cfg)
            cfg = {**cfg, "dkh_entity": dkh_ent}
            dkh = await self._history(dkh_ent, start, readings=True)
            naoh = await self._history(cfg.get("naoh_entity", ""), start)
            kalk = await self._history(cfg.get("kalk_entity", ""), start)
            adv = advisor.recommend(cfg, dkh, naoh, kalk)
            adv["source"] = dkh_label
            adv["source_entity"] = dkh_ent
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Sentinel Controller alkalinity advice failed")
            return
        adv["updated"] = dt_util.now().isoformat()
        self.advice = adv
        self._notify_advice(cfg, adv)
        if self.status:
            self.status["alk_advice"] = adv
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    @callback
    def _notify_advice(self, cfg: dict, adv: dict) -> None:
        """One message per new dKH reading that calls for a dose change."""
        if adv.get("state") not in ("raise", "lower"):
            return
        key = f"{adv.get('dkh_at')}|{round(adv.get('naoh_new') or 0)}"
        if key == self._last_advice_key:
            return
        self._last_advice_key = key
        self._save_rt()
        targets = [t for t in ((self.ctl.config.get("notify") or {}).get("targets") or []) if t]
        if not cfg.get("notify", True) or not targets:
            return
        for t in targets:
            svc = t.split(".", 1)[1] if t.startswith("notify.") else t
            self.hass.async_create_task(self.hass.services.async_call(
                "notify", svc, {"title": "Sentinel Controller: alkalinity", "message": adv.get("text", "")}, blocking=False))

    # ------------------------------------------------------------------ notifications
    @callback
    def _notify(self, status: dict, now: datetime) -> None:
        n = self.ctl.config.get("notify") or {}
        targets = [t for t in (n.get("targets") or []) if t]
        keys = {a["key"] for a in status["alarms"]}
        new = [a for a in status["alarms"] if a["key"] not in self._prev_alarm_keys]
        cleared = self._prev_alarm_keys - keys
        self._prev_alarm_keys = keys
        if not targets:
            return
        msgs: list[tuple[str, str]] = []
        if n.get("on_new_alarm", True) and new:
            msgs.append(("Sentinel Controller alarm", "\n".join(a["text"] for a in new)))
        if n.get("on_clear") and cleared:
            msgs.append(("Sentinel Controller", f"{len(cleared)} alarm(s) cleared"))
        rep = float(n.get("repeat_min") or 0)
        if rep > 0 and keys:
            if self._last_repeat is None or (now - self._last_repeat) >= timedelta(minutes=rep):
                if not new:
                    msgs.append(("Sentinel Controller alarm still active",
                                 "\n".join(a["text"] for a in status["alarms"])))
                self._last_repeat = now
        elif not keys:
            self._last_repeat = None
        daily = n.get("daily_at") or ""
        if daily and now.strftime("%H:%M") == daily[:5] and self._last_daily != now.date().isoformat():
            self._last_daily = now.date().isoformat()
            lines = [f"{p}: {v['value']}" for p, v in status["probes"].items()]
            on = [str(k) for k, v in status["channels"].items() if v["out"] and self.ctl.config["channels"][k - 1].get("entity")]
            lines.append("Channels ON: " + (", ".join(on) or "none"))
            lines.append(f"Alarms: {len(keys)}")
            msgs.append(("Sentinel Controller daily status", "\n".join(lines)))
        for title, message in msgs:
            for t in targets:
                svc = t.split(".", 1)[1] if t.startswith("notify.") else t
                self.hass.async_create_task(self.hass.services.async_call(
                    "notify", svc, {"title": title, "message": message}, blocking=False))

    # ------------------------------------------------------------------ preview
    def preview(self, kind: str, item: dict) -> dict:
        """Evaluate a draft channel or logic gate against current data without changing anything."""
        import copy
        from .logic import Controller
        sim = Controller(copy.deepcopy(self.ctl.config), copy.deepcopy(self.ctl.rt))
        key = "channels" if kind == "channel" else "logic"
        n = int(item.get("n", 0))
        for i, it in enumerate(sim.config[key]):
            if it.get("n") == n:
                merged = copy.deepcopy(it)
                merged.update(item)
                if kind == "channel":
                    merged["entity"] = merged.get("entity") or "preview"
                sim.config[key][i] = merged
                break
        else:
            raise ValueError(f"No {key[:-1]} {n}")
        st = sim.tick(dt_util.now(), self._inputs())
        if kind == "channel":
            return st["channels"].get(n) or {}
        return {"out": st["logic"].get(n), "reason": ""}

    # ------------------------------------------------------------------ actions
    async def async_action(self, action: str, n: int | None = None, value: Any = None) -> None:
        now = dt_util.now()
        c = self.ctl
        if action == "start_feed_pause":
            c.start_feed_pause(int(n), now)
        elif action == "stop_feed_pause":
            c.stop_feed_pause(int(n))
        elif action == "start_maintenance":
            c.start_maintenance(int(n), now)
        elif action == "stop_maintenance":
            c.stop_maintenance(int(n))
        elif action == "start_water_change":
            c.start_water_change(int(n), now)
        elif action == "stop_water_change":
            c.stop_water_change(int(n))
        elif action == "reset_level_error":
            c.reset_level_error(int(n))
        elif action == "acknowledge_reminder":
            c.ack_reminder(int(n), now.date())
            await self.async_save_config()
        elif action == "manual_override":
            current = {k: v["out"] for k, v in (self.status.get("channels") or {}).items()}
            c.set_manual_override(bool(value), current)
            await self.async_save_config()
        elif action == "channel_manual":
            ch = c._item("channels", int(n))
            if not ch:
                raise ValueError(f"No switch channel {n}")
            ch["manual"] = "on" if value in (True, "on", 1, "1") else "off"
            await self.async_save_config()
        elif action == "alk_control_run":
            await self.alk_control.async_run(force=True)
        elif action == "alk_control_reset":
            await self.alk_control.async_reset()
        elif action == "reset_hours":
            self._hours.pop(str(int(n)), None)
        else:
            raise ValueError(f"Unknown action {action}")
        self._tick()
