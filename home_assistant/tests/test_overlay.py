"""Exercise the packaged integration on Home Assistant Core with offline telemetry."""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from zipfile import ZipFile

from homeassistant import config_entries, loader
from homeassistant.components.recorder import get_instance
from homeassistant.components.sensor.recorder import compile_statistics
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from yaml import safe_load


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / ".build"
SELECTOR = Path(environ.get("GOODWE_SELECTOR_FIXTURE", Path(__file__).parent / "fixtures/selector.yaml"))
SERIAL = "0000DNS000000001"
ENTITIES = {
    "total_inverter_power": "goodwe_inverter_total_power",
    "meter_active_power": "goodwe_inverter_meter_active_power",
    "vgrid1": "goodwe_inverter_on_grid_l1_voltage",
    "meter_comm_label": "goodwe_inverter_meter_communication_status",
    "timestamp": "goodwe_inverter_timestamp",
    "meter_e_total_imp": "goodwe_inverter_meter_total_energy_import",
    "meter_e_total_exp": "goodwe_inverter_meter_total_energy_export",
    "house_consumption": "goodwe_inverter_house_consumption",
}


class GoodweOverlayTest(IsolatedAsyncioTestCase):
    async def test_existing_config_entry_fallback_recovery_and_reload(self):
        BUILD.mkdir(exist_ok=True)
        directory = self.enterContext(TemporaryDirectory(dir=BUILD))
        with ZipFile(ROOT / "dist/goodwe-ha-2026.11.3.2.zip") as archive:
            self.assertIsNone(archive.testzip())
            archive.extractall(directory)

        hass = HomeAssistant(directory)
        self.addAsyncCleanup(hass.async_stop, force=True)
        loader.async_setup(hass)
        loader.async_mount_config_dir(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        device_registry.async_setup(hass)
        await device_registry.async_load(hass)
        await entity_registry.async_load(hass)
        async_initialize_recorder(hass)
        self.assertTrue(await async_setup_component(hass, "recorder", {
            "recorder": {"auto_purge": False, "commit_interval": 0},
        }))
        await hass.async_start()
        recorder = get_instance(hass)
        registry = entity_registry.async_get(hass)
        integration = await loader.async_get_integration(hass, "goodwe")
        self.assertEqual(integration.pkg_path, "custom_components.goodwe")
        self.assertEqual(str(integration.version), "2026.11.3.2")
        await integration.async_get_component()
        vendor = import_module("custom_components.goodwe._vendor.goodwe.dt")

        entry = config_entries.ConfigEntry(
            domain="goodwe",
            data={"host": "127.0.0.1", "port": 502, "model_family": "DT"},
            title="GoodWe",
            options={},
            source="user",
            unique_id=SERIAL,
            version=2,
            minor_version=1,
            discovery_keys=MappingProxyType({}),
            subentries_data=None,
        )
        for sensor, entity in ENTITIES.items():
            record = registry.async_get_or_create(
                "sensor", "goodwe", f"goodwe-{sensor}-{SERIAL}",
                suggested_object_id=entity,
            )
            self.assertEqual(record.entity_id, f"sensor.{entity}")

        sample = ROOT / "tests/sample/dt/GW5000D-NS_running_data.hex"
        running = bytearray(bytes.fromhex(sample.read_text())[5:-2])
        device = bytearray(80)
        device[6:22] = SERIAL.encode()
        device[22:32] = b"GW5000DNS "
        meter = bytearray(30)
        meter[:4] = (-217).to_bytes(4, "big", signed=True)
        meter[4:8] = (7890).to_bytes(4, "big")
        meter[8:12] = (123456).to_bytes(4, "big")
        meter[28:30] = b"\x00\x01"
        clock = 1000
        stamp = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=30)
        meter_failed = True
        runtime_failure = None
        statistics_start = datetime.now(timezone.utc)

        async def read(inverter, command):
            if command == inverter._READ_DEVICE_VERSION_INFO:
                payload = device
            elif command == inverter._READ_RUNNING_DATA:
                if runtime_failure is not None:
                    raise runtime_failure
                running[:6] = bytes(
                    (stamp.year % 100, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)
                )
                payload = running
            elif command == inverter._READ_METER_DATA:
                if meter_failed:
                    raise vendor.RequestFailedException("simulated meter timeout")
                payload = meter
            else:
                raise vendor.RequestRejectedException(vendor.ILLEGAL_DATA_ADDRESS)
            packet = bytes(6) + bytes((0x7F, 3, len(payload))) + payload
            return vendor.ProtocolResponse(packet, command)

        def state(sensor):
            return hass.states.get(f"sensor.{ENTITIES[sensor]}").state

        with patch.object(vendor.DT, "_read_from_socket", read), patch.object(vendor, "monotonic", lambda: clock):
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
            self.assertEqual(state("meter_active_power"), "unavailable")
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            self.assertEqual(state("house_consumption"), "unavailable")
            self.assertEqual(state("total_inverter_power"), "0")

            selector = SelectorReplay(hass)
            self.assertEqual(selector.report(), ("hk1000", 0, -10))
            meter_failed = False
            clock += 15
            coordinator = entry.runtime_data.coordinator
            await coordinator.async_refresh()
            self.assertEqual(state("meter_active_power"), "-217")
            self.assertEqual(state("meter_comm_label"), "Normal")
            self.assertEqual(state("meter_e_total_imp"), "123.456")
            self.assertEqual(state("house_consumption"), "217")
            energy = hass.states.get(f"sensor.{ENTITIES['meter_e_total_imp']}")
            self.assertEqual(energy.attributes["state_class"], "total_increasing")
            self.assertEqual(energy.attributes["unit_of_measurement"], "kWh")
            self.assertEqual(selector.report(), ("hk1000", 1, -10))
            self.assertEqual(selector.report(), ("hk1000", 1, -10))
            stamp += timedelta(seconds=1)
            await coordinator.async_refresh()
            self.assertEqual(selector.report(), ("hk1000", 2, -10))
            stamp += timedelta(seconds=1)
            await coordinator.async_refresh()
            self.assertEqual(selector.report(), ("inverter", 3, 217))

            meter[8:12] = bytes(4)
            await coordinator.async_refresh()
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            meter[8:12] = bytes.fromhex("ffffffff")
            await coordinator.async_refresh()
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            meter[8:12] = (123457).to_bytes(4, "big")
            meter[4:8] = (7892).to_bytes(4, "big")
            await coordinator.async_refresh()
            self.assertEqual(state("meter_e_total_imp"), "123.457")

            meter[28:30] = b"\x00\x02"
            await coordinator.async_refresh()
            self.assertEqual(state("meter_comm_label"), "Disconnected")
            for sensor in ("meter_active_power", "house_consumption", "meter_e_total_exp", "meter_e_total_imp"):
                self.assertEqual(state(sensor), "unavailable")
            meter[28:30] = b"\x00\x01"
            await coordinator.async_refresh()

            runtime_failure = vendor.RequestFailedException("runtime response timed out", 1)
            await coordinator.async_refresh()
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            self.assertEqual(state("house_consumption"), "unavailable")
            self.assertEqual(state("total_inverter_power"), "0")
            runtime_failure = None
            await coordinator.async_refresh()

            runtime_failure = vendor.RequestRejectedException("SLAVE DEVICE BUSY")
            await coordinator.async_refresh()
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            runtime_failure = None
            await coordinator.async_refresh()
            meter_failed = True
            await coordinator.async_refresh()
            self.assertEqual(state("meter_active_power"), "unavailable")
            self.assertEqual(state("meter_comm_label"), "unavailable")
            self.assertEqual(state("meter_e_total_imp"), "unavailable")
            self.assertEqual(selector.report(), ("hk1000", 0, -10))

            self.assertTrue(await hass.config_entries.async_reload(entry.entry_id))
            await hass.async_block_till_done()
            self.assertIsNot(entry.runtime_data.coordinator, coordinator)
            self.assertEqual(state("meter_active_power"), "unavailable")
            clock += 15
            meter_failed = False
            await entry.runtime_data.coordinator.async_refresh()
            self.assertEqual(state("meter_active_power"), "-217")
            for sensor, entity in ENTITIES.items():
                self.assertEqual(
                    registry.async_get_entity_id("sensor", "goodwe", f"goodwe-{sensor}-{SERIAL}"),
                    f"sensor.{entity}",
                )
            self.assertEqual(dict(entry.data), {"host": "127.0.0.1", "port": 502, "model_family": "DT"})

        await recorder.async_block_till_done()

        def meter_statistics():
            with recorder.get_session() as session:
                result = compile_statistics(hass, session, statistics_start, datetime.now(timezone.utc), {})
            return {row["meta"]["statistic_id"]: row["stat"] for row in result.platform_stats}

        statistics = await recorder.async_add_executor_job(meter_statistics)
        for sensor, expected_sum, expected_state in (
            ("meter_e_total_imp", 0.001, 123.457),
            ("meter_e_total_exp", 0.002, 7.892),
        ):
            statistic = statistics[f"sensor.{ENTITIES[sensor]}"]
            self.assertAlmostEqual(statistic["sum"], expected_sum)
            self.assertAlmostEqual(statistic["state"], expected_state)

        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
        config = Path(directory).resolve()
        (config / "custom_components/goodwe").rename(config / "goodwe-overlay-rollback")
        rollback = HomeAssistant(directory)
        self.addAsyncCleanup(rollback.async_stop, force=True)
        loader.async_setup(rollback)
        loader.async_mount_config_dir(rollback)
        stock = await loader.async_get_integration(rollback, "goodwe")
        self.assertEqual(stock.pkg_path, "homeassistant.components.goodwe")
        self.assertEqual(stock.requirements, ["goodwe==0.4.10"])


class SelectorReplay:
    """Evaluate the installed selector's verbatim variable actions with Core templates."""

    def __init__(self, hass):
        self.hass = hass
        self.actions = safe_load(SELECTOR.read_text(encoding="utf-8"))["template"][0]["actions"]

    def report(self):
        states = self.hass.states
        for sensor, value in {
            "solar_generation_power": "100", "signed_grid_power": "-10",
            "household_consumption_power": "90", "grid_voltage": "240",
            "last_valid_telemetry": datetime.now(timezone.utc).isoformat(),
            "connection_health": "receiving",
        }.items():
            states.async_set(f"sensor.energy_meter_{sensor}", value)

        variables = {"trigger": SimpleNamespace(platform="time_pattern")}
        for action in self.actions:
            for key, value in action["variables"].items():
                if isinstance(value, str):
                    value = Template(value, self.hass).async_render(variables)
                variables[key] = value
        states.async_set("sensor.home_energy_source", variables["selected"], {
            "inverter_recovery_count": variables["inv_count"],
            "inverter_report_timestamp": variables["inv_stamp"] if variables["inv_valid"] else 0,
        })
        return variables["selected"], variables["inv_count"], variables["selected_grid"]
