// Tapping a doser pump tile sets its container size; the tile's level follows it.
// Run: node tests_js/doser_container_test.js custom_components/sentinel_controller/www/sentinel-controller-card.js
const { JSDOM } = require("jsdom"); const fs = require("fs");
const fx = JSON.parse(fs.readFileSync(process.argv[3] || __dirname + "/fixture_alk.json"));
delete fx.config.doser_containers;
const dom = new JSDOM(`<!DOCTYPE html><body></body>`, { runScripts: "outside-only", pretendToBeVisual: true });
const w = dom.window; const errs = []; const toasts = []; w.confirm = () => true;
w.addEventListener("error", (e) => errs.push("window error: " + e.message));
w.eval(fs.readFileSync(process.argv[2], "utf8"));
const calls = [];
const VOL = "sensor.ghl_doser_pump_1_calcium_volume_ml";
const states = {
  "sensor.ghl_doser_calcium_volume": { state: "100", attributes: { friendly_name: "GHL Doser Calcium volume", unit_of_measurement: "%" } },
  "sensor.ghl_doser_calcium_state": { state: "Normal", attributes: { friendly_name: "GHL Doser Calcium state" } },
  [VOL]: { state: "1704", attributes: { friendly_name: "GHL Doser Pump 1 Calcium volume ml", unit_of_measurement: "mL" } },
  "sensor.ghl_doser_naoh_volume": { state: "52", attributes: { friendly_name: "GHL Doser NaOH volume", unit_of_measurement: "%" } },
  "sensor.ghl_doser_pump_2_naoh_volume_ml": { state: "1980", attributes: { unit_of_measurement: "mL" } } };
const ents = Object.keys(states);
const hass = { states, services: {}, callWS: async (m) => { calls.push(m);
  if (m.type === "sentinel_controller/get") return fx;
  if (m.type === "sentinel_controller/save") { fx.config[m.section] = m.value; return { config: fx.config, status: fx.status }; }
  if (m.type === "config/entity_registry/list") return ents.map((e) => ({ entity_id: e, device_id: "d4", platform: "mqtt" }));
  if (m.type === "config/device_registry/list") return [{ id: "d4", name: "GHL Doser" }];
  if (m.type === "history/history_during_period") return {};
  return {}; },
  connection: { subscribeMessage: async () => () => {} } };
const sleep = (t = 20) => new Promise((r) => setTimeout(r, t));
const txt = (el) => el.textContent.replace(/\s+/g, " ");
(async () => {
  const el = w.document.createElement("sentinel-controller-card"); el.setConfig({}); w.document.body.appendChild(el); el.hass = hass;
  await sleep(80); const sr = el.shadowRoot; const q = (s) => sr.querySelector(s);
  el._toast = (t, bad) => toasts.push((bad ? "BAD " : "") + t);
  q('[data-tab="dosers"]').click(); await sleep();
  const tile = () => q(`button.card.pump[data-kind="pump"][data-n="${VOL}"]`);
  if (!tile()) { errs.push("pump tile is not a button"); console.log(errs); process.exit(1); }
  if (!txt(tile()).includes("100% · 1.70 L")) errs.push("before: tile should show the doser's %: " + txt(tile()));
  // tap the tile: the container editor opens
  tile().click(); await sleep();
  const dr = q(".drawer"); if (!dr) { errs.push("no drawer"); console.log(errs); process.exit(1); }
  if (!txt(dr).includes("Pump 1 · Calcium")) errs.push("drawer title: " + txt(dr).slice(0, 120));
  if (!txt(dr).includes("1.70 L")) errs.push("drawer should show what's in it");
  if (!q('[data-act="fullnow"]')) errs.push("no 'full now' button");
  if (q('.drawer [data-act="remove"]')) errs.push("pump drawer should not offer Remove");
  // negative is refused
  let inp = q('input[data-d="ml"]'); inp.value = "-5"; inp.dispatchEvent(new w.Event("change", { bubbles: true })); await sleep();
  q('[data-act="save"]').click(); await sleep();
  if (!toasts.some((t) => t.includes("negative"))) errs.push("no validation for a negative size");
  // 2000 mL: preview shows 85%
  inp = q('input[data-d="ml"]'); inp.value = "2000"; inp.dispatchEvent(new w.Event("change", { bubbles: true })); await sleep();
  if (!txt(q(".drawer")).includes("85% full")) errs.push("preview should say 85% full: " + txt(q(".drawer .dbody")));
  q('[data-act="save"]').click(); await sleep(40);
  const sv = calls.filter((c) => c.type === "sentinel_controller/save").pop();
  if (!sv || sv.section !== "doser_containers" || JSON.stringify(sv.value) !== JSON.stringify({ [VOL]: 2000 })) errs.push("save payload wrong: " + JSON.stringify(sv));
  if (q(".drawer")) errs.push("drawer should close after save");
  if (!txt(tile()).includes("85% · 1.70 L")) errs.push("after: tile should show 85%: " + txt(tile()));
  // the other pump still uses the doser's %
  const t2 = q('button.card.pump[data-n="sensor.ghl_doser_pump_2_naoh_volume_ml"]');
  if (!t2 || !txt(t2).includes("52%")) errs.push("pump 2 should keep the doser's %");
  // "It's full now" fills in what's in it
  tile().click(); await sleep(); q('[data-act="fullnow"]').click(); await sleep();
  if (q('input[data-d="ml"]').value !== "1704") errs.push("full now should set 1704, got " + q('input[data-d="ml"]').value);
  // clearing the box goes back to the doser's level
  inp = q('input[data-d="ml"]'); inp.value = ""; inp.dispatchEvent(new w.Event("change", { bubbles: true })); await sleep();
  q('[data-act="save"]').click(); await sleep(40);
  const sv2 = calls.filter((c) => c.type === "sentinel_controller/save").pop();
  if (JSON.stringify(sv2.value) !== "{}") errs.push("clear should save {}: " + JSON.stringify(sv2.value));
  if (!txt(tile()).includes("100% · 1.70 L")) errs.push("cleared: tile should show the doser's % again");
  // the Overview tiles open the same editor
  q('[data-tab="overview"]').click(); await sleep();
  const ov = q(`button.card.pump[data-n="${VOL}"]`); if (!ov) errs.push("overview tile not clickable"); else { ov.click(); await sleep(); if (!q(".drawer")) errs.push("overview tile opens nothing"); }
  console.log(errs.length ? "FAIL\n" + errs.join("\n") : "doser container test OK");
  process.exit(errs.length ? 1 : 0);
})().catch((e) => { console.log("FAIL " + e.stack); process.exit(1); });
