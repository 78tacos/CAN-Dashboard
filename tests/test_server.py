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
            "HTTP_PORT",
            "WEBSOCKET_PORT",
            "WEBSOCKET_HOST",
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
        self.assertEqual(server.HTTP_PORT, 3000)
        self.assertEqual(server.WEBSOCKET_PORT, 8080)
        self.assertEqual(server.WEBSOCKET_HOST, "127.0.0.1")
        self.assertEqual(server.CAN_INTERFACE, "vcan0")
        self.assertTrue(server.AUTO_OPEN_BROWSER)

    def test_reads_all_environment_overrides(self):
        server, _, _ = _import_server_with_env(
            {
                "HTTP_PORT": "4100",
                "WEBSOCKET_PORT": "9090",
                "WEBSOCKET_HOST": "0.0.0.0",
                "CAN_INTERFACE": "can0",
                "AUTO_OPEN_BROWSER": "false",
            }
        )
        self.assertEqual(server.HTTP_PORT, 4100)
        self.assertEqual(server.WEBSOCKET_PORT, 9090)
        self.assertEqual(server.WEBSOCKET_HOST, "0.0.0.0")
        self.assertEqual(server.CAN_INTERFACE, "can0")
        self.assertFalse(server.AUTO_OPEN_BROWSER)

    def test_boolean_env_parsing_variants(self):
        for truthy in ("1", "true", "TRUE", "yes", "on"):
            server, _, _ = _import_server_with_env({"AUTO_OPEN_BROWSER": truthy})
            self.assertTrue(server.AUTO_OPEN_BROWSER, msg=f"expected True for {truthy!r}")
        for falsy in ("0", "false", "FALSE", "no", "off", ""):
            server, _, _ = _import_server_with_env({"AUTO_OPEN_BROWSER": falsy})
            self.assertFalse(server.AUTO_OPEN_BROWSER, msg=f"expected False for {falsy!r}")

    def test_start_websocket_server_binds_configured_host_and_port(self):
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

        def _fake_serve(handler, host, port):
            serve_calls.append((handler, host, port))
            return _StopServe()

        fake_websockets.serve.side_effect = _fake_serve

        async def _run():
            with mock.patch.object(server, "can_reader", new=mock.AsyncMock()):
                with self.assertRaisesRegex(RuntimeError, "stop-loop"):
                    await server.start_websocket_server(bus=object())

        asyncio.run(_run())
        self.assertEqual(len(serve_calls), 1)
        self.assertEqual(serve_calls[0][1:], ("0.0.0.0", 9123))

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

        def _fake_serve(handler, host, port):
            serve_calls.append((handler, host, port))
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
        self.assertEqual(serve_calls[0][1:], ("0.0.0.0", 8099))

    def test_docker_files_configure_websocket_host_and_auto_open(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        setup_sh = (REPO_ROOT / "docker-setup.sh").read_text(encoding="utf-8")
        setup_bat = (REPO_ROOT / "docker-setup.bat").read_text(encoding="utf-8")

        self.assertIn("ENV WEBSOCKET_HOST=0.0.0.0", dockerfile)
        self.assertIn("ENV AUTO_OPEN_BROWSER=false", dockerfile)
        self.assertIn("WEBSOCKET_HOST=127.0.0.1", compose)
        self.assertIn("WEBSOCKET_HOST=0.0.0.0", setup_sh)
        self.assertIn("WEBSOCKET_HOST=0.0.0.0", setup_bat)


if __name__ == "__main__":
    unittest.main()
