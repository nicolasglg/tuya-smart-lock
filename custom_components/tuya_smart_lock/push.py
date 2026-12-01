"""Real-time device reports from the Tuya Message Service.

Cloud projects that enable the Message Service receive every datapoint their
linked devices report, through Apache Pulsar. This client uses Pulsar's
WebSocket API, so it needs nothing beyond aiohttp and cryptography, which
Home Assistant already ships.

The subscription is of the Failover type and Tuya's ``event`` topic is
partitioned: two consumers of the same Access ID would each receive only part
of the messages. One client is therefore shared by every lock configured with
the same Access ID.
"""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .const import PUSH_HOSTS

_LOGGER = logging.getLogger(__name__)

PUSH_PORT = 8285
PUSH_TOPIC = "event"
CONNECT_TIMEOUT = 30
HEARTBEAT_SECONDS = 30
# Reconnect delays in seconds. Network errors back off exponentially; a
# refused handshake (Message Service not enabled, wrong data center) is a
# configuration matter and is retried rarely.
RETRY_MIN = 5
RETRY_MAX = 300
REFUSED_RETRY = 1800
_REFUSED_STATUSES = {401, 403, 404}
# Reports older than this are a backlog delivered after a reconnect. The
# cloud read done at startup already covers them.
STALE_AFTER_SECONDS = 300

_GCM_NONCE_LENGTH = 12
_GCM_TAG_LENGTH = 16

Listener = Callable[["DeviceReport"], None]

# Indirection so tests can drive the reconnect loop without real delays.
_sleep = asyncio.sleep


@dataclass(frozen=True)
class DeviceReport:
    """Datapoints one device reported: values by code, report times in seconds."""

    device_id: str
    values: dict
    times: dict


def push_url(region: str, access_id: str) -> str:
    """WebSocket URL of the project's default Message Service subscription."""
    return (
        f"wss://{PUSH_HOSTS[region]}:{PUSH_PORT}/ws/v2/consumer/persistent/"
        f"{access_id}/out/{PUSH_TOPIC}/{access_id}-sub"
        "?ackTimeoutMillis=3000&subscriptionType=Failover"
    )


def _md5_hex(value: str) -> str:
    return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()


def push_password(access_id: str, access_secret: str) -> str:
    """Password Tuya expects on the WebSocket handshake."""
    return _md5_hex(access_id + _md5_hex(access_secret))[8:24]


def _as_json_object(raw: bytes) -> dict | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _decrypt_ecb(raw: bytes, key: bytes) -> dict | None:
    if not raw or len(raw) % 16:
        return None
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = decryptor.update(raw) + decryptor.finalize()
    pad = plain[-1]
    if not 1 <= pad <= 16:
        return None
    return _as_json_object(plain[:-pad])


def _decrypt_gcm(raw: bytes, key: bytes, aad: bytes | None) -> dict | None:
    """Try the AES-GCM layouts Tuya uses; the tag rejects a wrong guess."""
    layouts = [(raw[:_GCM_NONCE_LENGTH], raw[_GCM_NONCE_LENGTH:], None)]
    # Layout of Tuya's MQTT hub: nonce length on 4 bytes, nonce, ciphertext and
    # tag, authenticated with the message timestamp.
    if len(raw) > 4:
        nonce_length = int.from_bytes(raw[:4], "big")
        if 8 <= nonce_length <= 64 and len(raw) > 4 + nonce_length + _GCM_TAG_LENGTH:
            nonce = raw[4 : 4 + nonce_length]
            body = raw[4 + nonce_length :]
            layouts += [(nonce, body, aad), (nonce, body, None)]

    cipher = AESGCM(key)
    for nonce, body, associated in layouts:
        if len(body) <= _GCM_TAG_LENGTH:
            continue
        try:
            plain = cipher.decrypt(nonce, body, associated)
        except (InvalidTag, ValueError):
            continue
        return _as_json_object(plain)
    return None


def decrypt_message(
    data: str,
    access_secret: str,
    *,
    gcm_first: bool = False,
    aad: bytes | None = None,
) -> dict | None:
    """Decrypt a message's ``data`` field, or None when it cannot be read.

    The key is the middle 16 characters of the Access Secret. Tuya encrypts
    with AES-ECB unless the project switched its Message Service to AES-GCM.
    """
    try:
        raw = base64.b64decode(data)
        key = access_secret[8:24].encode()
        attempts = (
            (lambda: _decrypt_gcm(raw, key, aad), lambda: _decrypt_ecb(raw, key))
            if gcm_first
            else (lambda: _decrypt_ecb(raw, key), lambda: _decrypt_gcm(raw, key, aad))
        )
        for attempt in attempts:
            message = attempt()
            if message is not None:
                return message
    except (binascii.Error, TypeError, ValueError):
        pass
    return None


def _timestamp_seconds(value) -> float | None:
    """Tuya timestamps are 13-digit milliseconds; accept seconds as well."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return value / 1000 if value > 1e11 else float(value)


def parse_device_report(message: dict) -> DeviceReport | None:
    """Return the datapoints in a device report, or None for other messages.

    Handles the legacy status report (protocol 4: ``devId`` and ``status``),
    IoT Core property messages (``bizCode`` devicePropertyMessage, with
    ``bizData.properties``) and the older ``data`` wrapper.
    """
    for candidate in (message, message.get("bizData"), message.get("data")):
        if not isinstance(candidate, dict):
            continue
        device_id = candidate.get("devId")
        items = candidate.get("status")
        if items is None:
            items = candidate.get("properties")
        if isinstance(device_id, str) and isinstance(items, list):
            break
    else:
        return None

    values: dict = {}
    times: dict = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("code"), str) or "value" not in item:
            continue
        values[item["code"]] = item["value"]
        reported_at = _timestamp_seconds(item.get("t", item.get("time")))
        if reported_at is not None:
            times[item["code"]] = reported_at

    if not values:
        return None
    return DeviceReport(device_id=device_id, values=values, times=times)


class TuyaPushClient:
    """Holds one Message Service connection and dispatches reports per device."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_id: str,
        access_secret: str,
        region: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._session = session
        self._access_id = access_id
        self._access_secret = access_secret
        self._host = PUSH_HOSTS[region]
        self._url = push_url(region, access_id)
        self._clock = clock
        self._listeners: dict[str, list[Listener]] = {}
        self._task: asyncio.Task | None = None
        self._problem_logged = False
        self._decrypt_warning_logged = False
        self.connected = False

    def add_listener(self, device_id: str, listener: Listener) -> Callable[[], None]:
        """Call ``listener`` with each report of ``device_id``; return a remover."""
        self._listeners.setdefault(device_id, []).append(listener)

        def remove() -> None:
            listeners = self._listeners.get(device_id, [])
            if listener in listeners:
                listeners.remove(listener)
            if not listeners:
                self._listeners.pop(device_id, None)

        return remove

    def start(self, create_task: Callable[[Coroutine], asyncio.Task]) -> None:
        """Start the connection loop with the given task factory."""
        if self._task is None:
            self._task = create_task(self._async_run())

    async def async_stop(self) -> None:
        """Stop the connection loop and close the connection."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _async_run(self) -> None:
        backoff = RETRY_MIN
        while True:
            was_connected = False
            try:
                was_connected = await self._async_consume()
                wait = RETRY_MIN
            except aiohttp.WSServerHandshakeError as err:
                if err.status in _REFUSED_STATUSES:
                    self._log_problem(
                        "Tuya Message Service refused the connection (HTTP %s). Real-time "
                        "lock updates stay off until it is enabled for this cloud project "
                        "on iot.tuya.com, in the same data center as the API region. "
                        "Lock control is not affected",
                        err.status,
                    )
                    wait = REFUSED_RETRY
                else:
                    self._log_problem("Tuya Message Service handshake failed (HTTP %s); retrying", err.status)
                    wait = backoff
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                self._log_problem(
                    "Could not connect to the Tuya Message Service at %s (%s); retrying",
                    self._host,
                    type(err).__name__,
                )
                wait = backoff
            except Exception:  # noqa: BLE001 - keep real-time updates alive after a bug
                _LOGGER.exception("Unexpected error in the Tuya Message Service connection")
                wait = backoff

            backoff = RETRY_MIN if was_connected else min(backoff * 2, RETRY_MAX)
            await _sleep(wait)

    def _log_problem(self, message: str, *args) -> None:
        """Warn once per outage, then keep further attempts at debug level."""
        if self._problem_logged:
            _LOGGER.debug(message, *args)
        else:
            self._problem_logged = True
            _LOGGER.warning(message, *args)

    async def _async_consume(self) -> bool:
        """Hold one connection until it closes; raise when it cannot be opened."""
        headers = {
            "username": self._access_id,
            "password": push_password(self._access_id, self._access_secret),
        }
        async with asyncio.timeout(CONNECT_TIMEOUT):
            ws = await self._session.ws_connect(self._url, headers=headers, heartbeat=HEARTBEAT_SECONDS)

        async with ws:
            self.connected = True
            if self._problem_logged:
                _LOGGER.info("Connected to the Tuya Message Service at %s", self._host)
            else:
                _LOGGER.debug("Connected to the Tuya Message Service at %s", self._host)
            self._problem_logged = False
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._async_handle_frame(ws, msg.data)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        break
            except (aiohttp.ClientError, ConnectionError) as err:
                _LOGGER.debug("Tuya Message Service connection lost: %s", type(err).__name__)
            finally:
                self.connected = False
        _LOGGER.debug("Tuya Message Service connection closed; reconnecting")
        return True

    async def _async_handle_frame(self, ws, text: str) -> None:
        """Dispatch one Pulsar frame, then acknowledge it so it is not redelivered."""
        try:
            frame = json.loads(text)
        except ValueError:
            _LOGGER.debug("Ignoring a Message Service frame that is not JSON")
            return
        if not isinstance(frame, dict):
            return

        try:
            self._dispatch(frame)
        finally:
            message_id = frame.get("messageId")
            if message_id is not None:
                await ws.send_str(json.dumps({"messageId": message_id}))

    def _dispatch(self, frame: dict) -> None:
        try:
            envelope = json.loads(base64.b64decode(frame.get("payload") or ""))
        except (binascii.Error, TypeError, ValueError):
            _LOGGER.debug("Ignoring a Message Service frame without a readable payload")
            return
        if not isinstance(envelope, dict):
            return

        data = envelope.get("data", envelope.get("encryptPayload"))
        if not isinstance(data, str):
            return
        properties = frame.get("properties")
        encryption = properties.get("em") if isinstance(properties, dict) else None
        message = decrypt_message(
            data,
            self._access_secret,
            gcm_first=str(encryption or "").lower() in {"aes_gcm", "gcm"},
            aad=str(envelope.get("t", "")).encode(),
        )
        if message is None:
            if not self._decrypt_warning_logged:
                self._decrypt_warning_logged = True
                _LOGGER.warning(
                    "Could not decrypt a Tuya Message Service message (encryption %s). If "
                    "you changed the message encryption of the cloud project, set it back "
                    "to the default (AES-ECB)",
                    encryption or "not stated",
                )
            return

        report = parse_device_report(message)
        if report is None:
            _LOGGER.debug(
                "Ignoring Message Service message (protocol %s, %s)",
                envelope.get("protocol"),
                message.get("bizCode", "no bizCode"),
            )
            return

        listeners = self._listeners.get(report.device_id)
        if not listeners:
            return

        reported_at = max(report.times.values(), default=None)
        if reported_at is None:
            reported_at = _timestamp_seconds(envelope.get("t"))
        if reported_at is not None and self._clock() - reported_at > STALE_AFTER_SECONDS:
            _LOGGER.debug("Ignoring stale report from %s: %s", report.device_id, report.values)
            return

        _LOGGER.debug("Report from %s: %s", report.device_id, report.values)
        for listener in list(listeners):
            try:
                listener(report)
            except Exception:  # noqa: BLE001 - one bad listener must not drop the connection
                _LOGGER.exception("Error handling a report from %s", report.device_id)
