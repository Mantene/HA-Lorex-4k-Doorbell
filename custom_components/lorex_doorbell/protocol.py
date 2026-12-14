"""Async client for Lorex 4K Doorbell (B862AJ / Dahua DVR2 + 0xF6 JSON-RPC)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import socket
import struct
import time
from typing import Any
from urllib.parse import quote

from .const import (
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_RTSP_PORT,
    DHDISCOVER_UDP_PORT,
    KEEPALIVE_INTERVAL_SECONDS,
    RPC_TIMEOUT_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

_SUPERENCIPHER_ALPHABET = (
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)

_CHALLENGE_STEP1_PKT = bytes.fromhex(
    "a005006000000000" + "00" * 16 + "010200013c00a1aa"
)
_LOGIN_STEP2_TAIL = b"\x01\x02\x00\x08\x00\x00\xa1\xaa"

# Upper bounds on data accepted from the network, so a misbehaving or hostile
# device on the LAN cannot make Home Assistant buffer unbounded memory.
_MAX_PACKET_BODY = 1024 * 1024
_MAX_RPC_MESSAGE = 4 * 1024 * 1024
_MAX_PENDING_REASSEMBLIES = 64

_RE_REALM = re.compile(r"Realm:([^\r\n]+)")
_RE_RANDOM = re.compile(r"Random:([^\r\n]+)")


class LorexError(Exception):
    """Base exception for Lorex doorbell protocol errors."""


class LorexConnectionError(LorexError):
    """Raised when the doorbell cannot be reached or the connection drops."""


class LorexAuthError(LorexError):
    """Raised when local authentication fails."""


class LorexConfigError(LorexError):
    """Raised when a config table read back from the device has an unexpected shape."""


class LorexRpcError(LorexError):
    """Raised when an 0xF6 JSON-RPC call returns an error."""

    def __init__(self, method: str, code: int | None, message: str = "") -> None:
        self.method = method
        self.code = code
        self.message = message
        super().__init__(f"RPC {method} failed (code={code}): {message}")


@dataclass(slots=True)
class LorexDeviceInfo:
    """Identity metadata retrieved from a Lorex doorbell."""

    model: str = "B862AJ"
    serial: str = ""
    firmware: str = ""
    name: str = DEFAULT_NAME
    manufacturer: str = "Lorex"
    mac: str | None = None


@dataclass(slots=True)
class LorexDiscoveredDevice:
    """Device discovered via UDP 37810 DHDiscover."""

    host: str
    port: int
    model: str
    serial: str
    name: str
    manufacturer: str
    mac: str | None = None
    firmware: str = ""


@dataclass(slots=True)
class LorexEvent:
    """Single event item from client.notifyEventStream."""

    code: str
    action: str
    index: int = 0
    data: dict[str, Any] = field(default_factory=dict)


def compute_superencipherment(password: str) -> str:
    """Compute Dahua's 8-character Base62 MD5 password compression."""
    digest = hashlib.md5(password.encode("latin-1")).digest()
    return "".join(
        _SUPERENCIPHER_ALPHABET[(digest[2 * i] + digest[2 * i + 1]) % 62]
        for i in range(8)
    )


def compute_login_payload(
    username: str, password: str, realm: str, random_nonce: str
) -> bytes:
    """Build Step 2 dual-digest payload: `username&&<H1><H2>`."""
    a1 = (
        hashlib.md5(f"{username}:{realm}:{password}".encode("latin-1"))
        .hexdigest()
        .upper()
    )
    h1 = (
        hashlib.md5(f"{username}:{random_nonce}:{a1}".encode("latin-1"))
        .hexdigest()
        .upper()
    )
    dh_pwd = compute_superencipherment(password)
    h2 = (
        hashlib.md5(f"{username}:{random_nonce}:{dh_pwd}".encode("latin-1"))
        .hexdigest()
        .upper()
    )
    return f"{username}&&{h1}{h2}".encode("utf-8")


def parse_challenge_body(body: bytes) -> tuple[str, str]:
    """Parse `Realm:` and `Random:` from the Step 1 0xB0 challenge response."""
    text = body.decode("utf-8", errors="replace")
    m_realm = _RE_REALM.search(text)
    m_rand = _RE_RANDOM.search(text)
    if not (m_realm and m_rand):
        raise LorexConnectionError(
            f"Unexpected login challenge body: {text[:120]!r}"
        )
    return m_realm.group(1).strip(), m_rand.group(1).strip()


def build_challenge_packet() -> bytes:
    """Build the 32-byte Step 1 DVR2 challenge request packet."""
    return _CHALLENGE_STEP1_PKT


def build_login_packet(payload: bytes) -> bytes:
    """Build the Step 2 DVR2 authentication packet."""
    hdr = bytearray(32)
    hdr[0:4] = b"\xa0\x05\x00\x60"
    struct.pack_into("<I", hdr, 4, len(payload))
    hdr[24:32] = _LOGIN_STEP2_TAIL
    return bytes(hdr) + payload


def build_f6_packet(req_id: int, session_id: int, payload: bytes) -> bytes:
    """Build a 32-byte 0xF6 JSON-RPC header + payload."""
    hdr = bytearray(32)
    hdr[0] = 0xF6
    struct.pack_into("<I", hdr, 4, len(payload))
    struct.pack_into("<I", hdr, 8, req_id)
    struct.pack_into("<I", hdr, 16, len(payload))
    struct.pack_into("<I", hdr, 24, session_id)
    return bytes(hdr) + payload


def build_keepalive_packet() -> bytes:
    """Build a 32-byte 0xA1 DVR2 keepalive packet."""
    hdr = bytearray(32)
    hdr[0] = 0xA1
    return bytes(hdr)


def build_rtsp_url(
    host: str,
    rtsp_port: int,
    username: str,
    password: str,
    subtype: int = 0,
    channel: int = 1,
) -> str:
    """Build an authenticated RTSP URL with percent-encoded credentials."""
    enc_user = quote(username, safe="")
    enc_pass = quote(password, safe="")
    return (
        f"rtsp://{enc_user}:{enc_pass}@{host}:{rtsp_port}"
        f"/cam/realmonitor?channel={channel}&subtype={subtype}"
    )


def parse_event_stream_message(message: dict[str, Any]) -> list[LorexEvent]:
    """Extract normalized LorexEvent items from a client.notifyEventStream message."""
    if message.get("method") != "client.notifyEventStream":
        return []
    params = message.get("params")
    if not isinstance(params, dict):
        return []
    raw_list = params.get("eventList")
    if not isinstance(raw_list, list):
        return []
    events: list[LorexEvent] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        code = item.get("Code")
        action = item.get("Action")
        if not isinstance(code, str) or not isinstance(action, str):
            continue
        index = item.get("Index", 0)
        if not isinstance(index, int):
            index = 0
        data = item.get("Data")
        events.append(
            LorexEvent(
                code=code,
                action=action,
                index=index,
                data=data if isinstance(data, dict) else {},
            )
        )
    return events


def parse_dhdiscover_reply(
    data: bytes, source_host: str | None = None
) -> LorexDiscoveredDevice | None:
    """Parse a UDP 37810 DHIP DHDiscover reply packet.

    If ``source_host`` (the address the reply actually came from) is given, it is
    used as the device host instead of the self-reported IP in the payload, so a
    spoofed reply cannot point the config form at some other address.
    """
    if len(data) <= 32 or data[4:8] != b"DHIP":
        return None
    raw_json = data[32:].rstrip(b"\n\x00")
    try:
        msg = json.loads(raw_json.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    if not isinstance(msg, dict) or msg.get("method") != "client.notifyDevInfo":
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    info = params.get("deviceInfo")
    if not isinstance(info, dict):
        return None
    ipv4 = info.get("IPv4Address")
    reported_host = ipv4.get("IPAddress") if isinstance(ipv4, dict) else None
    host = source_host or reported_host
    if not host:
        return None
    try:
        port = int(info.get("Port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    if not 1 <= port <= 65535:
        port = DEFAULT_PORT
    mac = msg.get("mac")
    return LorexDiscoveredDevice(
        host=str(host),
        port=port,
        model=str(info.get("DeviceType") or "B862AJ"),
        serial=str(info.get("SerialNo") or ""),
        name=str(info.get("MachineName") or DEFAULT_NAME),
        manufacturer=str(info.get("Manufacturer") or "Lorex"),
        mac=mac if isinstance(mac, str) else None,
        firmware=str(info.get("Version") or ""),
    )


async def async_discover_devices(
    timeout: float = 2.0,
) -> list[LorexDiscoveredDevice]:
    """Send DHDiscover multicast & broadcast probes on UDP 37810."""
    body = json.dumps(
        {"method": "DHDiscover.search", "params": {"mac": "", "uni": 1}},
        separators=(",", ":"),
    ).encode("utf-8")
    hdr = struct.pack(
        "<I4sIIIIII", 0x20, b"DHIP", 0, 0, len(body), 0, len(body), 0
    )
    packet = hdr + body

    def _blocking_discover() -> list[LorexDiscoveredDevice]:
        found: dict[str, LorexDiscoveredDevice] = {}
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.settimeout(0.3)
            for target in ("239.255.255.251", "255.255.255.255"):
                try:
                    sock.sendto(packet, (target, DHDISCOVER_UDP_PORT))
                except OSError:
                    continue
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(8192)
                except socket.timeout:
                    continue
                try:
                    dev = parse_dhdiscover_reply(data, source_host=addr[0])
                except Exception:  # noqa: BLE001 - never let one bad reply abort discovery
                    _LOGGER.debug("Ignoring malformed DHDiscover reply from %s", addr[0])
                    continue
                if dev:
                    key = dev.serial or dev.host
                    found[key] = dev
        except OSError as err:
            _LOGGER.debug("DHDiscover unavailable: %s", err)
        finally:
            sock.close()
        return list(found.values())

    return await asyncio.to_thread(_blocking_discover)


class LorexDoorbellClient:
    """Async TCP client for Lorex 4K Doorbell (DVR2 + 0xF6 JSON-RPC)."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = DEFAULT_PORT,
        rtsp_port: int = DEFAULT_RTSP_PORT,
        keepalive_interval: float = KEEPALIVE_INTERVAL_SECONDS,
        rpc_timeout: float = RPC_TIMEOUT_SECONDS,
    ) -> None:
        self.host = host
        self.port = port
        self.rtsp_port = rtsp_port
        self.username = username
        self.password = password
        self._keepalive_interval = keepalive_interval
        self._rpc_timeout = rpc_timeout

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._session_id: int = 0
        self._seq: int = 0
        self._event_obj_id: int | None = None
        self._connected = False
        self._last_rx: float = 0.0

        self._pending_rpcs: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._event_callback: Callable[[LorexEvent], None] | None = None
        self._disconnect_callback: Callable[[Exception | None], None] | None = None

        self._reader_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        """Return True if an authenticated session is active."""
        return self._connected and self._writer is not None

    @property
    def session_id(self) -> int:
        """Return the active DVR2 session ID."""
        return self._session_id

    def rtsp_url(self, subtype: int = 0, channel: int = 1) -> str:
        """Return the authenticated RTSP URL for main (0) or sub (1) stream."""
        return build_rtsp_url(
            self.host, self.rtsp_port, self.username, self.password, subtype, channel
        )

    def set_disconnect_callback(
        self, callback: Callable[[Exception | None], None] | None
    ) -> None:
        """Register a callback invoked if the socket drops unexpectedly."""
        self._disconnect_callback = callback

    async def async_connect(self, timeout: float = 10.0) -> None:
        """Connect to the doorbell and perform 2-step DVR2 authentication."""
        await self.async_close()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=timeout,
            )
        except (OSError, asyncio.TimeoutError) as err:
            raise LorexConnectionError(
                f"Cannot connect to {self.host}:{self.port}: {err}"
            ) from err

        self._reader = reader
        self._writer = writer
        self._seq = 0
        self._event_obj_id = None

        try:
            # Step 1: Challenge request
            writer.write(build_challenge_packet())
            await writer.drain()
            hdr1, body1 = await asyncio.wait_for(
                self._read_packet(reader), timeout=timeout
            )
            if hdr1[0] != 0xB0:
                raise LorexConnectionError(
                    f"Unexpected Step 1 reply opcode: 0x{hdr1[0]:02x}"
                )
            realm, random_nonce = parse_challenge_body(body1)

            # Step 2: Dual-digest authentication
            payload2 = compute_login_payload(
                self.username, self.password, realm, random_nonce
            )
            writer.write(build_login_packet(payload2))
            await writer.drain()
            hdr2, _ = await asyncio.wait_for(
                self._read_packet(reader), timeout=timeout
            )
            if hdr2[0] != 0xB0:
                raise LorexConnectionError(
                    f"Unexpected Step 2 reply opcode: 0x{hdr2[0]:02x}"
                )
            status = hdr2[8]
            err_code = hdr2[9]
            if status != 0:
                raise LorexAuthError(
                    f"Authentication rejected (status={status}, err={err_code})"
                )

            self._session_id = struct.unpack("<I", hdr2[16:20])[0]
            self._connected = True
            self._last_rx = time.monotonic()
            self._reader_task = asyncio.create_task(
                self._reader_loop(), name=f"lorex_reader_{self.host}"
            )
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(), name=f"lorex_keepalive_{self.host}"
            )
        except Exception:
            await self.async_close()
            raise

    async def async_close(self) -> None:
        """Close the active connection and cancel background tasks."""
        # Prevent intentional close from triggering unexpected-disconnect callbacks
        self._disconnect_callback = None

        # Best-effort eventManager.destroy while reader loop is still active
        if (
            self._connected
            and self._event_obj_id is not None
            and self._writer is not None
        ):
            obj_id = self._event_obj_id
            self._event_obj_id = None
            try:
                await self.async_rpc(
                    "eventManager.destroy", None, obj=obj_id, timeout=2.0
                )
            except Exception:  # noqa: BLE001
                pass

        self._connected = False

        for task in (self._keepalive_task, self._reader_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._keepalive_task, self._reader_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._keepalive_task = None
        self._reader_task = None

        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        self._writer = None
        self._reader = None
        self._session_id = 0
        self._event_obj_id = None

        self._fail_pending_rpcs(LorexConnectionError("Connection closed"))

    def _fail_pending_rpcs(self, err: Exception) -> None:
        for fut in self._pending_rpcs.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending_rpcs.clear()

    @staticmethod
    async def _read_packet(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        hdr = await reader.readexactly(32)
        ext_len = struct.unpack("<I", hdr[4:8])[0]
        if ext_len > _MAX_PACKET_BODY:
            raise LorexConnectionError(f"Unreasonable packet length: {ext_len}")
        body = await reader.readexactly(ext_len) if ext_len > 0 else b""
        return hdr, body

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        reader = self._reader
        pending_chunks: dict[int, tuple[int, bytearray]] = {}
        drop_err: Exception | None = None

        try:
            while self._connected:
                hdr, body = await self._read_packet(reader)
                self._last_rx = time.monotonic()
                cmd = hdr[0]
                if cmd == 0xB1:
                    continue
                if cmd != 0xF6:
                    _LOGGER.debug(
                        "Ignoring non-0xF6 frame cmd=0x%02x len=%d", cmd, len(body)
                    )
                    continue

                req_id = struct.unpack("<I", hdr[8:12])[0]
                total_len = struct.unpack("<I", hdr[16:20])[0]

                if total_len > _MAX_RPC_MESSAGE:
                    raise LorexConnectionError(
                        f"Unreasonable RPC message length: {total_len}"
                    )
                if req_id not in pending_chunks:
                    if len(pending_chunks) >= _MAX_PENDING_REASSEMBLIES:
                        raise LorexConnectionError(
                            "Too many incomplete multi-packet RPC messages"
                        )
                    pending_chunks[req_id] = (total_len, bytearray())
                expected_total, buf = pending_chunks[req_id]
                buf.extend(body)
                if len(buf) > _MAX_RPC_MESSAGE:
                    raise LorexConnectionError("RPC message exceeded size limit")
                if len(buf) < expected_total:
                    continue

                pending_chunks.pop(req_id, None)
                raw = bytes(buf).rstrip(b"\n\x00")
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError as err:
                    _LOGGER.debug("Failed to decode 0xF6 JSON frame: %s", err)
                    continue

                if msg.get("method") == "client.notifyEventStream":
                    if self._event_callback is not None:
                        for event in parse_event_stream_message(msg):
                            try:
                                self._event_callback(event)
                            except Exception:  # noqa: BLE001
                                _LOGGER.exception(
                                    "Unhandled exception in Lorex event callback"
                                )
                    continue

                msg_id = msg.get("id")
                if isinstance(msg_id, int) and msg_id in self._pending_rpcs:
                    fut = self._pending_rpcs.pop(msg_id)
                    if not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            return
        except (asyncio.IncompleteReadError, EOFError, OSError, LorexConnectionError) as err:
            drop_err = LorexConnectionError(f"Connection lost: {err}")
        except Exception as err:  # noqa: BLE001
            drop_err = LorexConnectionError(f"Reader error: {err}")
        finally:
            if drop_err is not None:
                self._connected = False
                self._fail_pending_rpcs(drop_err)
                if self._disconnect_callback is not None:
                    self._disconnect_callback(drop_err)

    async def _keepalive_loop(self) -> None:
        stale_threshold = self._keepalive_interval * 3.5
        try:
            while self._connected:
                await asyncio.sleep(self._keepalive_interval)
                if not self._connected or self._writer is None:
                    return
                if time.monotonic() - self._last_rx > stale_threshold:
                    _LOGGER.warning(
                        "No response from Lorex doorbell %s for %.0fs; closing stale socket",
                        self.host,
                        stale_threshold,
                    )
                    self._writer.close()
                    return
                async with self._write_lock:
                    if not self._connected or self._writer is None:
                        return
                    self._writer.write(build_keepalive_packet())
                    await self._writer.drain()
        except asyncio.CancelledError:
            return
        except OSError as err:
            _LOGGER.debug("Keepalive write failed for %s: %s", self.host, err)
            if self._writer is not None:
                self._writer.close()

    async def async_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        obj: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send an 0xF6 JSON-RPC request and await its response."""
        if not self._connected or self._writer is None:
            raise LorexConnectionError("Not connected to doorbell")

        self._seq += 1
        seq = self._seq
        req_id = seq << 8
        req: dict[str, Any] = {
            "id": seq,
            "method": method,
            "params": params,
            "session": self._session_id,
        }
        if obj is not None:
            req["object"] = obj

        json_bytes = json.dumps(req, separators=(",", ":")).encode("utf-8") + b"\n\x00"
        packet = build_f6_packet(req_id, self._session_id, json_bytes)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[seq] = fut

        try:
            async with self._write_lock:
                if not self._connected or self._writer is None:
                    raise LorexConnectionError("Not connected to doorbell")
                self._writer.write(packet)
                await self._writer.drain()

            resp = await asyncio.wait_for(
                fut, timeout=timeout if timeout is not None else self._rpc_timeout
            )
        except asyncio.TimeoutError as err:
            self._pending_rpcs.pop(seq, None)
            raise LorexConnectionError(
                f"RPC {method} timed out after {timeout or self._rpc_timeout}s"
            ) from err
        except Exception:
            self._pending_rpcs.pop(seq, None)
            raise

        if resp.get("result") is False:
            err_obj = resp.get("error") or {}
            raise LorexRpcError(
                method,
                err_obj.get("code"),
                str(err_obj.get("message") or ""),
            )
        return resp

    async def async_get_device_info(self) -> LorexDeviceInfo:
        """Query model, serial, firmware, and friendly name over 0xF6 RPC."""
        info = LorexDeviceInfo()
        try:
            r = await self.async_rpc("magicBox.getDeviceType")
            dev_type = (r.get("params") or {}).get("type")
            if dev_type:
                info.model = str(dev_type)
        except LorexError:
            pass

        try:
            r = await self.async_rpc("magicBox.getSerialNo")
            sn = (r.get("params") or {}).get("sn")
            if sn:
                info.serial = str(sn)
        except LorexError:
            pass

        try:
            r = await self.async_rpc("magicBox.getSoftwareVersion")
            ver = ((r.get("params") or {}).get("version") or {}).get("Version")
            if ver:
                info.firmware = str(ver)
        except LorexError:
            pass

        try:
            r = await self.async_rpc("configManager.getConfig", {"name": "General"})
            machine_name = ((r.get("params") or {}).get("table") or {}).get(
                "MachineName"
            )
            if machine_name:
                info.name = str(machine_name)
        except LorexError:
            pass

        return info

    async def async_get_config(self, name: str) -> Any:
        """Fetch a config table via configManager.getConfig."""
        resp = await self.async_rpc("configManager.getConfig", {"name": name})
        return (resp.get("params") or {}).get("table")

    async def async_set_config(self, name: str, table: Any) -> None:
        """Update a config table via configManager.setConfig."""
        await self.async_rpc(
            "configManager.setConfig", {"name": name, "table": table}
        )

    async def async_get_status_led(self) -> bool | None:
        """Return whether the doorbell status LED (LightGlobal) is enabled."""
        table = await self.async_get_config("LightGlobal")
        if isinstance(table, list) and table and isinstance(table[0], dict):
            val = table[0].get("Enable")
            return bool(val) if val is not None else None
        return None

    async def async_set_status_led(self, enabled: bool) -> None:
        """Enable or disable the doorbell status LED (LightGlobal)."""
        table = await self.async_get_config("LightGlobal")
        if not (isinstance(table, list) and table and isinstance(table[0], dict)):
            # Refuse to guess: writing a synthesized table would overwrite
            # whatever the doorbell actually has stored.
            raise LorexConfigError(
                f"Unexpected LightGlobal config shape from {self.host}; "
                "not writing status LED setting"
            )
        table[0]["Enable"] = bool(enabled)
        await self.async_set_config("LightGlobal", table)

    async def async_get_doorbell_sound(self) -> dict[str, Any]:
        """Return the DoorBellSound config table."""
        table = await self.async_get_config("DoorBellSound")
        return dict(table) if isinstance(table, dict) else {}

    async def _async_read_doorbell_sound_for_write(self) -> dict[str, Any]:
        """Read DoorBellSound for a read-modify-write, refusing unexpected shapes."""
        table = await self.async_get_config("DoorBellSound")
        if not isinstance(table, dict) or not table:
            # Refuse to guess: writing a partial table would wipe the
            # doorbell's other chime settings.
            raise LorexConfigError(
                f"Unexpected DoorBellSound config shape from {self.host}; "
                "not writing chime setting"
            )
        return table

    async def async_set_silence_chime(self, silenced: bool) -> dict[str, Any]:
        """Toggle DoorBellSound.SilenceEnable while preserving other fields."""
        table = await self._async_read_doorbell_sound_for_write()
        table["SilenceEnable"] = bool(silenced)
        await self.async_set_config("DoorBellSound", table)
        return table

    async def async_set_ring_volume(self, volume: int) -> dict[str, Any]:
        """Set DoorBellSound.RingVolume (0..100) while preserving other fields."""
        clamped = max(0, min(100, int(volume)))
        table = await self._async_read_doorbell_sound_for_write()
        table["RingVolume"] = clamped
        await self.async_set_config("DoorBellSound", table)
        return table

    async def async_subscribe_events(
        self,
        callback: Callable[[LorexEvent], None],
        codes: list[str] | None = None,
    ) -> int:
        """Attach to eventManager real-time event stream."""
        self._event_callback = callback
        inst = await self.async_rpc("eventManager.factory.instance")
        obj_id = inst.get("result")
        if not isinstance(obj_id, int) or obj_id <= 0:
            raise LorexRpcError(
                "eventManager.factory.instance", None, f"Invalid handle: {obj_id}"
            )
        self._event_obj_id = obj_id
        att = await self.async_rpc(
            "eventManager.attach",
            {"codes": codes or ["All"]},
            obj=obj_id,
        )
        sid = (att.get("params") or {}).get("SID")
        return int(sid) if isinstance(sid, int) else 0
