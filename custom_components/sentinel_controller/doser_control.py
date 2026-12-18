"""Closed-loop NaOH dose control: hold the tank's averaged dKH on target by changing the NaOH dose.

Pure functions, no Home Assistant imports (unit-testable). Kalk is fixed, so the NaOH doser head is
the only actuator. The input is the Sentinel KH default KH: a rolling average of every accepted
Aquarino run in the last few days. That average lags the tank by about half its window, so the
controller does NOT react to its slope directly. It runs a small model instead:

    d(KH)/dt = g * D(t) - C            g = dKH one mL of NaOH adds to this tank
                                       D(t) = the NaOH dose the controller commanded (mL/day)
                                       C = net daily alkalinity loss (consumption minus kalk, dKH/day)

* C is fitted from the averaged readings and the controller's own dose history (a straight-line fit
  after the dose's effect on the average is subtracted), so a dose change is never mistaken for a
  change in the tank's appetite.
* The tank's true dKH now is the latest average plus the part of the recent movement the average
  has not caught up with yet.
* The new dose is the one that brings the true dKH to target over `correction_days`:
      D* = (C + (target - KH_now) / control_days) / g
  moved toward there in capped steps, at most once per hold period (3 days by default: a full averaging
  window), and always inside hard limits. The daily check still runs: a stale or implausible reading holds
  the dose, and an average well above target lowers it at once.

Nothing here talks to a doser. `decide()` returns a decision; the runtime applies it through a
backend (simulated for now, later the GHL doser).

1 meq/L alkalinity = 2.8 dKH. NaOH (40.00 g/mol) gives 1 meq per mmol, so c g/L carries c/40 meq/mL.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

DKH_PER_MEQ = 2.8
NAOH_G_PER_MOL = 40.00
L_PER_GAL = 3.78541
GRID_H = 1.0                # time step of the dose-effect integrals
FIT_DAYS = 4.0              # readings used to fit the tank's net loss
MIN_FIT_POINTS = 4
MIN_FIT_SPAN_H = 36.0       # readings must cover at least this long
MIN_ML_PER_DOSE = 0.5       # below this a pump is no longer accurate: use fewer, larger doses
MAX_ML_PER_DOSE = 3.0
MAX_DOSES_PER_DAY = 48

MODES = ("off", "simulate", "live")

# Shared with the alkalinity advisor (the glue merges its settings in); here only so decide() works on its own.
SHARED = {"target_dkh": 8.0, "tolerance": 0.2, "correction_days": 3, "tank_volume": 0, "volume_unit": "gal",
          "naoh_g_per_l": 0, "fluoride_mg_per_l": 0}

DEFAULTS: dict[str, Any] = {
    "mode": "off",              # off | simulate | live (live is not wired up yet)
    "decide_at": "07:00",       # daily decision time (local), after the 06:00 Aquarino run
    "avg_window_days": 3.0,     # the averaged dKH is a mean over this many days
    "control_days": 5.0,         # close a gap to target over this many days (slower than the advisor: the dose changes every 3 days)
    "min_hours_between_changes": 68.0,   # 3 days, so every decision sees a full averaging window of readings made after the last change
    "max_data_age_h": 8.0,      # newest reading older than this: hold
    "min_runs_24h": 2,          # fewer accepted runs in the last day: hold
    "sane_min_dkh": 4.0,        # a reading outside this range is a fault, not data
    "sane_max_dkh": 12.0,
    "doses_per_day": 24,
    "ml_per_dose": 1.6,         # the doser's setting when the controller is first switched on
    "dose_step_ml": 0.1,        # the smallest change the doser accepts per dose
    "max_step_pct": 25.0,       # largest change of the daily dose in one decision
    "max_dkh_per_day": 0.4,     # the NaOH dose may never add more than this per day
    "max_fluoride_mg_per_day": 0.0,   # 0 = no limit
    "no_raise_margin": 0.1,     # never raise the dose when the average is this far above target
    "force_lower_margin": 0.2,  # above target by this much: lower now, ignore the hold period
    "deadband_pct": 8.0,        # inside the tolerance band, moves smaller than this are not worth making
    "min_dose_ml_day": 0.0,     # floor for the daily dose
    "max_dose_ml_day": 0.0,     # 0 = limited only by max_dkh_per_day
}


def liters(cfg: dict) -> float:
    v = float(cfg.get("tank_volume") or 0)
    return v * L_PER_GAL if str(cfg.get("volume_unit", "gal")).lower() == "gal" else v


def gain(cfg: dict) -> float:
    """dKH added by 1 mL of NaOH (0 when the tank volume or the strength isn't set)."""
    lit, g_per_l = liters(cfg), float(cfg.get("naoh_g_per_l") or 0)
    if lit <= 0 or g_per_l <= 0:
        return 0.0
    return (g_per_l / NAOH_G_PER_MOL) * DKH_PER_MEQ / lit


def _secs(a: datetime, b: datetime) -> float:
    return (a - b).total_seconds()


def dose_at(history: list[tuple[datetime, float]], t: datetime) -> float:
    """The commanded daily dose (mL/day) in force at t. Before the first record: the first record."""
    cur = history[0][1]
    for when, ml in history:
        if when <= t:
            cur = ml
        else:
            break
    return cur


def _cum_effect(history, g: float, start: datetime, end: datetime) -> tuple[list[datetime], list[float]]:
    """Grid times and cumulative dKH the dose has added since `start` (hourly steps)."""
    n = int(_secs(end, start) / 3600.0 / GRID_H) + 1
    ts = [start + timedelta(hours=GRID_H * i) for i in range(n + 1)]
    cum = [0.0]
    for i in range(n):
        cum.append(cum[-1] + g * dose_at(history, ts[i]) * GRID_H / 24.0)
    return ts, cum


def fit_loss(cfg: dict, readings: list[tuple[datetime, float]], history: list[tuple[datetime, float]],
             now: datetime) -> dict[str, Any] | None:
    """Fit C (dKH/day) and the tank's true dKH now from averaged readings and the dose history."""
    g = gain(cfg)
    W = float(cfg["avg_window_days"])
    pts = sorted((t, v) for t, v in readings if _secs(now, t) <= FIT_DAYS * 86400 and t <= now)
    if g <= 0 or not history or len(pts) < MIN_FIT_POINTS:
        return None
    if _secs(pts[-1][0], pts[0][0]) / 3600.0 < MIN_FIT_SPAN_H:
        return None
    start = pts[0][0] - timedelta(days=W)
    ts, cum = _cum_effect(history, g, start, now)
    step = GRID_H * 3600.0

    def cum_at(t: datetime) -> float:
        x = min(max(_secs(t, start) / step, 0.0), len(cum) - 1.0)
        i = int(x)
        j = min(i + 1, len(cum) - 1)
        return cum[i] + (cum[j] - cum[i]) * (x - i)

    xs, us = [], []
    for t, y in pts:
        # mean over the averaging window of the cumulative dose effect
        k = max(2, int(W * 24 / GRID_H))
        mean_cum = sum(cum_at(t - timedelta(days=W) + timedelta(days=W * (m + 0.5) / k)) for m in range(k)) / k
        xs.append(_secs(t, pts[0][0]) / 86400.0)
        us.append(y - mean_cum)
    n = len(xs)
    mx, mu = sum(xs) / n, sum(us) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None
    slope = sum((x - mx) * (u - mu) for x, u in zip(xs, us)) / sxx   # = -C
    icpt = mu - slope * mx
    resid = [u - (icpt + slope * x) for x, u in zip(xs, us)]
    sd = (sum(r * r for r in resid) / max(1, n - 2)) ** 0.5
    loss = -slope
    # True dKH now: the average plus the recent movement it has not caught up with yet.
    latest_t, latest = pts[-1]
    k = max(2, int(W * 24 / GRID_H))
    catch_up = 0.0
    for m in range(k):
        frac = (m + 0.5) / k                       # position in the window, 0 = oldest
        r = latest_t - timedelta(days=W) + timedelta(days=W * frac)
        catch_up += frac * (g * dose_at(history, r) - loss) * (W / k)
    return {"loss_dkh_day": loss, "kh_now": latest + catch_up, "kh_avg": latest, "kh_avg_at": latest_t,
            "n": n, "span_h": _secs(pts[-1][0], pts[0][0]) / 3600.0, "resid_sd": sd}


def _round_step(x: float, step: float) -> float:
    return round(round(x / step) * step, 6) if step > 0 else x


def _split(daily_ml: float, doses: int, step: float) -> tuple[int, float]:
    """doses/day and mL per dose for a daily volume: keep the dose count unless the pump
    would run outside its accurate range."""
    doses = max(1, int(doses))
    while daily_ml / doses < MIN_ML_PER_DOSE and doses > 1:
        doses = max(1, doses // 2)
    while daily_ml / doses > MAX_ML_PER_DOSE and doses < MAX_DOSES_PER_DAY:
        doses = min(MAX_DOSES_PER_DAY, doses * 2)
    return doses, max(0.0, _round_step(daily_ml / doses, step))


def fluoride_mg_day(cfg: dict, daily_ml: float) -> float:
    return daily_ml * float(cfg.get("fluoride_mg_per_l") or 0) / 1000.0


def decide(cfg: dict, state: dict, readings: list[tuple[datetime, float]], now: datetime) -> dict[str, Any]:
    """One daily decision. `state` = {"doses_per_day", "ml_per_dose", "last_change", "history"};
    history is [(time, mL/day)] of the dose the controller has commanded, oldest first."""
    c = {**SHARED, **DEFAULTS, **(cfg or {})}
    doses, per = int(state["doses_per_day"]), float(state["ml_per_dose"])
    now_ml = doses * per
    out: dict[str, Any] = {
        "state": "hold", "at": now.isoformat(), "changed": False, "reasons": [],
        "target": float(c["target_dkh"]), "dose_now": now_ml, "dose_new": now_ml,
        "doses_per_day": doses, "ml_per_dose": per,
    }
    g = gain(c)
    missing = [w for w, ok in (("tank volume", liters(c) > 0), ("NaOH strength", float(c.get("naoh_g_per_l") or 0) > 0),
                               ("dKH source", bool(readings))) if not ok]
    if missing:
        out.update(state="setup", text="Set up: " + ", ".join(missing))
        return out

    def hold(state_name: str, text: str, **extra) -> dict[str, Any]:
        out.update(state=state_name, text=text, **extra)
        return out

    latest_t, latest = max(readings)
    age_h = _secs(now, latest_t) / 3600.0
    out["kh_avg"] = latest
    if not (float(c["sane_min_dkh"]) <= latest <= float(c["sane_max_dkh"])):
        return hold("blocked", f"dKH {latest:.2f} is outside {c['sane_min_dkh']:g}-{c['sane_max_dkh']:g}: dose held, check the Aquarino")
    if age_h > float(c["max_data_age_h"]):
        return hold("blocked", f"Newest dKH reading is {age_h:.0f} h old: dose held at {now_ml:.1f} mL/day")
    recent = sum(1 for t, _ in readings if 0 <= _secs(now, t) <= 86400)
    if recent < int(c["min_runs_24h"]):
        return hold("blocked", f"Only {recent} dKH update(s) in the last day: dose held at {now_ml:.1f} mL/day")

    def preview() -> dict[str, Any]:
        """What the controller would do if it were live today, assuming the current dose ran all week. Never applied."""
        fit = fit_loss(c, readings, [(now - timedelta(days=14), now_ml)], now)
        if fit is None:
            return {}
        tgt = float(c["target_dkh"])
        star = max(0.0, (fit["loss_dkh_day"] + (tgt - fit["kh_now"]) / max(1.0, float(c["control_days"]))) / g)
        cap = now_ml * float(c["max_step_pct"]) / 100.0
        new = min(max(star, now_ml - cap), now_ml + cap)
        d2, p2 = _split(new, doses, float(c["dose_step_ml"]))
        shown = d2 * p2
        return {"kh_now": fit["kh_now"], "loss_dkh_day": fit["loss_dkh_day"], "dose_star": star, "dose_new": shown,
                "doses_per_day": d2, "ml_per_dose": p2, "change_pct": (shown - now_ml) / now_ml * 100.0 if now_ml else 0.0}

    learn_until = state.get("learn_until")
    if learn_until and now < learn_until:
        return hold("learning", f"Learning: its own dose history must cover the averaging window first (first change after "
                                f"{learn_until.strftime('%b %d %H:%M')})", preview=preview(), learn_until=learn_until.isoformat())
    fit = fit_loss(c, readings, state["history"], now)
    if fit is None:
        return hold("learning", "Learning: needs about 2 days of dKH readings and dose history before the first change",
                    preview=preview())
    out.update(kh_now=fit["kh_now"], loss_dkh_day=fit["loss_dkh_day"], fit_n=fit["n"], fit_span_h=fit["span_h"],
               fit_sd=fit["resid_sd"])

    target, tol = float(c["target_dkh"]), float(c["tolerance"])
    tau = max(1.0, float(c["control_days"]))
    kh = fit["kh_now"]
    d_star = max(0.0, (fit["loss_dkh_day"] + (target - kh) / tau) / g)
    out["dose_star"] = d_star

    forced = latest > target + float(c["force_lower_margin"])
    last = state.get("last_change")
    since_h = _secs(now, last) / 3600.0 if last else 1e9
    last_target = state.get("last_target")
    retarget = last_target is not None and abs(float(last_target) - target) > 1e-9
    out["retarget"] = retarget
    if since_h < float(c["min_hours_between_changes"]) and not forced and not retarget:   # a new target is acted on at the next daily check
        return hold("hold", f"dKH {latest:.2f}: last change {since_h:.0f} h ago, waiting out the hold period")

    step_cap = now_ml * float(c["max_step_pct"]) / 100.0
    new = min(max(d_star, now_ml - step_cap), now_ml + step_cap)
    capped = new != d_star
    hi = float(c["max_dkh_per_day"]) / g
    if float(c["max_dose_ml_day"]) > 0:
        hi = min(hi, float(c["max_dose_ml_day"]))
    if float(c["max_fluoride_mg_per_day"]) > 0 and float(c.get("fluoride_mg_per_l") or 0) > 0:
        hi = min(hi, float(c["max_fluoride_mg_per_day"]) * 1000.0 / float(c["fluoride_mg_per_l"]))
    lo = float(c["min_dose_ml_day"])
    limited = new > hi or new < lo
    new = min(max(new, lo), hi)
    if latest >= target + float(c["no_raise_margin"]) and new > now_ml:
        new, limited = now_ml, True
        out["reasons"].append("average is above target: not raising")

    doses_new, per_new = _split(new, doses, float(c["dose_step_ml"]))
    step_ml = float(c["dose_step_ml"])
    while doses_new * per_new > hi + 1e-9 and per_new >= step_ml:      # rounding must never break a hard limit
        per_new = round(per_new - step_ml, 6)
    while doses_new * per_new < lo - 1e-9 and step_ml > 0:
        per_new = round(per_new + step_ml, 6)
    applied = doses_new * per_new
    in_band = abs(target - kh) <= tol
    small = now_ml > 0 and abs(applied - now_ml) / now_ml * 100.0 < float(c["deadband_pct"])
    if applied == now_ml or (small and in_band) or (small and not forced and abs(d_star - now_ml) <= step_cap * 0.25):
        return hold("hold", f"dKH {latest:.2f} (true ~{kh:.2f}, target {target:g}): keep {now_ml:.1f} mL/day")
    pct = (applied - now_ml) / now_ml * 100.0 if now_ml else 0.0
    verb = "raise" if applied > now_ml else "lower"
    note = " (step-limited)" if capped else ""
    if limited:
        note = " (limit applied)"
    out.update(state=verb, changed=True, dose_new=applied, doses_per_day=doses_new, ml_per_dose=per_new,
               change_pct=pct, capped=capped, limited=limited,
               text=f"dKH {latest:.2f} (true ~{kh:.2f}, target {target:g}): {verb} NaOH {now_ml:.1f} to {applied:.1f} mL/day "
                    f"({doses_new} x {per_new:.1f} mL, {pct:+.0f}%){note}")
    if float(c.get("fluoride_mg_per_l") or 0) > 0:
        out["fluoride_mg_day"] = fluoride_mg_day(c, applied)
    return out


def apply(state: dict, decision: dict, now: datetime) -> dict:
    """The new controller state after a decision (the simulated doser: what was 'commanded')."""
    new = {**state, "history": list(state["history"])}
    if decision.get("state") in ("hold", "raise", "lower") and decision.get("target") is not None:
        new["last_target"] = decision["target"]       # the target this decision was made against
    if decision.get("changed"):
        new.update(doses_per_day=decision["doses_per_day"], ml_per_dose=decision["ml_per_dose"], last_change=now)
        new["history"].append((now, decision["dose_new"]))
    cutoff = now - timedelta(days=14)
    keep = [h for h in new["history"] if h[0] >= cutoff]
    if len(keep) < len(new["history"]):   # keep the dose that was in force at the cutoff
        older = [h for h in new["history"] if h[0] < cutoff]
        keep.insert(0, (cutoff, older[-1][1]))
    new["history"] = keep
    return new
