"""Tests for the Tuya Message Service (real-time push) client."""

import asyncio
import base64
import enum
import hashlib
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _install_aiohttp_stub():
    # Other test modules may already have installed a minimal stub: extend it.
    aiohttp = sys.modules.get("aiohttp") or types.ModuleType("aiohttp")

    if not hasattr(aiohttp, "ClientError"):
        class ClientError(Exception):
            pass

        aiohttp.ClientError = ClientError

    class WSServerHandshakeError(aiohttp.ClientError):
        def __init__(self, status):
            super().__init__(f"handshake {status}")
            self.status = status

    class WSMsgType(enum.Enum):
        TEXT = 1
        ERROR = 2
        CLOSED = 3

    aiohttp.WSServerHandshakeError = WSServerHandshakeError
    aiohttp.WSMsgType = WSMsgType
    aiohttp.ClientSession = object
    sys.modules["aiohttp"] = aiohttp
    return aiohttp


def _load_push_module():
    package_name = "custom_components.tuya_smart_lock"
    root = Path(__file__).parents[1] / "custom_components" / "tuya_smart_lock"
    package = types.ModuleType(package_name)
    package.__path__ = [str(root)]
    sys.modules[package_name] = package

    for name in ("const", "push"):
        spec = importlib.util.spec_from_file_location(f"{package_name}.{name}", root / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{package_name}.push"]


aiohttp = _install_aiohttp_stub()
push = _load_push_module()

ACCESS_ID = "p3xxxxxxxxxxxxxxxxxx"
ACCESS_SECRET = "0123456789abcdef0123456789abcdef"
KEY = ACCESS_SECRET[8:24].encode()
NOW = 1_700_000_000.0


def encrypt_ecb(message):
    padder = padding.PKCS7(128).padder()
    padded = padder.update(json.dumps(message).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(KEY), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def encrypt_gcm(message):
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(KEY).encrypt(nonce, json.dumps(message).encode(), None)).decode()


def encrypt_gcm_mqtt_layout(message, t):
    nonce = os.urandom(12)
    body = AESGCM(KEY).encrypt(nonce, json.dumps(message).encode(), str(t).encode())
    return base64.b64encode(len(nonce).to_bytes(4, "big") + nonce + body).decode()


def status_report(device_id="lock1", t_ms=int(NOW * 1000), **values):
    """Decrypted body of a protocol 4 status report."""
    return {
        "dataId": "d1",
        "devId": device_id,
        "productKey": "pk",
        "status": [{"code": code, "value": value, "t": t_ms, "1": str(value)} for code, value in values.items()],
    }


def frame(message, message_id="m1", encrypt=encrypt_ecb, properties=None, protocol=4):
    envelope = {"data": encrypt(message), "protocol": protocol, "pv": "2.0", "sign": "x", "t": int(NOW * 1000)}
    result = {
        "messageId": message_id,
        "payload": base64.b64encode(json.dumps(envelope).encode()).decode(),
        "publishTime": "2023-11-14T22:13:20.000Z",
    }
    if properties is not None:
        result["properties"] = properties
    return json.dumps(result)


class FakeWebSocket:
    def __init__(self, frames=()):
        self.frames = list(frames)
        self.sent = []
        self.closed = False

    async def send_str(self, text):
        self.sent.append(json.loads(text))

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for text in self.frames:
            yield types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=text)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True


class FakeSession:
    """Each ws_connect call takes the next outcome: a FakeWebSocket or an exception."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.connects = []

    async def ws_connect(self, url, headers=None, heartbeat=None):
        self.connects.append({"url": url, "headers": headers, "heartbeat": heartbeat})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make_client(session=None):
    return push.TuyaPushClient(session or FakeSession([]), ACCESS_ID, ACCESS_SECRET, "eu", clock=lambda: NOW)


class HandshakeTests(unittest.TestCase):
    def test_password_matches_tuya_sdk_derivation(self):
        inner = hashlib.md5(ACCESS_SECRET.encode()).hexdigest()
        expected = hashlib.md5((ACCESS_ID + inner).encode()).hexdigest()[8:24]
        self.assertEqual(push.push_password(ACCESS_ID, ACCESS_SECRET), expected)
        self.assertEqual(len(expected), 16)

    def test_url_uses_default_subscription_of_the_project(self):
        self.assertEqual(
            push.push_url("eu", ACCESS_ID),
            f"wss://mqe.tuyaeu.com:8285/ws/v2/consumer/persistent/{ACCESS_ID}/out/event/"
            f"{ACCESS_ID}-sub?ackTimeoutMillis=3000&subscriptionType=Failover",
        )

    def test_every_api_region_has_a_push_host(self):
        const = sys.modules["custom_components.tuya_smart_lock.const"]
        self.assertEqual(set(const.PUSH_HOSTS), set(const.API_REGIONS))


class DecryptTests(unittest.TestCase):
    def test_ecb_default_encryption(self):
        message = status_report(lock_motor_state=True)
        self.assertEqual(push.decrypt_message(encrypt_ecb(message), ACCESS_SECRET), message)

    def test_gcm_encryption_with_or_without_hint(self):
        message = status_report(lock_motor_state=False)
        data = encrypt_gcm(message)
        self.assertEqual(push.decrypt_message(data, ACCESS_SECRET, gcm_first=True), message)
        self.assertEqual(push.decrypt_message(data, ACCESS_SECRET), message)

    def test_gcm_mqtt_layout_with_timestamp_aad(self):
        message = status_report(lock_motor_state=False)
        data = encrypt_gcm_mqtt_layout(message, 1234)
        self.assertEqual(push.decrypt_message(data, ACCESS_SECRET, aad=b"1234"), message)

    def test_wrong_secret_or_garbage_is_none(self):
        data = encrypt_ecb(status_report(lock_motor_state=True))
        self.assertIsNone(push.decrypt_message(data, "f" * 32))
        self.assertIsNone(push.decrypt_message("not base64!", ACCESS_SECRET))
        self.assertIsNone(push.decrypt_message(data, "short"))


class ParseTests(unittest.TestCase):
    def test_protocol_4_status_report(self):
        report = push.parse_device_report(status_report(t_ms=1_700_000_000_500, lock_motor_state=True))
        self.assertEqual(report.device_id, "lock1")
        self.assertEqual(report.values, {"lock_motor_state": True})
        self.assertEqual(report.times, {"lock_motor_state": 1_700_000_000.5})

    def test_iot_core_property_message(self):
        report = push.parse_device_report({
            "bizCode": "devicePropertyMessage",
            "bizData": {
                "dataId": "d",
                "devId": "lock1",
                "productId": "p",
                "properties": [{"code": "unlock_card", "dpId": 15, "time": 1_700_000_000_000, "value": 3}],
            },
            "ts": 1_700_000_000_000,
        })
        self.assertEqual(report.values, {"unlock_card": 3})
        self.assertEqual(report.times, {"unlock_card": 1_700_000_000.0})

    def test_legacy_data_wrapper(self):
        report = push.parse_device_report({
            "bizCode": "device",
            "eventType": "dp_report",
            "data": {"devId": "lock1", "status": [{"code": "unlock_password", "value": 2, "time": 1_700_000_000_000}]},
        })
        self.assertEqual(report.values, {"unlock_password": 2})

    def test_timestamps_in_seconds_are_accepted(self):
        report = push.parse_device_report(status_report(t_ms=1_700_000_000, lock_motor_state=True))
        self.assertEqual(report.times, {"lock_motor_state": 1_700_000_000.0})

    def test_other_messages_are_not_reports(self):
        self.assertIsNone(push.parse_device_report(
            {"devId": "lock1", "bizCode": "online", "bizData": {"time": 1_700_000_000_000}}
        ))
        self.assertIsNone(push.parse_device_report(
            {"bizCode": "deviceOnline", "bizData": {"devId": "lock1", "time": 1}}
        ))
        self.assertIsNone(push.parse_device_report({"devId": "lock1", "status": [{"code": "x"}]}))


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def handle(self, client, *frames):
        ws = FakeWebSocket()
        for text in frames:
            await client._async_handle_frame(ws, text)
        return ws

    async def test_report_reaches_listener_of_its_device_and_is_acknowledged(self):
        client = make_client()
        reports, others = [], []
        client.add_listener("lock1", reports.append)
        client.add_listener("lock2", others.append)

        ws = await self.handle(client, frame(status_report(lock_motor_state=True), message_id="abc"))

        self.assertEqual([r.values for r in reports], [{"lock_motor_state": True}])
        self.assertEqual(others, [])
        self.assertEqual(ws.sent, [{"messageId": "abc"}])

    async def test_gcm_property_hint(self):
        client = make_client()
        reports = []
        client.add_listener("lock1", reports.append)
        await self.handle(client, frame(status_report(unlock_app=1), encrypt=encrypt_gcm, properties={"em": "aes_gcm"}))
        self.assertEqual(len(reports), 1)

    async def test_other_devices_and_unreadable_messages_are_still_acknowledged(self):
        client = make_client()
        reports = []
        client.add_listener("lock1", reports.append)

        with self.assertLogs(push._LOGGER, level="WARNING") as logs:
            ws = await self.handle(
                client,
                frame(status_report(device_id="plug", switch_1=True), message_id="1"),
                frame(
                    status_report(lock_motor_state=True),
                    message_id="2",
                    encrypt=lambda m: encrypt_ecb(m)[:-8] + "AAAAAAA=",
                ),
                frame(status_report(lock_motor_state=True), message_id="3", encrypt=lambda m: "garbage"),
                json.dumps({"messageId": "4", "payload": "%%%"}),
            )

        self.assertEqual(reports, [])
        self.assertEqual([a["messageId"] for a in ws.sent], ["1", "2", "3", "4"])
        # The decryption problem is reported once, not for every message.
        self.assertEqual(len(logs.output), 1)
        self.assertIn("decrypt", logs.output[0])

    async def test_stale_backlog_is_ignored(self):
        client = make_client()
        reports = []
        client.add_listener("lock1", reports.append)
        old_ms = int((NOW - push.STALE_AFTER_SECONDS - 60) * 1000)

        ws = await self.handle(client, frame(status_report(t_ms=old_ms, unlock_fingerprint=1)))

        self.assertEqual(reports, [])
        self.assertEqual(len(ws.sent), 1)

    async def test_listener_error_does_not_break_dispatch(self):
        client = make_client()
        reports = []

        def broken(_report):
            raise RuntimeError("bug")

        client.add_listener("lock1", broken)
        client.add_listener("lock1", reports.append)
        with self.assertLogs(push._LOGGER, level="ERROR"):
            ws = await self.handle(client, frame(status_report(lock_motor_state=False)))
        self.assertEqual(len(reports), 1)
        self.assertEqual(len(ws.sent), 1)

    async def test_removed_listener_gets_nothing(self):
        client = make_client()
        reports = []
        remove = client.add_listener("lock1", reports.append)
        remove()
        remove()
        await self.handle(client, frame(status_report(lock_motor_state=False)))
        self.assertEqual(reports, [])
        self.assertEqual(client._listeners, {})


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def run_until(self, client, sleeps_wanted):
        """Run the reconnect loop, recording its sleeps, until enough have happened."""
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= sleeps_wanted:
                raise asyncio.CancelledError
            await asyncio.sleep(0)

        push._sleep = fake_sleep
        try:
            with self.assertRaises(asyncio.CancelledError):
                await client._async_run()
        finally:
            push._sleep = asyncio.sleep
        return sleeps

    async def test_connects_with_credentials_and_consumes_messages(self):
        ws = FakeWebSocket([frame(status_report(lock_motor_state=True), message_id="a")])
        session = FakeSession([ws])
        client = make_client(session)
        reports = []
        client.add_listener("lock1", reports.append)

        sleeps = await self.run_until(client, 1)

        connect = session.connects[0]
        self.assertEqual(connect["url"], push.push_url("eu", ACCESS_ID))
        self.assertEqual(connect["headers"], {
            "username": ACCESS_ID,
            "password": push.push_password(ACCESS_ID, ACCESS_SECRET),
        })
        self.assertEqual(connect["heartbeat"], push.HEARTBEAT_SECONDS)
        self.assertEqual(len(reports), 1)
        self.assertEqual(ws.sent, [{"messageId": "a"}])
        self.assertTrue(ws.closed)
        self.assertFalse(client.connected)
        # A connection that worked and closed is reopened quickly.
        self.assertEqual(sleeps, [push.RETRY_MIN])

    async def test_refused_handshake_warns_once_and_retries_rarely(self):
        session = FakeSession([aiohttp.WSServerHandshakeError(401), aiohttp.WSServerHandshakeError(401)])
        client = make_client(session)

        with self.assertLogs(push._LOGGER, level="DEBUG") as logs:
            sleeps = await self.run_until(client, 2)

        self.assertEqual(sleeps, [push.REFUSED_RETRY, push.REFUSED_RETRY])
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Message Service", warnings[0])

    async def test_network_errors_back_off_and_reset_after_success(self):
        session = FakeSession([
            aiohttp.ClientError("down"),
            TimeoutError(),
            OSError("unreachable"),
            FakeWebSocket(),
            aiohttp.ClientError("down"),
        ])
        client = make_client(session)

        with self.assertLogs(push._LOGGER, level="DEBUG") as logs:
            sleeps = await self.run_until(client, 5)

        self.assertEqual(sleeps, [5, 10, 20, 5, 5])
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        # One warning for the first outage, one for the outage after recovery.
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("Connected to the Tuya Message Service" in line for line in logs.output))

    async def test_start_and_stop(self):
        session = FakeSession([aiohttp.WSServerHandshakeError(401)])
        client = make_client(session)
        client.start(asyncio.get_running_loop().create_task)
        client.start(asyncio.get_running_loop().create_task)  # second start is ignored
        await asyncio.sleep(0)
        await client.async_stop()
        await client.async_stop()
        self.assertEqual(len(session.connects), 1)
        self.assertIsNone(client._task)


if __name__ == "__main__":
    unittest.main()
