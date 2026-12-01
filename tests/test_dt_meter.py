"""Regression tests for DT meter discovery and recovery."""

import asyncio
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from goodwe import connect
from goodwe.dt import DT
from goodwe.exceptions import RequestFailedException, RequestRejectedException
from goodwe.modbus import ILLEGAL_DATA_ADDRESS
from goodwe.protocol import ProtocolResponse


class DtMeterTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = 1000
        clock_patch = patch("goodwe.dt.monotonic", side_effect=lambda: self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.inverter = DT("localhost", 502)
        self.outcome = RequestFailedException("timed out")
        self.meter_requests = 0
        running = Path(__file__).parent / "sample/dt/GW5000D-NS_running_data.hex"
        self.running = bytes.fromhex(running.read_text())[5:-2]
        device = Path(__file__).parent / "sample/dt/Mock_device_info.hex"
        self.device = bytes.fromhex(device.read_text())[5:-2]
        self.inverter._read_from_socket = AsyncMock(side_effect=self.reply)

    @staticmethod
    def meter(power=-217, status=1, imported=123456):
        payload = bytearray(30)
        payload[:4] = power.to_bytes(4, "big", signed=True)
        payload[4:8] = (7890).to_bytes(4, "big")
        payload[8:12] = imported.to_bytes(4, "big")
        payload[28:30] = status.to_bytes(2, "big")
        return bytes(payload)

    @staticmethod
    def frame(payload):
        return b"\x00\x01\x00\x00" + (len(payload) + 3).to_bytes(2, "big") + bytes(
            (0x7F, 3, len(payload))
        ) + payload

    async def reply(self, command):
        if command == self.inverter._READ_RUNNING_DATA:
            payload = self.running
        elif command == self.inverter._READ_DEVICE_VERSION_INFO:
            payload = self.device
        elif command == self.inverter._READ_METER_DATA:
            self.meter_requests += 1
            if isinstance(self.outcome, Exception):
                raise self.outcome
            payload = self.outcome
        else:
            raise RequestRejectedException(ILLEGAL_DATA_ADDRESS)
        response = self.frame(payload)
        self.assertTrue(command.validator(response))
        return ProtocolResponse(response, command)

    async def test_discovery_and_restart_while_in_standby(self):
        # The meter version block can be unsupported even when runtime data is available.
        with patch("goodwe.DT", return_value=self.inverter):
            inverter = await connect("localhost", 502, family="DT")
        ids = {sensor.id_ for sensor in inverter.sensors()}
        self.assertIn("meter_active_power", ids)
        self.outcome = RequestRejectedException(ILLEGAL_DATA_ADDRESS)
        data = await inverter.read_runtime_data()
        self.assertEqual(data["work_mode"], 0)
        self.assertEqual(data["vgrid1"], 240.5)
        self.assertIn("timestamp", data)
        self.assertNotIn("meter_active_power", data)
        self.assertEqual(ids, {sensor.id_ for sensor in inverter.sensors()})
        self.clock += 15
        self.outcome = self.meter()
        self.assertEqual((await inverter.read_runtime_data())["meter_active_power"], -217)

        restarted = DT("localhost", 502)
        restarted._read_from_socket = AsyncMock(side_effect=self.reply)
        await restarted.read_device_info()
        self.assertEqual(ids, {sensor.id_ for sensor in restarted.sensors()})
        self.assertEqual((await restarted.read_runtime_data())["meter_active_power"], -217)

    async def test_meter_timeout_leaves_runtime_fresh_and_recovers_without_reload(self):
        self.outcome = self.meter(power=413)
        self.assertEqual((await self.inverter.read_runtime_data())["meter_active_power"], 413)
        self.outcome = RequestFailedException("timed out")
        failed = await self.inverter.read_runtime_data()
        self.assertIn("timestamp", failed)
        self.assertEqual(failed["total_inverter_power"], 0)
        self.assertFalse(set(failed) & {s.id_ for s in self.inverter.meter_sensors})
        self.outcome = self.meter(power=0)
        self.clock += 14
        self.assertNotIn("meter_active_power", await self.inverter.read_runtime_data())
        self.assertEqual(self.meter_requests, 2)
        self.clock += 1
        self.assertEqual((await self.inverter.read_runtime_data())["meter_active_power"], 0)
        self.assertEqual((await self.inverter.read_runtime_data())["meter_comm_label"], "Normal")
        self.assertEqual(self.meter_requests, 4)

    async def test_temporary_rejections_and_timeouts_have_capped_backoff(self):
        self.outcome = self.meter()
        await self.inverter.read_runtime_data()
        for index, delay in enumerate((15, 30, 60, 120, 240, 300, 300)):
            self.outcome = (
                RequestRejectedException(ILLEGAL_DATA_ADDRESS) if index % 2
                else RequestRejectedException("SLAVE DEVICE BUSY")
            )
            await self.assert_retry_delay(delay)
        self.outcome = self.meter()
        await self.inverter.read_runtime_data()
        self.outcome = RequestFailedException("timed out again")
        await self.assert_retry_delay(15)

    async def test_unconfirmed_illegal_address_probes_infrequently(self):
        self.outcome = RequestRejectedException(ILLEGAL_DATA_ADDRESS)
        for delay in (15, 30, 60, 120, 240, 480, 900, 900):
            await self.assert_retry_delay(delay)
        self.outcome = self.meter()
        self.assertEqual((await self.inverter.read_runtime_data())["meter_active_power"], -217)

    async def assert_retry_delay(self, delay):
        count = self.meter_requests
        self.assertNotIn("meter_active_power", await self.inverter.read_runtime_data())
        self.clock += delay - 1
        self.assertNotIn("meter_active_power", await self.inverter.read_runtime_data())
        self.assertEqual(self.meter_requests, count + 1)
        self.clock += 1

    async def test_disconnected_or_undefined_meter_values_are_unavailable(self):
        for status, code, label in ((2, 2, "Disconnected"), (0, 0, None), (0xFFFF, None, None)):
            self.outcome = self.meter(status=status)
            data = await self.inverter.read_runtime_data()
            self.assertEqual(data["meter_comm_status"], code)
            self.assertEqual(data["meter_comm_label"], label)
            for field in ("meter_active_power", "house_consumption", "meter_e_total_imp", "meter_e_total_exp"):
                self.assertIsNone(data[field])
        self.outcome = self.meter(imported=0xFFFFFFFF)
        data = await self.inverter.read_runtime_data()
        self.assertIsNone(data["meter_e_total_imp"])
        self.assertIsNone(data["leakage_current"])
        self.assertEqual(data["meter_e_total_exp"], 7.89)
        self.assertEqual(data["house_consumption"], 217)

    async def test_concurrent_polls_share_one_failed_recovery_attempt(self):
        async def delayed_reply(command):
            if command == self.inverter._READ_METER_DATA:
                await asyncio.sleep(0)
            return await self.reply(command)

        self.inverter._read_from_socket.side_effect = delayed_reply
        first, second = await asyncio.gather(
            self.inverter.read_runtime_data(), self.inverter.read_runtime_data()
        )
        self.assertNotIn("meter_active_power", first)
        self.assertNotIn("meter_active_power", second)
        self.assertEqual(self.meter_requests, 1)

    async def test_tcp_meter_rejection_then_recovery_and_timeout_streak(self):
        async def respond(reader, writer):
            try:
                while True:
                    request = await reader.readexactly(12)
                    register = int.from_bytes(request[8:10], "big")
                    if register == 30100 and not primary_down:
                        writer.write(self.frame(self.running))
                    elif register == 30195:
                        if meter_busy:
                            writer.write(bytes.fromhex("0001000000037f8306"))
                        elif not meter_down:
                            writer.write(self.frame(self.meter()))
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        primary_down = meter_down = False
        meter_busy = True
        server = await asyncio.start_server(respond, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            inverter = DT("127.0.0.1", port, timeout=0.1, retries=1)
            failed = await inverter.read_runtime_data()
            self.assertIn("timestamp", failed)
            self.assertNotIn("meter_active_power", failed)

            meter_busy = False
            self.clock += 15
            self.assertEqual((await inverter.read_runtime_data())["meter_active_power"], -217)

            meter_down = True
            self.assertNotIn("meter_active_power", await inverter.read_runtime_data())
            primary_down = True
            with self.assertRaises(RequestFailedException) as failure:
                await inverter.read_runtime_data()
            self.assertEqual(failure.exception.consecutive_failures_count, 1)
