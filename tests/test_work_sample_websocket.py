"""Exercise the actual coordinator and WebSocket handler with offline HA stubs."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

import test_work_freshness

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/reqnet"
LOADED = object()


class WireTests(unittest.TestCase):
    def setUp(self):
        source = test_work_freshness.WorkFreshnessTests()
        source.setUp()
        self.source = source
        self.c = source.c
        self.hass = self.c.hass
        self.entry = self.c.entry
        self.entry.domain, self.entry.entry_id, self.entry.state = "reqnet", "fixture", LOADED
        self.entry.runtime_data = self.c
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda key: self.entry if key == "fixture" else None)
        self.listeners, self.timers, self.wire = [], [], []
        self.airflow, self.fan = "sensor.renamed_airflow", "sensor.renamed_fan"
        self.rows = {self.airflow: self.row("supply_airflow"), self.fan: self.row("supply_fan_output")}
        registry = SimpleNamespace(async_get=self.rows.get,
                                   async_get_entity_id=lambda domain, platform, unique: next(
                                       (name for name, row in self.rows.items() if row.unique_id == unique
                                        and row.domain == domain and row.platform == platform), None))
        self.hass.loop = SimpleNamespace(call_later=self.call_later)
        self.c.async_add_listener = self.add_listener
        original_update = self.c.async_set_updated_data

        def update(data):
            original_update(data)
            for listener in tuple(self.listeners):
                listener()

        self.c.async_set_updated_data = update
        self.readable = {self.airflow, self.fan}
        self.connection = SimpleNamespace(
            user=SimpleNamespace(is_active=True, permissions=SimpleNamespace(check_entity=self.check_entity)),
            subscriptions={}, send_result=lambda ident: self.wire.append(("ack", ident)),
            send_error=lambda ident, code, _msg: self.wire.append(("error", ident, code)),
            send_event=lambda ident, event: self.wire.append(("event", ident, event)),
        )
        tree = ast.parse((COMPONENT / "websocket.py").read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
        env = dict(time_ns=lambda: int(source.clock * 1_000_000_000), POLICY_READ="read",
                   callback=lambda fn: fn, probatio=SimpleNamespace(Required=lambda key: key),
                   websocket_api=SimpleNamespace(websocket_command=lambda _schema: lambda fn: fn),
                   cv=SimpleNamespace(entity_domain=lambda domain: domain), er=SimpleNamespace(async_get=lambda _hass: registry),
                   DOMAIN="reqnet", ConfigEntryState=SimpleNamespace(LOADED=LOADED), ReqnetCoordinator=type(self.c))
        exec(compile(tree, "websocket.py", "exec"), env)
        self.subscribe = env["subscribe_work_samples"]

    def row(self, key, **overrides):
        return SimpleNamespace(**dict(dict(domain="sensor", platform="reqnet", config_entry_id="fixture",
                                           unique_id=f"{self.c.serial}_{key}", disabled_by=None), **overrides))

    def add_listener(self, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def call_later(self, delay, listener):
        timer = SimpleNamespace(delay=delay, listener=listener, cancelled=False)
        timer.cancel = lambda: setattr(timer, "cancelled", True)
        self.timers.append(timer)
        return timer

    def check_entity(self, entity_id, policy):
        return policy == "read" and entity_id in self.readable

    def begin(self, entity_id=None):
        self.subscribe(self.hass, self.connection, {"id": 13, "entity_id": entity_id or self.airflow})

    def frame(self, airflow=180, fan=45, retain=False):
        work = self.source.work()
        work["Values"][3], work["Values"][65] = airflow, fan
        self.source.message("CurrentWorkParametersResult", work, retain=retain)

    def test_ack_and_equal_measurements_refresh_without_changing_sensor_snapshot(self):
        self.begin()
        self.assertEqual(self.wire[:2], [("ack", 13), ("event", 13, {"sample": None, "sent_at_ms": 1_000_000})])
        tree = ast.parse((COMPONENT / "sensor.py").read_text(encoding="utf-8"))
        sensor = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ReqnetSensor")
        selected = [node for node in sensor.body if isinstance(node, ast.FunctionDef)
                    and node.name in ("native_value", "extra_state_attributes", "_rows")]
        node = ast.ClassDef(name="Sensor", bases=[], keywords=[], body=selected, decorator_list=[])
        env = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "sensor.py", "exec"), env)
        entity = env["Sensor"]()
        entity.coordinator, entity.source, entity.field = self.c, "work", 3
        self.frame()
        self.assertEqual((entity.native_value, entity.extra_state_attributes), (180, None))
        self.source.clock += 3
        self.frame()
        self.assertEqual((entity.native_value, entity.extra_state_attributes), (180, None))
        self.assertEqual([row[2]["sample"]["received_at_ms"] for row in self.wire[-2:]], [1_000_000, 1_003_000])

    def test_invalid_retained_and_expiration(self):
        self.begin()
        self.frame()
        self.frame(190, retain=True)
        self.source.message("CurrentTemperaturesResult", {"CurrentTemperaturesResult": True, "Intake": 10})
        self.assertEqual(len(self.wire), 3)
        self.frame(fan=True)
        self.assertIsNone(self.wire[-1][2]["sample"])
        self.frame()
        self.source.clock += 91
        self.timers[-1].listener()
        self.assertIsNone(self.wire[-1][2]["sample"])
        self.assertFalse(any(not row.cancelled for row in self.timers))

    def test_native_fan_permission_and_revocation(self):
        self.readable.remove(self.fan)
        self.begin()
        self.assertEqual(self.wire, [("error", 13, "unauthorized")])
        self.readable.add(self.fan)
        self.begin()
        self.frame()
        self.readable.remove(self.fan)
        before = len(self.wire)
        self.frame(181)
        self.assertEqual(len(self.wire), before)
        self.assertFalse(self.listeners or self.connection.subscriptions)

    def test_registry_replacement_and_stale_id(self):
        self.begin("sensor.reqnet_supply_airflow")
        self.assertEqual(self.wire, [("error", 13, "not_found")])
        self.begin()
        self.rows[self.fan] = self.row("supply_fan_output", config_entry_id="foreign")
        before = len(self.wire)
        self.frame()
        self.assertEqual(len(self.wire), before)
        self.assertFalse(self.connection.subscriptions)

    def test_extract_uses_only_its_paired_fan_sensor_and_values(self):
        extract, fan = "sensor.custom_extract", "sensor.custom_extract_fan"
        self.rows[extract] = self.row("extract_airflow")
        self.rows[fan] = self.row("extract_fan_output")
        self.readable = {extract, fan}
        self.begin(extract)
        work = self.source.work()
        work["Values"][3:5] = [180, 240]
        work["Values"][65:67] = [45, 59]
        self.source.message("CurrentWorkParametersResult", work)
        self.assertEqual(self.wire[-1][2]["sample"], {
            "received_at_ms": 1_000_000, "airflow": 240, "fan_output": 59,
        })

    def test_core_unsubscribe_request_disposes_even_after_map_pop(self):
        self.begin()
        self.frame()
        self.connection.subscriptions.pop(13)()
        self.assertFalse(self.listeners or self.c.work_subscriptions)
        self.assertTrue(self.timers[-1].cancelled)

    def test_connection_close_and_entry_unload_release_resources(self):
        self.begin()
        self.frame()
        # Core deletes its registry item after invoking the callback on disconnect.
        self.connection.subscriptions[13]()
        del self.connection.subscriptions[13]
        self.assertFalse(self.listeners or self.c.work_subscriptions)
        self.assertTrue(self.timers[-1].cancelled)
        self.begin()
        self.c.close_work_subscriptions()
        self.assertFalse(self.listeners or self.connection.subscriptions or self.c.work_subscriptions)
