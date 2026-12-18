// NaOH dose control: Setup form (mode, limits, save) and the Overview card.
// Run: node tests_js/alk_control_test.js custom_components/sentinel_controller/www/sentinel-controller-card.js
const { JSDOM } = require("jsdom"); const fs = require("fs");
const fx = JSON.parse(fs.readFileSync(__dirname + "/fixture_alk.json"));
fx.limits.alk_control_defaults = { mode: "off", decide_at: "07:00", doses_per_day: 24, ml_per_dose: 1.6, dose_step_ml: 0.1, max_step_pct: 25, control_days: 5,
  min_hours_between_changes: 68, max_dkh_per_day: 0.4, no_raise_margin: 0.1, force_lower_margin: 0.2, max_fluoride_mg_per_day: 0, notify: true };
const dom = new JSDOM(`<!DOCTYPE html><body></body>`, { runScripts: "outside-only", pretendToBeVisual: true });
const w = dom.window; const errs = []; w.confirm = () => true;
w.addEventListener("error", (e) => errs.push("window error: " + e.message));
w.eval(fs.readFileSync(process.argv[2], "utf8"));
const calls = [];
const hass = { states: {}, services: {}, callWS: async (m) => { calls.push(m);
  if (m.type === "sentinel_controller/get") return fx;
  if (m.type === "sentinel_controller/save") { fx.config[m.section] = m.value; return { config: fx.config, status: fx.status }; }
  if (m.type === "sentinel_controller/action") return { config: fx.config, status: fx.status };
  if (m.type.endsWith("_registry/list")) return []; return {}; },
  connection: { subscribeMessage: async () => () => {} } };
const sleep = (t = 20) => new Promise((r) => setTimeout(r, t));
(async () => {
  const el = w.document.createElement("sentinel-controller-card"); el.setConfig({}); w.document.body.appendChild(el); el.hass = hass;
  await sleep(80); const sr = el.shadowRoot; const q = (s) => sr.querySelector(s);
  if (q(".page").textContent.includes("NaOH dose control")) errs.push("overview shows the card while the mode is off");
  q('[data-tab="setup"]').click(); await sleep();
  if (!q(".page").textContent.includes("NaOH dose control")) errs.push("setup has no dose control section");
  if (q('input[data-f="alkctl|alk_control.max_step_pct"]')) errs.push("limits should be hidden while off");
  const seg = q('[data-f="alkctl|alk_control.mode"][data-v="simulate"]'); if (!seg) { errs.push("no Simulated button"); console.log(errs); process.exit(1); }
  seg.click(); await sleep();
  if (!q('input[data-f="alkctl|alk_control.max_step_pct"]')) errs.push("limits should show when simulating");
  const save = sr.querySelector('[data-formbar="alkctl"] [data-act="form_save"]'); if (!save) errs.push("no save button"); else { save.click(); await sleep(); }
  const sv = calls.filter((c) => c.type === "sentinel_controller/save" && c.section === "alk_control").pop();
  if (!sv || sv.value.mode !== "simulate" || sv.value.max_step_pct !== 25) errs.push("saved: " + JSON.stringify(sv && sv.value));
  const run = sr.querySelector('[data-act="alkctl_run"]'); if (!run) errs.push("no Decide now button"); else { run.click(); await sleep(); }
  if (!calls.some((c) => c.type === "sentinel_controller/action" && c.action === "alk_control_run")) errs.push("Decide now sent no action");
  fx.status.alk_control = { mode: "simulate", dose: { doses_per_day: 24, ml_per_dose: 1.7, ml_day: 40.8, last_change: null },
    decision: { state: "raise", at: "2026-12-18T12:00:00Z", text: "dKH 7.30: raise NaOH 38.4 to 40.8 mL/day", kh_avg: 7.3, kh_now: 7.38, loss_dkh_day: 0.29 } };
  q('[data-tab="overview"]').click(); await sleep(); el.hass = { ...hass }; await sleep(60);
  const txt = q(".page").textContent;
  for (const s of ["NaOH dose control (simulated)", "Raise NaOH", "40.8", "24 × 1.7 mL", "true now ≈ 7.38", "nothing is sent to the doser"]) if (!txt.includes(s)) errs.push("overview missing: " + s);
  console.log(errs.length ? "FAIL\n" + errs.join("\n") : "ALK CONTROL OK"); process.exit(errs.length ? 1 : 0);
})();
