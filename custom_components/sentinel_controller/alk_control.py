"""Home Assistant side of the NaOH dose controller: schedule, history, doser backend, notification.

The maths is in doser_control.py. Today the doser is simulated: the controller keeps the dose it
"commanded" and nothing is written to a real device. A later backend will write the GHL doser's
per-dose volume; the decision code does not change.
"""
from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import advisor, doser_control as dc

_LOGGER = logging.getLogger(__name__)
LOG_KEEP = 400            # decisions kept in Home Assistant's own storage (the CSV below keeps everything)
LOG_FILE = "sentinel_controller_naoh_log.csv"      # in the Home Assistant config folder, so it is in backups
LOG_FIELDS = ["time", "mode", "manual", "state", "changed", "target_dkh", "avg_dkh", "true_dkh_est", "net_loss_dkh_per_day",
              "dose_before_ml_day", "dose_after_ml_day", "doses_per_day", "ml_per_dose", "change_pct", "fit_points", "fit_sd", "note"]


def _append_csv(path: str, row: dict) -> None:
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def _r(v, n=3):
    return "" if v is None else round(float(v), n)


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def _parse(s: Any) -> datetime | None:
    t = dt_util.parse_datetime(str(s)) if s else None
    return dt_util.as_utc(t) if t else None


class AlkControl:
    """One per Runtime. State survives restarts in the runtime store."""

    def __init__(self, hass: HomeAssistant, runtime) -> None:
        self.hass = hass
        self.rt = runtime
        self.state: dict[str, Any] = {}
        self.decision: dict[str, Any] = {}
        self.log: list[dict[str, Any]] = []
        self.last_run_date = ""

    # ------------------------------------------------------------------ config
    def cfg(self) -> dict[str, Any]:
        """Control settings merged over the advisor's shared ones (target, tank, NaOH strength)."""
        conf = self.rt.ctl.config
        shared = {**advisor.DEFAULTS, **(conf.get("alk_advisor") or {})}
        return {**dc.DEFAULTS, **shared, **(conf.get("alk_control") or {})}

    @property
    def mode(self) -> str:
        m = str(self.cfg().get("mode") or "off")
        return m if m in dc.MODES else "off"

    # ------------------------------------------------------------------ persistence
    def load(self, saved: dict | None) -> None:
        saved = saved or {}
        st = saved.get("state") or {}
        if st.get("history"):
            self.state = {
                "doses_per_day": int(st["doses_per_day"]), "ml_per_dose": float(st["ml_per_dose"]),
                "last_change": _parse(st.get("last_change")),
                "learn_until": _parse(st.get("learn_until")), "last_target": st.get("last_target"),
                "history": [(_parse(t), float(ml)) for t, ml in st["history"] if _parse(t)],
            }
        self.decision = saved.get("decision") or {}
        self.log = saved.get("log") or []
        self.last_run_date = saved.get("last_run_date") or ""

    def dump(self) -> dict[str, Any]:
        st = self.state
        return {
            "state": {} if not st else {
                "doses_per_day": st["doses_per_day"], "ml_per_dose": st["ml_per_dose"],
                "last_change": _iso(st.get("last_change")), "learn_until": _iso(st.get("learn_until")),
                "last_target": st.get("last_target"),
                "history": [(_iso(t), ml) for t, ml in st["history"]]},
            "decision": self.decision, "log": self.log[-LOG_KEEP:], "last_run_date": self.last_run_date}

    # ------------------------------------------------------------------ the simulated doser
    def _init_state(self, now: datetime) -> None:
        """Start from the doser's current setting (from the settings), assumed unchanged unless a seed history is given."""
        c = self.cfg()
        doses, per = int(c["doses_per_day"]), float(c["ml_per_dose"])
        seeds = sorted((_parse(s.get("at")), float(s.get("ml_day"))) for s in (c.get("seed_history") or [])
                       if isinstance(s, dict) and _parse(s.get("at")) and s.get("ml_day") is not None)
        hist = [*seeds, (now, doses * per)] if seeds and seeds[-1][1] != doses * per else (seeds or [(now, doses * per)])
        learn = None if seeds else now + timedelta(days=float(c["avg_window_days"]) + 1)
        self.state = {"doses_per_day": doses, "ml_per_dose": per, "last_change": None, "learn_until": learn,
                      "history": hist}

    async def async_reset(self) -> None:
        """Forget the simulated doser and start again from the settings."""
        self.state, self.decision, self.log, self.last_run_date = {}, {}, [], ""
        if self.mode != "off":
            self._init_state(dt_util.utcnow())
        self.rt.mark_dirty()

    # ------------------------------------------------------------------ schedule
    async def async_tick(self, now: datetime) -> None:
        """Called every few minutes: make the daily decision once, at/after the decision time."""
        if self.mode == "off" or not self.rt.ctl:
            return
        local = dt_util.as_local(now)
        at = str(self.cfg().get("decide_at") or "07:00")[:5]
        if self.last_run_date == local.date().isoformat() or local.strftime("%H:%M") < at:
            return
        await self.async_run()

    async def async_run(self, force: bool = False) -> None:
        if self.mode == "off":
            self.decision = {}
            return
        now = dt_util.utcnow()
        c = self.cfg()
        if not self.state:
            self._init_state(now)
        try:
            dkh_ent, label = self.rt.resolve_dkh(c)
            start = now - timedelta(days=dc.FIT_DAYS + float(c["avg_window_days"]) + 1)
            readings = await self.rt._history(dkh_ent, start, readings=True) if dkh_ent else []
            d = dc.decide(c, self.state, readings, now)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Sentinel Controller dose control failed")
            return
        d["source"], d["mode"] = label, self.mode
        if self.mode == "live":
            d.update(changed=False, state="blocked", text="Live control isn't connected to a doser yet. Nothing was changed")
        if d.get("changed"):
            self.state = dc.apply(self.state, d, now)   # simulated doser: the commanded dose
        if not force:
            self.last_run_date = dt_util.as_local(now).date().isoformat()
        self.decision = d
        self.log.append({"at": d["at"], "state": d["state"], "changed": bool(d.get("changed")), "text": d.get("text", ""),
                         "dose_before": d.get("dose_now"), "dose": d.get("dose_new"), "target": d.get("target"),
                         "kh_avg": d.get("kh_avg"), "kh_now": d.get("kh_now"), "loss": d.get("loss_dkh_day")})
        self.log = self.log[-LOG_KEEP:]
        row = {"time": dt_util.as_local(now).isoformat(timespec="minutes"), "mode": self.mode, "manual": int(force),
               "state": d["state"], "changed": int(bool(d.get("changed"))), "target_dkh": _r(d.get("target"), 2),
               "avg_dkh": _r(d.get("kh_avg"), 2), "true_dkh_est": _r(d.get("kh_now"), 2),
               "net_loss_dkh_per_day": _r(d.get("loss_dkh_day")), "dose_before_ml_day": _r(d.get("dose_now"), 1),
               "dose_after_ml_day": _r(d.get("dose_new"), 1), "doses_per_day": d.get("doses_per_day", ""),
               "ml_per_dose": _r(d.get("ml_per_dose"), 2), "change_pct": _r(d.get("change_pct"), 1),
               "fit_points": d.get("fit_n", ""), "fit_sd": _r(d.get("fit_sd")), "note": d.get("text", "")}
        try:     # every decision, held or changed, so the whole history can be assessed later
            await self.hass.async_add_executor_job(_append_csv, self.hass.config.path(LOG_FILE), row)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Could not write %s", LOG_FILE, exc_info=True)
        self.rt.mark_dirty()
        self._notify(d)

    def _notify(self, d: dict) -> None:
        if not (d.get("changed") or d.get("state") == "blocked") or not self.cfg().get("notify", True):
            return
        targets = [t for t in ((self.rt.ctl.config.get("notify") or {}).get("targets") or []) if t]
        tag = "simulated" if self.mode == "simulate" else self.mode
        for t in targets:
            svc = t.split(".", 1)[1] if t.startswith("notify.") else t
            self.hass.async_create_task(self.hass.services.async_call(
                "notify", svc, {"title": f"Sentinel Controller: NaOH dose ({tag})", "message": d.get("text", "")},
                blocking=False))

    # ------------------------------------------------------------------ for the card and sensors
    def public(self) -> dict[str, Any]:
        st = self.state
        out: dict[str, Any] = {"mode": self.mode, "decision": self.decision, "log": [e for e in self.log if e.get("changed")][-8:], "log_file": LOG_FILE}
        if st:
            out["dose"] = {"doses_per_day": st["doses_per_day"], "ml_per_dose": st["ml_per_dose"],
                           "ml_day": st["doses_per_day"] * st["ml_per_dose"], "last_change": _iso(st.get("last_change")),
                           "learn_until": _iso(st.get("learn_until"))}
        return out
