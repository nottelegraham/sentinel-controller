"""NaOH dose controller: model fit, decisions, hard limits, and a closed-loop simulation."""
import asyncio
import importlib.util
import pathlib
import random
import sys
import types
from datetime import datetime, timedelta, timezone

_DIR = pathlib.Path(__file__).parents[1] / "custom_components" / "sentinel_controller"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", _DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dc = _load("doser_control")
UTC = timezone.utc
T0 = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)
CFG = {"target_dkh": 7.5, "tolerance": 0.15, "correction_days": 3, "control_days": 3, "max_step_pct": 15, "min_hours_between_changes": 20, "tank_volume": 100, "volume_unit": "gal",
       "naoh_g_per_l": 40.0}


def fresh(ml_day=38.4, doses=24):
    return {"doses_per_day": doses, "ml_per_dose": ml_day / doses, "last_change": None, "learn_until": None,
            "history": [(T0 - timedelta(days=30), ml_day)]}


def avg_series(now, kh_fn, days=4.5, per_day=4, window=3.0):
    """Averaged-KH readings like Sentinel KH's: every run, mean of the runs in the last `window` days."""
    runs = [(now - timedelta(hours=24 / per_day * i), kh_fn(now - timedelta(hours=24 / per_day * i)))
            for i in range(int((days + window) * per_day))][::-1]
    out = []
    for t, _ in runs:
        if t < now - timedelta(days=days):
            continue
        w = [v for s, v in runs if t - timedelta(days=window) < s <= t]
        out.append((t, sum(w) / len(w)))
    return out


def test_gain_matches_chemistry():
    g = dc.gain({**dc.DEFAULTS, **CFG})
    assert abs(g - 2.8 * 1.0 / (100 * 3.78541)) < 1e-9        # 1 M NaOH = 1 meq/mL
    assert abs(38.4 * g - 0.284) < 0.001
    assert dc.gain({**dc.DEFAULTS, "naoh_g_per_l": 40}) == 0.0  # no tank volume


def test_fit_recovers_net_loss_with_a_dose_change_in_the_window():
    g = dc.gain({**dc.DEFAULTS, **CFG})
    loss, d1, d2 = 0.30, 38.4, 48.0
    change = T0 - timedelta(days=2)
    hist = [(T0 - timedelta(days=30), d1), (change, d2)]

    def kh(t):   # exact tank dKH: dKH/dt = g*D - loss, anchored at 7.4 at T0
        def integ(a, b):
            tot = 0.0
            if a < change < b:
                return integ(a, change) + integ(change, b)
            d = d2 if a >= change else d1
            return (g * d - loss) * (b - a).total_seconds() / 86400
        return 7.4 + (integ(T0, t) if t >= T0 else -integ(t, T0))
    fit = dc.fit_loss({**dc.DEFAULTS, **CFG}, avg_series(T0, kh), hist, T0)
    assert abs(fit["loss_dkh_day"] - loss) < 0.01
    assert abs(fit["kh_now"] - 7.4) < 0.03        # the average lags; the estimate catches up


def test_on_target_holds():
    cfg = {**dc.DEFAULTS, **CFG}
    g = dc.gain(cfg)
    d = dc.decide(CFG, fresh(), avg_series(T0, lambda t: 7.5 + (g * 38.4 - 0.2842) * (t - T0).total_seconds() / 86400 * 0), T0)
    assert d["state"] == "hold" and not d["changed"]


def test_low_kh_raises_and_high_kh_lowers():
    g = dc.gain({**dc.DEFAULTS, **CFG})
    flat = lambda v: avg_series(T0, lambda t: v)
    # flat 7.0 with the dose balancing the loss exactly: raise to close the 0.5 gap
    up = dc.decide({**CFG, "max_step_pct": 100, "max_dkh_per_day": 1.0}, fresh(), flat(7.0), T0)
    assert up["state"] == "raise" and up["dose_new"] > 38.4
    assert abs((up["dose_new"] - 38.4) * g * 3 - 0.5) < 0.1      # about 0.5 dKH over 3 days
    down = dc.decide({**CFG, "max_step_pct": 100}, fresh(), flat(8.0), T0)
    assert down["state"] == "lower" and down["dose_new"] < 38.4


def test_step_cap_and_dose_split():
    d = dc.decide(CFG, fresh(), avg_series(T0, lambda t: 6.5), T0)
    assert d["state"] == "raise" and d["dose_new"] <= 38.4 * 1.15 + 1.5
    assert d["doses_per_day"] == 24 and abs(d["ml_per_dose"] * 24 - d["dose_new"]) < 1e-6
    assert dc._split(6.0, 24, 0.1) == (12, 0.5)       # too small a dose for 24 doses: fewer doses
    assert dc._split(120.0, 24, 0.1) == (48, 2.5)     # too big: more doses


def test_hard_limits():
    big = dc.decide({**CFG, "max_step_pct": 1000, "max_dkh_per_day": 0.30}, fresh(), avg_series(T0, lambda t: 6.0), T0)
    assert big["dose_new"] <= 0.30 / dc.gain({**dc.DEFAULTS, **CFG}) + 1e-6
    fl = dc.decide({**CFG, "max_step_pct": 1000, "fluoride_mg_per_l": 20, "max_fluoride_mg_per_day": 0.5}, fresh(),
                   avg_series(T0, lambda t: 6.0), T0)
    assert fl["dose_new"] <= 25.0 + 1e-6               # 0.5 mg/day at 20 mg/L = 25 mL/day
    ceil = dc.decide({**CFG, "max_dose_ml_day": 40}, fresh(), avg_series(T0, lambda t: 6.5), T0)
    assert ceil["dose_new"] <= 40 + 1e-6


def test_no_raise_when_average_is_high_and_forced_lower_ignores_hold():
    st = fresh(); st["last_change"] = T0 - timedelta(hours=2)
    hold = dc.decide(CFG, st, avg_series(T0, lambda t: 7.3), T0)
    assert hold["state"] == "hold" and "hold period" in hold["text"]
    forced = dc.decide(CFG, st, avg_series(T0, lambda t: 7.9), T0)       # 0.4 above target
    assert forced["state"] == "lower" and forced["changed"]
    # average above target + margin with a rising trend that wants more: never raise
    cfg = {**CFG, "no_raise_margin": 0.1, "force_lower_margin": 5}
    d = dc.decide(cfg, fresh(), avg_series(T0, lambda t: 7.65 - 0.5 * (T0 - t).total_seconds() / 86400 / 4.5 * -1), T0)
    assert not (d["state"] == "raise")


def test_follows_the_target_and_acts_on_a_change_at_once():
    st = fresh(); st["last_change"] = T0 - timedelta(hours=2); st["last_target"] = 7.5
    flat = avg_series(T0, lambda t: 7.5)
    same = dc.decide({**CFG, "target_dkh": 7.5}, st, flat, T0)
    assert same["state"] == "hold" and "hold period" in same["text"]
    moved = dc.decide({**CFG, "target_dkh": 7.8}, st, flat, T0)         # target edited in Sentinel Controller
    assert moved["target"] == 7.8 and moved["retarget"] and moved["state"] == "raise"
    after = dc.apply(st, moved, T0)
    assert after["last_target"] == 7.8
    assert dc.decide({**CFG, "target_dkh": 7.8}, after, flat, T0 + timedelta(hours=1))["retarget"] is False


def test_blocked_and_learning_states():
    ok = avg_series(T0, lambda t: 7.0)
    assert dc.decide(CFG, fresh(), [(t, 3.0) for t, _ in ok], T0)["state"] == "blocked"        # insane value
    stale = dc.decide(CFG, fresh(), ok, T0 + timedelta(hours=12))
    assert stale["state"] == "blocked" and "old" in stale["text"] and not stale["changed"]
    sparse = dc.decide(CFG, fresh(), [ok[-1]], T0)
    assert sparse["state"] == "blocked" or sparse["state"] == "learning"
    st = fresh(); st["learn_until"] = T0 + timedelta(days=1)
    assert dc.decide(CFG, st, ok, T0)["state"] == "learning"
    assert dc.decide({}, fresh(), ok, T0)["state"] == "setup"


def test_apply_records_the_dose_and_trims_history():
    st = fresh()
    d = dc.decide({**CFG, "max_step_pct": 100}, st, avg_series(T0, lambda t: 7.0), T0)
    new = dc.apply(st, d, T0)
    assert new["last_change"] == T0 and new["history"][-1] == (T0, d["dose_new"])
    assert new["history"][0][0] >= T0 - timedelta(days=14) and new["history"][0][1] == 38.4   # kept the dose in force
    same = dc.apply(st, {"changed": False}, T0)
    assert same["history"][-1][1] == st["history"][-1][1] and same["ml_per_dose"] == st["ml_per_dose"] and same["last_change"] is None


def simulate(days=40, seed=1, noise=0.12, kh0=7.3, loss0=0.284, loss_shift=None, start_ml=38.4, target=7.5, cfg=None):
    rnd = random.Random(seed)
    cfg = {**(cfg or CFG), "target_dkh": target}
    g = dc.gain({**dc.DEFAULTS, **cfg})
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    st = {"doses_per_day": 24, "ml_per_dose": start_ml / 24, "last_change": None, "learn_until": None, "history": [(t0, start_ml)]}
    kh, runs, avg, true_log = kh0, [], [], []
    for i in range(int(days * 24 * 4)):
        now = t0 + timedelta(minutes=15 * i)
        loss = loss0 * (loss_shift[1] if loss_shift and now >= t0 + timedelta(days=loss_shift[0]) else 1)
        kh += (g * st["doses_per_day"] * st["ml_per_dose"] - loss) / 96
        if i % 24 == 0:                                   # a run every 6 h
            runs.append((now, kh + rnd.gauss(0, noise)))
            w = [v for t, v in runs if now - t <= timedelta(days=3)]
            avg.append((now, sum(w) / len(w)))
        if now.hour == 7 and now.minute == 0 and now > t0 + timedelta(days=2):
            d = dc.decide(cfg, st, avg, now)
            st = dc.apply(st, d, now)
        true_log.append(kh)
    return true_log, st


def test_closed_loop_holds_target_and_recovers():
    for kw in ({}, {"kh0": 8.2}, {"kh0": 6.8}, {"loss_shift": (15, 1.25)}, {"loss_shift": (15, 0.7)}):
        for seed in (1, 2, 3):
            true_log, st = simulate(seed=seed, **kw)
            tail = true_log[-15 * 96:]
            assert 7.25 <= min(tail) and max(tail) <= 7.75, (kw, seed, min(tail), max(tail))


def test_default_three_day_cadence_holds_target():
    base = {k: v for k, v in CFG.items() if k not in ("control_days", "max_step_pct", "min_hours_between_changes")}
    for kw in ({}, {"kh0": 8.0}, {"loss_shift": (15, 1.25)}, {"loss_shift": (15, 0.7)}):
        for seed in (1, 2, 3, 4):
            true_log, st = simulate(seed=seed, cfg=base, **kw)
            tail = true_log[-12 * 96:]
            assert 7.1 <= min(tail) and max(tail) <= 7.8, (kw, seed, min(tail), max(tail))
            assert len(st["history"]) - 1 <= 16        # about one change per 3 days


def test_closed_loop_does_not_chatter():
    changes = 0
    _, st = simulate(seed=5, days=40)
    changes = len([h for h in st["history"]]) - 1
    assert changes <= 28          # at most about one change every 1.4 days over 38 days


# ---- Home Assistant glue, with the HA bits stubbed out -------------------------------------------------
def _glue():
    ha = types.ModuleType("homeassistant"); core = types.ModuleType("homeassistant.core")
    util = types.ModuleType("homeassistant.util"); dtm = types.ModuleType("homeassistant.util.dt")
    core.HomeAssistant = object
    dtm.utcnow = lambda: datetime.now(UTC)
    dtm.as_utc = lambda t: t.astimezone(UTC)
    dtm.as_local = lambda t: t
    dtm.parse_datetime = lambda s: datetime.fromisoformat(s)
    util.dt = dtm; ha.core = core; ha.util = util
    sys.modules.update({"homeassistant": ha, "homeassistant.core": core, "homeassistant.util": util, "homeassistant.util.dt": dtm})
    pkg = types.ModuleType("scpkg"); pkg.__path__ = [str(_DIR)]; sys.modules["scpkg"] = pkg
    for n in ("advisor", "doser_control", "alk_control"):
        spec = importlib.util.spec_from_file_location(f"scpkg.{n}", _DIR / f"{n}.py")
        m = importlib.util.module_from_spec(spec); sys.modules[f"scpkg.{n}"] = m; spec.loader.exec_module(m)
    return sys.modules["scpkg.alk_control"]


class _Hass:
    def __init__(self, folder=None):
        self.created = []
        self.config = types.SimpleNamespace(path=lambda f: str(folder / f))
    async def async_add_executor_job(self, fn, *a): return fn(*a)
    def async_create_task(self, c): self.created.append(c); c.close()
    services = types.SimpleNamespace(async_call=lambda *a, **k: None)


class _Ctl:
    def __init__(self, conf): self.config = conf


class _Rt:
    def __init__(self, conf, readings):
        self.ctl, self._readings, self.dirty = _Ctl(conf), readings, 0
    def mark_dirty(self): self.dirty += 1
    def resolve_dkh(self, cfg): return "sensor.kh", "Sentinel KH"
    async def _history(self, ent, start, readings=False): return self._readings


def test_glue_runs_simulates_and_survives_a_restart(tmp_path):
    ac = _glue()
    now = datetime.now(UTC)
    readings = avg_series(now, lambda t: 7.0)
    conf = {"alk_advisor": {**CFG, "enabled": True}, "alk_control": {"mode": "simulate"}, "notify": {"targets": []}}
    rt = _Rt(conf, readings)
    c = ac.AlkControl(_Hass(tmp_path), rt)
    assert c.mode == "simulate" and c.public()["decision"] == {}
    asyncio.run(c.async_run(force=True))
    assert c.decision["state"] == "learning" and not c.decision["changed"]      # no seed history: learns first
    c.state["learn_until"] = None
    asyncio.run(c.async_run(force=True))
    assert c.decision["state"] == "raise" and c.public()["dose"]["ml_day"] == c.decision["dose_new"]
    saved = c.dump()
    conf["alk_advisor"]["target_dkh"] = 7.9                        # the target comes from the advisor settings
    asyncio.run(c.async_run(force=True)); assert c.decision["target"] == 7.9
    saved = c.dump()
    c2 = ac.AlkControl(_Hass(tmp_path), rt); c2.load(saved)
    assert c2.public()["dose"] == c.public()["dose"] and c2.state["history"] == c.state["history"]
    conf["alk_control"]["mode"] = "off"
    asyncio.run(c.async_run()); assert c.decision == {}
    conf["alk_control"] = {"mode": "live"}
    c.decision = {}; asyncio.run(c.async_run(force=True))
    assert c.decision["state"] == "blocked" and "Live" in c.decision["text"]
    import csv
    rows = list(csv.DictReader(open(tmp_path / ac.LOG_FILE, encoding="utf-8")))
    assert [r["state"] for r in rows][:2] == ["learning", "raise"] and rows[1]["changed"] == "1"
    assert float(rows[1]["dose_after_ml_day"]) > float(rows[1]["dose_before_ml_day"]) and rows[1]["manual"] == "1"
    assert list(rows[0].keys()) == ac.LOG_FIELDS and len(rows) == 4          # learning, raise, raise (target 7.9), blocked (live)
    assert [e["changed"] for e in c.public()["log"]] and all(e["changed"] for e in c.public()["log"])


def test_learning_shows_preview():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    readings = [(now - timedelta(hours=6 * i), 7.4 - 0.005 * (i % 4)) for i in range(16)][::-1]
    st = {"doses_per_day": 24, "ml_per_dose": 1.6, "last_change": None, "history": [], "learn_until": now + timedelta(days=3)}
    out = dc.decide({"target_dkh": 8.0, "tank_volume": 100, "volume_unit": "gal", "naoh_g_per_l": 36}, st, readings, now)
    assert out["state"] == "learning" and out["dose_new"] == out["dose_now"] and not out["changed"]
    assert out["preview"]["dose_new"] > out["dose_now"]          # KH is below target: the preview raises
