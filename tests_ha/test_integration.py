from datetime import timedelta
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from custom_components.sentinel_controller.const import CARD_VERSION

DOMAIN = "sentinel_controller"


async def test_full_flow(hass, hass_ws_client):
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"heater": {"name": "Heater"}}})
    hass.states.async_set("sensor.tank_temp", "76.5")
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "sentinel_controller/get"})
    r = await ws.receive_json()
    assert r["success"], r
    cfg = r["result"]["config"]
    assert len(cfg["channels"]) == 48 and len(cfg["timers"]) == 32

    probes = [{"id": "p1", "name": "Tank", "kind": "temperature", "entity": "sensor.tank_temp", "unit": "°F",
               "nominal": 77, "hysteresis": 0.36, "alarm": {"active": True, "deviation": 2}}]
    await ws.send_json({"id": 2, "type": "sentinel_controller/save", "section": "probes", "value": probes})
    r = await ws.receive_json(); assert r["success"], r
    chans = r["result"]["config"]["channels"]
    chans[0].update({"name": "Heater", "entity": "input_boolean.heater",
                     "fn": {"type": "temperature", "param": "p1", "mode": "heater"}})
    await ws.send_json({"id": 3, "type": "sentinel_controller/save", "section": "channels", "value": chans})
    r = await ws.receive_json(); assert r["success"], r
    await hass.async_block_till_done()
    assert hass.states.get("input_boolean.heater").state == "on"

    hass.states.async_set("sensor.tank_temp", "77.3")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))
    await hass.async_block_till_done()
    assert hass.states.get("input_boolean.heater").state == "off"

    # feed pause via service, binary sensor reflects it
    await hass.services.async_call(DOMAIN, "start_feed_pause", {"n": 1}, blocking=True)
    await hass.async_block_till_done()
    fp = [s for s in hass.states.async_all("binary_sensor") if s.entity_id.endswith("feed_pause_1")]
    assert fp and fp[0].state == "on"

    # alarm entity: temp way off
    hass.states.async_set("sensor.tank_temp", "73.0")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=40))
    await hass.async_block_till_done()
    al = [s for s in hass.states.async_all("binary_sensor") if s.entity_id.endswith("_alarm")]
    assert al and al[0].state == "on", al
    assert "Tank" in " ".join(al[0].attributes["alarms"])

    # subscribe gets pushes
    await ws.send_json({"id": 4, "type": "sentinel_controller/subscribe"})
    r = await ws.receive_json(); assert r["success"]
    r = await ws.receive_json(); assert "status" in r["event"]

    # bad action rejected cleanly
    await ws.send_json({"id": 5, "type": "sentinel_controller/action", "action": "start_water_change", "n": 1})
    r = await ws.receive_json()
    while r.get("type") == "event":
        r = await ws.receive_json()
    assert not r["success"]

    # reload keeps config
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    rt = hass.data[DOMAIN]["runtime"]
    assert rt.ctl.config["channels"][0]["entity"] == "input_boolean.heater"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_preview(hass, hass_ws_client):
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"heater": {"name": "Heater"}}})
    hass.states.async_set("sensor.tank_temp", "76.5")
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    probes = [{"id": "p1", "name": "Tank", "kind": "temperature", "entity": "sensor.tank_temp",
               "nominal": 77, "hysteresis": 0.36, "alarm": {"active": False}}]
    await ws.send_json({"id": 1, "type": "sentinel_controller/save", "section": "probes", "value": probes})
    assert (await ws.receive_json())["success"]
    await ws.send_json({"id": 2, "type": "sentinel_controller/preview", "kind": "channel",
                        "item": {"n": 5, "fn": {"type": "temperature", "param": "p1", "mode": "heater"}}})
    r = await ws.receive_json()
    assert r["success"] and r["result"]["out"] is True, r
    assert hass.states.get("input_boolean.heater").state == "off"  # preview never switches anything
    assert hass.data[DOMAIN]["runtime"].ctl.config["channels"][4]["fn"]["type"] == "always_off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_card_version_endpoint(hass, hass_client):
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_client()
    r = await client.get("/api/sentinel_controller/card_version")
    assert r.status == 200 and r.headers.get("Cache-Control") == "no-store"
    j = await r.json(); v = j["version"]
    assert "-" in v and len(v.split("-")[1]) == 10 and j["running"] == CARD_VERSION
    r = await client.get("/sentinel_controller_static/sentinel-controller-loader.js")
    assert r.status == 200 and "card_version" in await r.text()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dashboard_resource(hass, hass_ws_client):
    assert await async_setup_component(hass, "lovelace", {})
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_start()
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "lovelace/resources"})
    r = await ws.receive_json()
    urls = [x["url"] for x in r["result"] if "sentinel-controller-loader.js" in x["url"]]
    assert len(urls) == 1 and "?v=0." in urls[0], r


async def test_dashboard_resource_replaces_stale_copies(hass, hass_ws_client):
    assert await async_setup_component(hass, "lovelace", {})
    ws = await hass_ws_client(hass)
    for i, u in enumerate(["/local/sentinel-controller-card.js", "/sentinel_controller_static/sentinel-controller-loader.js"]):
        await ws.send_json({"id": i + 1, "type": "lovelace/resources/create", "res_type": "module", "url": u})
        assert (await ws.receive_json())["success"]
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_start()
    await hass.async_block_till_done()
    await ws.send_json({"id": 9, "type": "lovelace/resources"})
    r = await ws.receive_json()
    urls = [x["url"] for x in r["result"]]
    assert len(urls) == 1 and urls[0].startswith("/sentinel_controller_static/sentinel-controller-loader.js?v=" + CARD_VERSION + "-"), urls


async def test_drives_apex_style_select(hass, hass_ws_client):
    """An Apex Fusion outlet is a select (Off / Auto / On); Sentinel sets On or Off on it."""
    hass.states.async_set("sensor.tank_temp", "76.5")
    calls = []

    async def _opt(call):
        calls.append(call.data["option"])
        hass.states.async_set(call.data["entity_id"], call.data["option"], {"options": ["Off", "Auto", "On"]})
    hass.services.async_register("select", "select_option", _opt)
    hass.states.async_set("select.apex_heater", "Auto", {"options": ["Off", "Auto", "On"]})

    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    probes = [{"id": "p1", "name": "Tank", "kind": "temperature", "entity": "sensor.tank_temp", "unit": "°F",
               "nominal": 77, "hysteresis": 0.36, "alarm": {"active": False}}]
    await ws.send_json({"id": 1, "type": "sentinel_controller/save", "section": "probes", "value": probes})
    r = await ws.receive_json(); assert r["success"], r
    chans = r["result"]["config"]["channels"]
    chans[0].update({"name": "Heater", "entity": "select.apex_heater",
                     "fn": {"type": "temperature", "param": "p1", "mode": "heater"}})
    await ws.send_json({"id": 2, "type": "sentinel_controller/save", "section": "channels", "value": chans})
    r = await ws.receive_json(); assert r["success"], r
    await hass.async_block_till_done()
    assert hass.states.get("select.apex_heater").state == "On" and calls == ["On"]

    hass.states.async_set("sensor.tank_temp", "77.3")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))
    await hass.async_block_till_done()
    assert hass.states.get("select.apex_heater").state == "Off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_alk_advice_runs_when_ha_finishes_starting(hass, hass_ws_client):
    """Integration loads while HA is still starting; the first advice must run at EVENT_HOMEASSISTANT_STARTED."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState
    hass.set_state(CoreState.not_running)
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "sentinel_controller/save", "section": "alk_advisor",
                        "value": {"enabled": True, "dkh_entity": "sensor.dkh", "tank_volume": 100,
                                  "naoh_entity": "sensor.naoh", "naoh_g_per_l": 36}})
    r = await ws.receive_json(); assert r["success"], r
    rt = hass.data[DOMAIN]["runtime"]
    rt.advice = {}  # forget the run the save triggered; the startup hook must fill it
    hass.states.async_set("sensor.dkh", "7.8", {"unit_of_measurement": "dKH"})
    hass.states.async_set("sensor.naoh", "83.9", {"unit_of_measurement": "fl. oz."})
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert rt.advice.get("state"), rt.advice  # ran (no thread-safety error), produced advice


async def test_dkh_source_from_sentinel_kh(hass, hass_ws_client):
    """A Sentinel KH sensor is offered as a dKH source and used, timed by its test_time attribute."""
    from homeassistant.helpers import entity_registry as er
    kh = MockConfigEntry(domain="aquarino_kh", data={}, title="AquarinoKH", entry_id="KH1")
    kh.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("sensor", "aquarino_kh", "KH1_alkalinity",
                                            config_entry=kh, suggested_object_id="aquarinokh_alkalinity")
    hass.states.async_set("sensor.aquarinokh_alkalinity", "9.3",
                          {"unit_of_measurement": "dKH", "test_time": "2026-12-04T12:00:26-05:00"})
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "sentinel_controller/get"})
    r = await ws.receive_json(); assert r["success"], r
    srcs = r["result"]["dkh_sources"]
    assert [s["id"] for s in srcs] == ["aquarino_kh:KH1:alkalinity"], srcs
    assert srcs[0]["entity"] == "sensor.aquarinokh_alkalinity"
    await ws.send_json({"id": 2, "type": "sentinel_controller/save", "section": "alk_advisor",
                        "value": {"enabled": True, "dkh_source": srcs[0]["id"], "dkh_entity": "sensor.old",
                                  "tank_volume": 100, "naoh_entity": "sensor.naoh", "naoh_g_per_l": 36}})
    r = await ws.receive_json(); assert r["success"], r
    await hass.async_block_till_done()
    adv = hass.data[DOMAIN]["runtime"].advice
    assert adv["source_entity"] == "sensor.aquarinokh_alkalinity", adv
    assert "default KH" in adv["source"] and adv["dkh"] == 9.3
    assert adv["dkh_at"].startswith("2026-12-04T17:00:26"), adv["dkh_at"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_older_sentinel_kh_choice_reads_the_default_kh(hass, hass_ws_client):
    """A saved 'average of probe mV and Aquarino' choice now reads the same KH as the dashboards."""
    from custom_components.sentinel_controller import advisor
    assert advisor.effective_key("aquarino_kh", "alkalinity_average") == "alkalinity"
    assert advisor.effective_key("aquarino_kh", "last_manual_test") == "last_manual_test"
    assert advisor.effective_key("other", "alkalinity_average") == "alkalinity_average"


async def test_doser_container_numbers(hass, hass_ws_client):
    vol = "sensor.ghl_doser_pump_1_calcium_volume_ml"
    hass.states.async_set(vol, "1704", {"friendly_name": "GHL Doser Pump 1 Calcium volume ml", "unit_of_measurement": "mL"})
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.states.async_all("number")

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "sentinel_controller/save", "section": "doser_containers",
                        "value": {vol: 2000, "sensor.ghl_doser_pump_5_change_waste_volume_ml": 0}})
    r = await ws.receive_json(); assert r["success"], r
    assert r["result"]["config"]["doser_containers"] == {vol: 2000}
    await hass.async_block_till_done()
    st = hass.states.get("number.sentinel_controller_ghl_doser_pump_1_calcium_container")
    assert st is not None, [s.entity_id for s in hass.states.async_all("number")]
    assert float(st.state) == 2000
    assert st.attributes["volume_entity"] == vol and st.attributes["level_pct"] == 85.2

    # setting the number (e.g. from an automation) updates the same setting
    await hass.services.async_call("number", "set_value", {"entity_id": st.entity_id, "value": 1800}, blocking=True)
    await hass.async_block_till_done()
    await ws.send_json({"id": 2, "type": "sentinel_controller/get"})
    r = await ws.receive_json(); assert r["result"]["config"]["doser_containers"] == {vol: 1800}

    # bad values are refused
    await ws.send_json({"id": 3, "type": "sentinel_controller/save", "section": "doser_containers", "value": {vol: -1}})
    r = await ws.receive_json(); assert not r["success"]

    # clearing the size removes the entity
    await ws.send_json({"id": 4, "type": "sentinel_controller/save", "section": "doser_containers", "value": {}})
    r = await ws.receive_json(); assert r["success"], r
    await hass.async_block_till_done()
    assert hass.states.get(st.entity_id) is None


async def test_naoh_dose_control_simulated(hass, hass_ws_client):
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="Sentinel Controller")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "sentinel_controller/save", "section": "alk_control", "value": {"mode": "simulate"}})
    r = await ws.receive_json(); assert r["success"], r
    await ws.send_json({"id": 2, "type": "sentinel_controller/action", "action": "alk_control_run"})
    r = await ws.receive_json(); assert r["success"], r
    ctl = r["result"]["status"]["alk_control"]
    assert ctl["mode"] == "simulate" and ctl["decision"]["state"] in ("setup", "blocked", "learning")
    assert ctl["dose"]["ml_day"] > 0                      # the simulated doser starts at the settings' dose
    await ws.send_json({"id": 3, "type": "sentinel_controller/action", "action": "alk_control_reset"})
    r = await ws.receive_json(); assert r["success"], r
    await hass.services.async_call(DOMAIN, "alk_control_run", {}, blocking=True)
    assert hass.states.get("sensor.sentinel_controller_naoh_dose_control") is not None
