"""Authenticated appliance commands and SignalR notifications."""

import asyncio
import base64
import json
import logging
import math
import random
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn
from urllib.parse import quote

import aiohttp
from yarl import URL

from .app_config import APP_HEADERS, AUTH_HEADERS
from .auth import CLIENT_ID, SCOPES, TOKEN_URL, InvalidAuth
from .const import (
    FAULT_SEVERITIES,
    MAX_RECONNECT_DELAY,
    RECONNECT_DELAY,
    STATE_KEYS,
    WRITABLE_BOOLEAN_KEYS,
    WRITABLE_INTEGER_KEYS,
)
from .controls import is_hood

API_BASE = "https://prod.iot.subzero.com"
SEPARATOR = "\x1e"
PING_INTERVAL = 15
# Seconds before trying a full live-update service again, randomized up to double.
CONNECTION_LIMIT_RETRY = 120
# Match the Owner's App 4.7.1 keep-alive for appliance update channels.
CHANNEL_REOPEN_INTERVAL = 29 * 60
# Seconds after renewing the sign-in during which a refused request doesn't renew it again.
REFUSED_RENEWAL_INTERVAL = 60

_LOGGER = logging.getLogger(__name__)


class ApiError(Exception):
    """The cloud service or appliance could not complete a request."""

    def __init__(self, message, status: int | None = None):
        super().__init__(message)
        self.status = status


class ApplianceOffline(ApiError):
    """Sub-Zero could not reach this appliance."""

    def __init__(self, *, status_received: bool = False):
        super().__init__("Sub-Zero reports that the appliance is offline (HTTP 404).", status=404)
        # A concurrent read can keep readings available, but cannot open a channel.
        self.status_received = status_received


class RateLimited(ApiError):
    """Wait before making another request to the service."""

    def __init__(self, retry_after: float, message: str = "Sub-Zero temporarily limited requests."):
        self.retry_after = max(1, retry_after)
        super().__init__(message)


class ConnectionLimitReached(RateLimited):
    """Sub-Zero's live-update service is full until another client disconnects."""

    def __init__(self, retry_after: float):
        super().__init__(retry_after, "Sub-Zero's live-update service has no free connections.")


@dataclass(frozen=True)
class Appliance:
    id: str
    name: str
    temperature_unit: str | None
    is_hood: bool = False


@dataclass(frozen=True)
class StateUpdate:
    properties: dict
    full: bool
    order: tuple[datetime, int] | None = None


@dataclass(frozen=True)
class ApplianceFault:
    code: str | None
    severity: int
    active: bool
    created: str
    description: str | None


def fault_record(fault: ApplianceFault) -> dict:
    record = {}
    if fault.code is not None:
        record["code"] = fault.code
    record["severity"] = FAULT_SEVERITIES.get(fault.severity, "unknown")
    if fault.description is not None:
        record["description"] = fault.description
    record["created"] = fault.created
    return record


@dataclass(frozen=True)
class ChannelOpened:
    """The appliance accepted its update channel."""


def _token_claims(token: str) -> dict:
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    if not isinstance(claims, dict):
        raise ValueError
    return claims


def sign_in_time(tokens: dict) -> datetime | None:
    """The original sign-in time, independent of subsequent token renewals."""
    identity = tokens.get("id_token")
    if not isinstance(identity, str):
        return None
    try:
        timestamp = _token_claims(identity).get("auth_time")
        if type(timestamp) is int and timestamp > 0:
            return datetime.fromtimestamp(timestamp, UTC)
    except IndexError, ValueError, OverflowError, OSError:
        pass
    return None


def token_state(tokens: dict, previous: dict | None = None) -> dict:
    previous = previous or {}
    try:
        access = tokens["access_token"]
        if not isinstance(access, str) or not access:
            raise ValueError
        identity = tokens.get("id_token")
        if identity is not None and (not isinstance(identity, str) or not identity):
            raise ValueError
        bearer = identity or access
        claims = _token_claims(bearer)
        user_id = claims.get("mergedId") or claims["sub"]
        refresh = tokens.get("refresh_token") or previous["refresh_token"]
        expires_at = float(tokens.get("expires_at") or claims["exp"])
        if (
            not isinstance(user_id, str)
            or not user_id
            or not isinstance(refresh, str)
            or not refresh
            or not math.isfinite(expires_at)
        ):
            raise ValueError
    except KeyError, ValueError, IndexError, TypeError:
        raise InvalidAuth("Sub-Zero returned incomplete login tokens.") from None
    if user_id != user_id.lower():
        _LOGGER.debug("Normalizing account ID casing for cloud notifications")
    state = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires_at,
        "user_id": user_id.lower(),
        "api_user_id": user_id,
        # Every form of the account id the token carries; a pushed frame may name either.
        "account_ids": sorted(
            value.lower()
            for value in {claims.get("mergedId"), claims.get("sub")}
            if isinstance(value, str) and value
        ),
    }
    if identity is not None:
        state["id_token"] = identity
    return state


def _is_signalr_endpoint(url: str | URL) -> bool:
    endpoint = URL(url)
    label, _, domain = (endpoint.raw_host or "").partition(".")
    return (
        endpoint.scheme == "https"
        and endpoint.port == 443
        and endpoint.user is None
        and endpoint.password is None
        and bool(label)
        and domain == "service.signalr.net"
    )


def retry_delay(value: str | None) -> float:
    if value:
        try:
            delay = float(value)
            return max(1, delay) if math.isfinite(delay) else 600
        except ValueError:
            try:
                return max(1, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
            except TypeError, ValueError, OverflowError:
                pass
    return 600


INVALID_RESPONSE = "Sub-Zero returned an invalid API response."


def _object(value, expected=dict, message="Sub-Zero sent an invalid notification.") -> dict | list:
    layers = 0
    while isinstance(value, str):
        try:
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                decoded = json.loads(f'"{value}"')
                if decoded == value:
                    raise ValueError from None
                value = decoded
        except ValueError, RecursionError:
            raise ApiError(message) from None
        layers += 1
    if not isinstance(value, expected):
        raise ApiError(message)
    if layers > 1:
        _LOGGER.debug("Decoded %d JSON string layers", layers)
    return value


def _parse_fault(item) -> ApplianceFault | None:
    if not isinstance(item, dict):
        return None
    created = item.get("createdTime")
    if not isinstance(created, str):
        return None
    try:
        datetime.fromisoformat(created)
    except ValueError:
        return None
    severity = item.get("corporateSeverity", 1)
    if type(severity) is not int:
        severity = 1
    active = item.get("active")
    if isinstance(active, str):
        active = active == "true"
    else:
        active = active is True
    code = item.get("fault")
    description = item.get("description")
    return ApplianceFault(
        code if isinstance(code, str) else None,
        severity,
        active,
        created,
        description if isinstance(description, str) else None,
    )


def _rejected(response: dict) -> bool:
    """Whether an appliance command result carries a non-zero status."""
    for depth in range(3):
        status = response.get("status")
        if status is not None and (type(status) is not int or status != 0):
            return True
        if depth == 2 or response.get("pload") is None:
            break
        response = _object(response["pload"], message=INVALID_RESPONSE)
    return False


def _check_control_response(response: dict, message: str) -> None:
    if _rejected(response):
        raise ApiError(message)
    response = _object(response.get("resp", response), message=INVALID_RESPONSE)
    if _rejected(response):
        raise ApiError(message)
    for _ in range(2):
        if "status" in response or response.get("pload") is None:
            break
        response = _object(response["pload"], message=INVALID_RESPONSE)
    if response and "status" not in response:
        raise ApiError(message)


def validate_ice_delay(duration: int, start_offset: int, recurring: bool) -> None:
    if (
        type(duration) is not int
        or duration not in range(0, 43201, 3600)
        or type(start_offset) is not int
        or not 0 <= start_offset < 86400
        or type(recurring) is not bool
    ):
        raise ValueError("Enter a delay of 1 to 12 hours within the next day.")


def notification_records(properties: dict) -> list[dict]:
    records = [properties] if "notif_seq" in properties else properties.get("notifs")
    if not isinstance(records, list):
        return []
    return [
        {key: record[key] for key in ("notif_seq", "notif_type", "timestamp")}
        for record in records
        if isinstance(record, dict)
        and type(record.get("notif_seq")) is int
        and type(record.get("notif_type")) is int
        and isinstance(record.get("timestamp"), str)
    ]


def parse_notification(
    event: dict, account_ids: str | Collection[str], device_ids: list[str]
) -> tuple[str, StateUpdate | None] | None:
    """Read state from response, property-change, or root payloads.

    A legacy two-argument frame names the account it is for, in whichever form of
    the account id the service chose.
    """
    if event.get("type") != 1 or event.get("target") != "ConnectedApplianceMessage":
        return None
    arguments = event.get("arguments", [])
    if not isinstance(arguments, list):
        raise ApiError("Sub-Zero sent invalid notification arguments.")
    if len(arguments) == 2:
        accepted = {account_ids} if isinstance(account_ids, str) else set(account_ids)
        if not isinstance(arguments[0], str) or arguments[0].lower() not in {
            account_id.lower() for account_id in accepted
        }:
            _LOGGER.debug("Ignoring a notification addressed to another account")
            return None
        envelope = _object(arguments[1])
    elif len(arguments) == 1:
        envelope = _object(arguments[0])
    else:
        return None
    device_id = envelope.get("DeviceId")
    if not isinstance(device_id, str) or not device_id:
        raise ApiError("Sub-Zero sent a notification without an appliance.")
    if device_id not in device_ids:
        _LOGGER.debug("Ignoring a notification for an unselected appliance")
        return None
    payload = _object(envelope.get("Payload"))
    if "api.async_channel" not in payload:
        return None
    message = _object(payload["api.async_channel"])
    if message.get("device_id", device_id) != device_id:
        _LOGGER.debug("Ignoring a notification with conflicting appliance IDs")
        return None
    properties = _object(message.get("pload"))
    message_type = message.get("type")
    timestamp = properties.get("timestamp")
    timestamp_type = type(timestamp).__name__
    if isinstance(timestamp, str):
        try:
            timestamp = datetime.fromisoformat(timestamp)
        except ValueError:
            timestamp = None
    elif type(timestamp) not in (int, float) or (
        type(timestamp) is float and not math.isfinite(timestamp)
    ):
        timestamp = None
    sequence = properties.get("seq")
    _LOGGER.debug(
        "Appliance %d notification: type=%s, payload keys=%s, "
        "timestamp=%s (%s), seq=%s (%s), arguments=%d",
        device_ids.index(device_id) + 1,
        message_type if isinstance(message_type, int) else "unknown",
        sorted(properties),
        timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
        timestamp_type,
        sequence if type(sequence) is int else None,
        type(sequence).__name__,
        len(arguments),
    )
    wrapper = "root"
    for key in ("resp", "props"):
        if properties.get(key) is not None:
            properties = _object(properties[key])
            wrapper = key
            break
    _LOGGER.debug(
        "Appliance %d notification: wrapper=%s, state keys=%s",
        device_ids.index(device_id) + 1,
        wrapper,
        sorted(properties),
    )
    if "notif_seq" in properties:
        records = notification_records(properties)
        properties = {
            key: value
            for key, value in properties.items()
            if key not in {"notif_seq", "notif_type", "timestamp"}
        }
        properties["notifs"] = records
    if not properties or (wrapper == "root" and properties.keys().isdisjoint(STATE_KEYS)):
        return device_id, None
    model = properties.get("appliance_model")
    full = wrapper != "props" and isinstance(model, str) and bool(model)
    # Only compare unambiguous instants. Numeric timestamps have no known unit.
    order = None
    if (
        not full
        and isinstance(timestamp, datetime)
        and timestamp.tzinfo is not None
        and 1 < timestamp.year < 9999
        and type(sequence) is int
    ):
        order = timestamp, sequence
    return device_id, StateUpdate(properties, full=full, order=order)


type _Connection = tuple[AsyncExitStack, aiohttp.ClientWebSocketResponse, str]


def _failure(error: ApiError | InvalidAuth) -> dict:
    failure: dict = {
        "time": datetime.now(UTC).isoformat(),
        "error": type(error).__name__,
        "message": str(error),
    }
    if isinstance(error, ApiError) and error.status is not None:
        failure["http_status"] = error.status
    return failure


def _transport_error(error: aiohttp.ClientError | TimeoutError) -> ApiError:
    status = error.status if isinstance(error, aiohttp.WSServerHandshakeError) else None
    _LOGGER.debug(
        "Notification transport failed: exception=%s status=%s", type(error).__name__, status
    )
    return ApiError("Could not maintain Sub-Zero's notification connection.", status=status)


def _log_notification_frame(
    websocket: aiohttp.ClientWebSocketResponse, message: aiohttp.WSMessage, phase: str
) -> None:
    error = message.data if message.type == aiohttp.WSMsgType.ERROR else websocket.exception()
    reason = (
        message.extra[:256]
        if message.type == aiohttp.WSMsgType.CLOSE and isinstance(message.extra, str)
        else None
    )
    _LOGGER.debug(
        "Notification %s: frame_type=%s close_code=%s reason=%r exception=%s",
        phase,
        message.type.name,
        websocket.close_code,
        reason,
        type(error).__name__ if error is not None else None,
    )


async def _decode_command_response(response: aiohttp.ClientResponse) -> dict | None:
    """Recognize appliance replies, including offline errors and HTTP 500 acknowledgments."""
    body = (await response.text(errors="replace")).strip()
    if response.status < 300 and body in ("", "OK", '"OK"'):
        return {}
    try:
        result = _object(body, message=INVALID_RESPONSE)
        if response.status == 404:
            # Both the detail and the message inside it are JSON strings.
            result = _object(_object(result.get("detail")).get("Message"))
    except ApiError:
        result = None
    if response.status == 404 and result and result.get("errorCode") == 404103:
        raise ApplianceOffline()
    if (
        response.status == 500
        and isinstance(result, dict)
        and result.get("Message", result.get("message")) == "OK"
    ):
        return {}
    if response.status < 300:
        return _object(result, message=INVALID_RESPONSE)
    return None


async def _decode_json_response(
    response: aiohttp.ClientResponse, *, list_response: bool, any_response: bool
) -> Any:
    if any_response:
        # Alert endpoints return an ID, a boolean, a list, or no body.
        body = (await response.text(errors="replace")).strip()
        try:
            return json.loads(body) if body else None
        except ValueError:
            raise ApiError(INVALID_RESPONSE) from None
    try:
        payload = await response.json(content_type=None)
        if list_response:
            return _object(payload, expected=(dict, list), message=INVALID_RESPONSE)
        if isinstance(payload, list):
            raise ApiError(INVALID_RESPONSE)
        return _object(payload, message=INVALID_RESPONSE)
    except ValueError:
        raise ApiError(INVALID_RESPONSE) from None


@dataclass
class _PendingChannel:
    """Open schedule in event loop time, with a backoff in seconds."""

    at: float
    backoff: float
    limited_until: float = 0
    push_after: float = 0
    # Updates already arrive, from an earlier connection's open or one whose reply was lost.
    delivering: bool = False


class _SignalRWatch:
    """Manage channel opens, periodic reopens, heartbeats, and SignalR framing."""

    def __init__(
        self,
        client: SubZeroClient,
        websocket: aiohttp.ClientWebSocketResponse,
        device_ids: list[str],
        pending: str,
    ) -> None:
        self._client = client
        self._websocket = websocket
        self._device_ids = device_ids
        self._pending = pending
        self._channel_events: deque[tuple[str, ApiError | ChannelOpened, int]] = deque()
        self._channel_ready = asyncio.Event()
        self._status_reads = dict.fromkeys(device_ids, 0)
        self._pending_channels = {
            device_id: _PendingChannel(0, RECONNECT_DELAY) for device_id in device_ids
        }
        self._schedule_changed = asyncio.Event()

    def _report_channel(self, device_id: str, event: ApiError | ChannelOpened, reads: int) -> None:
        self._channel_events.append((device_id, event, reads))
        self._channel_ready.set()

    def retry_channel(self, device_id: str, *, failure: ApiError | None = None) -> None:
        """Schedule a retry after an offline report or a failed open."""
        pending = self._pending_channels.get(device_id)
        if pending and failure is None:
            # A read or control detected the outage while an open was already pending.
            return
        now = asyncio.get_running_loop().time()
        retry_after = failure.retry_after if isinstance(failure, RateLimited) else 0
        backoff = pending.backoff if pending else RECONNECT_DELAY
        # Allow a prompt first attempt. After that, a backlog of delayed messages
        # must not turn a failed open into a burst of requests.
        retrying_offline = pending is not None and device_id in self._client._offline
        self._pending_channels[device_id] = _PendingChannel(
            at=now + max(backoff, retry_after) + random.uniform(0, 5),
            backoff=min(backoff * 2, MAX_RECONNECT_DELAY),
            limited_until=now + retry_after,
            push_after=now + RECONNECT_DELAY if retrying_offline else now,
            delivering=pending is not None
            and pending.delivering
            and not isinstance(failure, ApplianceOffline),
        )
        self._schedule_changed.set()

    def _prompt_open(self, device_id: str, *, from_push: bool) -> None:
        if not (pending := self._pending_channels.get(device_id)):
            return
        at = pending.limited_until
        if from_push:
            at = max(at, pending.push_after)
        else:
            # A successful status request shows the appliance is reachable again.
            pending.backoff = RECONNECT_DELAY
        if at < pending.at:
            pending.at = at
            self._schedule_changed.set()

    def status_received(self, device_id: str) -> None:
        """A status read can find an appliance back online before its next retry."""
        self._status_reads[device_id] += 1
        if device_id in self._client._offline:
            self._prompt_open(device_id, from_push=False)

    def _retry_failed_open(self, device_id: str, error: ApiError, reads: int) -> None:
        self.retry_channel(device_id, failure=error)
        if isinstance(error, ApplianceOffline):
            self._client._offline.add(device_id)
            if self._status_reads[device_id] != reads:
                # A read completed before the failure, so it couldn't wake this retry.
                self._prompt_open(device_id, from_push=False)
        self._report_channel(device_id, error, reads)

    async def _open_channels(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            for index, device_id in enumerate(self._device_ids, 1):
                pending = self._pending_channels.get(device_id)
                if pending is None or pending.at > loop.time():
                    continue
                _LOGGER.debug("Opening update channel for appliance %d", index)
                reads = self._status_reads[device_id]
                try:
                    await self._client.open_channel(device_id)
                except InvalidAuth as error:
                    self._client._channel_failed(device_id, error, reopen=False)
                    raise
                except ApiError as error:
                    self._client._channel_failed(device_id, error, reopen=False)
                    if pending.delivering and not isinstance(error, ApplianceOffline):
                        # The appliance's updates still arrive, so only the open is retried.
                        self.retry_channel(device_id, failure=error)
                    else:
                        self._retry_failed_open(device_id, error, reads)
                else:
                    _LOGGER.debug("Update channel accepted for appliance %d", index)
                    self._client._offline.discard(device_id)
                    self._report_channel(device_id, ChannelOpened(), reads)
                    self._pending_channels.pop(device_id, None)

            self._schedule_changed.clear()
            deadline = min((p.at for p in self._pending_channels.values()), default=None)
            try:
                async with asyncio.timeout_at(deadline):
                    await self._schedule_changed.wait()
            except TimeoutError:
                pass

    async def _reopen_channels(self) -> None:
        delay = CHANNEL_REOPEN_INTERVAL
        # Appliance messages received when the last accepted reopen started, and how
        # many accepted reopens in a row the connection has left unanswered.
        reopened_at: int | None = None
        unanswered = 0
        while True:
            await asyncio.sleep(delay)
            delay = CHANNEL_REOPEN_INTERVAL
            received = self._client.notification_stats["received"]
            unanswered = unanswered + 1 if received == reopened_at else 0
            if unanswered >= 2:
                raise ApiError("Sub-Zero's notification connection stopped delivering updates.")
            reopened_at = None
            for index, device_id in enumerate(self._device_ids, 1):
                if device_id in self._pending_channels:
                    continue
                _LOGGER.debug("Reopening update channel for appliance %d", index)
                reads = self._status_reads[device_id]
                try:
                    await self._client.open_channel(device_id)
                except InvalidAuth as error:
                    self._client._channel_failed(device_id, error, reopen=True)
                    raise
                except RateLimited as error:
                    self._client._channel_failed(device_id, error, reopen=True)
                    delay = max(delay, error.retry_after)
                    _LOGGER.debug("Update channel reopen deferred: %s", error)
                    break
                except ApiError as error:
                    self._client._channel_failed(device_id, error, reopen=True)
                    if (
                        isinstance(error, ApplianceOffline)
                        and device_id not in self._pending_channels
                    ):
                        self._retry_failed_open(device_id, error, reads)
                    _LOGGER.debug(
                        "Could not reopen update channel for appliance %d: %s",
                        index,
                        error,
                    )
                else:
                    _LOGGER.debug("Update channel reopen accepted for appliance %d", index)
                    reopened_at = received

    def _parse_frame(self, frame: str) -> tuple[str, StateUpdate] | None:
        try:
            event = _object(frame)
        except ApiError as error:
            self._client.notification_stats["invalid"] += 1
            _LOGGER.debug("Skipping invalid notification frame: %s", error)
            return None
        if event.get("type") == 7:
            error = event.get("error")
            reconnect = event.get("allowReconnect")
            _LOGGER.debug(
                "SignalR closed notification connection: error=%r allowReconnect=%s",
                error[:256] if isinstance(error, str) else None,
                reconnect if isinstance(reconnect, bool) else None,
            )
            raise ApiError("Sub-Zero closed the notification connection.")
        if event.get("type") != 1 or event.get("target") != "ConnectedApplianceMessage":
            return None
        self._client.notification_stats["received"] += 1
        self._client.notification_stats["last_received"] = datetime.now(UTC).isoformat()
        try:
            parsed = parse_notification(event, self._client.tokens["account_ids"], self._device_ids)
        except ApiError as error:
            self._client.notification_stats["invalid"] += 1
            _LOGGER.debug("Skipping invalid appliance notification: %s", error)
            return None
        if parsed is not None:
            self._client.last_messages[parsed[0]] = datetime.now(UTC).isoformat()
        if parsed is None or parsed[1] is None:
            self._client.notification_stats["ignored"] += 1
            return None
        device_id, update = parsed
        if not update.properties.keys().isdisjoint(STATE_KEYS):
            if device_id in self._client._offline:
                self._prompt_open(device_id, from_push=True)
            elif pending := self._pending_channels.get(device_id):
                # The update can come from an earlier connection's open, so this one still goes out.
                pending.delivering = True
        return device_id, update

    def _drain_channel_events(self) -> Iterator[tuple[str, ApiError | ChannelOpened]]:
        while self._channel_events:
            device_id, event, reads = self._channel_events.popleft()
            if isinstance(event, ApplianceOffline) and self._status_reads[device_id] != reads:
                event = ApplianceOffline(status_received=True)
            yield device_id, event

    def _drain_frames(self) -> Iterator[tuple[str, StateUpdate]]:
        while SEPARATOR in self._pending:
            frame, self._pending = self._pending.split(SEPARATOR, 1)
            if not frame:
                continue
            if (parsed := self._parse_frame(frame)) is not None:
                yield parsed

    async def run(self) -> AsyncIterator[tuple[str, StateUpdate | ApiError | ChannelOpened]]:
        opening = asyncio.create_task(self._open_channels())
        reopening = asyncio.create_task(self._reopen_channels())
        receiving = asyncio.create_task(self._websocket.receive())
        channel = asyncio.create_task(self._channel_ready.wait())
        tasks = {opening, reopening, receiving, channel}
        try:
            next_ping = time.monotonic() + PING_INTERVAL
            last_received = time.monotonic()
            while True:
                # Report every queued result before the frames that follow it.
                for result in self._drain_channel_events():
                    yield result
                for item in self._drain_frames():
                    yield item
                now = time.monotonic()
                if now - last_received > 60:
                    raise ApiError("Sub-Zero's notification connection stopped responding.")
                if now >= next_ping:
                    await self._websocket.send_str('{"type":6}' + SEPARATOR)
                    next_ping = now + PING_INTERVAL
                await asyncio.wait(
                    tasks,
                    timeout=max(0.1, next_ping - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if opening.done():
                    opening.result()
                if reopening.done():
                    reopening.result()
                if channel.done():
                    tasks.remove(channel)
                    self._channel_ready.clear()
                    channel = asyncio.create_task(self._channel_ready.wait())
                    tasks.add(channel)
                if not receiving.done():
                    continue
                message = receiving.result()
                if message.type != aiohttp.WSMsgType.TEXT:
                    _log_notification_frame(self._websocket, message, "disconnected")
                    raise ApiError("Sub-Zero's notification connection disconnected.")
                tasks.remove(receiving)
                receiving = asyncio.create_task(self._websocket.receive())
                tasks.add(receiving)
                last_received = time.monotonic()
                self._client.notification_stats["last_frame_received"] = datetime.now(
                    UTC
                ).isoformat()
                self._pending += message.data
                if len(self._pending) > 262144:
                    raise ApiError("Sub-Zero sent an oversized notification.")
        except Exception:
            # The client already applied these results. The coordinator needs them
            # too, since both remember offline appliances across reconnects.
            for result in self._drain_channel_events():
                yield result
            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class SubZeroClient:
    """One account's API token and connection; passwords are not needed."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        subscription_key: str,
        tokens: dict,
        on_tokens: Callable[[dict], Awaitable[None]] | None = None,
    ):
        self.session = session
        self.subscription_key = subscription_key
        self.tokens = token_state(tokens)
        if "id_token" not in self.tokens:
            # Refresh existing logins once to obtain an ID token.
            self.tokens["expires_at"] = 0
        self.on_tokens = on_tokens
        self._refresh_lock = asyncio.Lock()
        self._refreshed_at = -math.inf
        # Sub-Zero's API and its SignalR service limit requests separately.
        self._retry_at: dict[URL, float] = {}
        self.push_connected = False
        self._watch: _SignalRWatch | None = None
        # An explicit offline report requires an accepted open, even across reconnects.
        self._offline: set[str] = set()
        self.notification_stats: dict[str, int | str | None] = {
            "received": 0,
            "ignored": 0,
            "invalid": 0,
            "last_received": None,
            # When the current connection completed its handshake, and when it last
            # received any frame, heartbeats included. A quiet channel on a connection
            # that still receives heartbeats is not a dead connection.
            "connected_at": None,
            "last_frame_received": None,
        }
        # Any message from a selected appliance, including ones without state, shows
        # that its update channel is still delivering.
        self.last_messages: dict[str, str] = {}
        # The latest connection attempts that failed, connections that ended, and
        # rate limits, for diagnostics.
        self.failed_connections: deque[dict] = deque(maxlen=10)
        self.disconnects: deque[dict] = deque(maxlen=10)
        self.rate_limits: deque[dict] = deque(maxlen=10)
        # Per appliance, the latest attempts to open its update channel that failed.
        self.channel_errors: dict[str, deque[dict]] = {}

    @property
    def _api_token(self) -> str:
        return self.tokens.get("id_token", self.tokens["access_token"])

    async def _handle_rate_limit(
        self, response: aiohttp.ClientResponse, origin: URL, url: str | URL
    ) -> NoReturn:
        header = response.headers.get("Retry-After")
        if (
            header is None
            and _is_signalr_endpoint(url)
            and "Connection count reaches limit" in await response.text(errors="replace")
        ):
            # A connection frees up only when another client disconnects,
            # so the wait does not grow; spread out the attempts.
            error: RateLimited = ConnectionLimitReached(
                random.uniform(CONNECTION_LIMIT_RETRY, 2 * CONNECTION_LIMIT_RETRY)
            )
        else:
            error = RateLimited(retry_delay(header))
        self._retry_at[origin] = time.monotonic() + error.retry_after
        self.rate_limits.append(
            {
                "time": datetime.now(UTC).isoformat(),
                "server": origin.host,
                # The API's name only; later segments can hold appliance IDs.
                "api": URL(url).path.strip("/").split("/", 1)[0],
                "wait_seconds": round(error.retry_after),
                "retry_after_sent": header is not None,
                "service_full": isinstance(error, ConnectionLimitReached),
            }
        )
        _LOGGER.debug(
            "%s limited requests for %.0f s (Retry-After %s): %s",
            origin.host,
            error.retry_after,
            "missing" if header is None else "sent",
            error,
        )
        raise error

    async def _json(
        self,
        method: str,
        url: str | URL,
        *,
        token_request=False,
        appliance_command=False,
        list_response=False,
        any_response=False,
        headers: dict[str, str] | None = None,
        **kwargs,
    ) -> dict | list:
        origin = URL(url).origin()
        if (retry_at := self._retry_at.get(origin, 0)) > time.monotonic():
            raise RateLimited(retry_at - time.monotonic())
        try:
            async with self.session.request(
                method,
                url,
                headers={**(AUTH_HEADERS if token_request else APP_HEADERS), **(headers or {})},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=40),
                **kwargs,
            ) as response:
                if response.status == 429:
                    await self._handle_rate_limit(response, origin, url)
                if token_request and response.status in (400, 401, 403):
                    raise InvalidAuth("Sub-Zero requires a new sign-in.")
                if appliance_command and (
                    200 <= response.status < 300 or response.status in (404, 500)
                ):
                    if (decoded := await _decode_command_response(response)) is not None:
                        return decoded
                if response.status != 200:
                    raise ApiError(
                        f"Sub-Zero returned HTTP {response.status}.", status=response.status
                    )
                return await _decode_json_response(
                    response, list_response=list_response, any_response=any_response
                )
        except aiohttp.ClientError, TimeoutError:
            raise ApiError("Could not connect to Sub-Zero.") from None

    async def refresh(self, *, rejected_token: str | None = None) -> None:
        async with self._refresh_lock:
            if self.tokens["expires_at"] > time.time() + 300 and (
                self._api_token != rejected_token
                # A request refused right after a renewal won't do better with another.
                or time.monotonic() - self._refreshed_at < REFUSED_RENEWAL_INTERVAL
            ):
                return
            data = await self._json(
                "POST",
                TOKEN_URL,
                token_request=True,
                data={
                    "grant_type": "refresh_token",
                    "client_id": CLIENT_ID,
                    "refresh_token": self.tokens["refresh_token"],
                    "scope": SCOPES,
                },
            )
            updated = token_state(data, self.tokens)
            if updated["user_id"].lower() != self.tokens["user_id"].lower():
                raise InvalidAuth("Sub-Zero refreshed a different account.")
            self.tokens = updated
            self._refreshed_at = time.monotonic()
            if self.on_tokens:
                await self.on_tokens(dict(updated))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        user_id: str | None = None,
        extra_headers: dict[str, str] | None = None,
        list_response=False,
        **kwargs,
    ) -> dict | list:
        await self.refresh()
        token = self._api_token
        headers = {
            "Authorization": "Bearer " + token,
            "Ocp-Apim-Subscription-Key": self.subscription_key,
            "Userid": user_id or self.tokens["api_user_id"],
            "Accept": "application/json",
            **(extra_headers or {}),
        }
        try:
            return await self._json(
                method, API_BASE + path, headers=headers, list_response=list_response, **kwargs
            )
        except ApiError as error:
            if error.status not in (401, 403):
                raise
            # Retry once with a renewed sign-in. Only a refused renewal asks for a new
            # sign-in; a refusal after renewing is this request's own error.
            await self.refresh(rejected_token=token)
            if self._api_token == token:
                raise
        headers["Authorization"] = "Bearer " + self._api_token
        headers["Userid"] = user_id or self.tokens["api_user_id"]
        return await self._json(
            method, API_BASE + path, headers=headers, list_response=list_response, **kwargs
        )

    async def appliances(self) -> list[Appliance]:
        try:
            data = await self._request("GET", "/consumerapp/user/devices")
        except ApiError as error:
            # Sub-Zero answers 204 No Content when no appliance on the account is ready,
            # such as one that still shows Finish setup in the app.
            if error.status != 204:
                raise
            return []
        if not isinstance(data.get("devices"), list):
            raise ApiError("Sub-Zero did not return the appliance list.")
        account_id = data.get("mySubZeroUniqueUserId")
        if isinstance(account_id, str) and account_id.lower() != self.tokens["user_id"].lower():
            _LOGGER.debug("The appliance list names a different account id than the sign-in")
        appliances = []
        for device in data["devices"]:
            if (
                not isinstance(device, dict)
                or not isinstance(device.get("id"), str)
                or not device["id"]
                or not isinstance(device.get("name") or "Sub-Zero", str)
            ):
                raise ApiError("Sub-Zero returned an invalid appliance list.")
            appliances.append(
                Appliance(
                    device["id"],
                    device.get("name") or "Sub-Zero",
                    device.get("temperatureUnitForAppliance"),
                    is_hood=is_hood(device),
                )
            )
        return appliances

    async def _command(self, device_id: str, command: str, params: dict | None = None) -> dict:
        if command not in {"get", "open_cloud_async", "set", "reset_air_filter", "exit_delay"}:
            raise ValueError("Unsupported appliance command")
        payload = {"cmd": command}
        if params is not None:
            payload["params"] = params
        path = "/consumerapp/device/" + quote(device_id, safe="") + "/directmethod/executeAPICmd"
        return await self._request(
            "POST",
            path,
            json={"req_id": str(uuid.uuid4()), "pload": payload},
            appliance_command=True,
        )

    async def state(self, device_id: str) -> dict:
        watch = self._watch
        data = await self._command(device_id, "get")
        if _rejected(data):
            raise ApiError("The appliance rejected the status request.")
        data = _object(data.get("resp", data), message=INVALID_RESPONSE)
        if _rejected(data):
            raise ApiError("The appliance rejected the status request.")
        model = data.get("appliance_model")
        if not isinstance(model, str) or not model:
            raise ApiError("The appliance did not return a status snapshot.")
        if watch is not None and watch is self._watch:
            watch.status_received(device_id)
        return data

    def _channel_failed(
        self, device_id: str, error: ApiError | InvalidAuth, *, reopen: bool
    ) -> None:
        self.channel_errors.setdefault(device_id, deque(maxlen=10)).append(
            {**_failure(error), "reopen": reopen}
        )

    def retry_channel(self, device_id: str) -> None:
        """Reopen the appliance's channel when it comes back online."""
        self._offline.add(device_id)
        if self._watch is not None:
            self._watch.retry_channel(device_id)

    async def open_channel(self, device_id: str) -> None:
        response = await self._command(device_id, "open_cloud_async")
        if _rejected(response) or _rejected(
            _object(response.get("resp", {}), message=INVALID_RESPONSE)
        ):
            raise ApiError("The appliance rejected opening its update channel.")

    async def set_property(self, device_id: str, key: str, value: bool | int) -> None:
        if not (
            (key in WRITABLE_BOOLEAN_KEYS and type(value) is bool)
            or (key in WRITABLE_INTEGER_KEYS and type(value) is int)
        ):
            raise ValueError("Unsupported setting or value type")
        response = await self._command(device_id, "set", {key: value})
        _check_control_response(response, "Sub-Zero rejected the setting.")

    async def reset_air_filter(self, device_id: str) -> None:
        response = await self._command(device_id, "reset_air_filter")
        _check_control_response(response, "Sub-Zero rejected the air filter reset.")

    async def set_ice_delay(
        self, device_id: str, duration: int, start_offset: int = 0, recurring: bool = False
    ) -> None:
        validate_ice_delay(duration, start_offset, recurring)
        properties = {"delay_duration": duration}
        if duration:
            properties = {
                **({"delay_start_offset": start_offset} if start_offset else {}),
                **properties,
                "delay_recurring": recurring,
            }
        response = await self._command(device_id, "set", properties)
        _check_control_response(response, "Sub-Zero rejected the ice delay.")

    async def exit_ice_delay(self, device_id: str) -> dict:
        response = await self._command(device_id, "exit_delay")
        if _rejected(response):
            raise ApiError("Sub-Zero rejected ending the ice delay.")
        properties = _object(response.get("resp", response), message=INVALID_RESPONSE)
        if _rejected(properties):
            raise ApiError("Sub-Zero rejected ending the ice delay.")
        return properties

    async def appliance_faults(self, device_id: str) -> list[ApplianceFault]:
        path = "/fault-notifications/v1/notifications/device/" + quote(device_id, safe="")
        try:
            data = await self._request("GET", path, list_response=True)
        except ApiError as error:
            if error.status == 404:
                return []
            raise
        if not isinstance(data, list):
            raise ApiError(INVALID_RESPONSE)
        faults = []
        for item in data:
            if fault := _parse_fault(item):
                faults.append(fault)
        return faults

    async def fault_metadata(self, code: str, applies_to: str) -> dict | None:
        path = (
            "/faults-meta-data/v1/Search?code="
            + quote(code, safe="")
            + "&appliesTo="
            + quote(applies_to, safe="")
        )
        try:
            data = await self._request("GET", path, list_response=True)
        except ApiError, InvalidAuth:
            return None
        if not isinstance(data, list) or not data:
            return None
        item = data[-1]
        if not isinstance(item, dict):
            return None
        metadata = {}
        if isinstance(item.get("title"), str):
            metadata["title"] = item["title"]
        steps = item.get("resolutionSteps")
        if isinstance(steps, str):
            metadata["resolution_steps"] = steps
        elif isinstance(steps, list) and steps and all(isinstance(step, str) for step in steps):
            metadata["resolution_steps"] = "\n".join(steps)
        return metadata or None

    async def _alerts_request(self, method: str, path: str, psid: str | None = None, **kwargs):
        """Send a phone alert request the way the app does, with its device ID as `uuid`."""
        result = await self._request(
            method,
            "/consumerapp/api/notification" + path,
            extra_headers={"uuid": psid} if psid else None,
            any_response=True,
            **kwargs,
        )
        if method != "GET" and result is False:
            raise ApiError("Sub-Zero declined the alert subscription change.")
        return result

    async def alert_registration(self, psid: str, device_id: str) -> dict | None:
        """Return the alert registration of a phone ID for an appliance, if there is one.

        Like the app, read the response as a list and take the appliance's record.
        """
        try:
            data = await self._alerts_request(
                "GET",
                f"/registrations/devices/{quote(psid, safe='')}/appliances/"
                + quote(device_id, safe=""),
                psid,
            )
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return next(
            (
                record
                for record in (data if isinstance(data, list) else [data])
                if isinstance(record, dict)
                and isinstance(record.get("id"), str)
                and record.get("deviceId", device_id) == device_id
                and record.get("psid", psid) == psid
            ),
            None,
        )

    async def register_for_alerts(self, registration: dict, *, update: bool) -> None:
        """Create or update an appliance's alert registration, as the app does."""
        await self._alerts_request("PUT" if update else "POST", "/registrations", json=registration)

    async def alert_types(self, psid: str, device_id: str) -> set[int]:
        """Return the alert codes a phone ID receives for an appliance."""
        data = await self._alerts_request(
            "GET",
            f"/devices/{quote(psid, safe='')}/appliances/{quote(device_id, safe='')}/events",
            psid,
        )
        if not isinstance(data, list):
            raise ApiError("Sub-Zero returned invalid alert subscriptions.")
        codes = set()
        for item in data:
            value = item.get("valueType") if isinstance(item, dict) else None
            if not isinstance(value, int | str) or not str(value).isdecimal():
                raise ApiError("Sub-Zero returned invalid alert subscriptions.")
            codes.add(int(value))
        return codes

    async def subscribe_alerts(self, psid: str, device_id: str, keys: dict[int, str]) -> None:
        """Receive the given alert codes, each with the app's localization key."""
        await self._alerts_request(
            "POST",
            f"/devices/{quote(psid, safe='')}/events",
            psid,
            json=[
                {
                    "deviceId": device_id,
                    "mutable_content": False,
                    "valueType": code,
                    "body_loc_key": key,
                    "sound": None,
                    "clickAction": None,
                }
                for code, key in sorted(keys.items())
            ],
        )

    async def unsubscribe_alerts(self, psid: str, device_id: str, codes: set[int]) -> None:
        await self._alerts_request(
            "DELETE",
            f"/devices/{quote(psid, safe='')}/events/type",
            psid,
            json={"valueTypes": [str(code) for code in sorted(codes)], "deviceId": device_id},
        )

    async def unsubscribe_all_alerts(self, psid: str, device_id: str) -> None:
        """Stop every alert to a phone ID for an appliance.

        No request removes the registration itself, so this is all the cleanup there is.
        """
        if codes := await self.alert_types(psid, device_id):
            await self.unsubscribe_alerts(psid, device_id, codes)

    async def watch(
        self, device_ids: list[str]
    ) -> AsyncIterator[tuple[str, StateUpdate | ApiError | ChannelOpened]]:
        try:
            async with aclosing(self._watch_connection(device_ids)) as updates:
                async for event in updates:
                    yield event
        except ApiError as error:
            if self.push_connected:
                self.disconnects.append(_failure(error))
            raise
        finally:
            self.push_connected = False
            self._watch = None

    async def _connect(self) -> _Connection:
        """Open a notification connection and complete its SignalR handshake."""
        try:
            return await self._open_connection()
        except ApiError as error:
            self.failed_connections.append(_failure(error))
            raise

    async def _open_connection(self) -> _Connection:
        info = await self._request(
            "POST", "/signal-r/negotiateUser", user_id=self.tokens["user_id"]
        )
        try:
            url = info["url"]
            access_token = info["accessToken"]
            if not _is_signalr_endpoint(url) or not isinstance(access_token, str):
                raise ValueError
            endpoint = URL(url)
        except KeyError, TypeError, ValueError:
            raise ApiError("Sub-Zero returned an unexpected notification endpoint.") from None
        headers = {"Authorization": "Bearer " + access_token}
        negotiate = endpoint.with_path(
            endpoint.path.rstrip("/") + "/negotiate", keep_query=True
        ).update_query(negotiateVersion=1)
        transport = await self._json(
            "POST",
            negotiate,
            headers={
                **headers,
                "X-Requested-With": "FlutterHttpClient",
                "Content-Type": "text/plain;charset=UTF-8",
            },
        )
        connection = transport.get("connectionToken") or transport.get("connectionId")
        if not connection:
            raise ApiError("Sub-Zero did not open a notification connection.")
        ws_url = endpoint.with_scheme("wss" if endpoint.scheme == "https" else "ws").update_query(
            id=connection
        )
        # Azure SignalR refuses a connection made more than 5 s after its negotiate.
        stack = AsyncExitStack()
        try:
            async with asyncio.timeout(30):
                websocket = await stack.enter_async_context(
                    self.session.ws_connect(
                        ws_url, headers={**APP_HEADERS, **headers}, max_msg_size=262144
                    )
                )
            await websocket.send_str('{"protocol":"json","version":1}' + SEPARATOR)
            first = await websocket.receive(timeout=20)
            if first.type != aiohttp.WSMsgType.TEXT or SEPARATOR not in first.data:
                _log_notification_frame(websocket, first, "handshake incomplete")
                raise ApiError("Sub-Zero did not complete the notification handshake.")
            handshake, pending = first.data.split(SEPARATOR, 1)
            try:
                handshake = _object(handshake)
            except ApiError:
                _log_notification_frame(websocket, first, "handshake invalid")
                raise
            if handshake != {}:
                _log_notification_frame(websocket, first, "handshake rejected")
                error = handshake.get("error")
                _LOGGER.debug(
                    "SignalR notification handshake rejected: error=%r",
                    error[:256] if isinstance(error, str) else None,
                )
                raise ApiError("Sub-Zero rejected the notification handshake.")
        except BaseException as error:
            await stack.aclose()
            if isinstance(error, aiohttp.ClientError | TimeoutError):
                raise _transport_error(error) from None
            raise
        return stack, websocket, pending

    async def _watch_connection(
        self, device_ids: list[str]
    ) -> AsyncIterator[tuple[str, StateUpdate | ApiError | ChannelOpened]]:
        stack, websocket, pending = await self._connect()
        try:
            async with stack:
                self.push_connected = True
                connected_at = datetime.now(UTC).isoformat()
                self.notification_stats["connected_at"] = connected_at
                self.notification_stats["last_frame_received"] = connected_at
                self._watch = _SignalRWatch(self, websocket, device_ids, pending)
                async with aclosing(self._watch.run()) as events:
                    async for event in events:
                        yield event
        except (aiohttp.ClientError, TimeoutError) as error:
            raise _transport_error(error) from None
