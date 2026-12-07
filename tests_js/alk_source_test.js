// dKH data source picker (Setup > Alkalinity advice) and the source line on Overview.
// Run: node tests_js/alk_source_test.js custom_components/sentinel_controller/www/sentinel-controller-card.js
const { JSDOM } = require("jsdom"); const fs = require("fs");
const fx = JSON.parse(fs.readFileSync(process.argv[3] || __dirname + "/fixture_alk.json"));
const dom = new JSDOM(`<!DOCTYPE html><body></body>`, { runScripts: "outside-only", pretendToBeVisual: true });
const w = dom.window; const errs = []; w.confirm = () => true;
w.addEventListener("error", (e) => errs.push("window error: " + e.message));
w.eval(fs.readFileSync(process.argv[2], "utf8"));
const calls = [];
const states = { "sensor.aquarinokh_alkalinity": { state: "9.05", attributes: { friendly_name: "AquarinoKH Alkalinity", unit_of_measurement: "dKH" } },
  "sensor.aquarinokh_alkalinity_probe_mv": { state: "9.3", attributes: { friendly_name: "AquarinoKH Alkalinity (probe mV)", unit_of_measurement: "dKH" } },
  "sensor.ghl_doser_pump_2_naoh_volume_ml": { state: "23.7", attributes: { unit_of_measurement: "fl. oz." } } };
const hass = { states, services: {}, callWS: async (m) => { calls.push(m);
  if (m.type === "sentinel_controller/get") return fx;
  if (m.type === "sentinel_controller/save") { fx.config[m.section] = m.value; return { config: fx.config, status: fx.status }; }
  if (m.type.endsWith("_registry/list")) return []; return {}; },
  connection: { subscribeMessage: async () => () => {} } };
const sleep = (t = 20) => new Promise((r) => setTimeout(r, t));
(async () => {
  const el = w.document.createElement("sentinel-controller-card"); el.setConfig({}); w.document.body.appendChild(el); el.hass = hass;
  await sleep(80); const sr = el.shadowRoot; const q = (s) => sr.querySelector(s);
  // Overview shows the source
  if (!q(".page").textContent.includes("dKH from Sentinel KH")) errs.push("overview has no source line");
  q('[data-tab="setup"]').click(); await sleep();
  const sel = q('select[data-f="alk|alk_advisor.dkh_source"]');
  if (!sel) { errs.push("no source select"); console.log(errs); process.exit(1); }
  const opts = [...sel.options].map((o) => o.value + "=" + o.textContent);
  console.log(opts.join("\n"));
  if (sel.value !== "custom") errs.push("existing dkh_entity should show as custom, got " + sel.value);
  if (!q('select[data-f="alk|alk_advisor.dkh_entity"]')) errs.push("custom should show entity picker");
  sel.value = "aquarino_kh:KH1:alkalinity_probe_mv"; sel.dispatchEvent(new w.Event("change", { bubbles: true })); await sleep();
  if (q('select[data-f="alk|alk_advisor.dkh_entity"]')) errs.push("entity picker should hide for a Sentinel KH source");
  if (!q(".page").textContent.includes("Reads sensor.aquarinokh_alkalinity_probe_mv")) errs.push("no reads hint");
  const save = sr.querySelector('[data-formbar="alk"] [data-act="form_save"]'); if (!save) errs.push("no save button"); else { save.click(); await sleep(); }
  const sv = calls.filter((c) => c.type === "sentinel_controller/save" && c.section === "alk_advisor").pop();
  if (!sv || sv.value.dkh_source !== "aquarino_kh:KH1:alkalinity_probe_mv") errs.push("saved: " + JSON.stringify(sv && sv.value));
  console.log(errs.length ? "FAIL\n" + errs.join("\n") : "ALK SOURCE OK"); process.exit(errs.length ? 1 : 0);
})();
