import asyncio
import importlib
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_server_with_env(env_overrides):
    """Import server.py fresh under controlled environment and stubbed dependencies."""
    fake_websockets = types.ModuleType("websockets")
    fake_websockets.exceptions = types.SimpleNamespace(ConnectionClosed=Exception)
    fake_websockets.serve = mock.MagicMock()

    fake_can = types.ModuleType("can")
    fake_can.Message = mock.MagicMock()
    fake_can.interface = types.SimpleNamespace(Bus=mock.MagicMock())

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {
            "HTTP_HOST",
            "HTTP_PORT",
            "WEBSOCKET_PORT",
            "WEBSOCKET_HOST",
            "WEBSOCKET_ALLOWED_ORIGINS",
            "ALLOW_CAN_TX",
            "CAN_INTERFACE",
            "AUTO_OPEN_BROWSER",
        }
    }
    clean_env.update(env_overrides)

    with mock.patch.dict(os.environ, clean_env, clear=True):
        with mock.patch.dict(
            sys.modules,
            {"websockets": fake_websockets, "can": fake_can},
        ):
            if str(REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(REPO_ROOT))
            sys.modules.pop("server", None)
            module = importlib.import_module("server")
            return module, fake_websockets, fake_can


class ServerConfigTests(unittest.TestCase):
    def test_defaults_when_env_unset(self):
        server, _, _ = _import_server_with_env({})
        self.assertEqual(server.HTTP_HOST, "127.0.0.1")
        self.assertEqual(server.HTTP_PORT, 3000)
        self.assertEqual(server.WEBSOCKET_PORT, 8080)
        self.assertEqual(server.WEBSOCKET_HOST, "127.0.0.1")
        self.assertTrue(server.ALLOW_CAN_TX)
        self.assertIn("http://localhost:3000", server.WEBSOCKET_ALLOWED_ORIGINS)
        self.assertIn("http://127.0.0.1:3000", server.WEBSOCKET_ALLOWED_ORIGINS)
        self.assertEqual(server.CAN_INTERFACE, "vcan0")
        self.assertTrue(server.AUTO_OPEN_BROWSER)

    def test_reads_all_environment_overrides(self):
        server, _, _ = _import_server_with_env(
            {
                "HTTP_HOST": "0.0.0.0",
                "HTTP_PORT": "4100",
                "WEBSOCKET_PORT": "9090",
                "WEBSOCKET_HOST": "0.0.0.0",
                "CAN_INTERFACE": "can0",
                "AUTO_OPEN_BROWSER": "false",
            }
        )
        self.assertEqual(server.HTTP_HOST, "0.0.0.0")
        self.assertEqual(server.HTTP_PORT, 4100)
        self.assertEqual(server.WEBSOCKET_PORT, 9090)
        self.assertEqual(server.WEBSOCKET_HOST, "0.0.0.0")
        # Non-loopback WEBSOCKET_HOST defaults ALLOW_CAN_TX to False unless opted in.
        self.assertFalse(server.ALLOW_CAN_TX)
        self.assertIn("http://localhost:4100", server.WEBSOCKET_ALLOWED_ORIGINS)
        self.assertEqual(server.CAN_INTERFACE, "can0")
        self.assertFalse(server.AUTO_OPEN_BROWSER)

    def test_boolean_env_parsing_variants(self):
        for truthy in ("1", "true", "TRUE", "yes", "on"):
            server, _, _ = _import_server_with_env({"AUTO_OPEN_BROWSER": truthy})
            self.assertTrue(server.AUTO_OPEN_BROWSER, msg=f"expected True for {truthy!r}")
        for falsy in ("0", "false", "FALSE", "no", "off", ""):
            server, _, _ = _import_server_with_env({"AUTO_OPEN_BROWSER": falsy})
            self.assertFalse(server.AUTO_OPEN_BROWSER, msg=f"expected False for {falsy!r}")

    def test_start_websocket_server_binds_configured_host_port_and_origins(self):
        server, fake_websockets, _ = _import_server_with_env(
            {
                "WEBSOCKET_HOST": "0.0.0.0",
                "WEBSOCKET_PORT": "9123",
                "CAN_INTERFACE": "can1",
            }
        )

        serve_calls = []

        class _StopServe:
            async def __aenter__(self):
                raise RuntimeError("stop-loop")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def _fake_serve(handler, host, port, **kwargs):
            serve_calls.append((handler, host, port, kwargs))
            return _StopServe()

        fake_websockets.serve.side_effect = _fake_serve

        async def _run():
            with mock.patch.object(server, "can_reader", new=mock.AsyncMock()):
                with self.assertRaisesRegex(RuntimeError, "stop-loop"):
                    await server.start_websocket_server(bus=object())

        asyncio.run(_run())
        self.assertEqual(len(serve_calls), 1)
        self.assertEqual(serve_calls[0][1:3], ("0.0.0.0", 9123))
        self.assertEqual(serve_calls[0][3].get("origins"), server.WEBSOCKET_ALLOWED_ORIGINS)

    def test_simulation_mode_binds_configured_host_and_respects_auto_open_false(self):
        server, fake_websockets, fake_can = _import_server_with_env(
            {
                "HTTP_PORT": "3050",
                "WEBSOCKET_HOST": "0.0.0.0",
                "WEBSOCKET_PORT": "8099",
                "CAN_INTERFACE": "can9",
                "AUTO_OPEN_BROWSER": "false",
            }
        )

        fake_can.interface.Bus.side_effect = OSError("no vcan")
        serve_calls = []

        class _StopServe:
            async def __aenter__(self):
                raise RuntimeError("stop-sim")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def _fake_serve(handler, host, port, **kwargs):
            serve_calls.append((handler, host, port, kwargs))
            return _StopServe()

        fake_websockets.serve.side_effect = _fake_serve

        with mock.patch.object(server.threading, "Thread") as mock_thread:
            with mock.patch.object(server.webbrowser, "open") as mock_open:
                with self.assertRaisesRegex(RuntimeError, "stop-sim"):
                    server.main()
                mock_open.assert_not_called()
                mock_thread.assert_called_once()

        fake_can.interface.Bus.assert_called_once_with(channel="can9", interface="socketcan")
        self.assertEqual(len(serve_calls), 1)
        self.assertEqual(serve_calls[0][1:3], ("0.0.0.0", 8099))
        self.assertIn("http://localhost:3050", serve_calls[0][3].get("origins"))

    def test_websocket_handler_blocks_tx_on_non_loopback_unless_enabled(self):
        class _FakeWS:
            def __init__(self, messages):
                self._messages = list(messages)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._messages:
                    raise StopAsyncIteration
                return self._messages.pop(0)

        # Default on 0.0.0.0 -> ALLOW_CAN_TX is False -> bus.send must not be called
        server, _, _ = _import_server_with_env({"WEBSOCKET_HOST": "0.0.0.0"})
        fake_bus = mock.MagicMock()
        server.bus = fake_bus
        ws = _FakeWS(['{"id": 256, "data": [1, 2, 3]}'])
        asyncio.run(server.websocket_handler(ws))
        fake_bus.send.assert_not_called()

        # Loopback -> ALLOW_CAN_TX is True -> valid frame sent, invalid frames rejected
        server_local, _, fake_can = _import_server_with_env({"WEBSOCKET_HOST": "127.0.0.1"})
        fake_bus2 = mock.MagicMock()
        server_local.bus = fake_bus2
        ws2 = _FakeWS(
            [
                '{"id": 256, "data": [1, 2, 3]}',
                '{"id": 999999, "data": [1]}',
                '{"id": 256, "data": [300]}',
                '{"id": 256, "data": [1,2,3,4,5,6,7,8,9]}',
            ]
        )
        asyncio.run(server_local.websocket_handler(ws2))
        fake_can.Message.assert_called_once_with(
            arbitration_id=256,
            data=[1, 2, 3],
            is_extended_id=False,
        )
        fake_bus2.send.assert_called_once()

    def test_docker_files_bind_host_ports_to_loopback_and_configure_env(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        setup_sh = (REPO_ROOT / "docker-setup.sh").read_text(encoding="utf-8")
        setup_bat = (REPO_ROOT / "docker-setup.bat").read_text(encoding="utf-8")

        self.assertIn("ENV HTTP_HOST=0.0.0.0", dockerfile)
        self.assertIn("ENV WEBSOCKET_HOST=0.0.0.0", dockerfile)
        self.assertIn("ENV AUTO_OPEN_BROWSER=false", dockerfile)
        self.assertIn("WEBSOCKET_HOST=127.0.0.1", compose)
        self.assertIn("HTTP_HOST=127.0.0.1", compose)
        self.assertIn("127.0.0.1:8080:8080", compose)
        self.assertIn("-p 127.0.0.1:3000:3000", setup_sh)
        self.assertIn("-p 127.0.0.1:8080:8080", setup_sh)
        self.assertNotIn("-p 8080:8080", setup_sh)
        self.assertIn("-p 127.0.0.1:3000:3000", setup_bat)
        self.assertIn("-p 127.0.0.1:8080:8080", setup_bat)
        self.assertNotIn("-p 8080:8080", setup_bat)

    def test_standalone_bridge_validates_frames_and_origins(self):
        fake_can = types.ModuleType("can")
        fake_can.interface = types.SimpleNamespace(Bus=mock.MagicMock())
        fake_can.Message = mock.MagicMock(side_effect=lambda **kw: kw)
        fake_ws = types.ModuleType("websockets")
        fake_ws.exceptions = types.SimpleNamespace(ConnectionClosed=Exception)
        fake_ws.serve = mock.MagicMock()

        spec = importlib.util.spec_from_file_location(
            "can_websocket_bridge_test", REPO_ROOT / "can_websocket_bridge.py"
        )
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"can": fake_can, "websockets": fake_ws}):
            spec.loader.exec_module(mod)

        fake_can.interface.Bus.assert_not_called()
        msg = mod.parse_can_tx_message('{"id": 256, "data": [1, 2, 255]}')
        self.assertEqual(msg, {"arbitration_id": 256, "data": [1, 2, 255], "is_extended_id": False})
        for bad in (
            '[]',
            '{"id": true, "data": [1]}',
            '{"id": 2048, "data": [1]}',
            '{"id": 256, "data": [300]}',
            '{"id": 256, "data": [1,2,3,4,5,6,7,8,9]}',
            '{"id": 256, "data": [true]}',
        ):
            with self.assertRaises(ValueError):
                mod.parse_can_tx_message(bad)

        origins = mod._parse_allowed_origins()
        self.assertIn("http://localhost:3000", origins)
        self.assertIn(None, origins)
        self.assertNotIn("*", origins)


if __name__ == "__main__":
    unittest.main()
