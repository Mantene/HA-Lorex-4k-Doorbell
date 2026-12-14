"""Unit tests for the Lorex 4K Doorbell async protocol client."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import struct
import sys
import types
import unittest

# Load protocol.py without requiring homeassistant to be installed locally.
_COMP_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "lorex_doorbell"
)


def _load_protocol_module():
    pkg_name = "lorex_doorbell_testpkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_COMP_DIR)]
        sys.modules[pkg_name] = pkg

        const_spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.const", _COMP_DIR / "const.py"
        )
        const_mod = importlib.util.module_from_spec(const_spec)
        sys.modules[f"{pkg_name}.const"] = const_mod
        assert const_spec.loader is not None
        const_spec.loader.exec_module(const_mod)

        proto_spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.protocol", _COMP_DIR / "protocol.py"
        )
        proto_mod = importlib.util.module_from_spec(proto_spec)
        sys.modules[f"{pkg_name}.protocol"] = proto_mod
        assert proto_spec.loader is not None
        proto_spec.loader.exec_module(proto_mod)
    return sys.modules[f"{pkg_name}.protocol"]


proto = _load_protocol_module()


class TestProtocolHelpers(unittest.TestCase):
    """Pure function tests for framing, hashing, discovery, and event parsing."""

    def test_superencipherment_and_login_payload(self) -> None:
        token = proto.compute_superencipherment("TestPass123!")
        self.assertEqual(len(token), 8)
        payload = proto.compute_login_payload(
            "admin", "TestPass123!", "Login to abcdef", "123456789"
        )
        text = payload.decode("utf-8")
        self.assertTrue(text.startswith("admin&&"))
        hashes = text.split("&&", 1)[1]
        self.assertEqual(len(hashes), 64)
        self.assertEqual(hashes, hashes.upper())

    def test_parse_challenge_body(self) -> None:
        body = b"Realm:Login to 6a197c57beb18cffbe618f6d72cffe4f\r\nRandom:1395417338\r\n\r\n"
        realm, rand = proto.parse_challenge_body(body)
        self.assertEqual(realm, "Login to 6a197c57beb18cffbe618f6d72cffe4f")
        self.assertEqual(rand, "1395417338")

        with self.assertRaises(proto.LorexConnectionError):
            proto.parse_challenge_body(b"invalid")

    def test_f6_packet_layout(self) -> None:
        payload = b'{"id":1}\n\x00'
        pkt = proto.build_f6_packet(req_id=1 << 8, session_id=0x12345678, payload=payload)
        self.assertEqual(len(pkt), 32 + len(payload))
        self.assertEqual(pkt[0], 0xF6)
        self.assertEqual(struct.unpack("<I", pkt[4:8])[0], len(payload))
        self.assertEqual(struct.unpack("<I", pkt[8:12])[0], 256)
        self.assertEqual(struct.unpack("<I", pkt[16:20])[0], len(payload))
        self.assertEqual(struct.unpack("<I", pkt[24:28])[0], 0x12345678)
        self.assertEqual(pkt[32:], payload)

    def test_rtsp_url_percent_encoding(self) -> None:
        url = proto.build_rtsp_url(
            "192.168.1.20", 554, "admin", "p@ss#w:rd?&!", subtype=1
        )
        self.assertEqual(
            url,
            "rtsp://admin:p%40ss%23w%3Ard%3F%26%21@192.168.1.20:554/cam/realmonitor?channel=1&subtype=1",
        )

    def test_parse_dhdiscover_reply(self) -> None:
        body = json.dumps(
            {
                "mac": "00:1f:54:c4:e7:c3",
                "method": "client.notifyDevInfo",
                "params": {
                    "deviceInfo": {
                        "DeviceType": "B862AJ",
                        "IPv4Address": {"IPAddress": "192.168.1.20"},
                        "MachineName": "The Front Door",
                        "Manufacturer": "LOREX",
                        "Port": 35000,
                        "SerialNo": "NV012503015143",
                        "Version": "2.820.0000000.28.R",
                    }
                },
            }
        ).encode("utf-8") + b"\n\x00"
        hdr = struct.pack("<I4sIIIIII", 0x20, b"DHIP", 0, 0, len(body), 0, len(body), 0)
        dev = proto.parse_dhdiscover_reply(hdr + body)
        self.assertIsNotNone(dev)
        assert dev is not None
        self.assertEqual(dev.host, "192.168.1.20")
        self.assertEqual(dev.port, 35000)
        self.assertEqual(dev.model, "B862AJ")
        self.assertEqual(dev.serial, "NV012503015143")
        self.assertEqual(dev.name, "The Front Door")
        self.assertEqual(dev.mac, "00:1f:54:c4:e7:c3")

    def test_parse_event_stream_message(self) -> None:
        msg = {
            "id": 2,
            "method": "client.notifyEventStream",
            "params": {
                "SID": 513,
                "eventList": [
                    {
                        "Action": "Start",
                        "Code": "CrossRegionDetection",
                        "Data": {"Name": "IVS-1", "Object": {"ObjectType": "Human"}},
                        "Index": 0,
                    },
                    {
                        "Action": "Start",
                        "Code": "CallNoAnswered",
                        "Data": {"CallID": "9"},
                        "Index": 0,
                    },
                ],
            },
        }
        events = proto.parse_event_stream_message(msg)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].code, "CrossRegionDetection")
        self.assertEqual(events[0].data["Object"]["ObjectType"], "Human")
        self.assertEqual(events[1].code, "CallNoAnswered")
        self.assertEqual(events[1].data["CallID"], "9")


class TestAsyncClientMockServer(unittest.IsolatedAsyncioTestCase):
    """End-to-end async client test against a mock DVR2/0xF6 server."""

    async def test_login_rpc_multipacket_events_and_controls(self) -> None:
        realm = "Login to mockrealm123"
        rand = "987654321"
        expected_payload = proto.compute_login_payload("admin", "secret!", realm, rand)
        session_id = 0x55AA1234
        light_global = [{"Enable": True}]
        doorbell_sound = {"RingFile": "A", "RingVolume": 80, "SilenceEnable": False}
        destroyed_objects: list[int] = []

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                # Step 1: challenge
                h1 = await reader.readexactly(32)
                assert h1[0] == 0xA0
                cbody = f"Realm:{realm}\r\nRandom:{rand}\r\n\r\n".encode()
                r1 = bytearray(32)
                r1[0] = 0xB0
                struct.pack_into("<I", r1, 4, len(cbody))
                r1[8] = 1
                r1[9] = 14
                writer.write(bytes(r1) + cbody)
                await writer.drain()

                # Step 2: login
                h2 = await reader.readexactly(32)
                l2 = struct.unpack("<I", h2[4:8])[0]
                p2 = await reader.readexactly(l2)
                r2 = bytearray(32)
                r2[0] = 0xB0
                if p2 == expected_payload:
                    r2[8] = 0
                    struct.pack_into("<I", r2, 16, session_id)
                else:
                    r2[8] = 1
                    r2[9] = 0
                writer.write(bytes(r2))
                await writer.drain()
                if p2 != expected_payload:
                    return

                # Main loop
                while True:
                    hdr = await reader.readexactly(32)
                    ext_len = struct.unpack("<I", hdr[4:8])[0]
                    body = await reader.readexactly(ext_len) if ext_len else b""
                    if hdr[0] == 0xA1:
                        ack = bytearray(32)
                        ack[0] = 0xB1
                        writer.write(bytes(ack))
                        await writer.drain()
                        continue
                    if hdr[0] != 0xF6:
                        continue
                    req_id = struct.unpack("<I", hdr[8:12])[0]
                    req = json.loads(body.rstrip(b"\n\x00").decode("utf-8"))
                    method = req["method"]
                    seq = req["id"]
                    params = req.get("params") or {}

                    def send_f6(obj: dict, split: bool = False) -> None:
                        jb = (json.dumps(obj, separators=(",", ":")) + "\n\x00").encode()
                        chunks = [jb[: len(jb) // 2], jb[len(jb) // 2 :]] if split else [jb]
                        for chunk in chunks:
                            rh = bytearray(32)
                            rh[0] = 0xF6
                            struct.pack_into("<I", rh, 4, len(chunk))
                            struct.pack_into("<I", rh, 8, req_id)
                            struct.pack_into("<I", rh, 16, len(jb))
                            writer.write(bytes(rh) + chunk)

                    if method == "magicBox.getDeviceType":
                        send_f6({"id": seq, "result": True, "params": {"type": "B862AJ"}}, split=True)
                    elif method == "magicBox.getSerialNo":
                        send_f6({"id": seq, "result": True, "params": {"sn": "NV012503015143"}})
                    elif method == "magicBox.getSoftwareVersion":
                        send_f6({"id": seq, "result": True, "params": {"version": {"Version": "2.820.0000000.28.R"}}})
                    elif method == "configManager.getConfig":
                        name = params["name"]
                        if name == "General":
                            send_f6({"id": seq, "result": True, "params": {"table": {"MachineName": "The Front Door"}}})
                        elif name == "LightGlobal":
                            send_f6({"id": seq, "result": True, "params": {"table": light_global}})
                        elif name == "DoorBellSound":
                            send_f6({"id": seq, "result": True, "params": {"table": doorbell_sound}})
                    elif method == "configManager.setConfig":
                        name = params["name"]
                        if name == "LightGlobal":
                            light_global[:] = params["table"]
                        elif name == "DoorBellSound":
                            doorbell_sound.clear()
                            doorbell_sound.update(params["table"])
                        send_f6({"id": seq, "result": True, "params": {"options": None}})
                    elif method == "eventManager.factory.instance":
                        send_f6({"id": seq, "result": 4242})
                    elif method == "eventManager.attach":
                        send_f6({"id": seq, "result": True, "params": {"SID": 513}})
                        # Push a live doorbell ring event right after attach
                        send_f6(
                            {
                                "id": seq,
                                "method": "client.notifyEventStream",
                                "params": {
                                    "SID": 513,
                                    "eventList": [
                                        {
                                            "Action": "Start",
                                            "Code": "CallNoAnswered",
                                            "Data": {"CallID": "7"},
                                            "Index": 0,
                                        }
                                    ],
                                },
                            }
                        )
                    elif method == "eventManager.destroy":
                        destroyed_objects.append(req["object"])
                        send_f6({"id": seq, "result": True})
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        try:
            # 1. Bad password raises LorexAuthError
            bad_client = proto.LorexDoorbellClient("127.0.0.1", "admin", "wrong", port=port)
            with self.assertRaises(proto.LorexAuthError):
                await bad_client.async_connect()

            # 2. Good password succeeds and handles multi-packet RPC + controls + push events
            client = proto.LorexDoorbellClient(
                "127.0.0.1", "admin", "secret!", port=port, keepalive_interval=60.0
            )
            await client.async_connect()
            self.assertTrue(client.connected)
            self.assertEqual(client.session_id, session_id)

            info = await client.async_get_device_info()
            self.assertEqual(info.model, "B862AJ")
            self.assertEqual(info.serial, "NV012503015143")
            self.assertEqual(info.name, "The Front Door")

            self.assertTrue(await client.async_get_status_led())
            await client.async_set_status_led(False)
            self.assertFalse(await client.async_get_status_led())

            await client.async_set_silence_chime(True)
            await client.async_set_ring_volume(55)
            sound = await client.async_get_doorbell_sound()
            self.assertEqual(sound, {"RingFile": "A", "RingVolume": 55, "SilenceEnable": True})

            received: list[object] = []
            ev_received = asyncio.Event()

            def on_event(ev) -> None:
                received.append(ev)
                ev_received.set()

            sid = await client.async_subscribe_events(on_event)
            self.assertEqual(sid, 513)
            await asyncio.wait_for(ev_received.wait(), timeout=2.0)
            self.assertEqual(received[0].code, "CallNoAnswered")
            self.assertEqual(received[0].action, "Start")

            await client.async_close()
            self.assertFalse(client.connected)
            self.assertEqual(destroyed_objects, [4242])
        finally:
            server.close()
            await server.wait_closed()


class TestConfigWriteSafety(unittest.IsolatedAsyncioTestCase):
    """Read-modify-write helpers must never write a table they did not read."""

    def _client_with_table(self, table):
        client = proto.LorexDoorbellClient("127.0.0.1", "admin", "x")
        writes: list[tuple[str, object]] = []

        async def fake_get(name):
            return table

        async def fake_set(name, value):
            writes.append((name, value))

        client.async_get_config = fake_get  # type: ignore[method-assign]
        client.async_set_config = fake_set  # type: ignore[method-assign]
        return client, writes

    async def test_status_led_refuses_unexpected_shapes(self) -> None:
        for bad in (None, {}, [], ["x"], {"Enable": True}, "garbage"):
            client, writes = self._client_with_table(bad)
            with self.assertRaises(proto.LorexConfigError):
                await client.async_set_status_led(True)
            self.assertEqual(writes, [], f"wrote a guessed table for {bad!r}")

    async def test_status_led_writes_back_read_table(self) -> None:
        table = [{"Enable": True, "Other": 7}, {"Enable": True}]
        client, writes = self._client_with_table(table)
        await client.async_set_status_led(False)
        self.assertEqual(
            writes, [("LightGlobal", [{"Enable": False, "Other": 7}, {"Enable": True}])]
        )

    async def test_doorbell_sound_refuses_unexpected_shapes(self) -> None:
        for bad in (None, {}, [], "garbage"):
            client, writes = self._client_with_table(bad)
            with self.assertRaises(proto.LorexConfigError):
                await client.async_set_silence_chime(True)
            with self.assertRaises(proto.LorexConfigError):
                await client.async_set_ring_volume(10)
            self.assertEqual(writes, [])


class TestNetworkInputLimits(unittest.IsolatedAsyncioTestCase):
    """Oversized or hostile frames from the LAN must be rejected, not buffered."""

    async def test_oversized_packet_rejected(self) -> None:
        reader = asyncio.StreamReader()
        hdr = bytearray(32)
        hdr[0] = 0xF6
        struct.pack_into("<I", hdr, 4, proto._MAX_PACKET_BODY + 1)
        reader.feed_data(bytes(hdr))
        with self.assertRaises(proto.LorexConnectionError):
            await proto.LorexDoorbellClient._read_packet(reader)

    def test_discovery_uses_source_address_and_tolerates_junk(self) -> None:
        def pkt(payload) -> bytes:
            body = json.dumps(payload).encode()
            return struct.pack("<I4sIIIIII", 0x20, b"DHIP", 0, 0, len(body), 0, len(body), 0) + body

        good = pkt({"method": "client.notifyDevInfo", "params": {"deviceInfo": {
            "IPv4Address": {"IPAddress": "8.8.8.8"}, "Port": 35000}}})
        dev = proto.parse_dhdiscover_reply(good, source_host="192.168.1.50")
        self.assertIsNotNone(dev)
        self.assertEqual(dev.host, "192.168.1.50")

        junk = pkt({"method": "client.notifyDevInfo", "params": {"deviceInfo": {
            "IPv4Address": "not-a-dict", "Port": "abc"}}})
        dev = proto.parse_dhdiscover_reply(junk, source_host="192.168.1.51")
        self.assertIsNotNone(dev)
        self.assertEqual(dev.port, proto.DEFAULT_PORT)

        self.assertIsNone(proto.parse_dhdiscover_reply(pkt(["not", "a", "dict"])))


if __name__ == "__main__":
    unittest.main()
