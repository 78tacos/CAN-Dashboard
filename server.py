#!/usr/bin/env python3
"""
CAN Bus Train Monitor - Python Server
Serves the React app and runs the WebSocket CAN bridge
"""

import asyncio
import websockets
import json
import can
import http.server
import socketserver
import threading
import webbrowser
import os
from pathlib import Path

def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off", ""):
        return False
    return default


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1")


def _parse_allowed_origins(http_port: int):
    raw = os.environ.get('WEBSOCKET_ALLOWED_ORIGINS')
    if raw is not None and raw.strip():
        origins = []
        for item in raw.split(','):
            val = item.strip()
            if not val:
                continue
            origins.append(None if val.lower() == 'none' else val)
        return origins
    origins = [
        f'http://localhost:{http_port}',
        f'http://127.0.0.1:{http_port}',
        f'http://[::1]:{http_port}',
    ]
    if http_port == 80:
        origins.extend(['http://localhost', 'http://127.0.0.1', 'http://[::1]'])
    origins.append(None)  # Allow local non-browser clients without an Origin header
    return origins


def load_config():
    http_port = _parse_int_env('HTTP_PORT', 3000)
    websocket_host = os.environ.get('WEBSOCKET_HOST', '').strip() or '127.0.0.1'
    return {
        'http_host': os.environ.get('HTTP_HOST', '').strip() or '127.0.0.1',
        'http_port': http_port,
        'websocket_port': _parse_int_env('WEBSOCKET_PORT', 8080),
        'websocket_host': websocket_host,
        'websocket_allowed_origins': _parse_allowed_origins(http_port),
        'allow_can_tx': _parse_bool_env('ALLOW_CAN_TX', _is_loopback_host(websocket_host)),
        'can_interface': os.environ.get('CAN_INTERFACE', '').strip() or 'vcan0',
        'auto_open_browser': _parse_bool_env('AUTO_OPEN_BROWSER', True),
    }


_config = load_config()
HTTP_HOST = _config['http_host']
HTTP_PORT = _config['http_port']
WEBSOCKET_PORT = _config['websocket_port']
WEBSOCKET_HOST = _config['websocket_host']
WEBSOCKET_ALLOWED_ORIGINS = _config['websocket_allowed_origins']
ALLOW_CAN_TX = _config['allow_can_tx']
CAN_INTERFACE = _config['can_interface']
AUTO_OPEN_BROWSER = _config['auto_open_browser']

clients = set()
bus = None

class CORSHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler with CORS support for React development"""
    
    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        super().end_headers()
    
    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()
    
    def log_message(self, format, *args):
        # Suppress excessive logging
        pass


async def can_reader(bus):
    """Read CAN messages and broadcast to all WebSocket clients"""
    loop = asyncio.get_event_loop()
    
    while True:
        try:
            msg = await loop.run_in_executor(None, bus.recv, 0.1)
            
            if msg is not None:
                can_data = {
                    'id': msg.arbitration_id,
                    'data': list(msg.data),
                    'timestamp': msg.timestamp,
                    'is_extended': msg.is_extended_id
                }
                
                if clients:
                    message = json.dumps(can_data)
                    await asyncio.gather(
                        *[client.send(message) for client in clients],
                        return_exceptions=True
                    )
        except Exception as e:
            print(f"Error reading CAN: {e}")
            await asyncio.sleep(0.1)


async def websocket_handler(websocket):
    """Handle WebSocket connections"""
    clients.add(websocket)
    print(f"✓ WebSocket client connected (Total: {len(clients)})")
    
    try:
        async for message in websocket:
            if not ALLOW_CAN_TX or bus is None:
                continue
            try:
                data = json.loads(message)
                if not isinstance(data, dict):
                    raise ValueError("Payload must be a JSON object")

                arb_id = data.get('id')
                payload = data.get('data')
                is_extended = bool(data.get('is_extended', False))
                max_id = 0x1FFFFFFF if is_extended else 0x7FF
                if isinstance(arb_id, bool) or not isinstance(arb_id, int) or not (0 <= arb_id <= max_id):
                    raise ValueError("Invalid CAN arbitration ID")
                if not isinstance(payload, list) or len(payload) > 8 or any(
                    isinstance(b, bool) or not isinstance(b, int) or not (0 <= b <= 255)
                    for b in payload
                ):
                    raise ValueError("Invalid CAN payload bytes")

                can_msg = can.Message(
                    arbitration_id=arb_id,
                    data=payload,
                    is_extended_id=is_extended
                )
                
                bus.send(can_msg)
                print(f"→ Sent CAN: ID=0x{arb_id:X}")
                
            except json.JSONDecodeError:
                print("✗ Invalid JSON received")
            except Exception as e:
                print(f"✗ Error sending CAN: {e}")
    
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        clients.remove(websocket)
        print(f"✗ WebSocket client disconnected (Total: {len(clients)})")


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def start_http_server():
    """Start HTTP server in a separate thread"""
    handler = CORSHTTPRequestHandler
    
    with _ReusableTCPServer((HTTP_HOST, HTTP_PORT), handler) as httpd:
        print(f"✓ HTTP Server running on http://{HTTP_HOST}:{HTTP_PORT}")
        httpd.serve_forever()


async def start_websocket_server(bus):
    """Start WebSocket server for CAN communication"""
    
    asyncio.create_task(can_reader(bus))

    async with websockets.serve(
        websocket_handler,
        WEBSOCKET_HOST,
        WEBSOCKET_PORT,
        origins=WEBSOCKET_ALLOWED_ORIGINS,
    ):
        print(f"✓ WebSocket server running on ws://{WEBSOCKET_HOST}:{WEBSOCKET_PORT}")
        print(f"✓ Connected to CAN interface: {CAN_INTERFACE}")
        await asyncio.Future()  # Run forever


def main():
    """Main entry point"""
    
    print("\n" + "="*60)
    print("CAN Bus Train Monitor - Python Server")
    print("="*60 + "\n")
    
    print("Starting server...")
    
    try:
        global bus
        bus = can.interface.Bus(channel=CAN_INTERFACE, interface='socketcan')
        print(f"✓ Connected to CAN interface: {CAN_INTERFACE}")
    except Exception as e:
        print(f"✗ Could not connect to CAN interface '{CAN_INTERFACE}': {e}")
        print("  Running in simulation mode (no real CAN data)")
        bus = None
    
    http_thread = threading.Thread(target=start_http_server, daemon=True)
    http_thread.start()
    
    if AUTO_OPEN_BROWSER:
        import time
        time.sleep(1)  # Wait for server to start
        webbrowser.open(f'http://localhost:{HTTP_PORT}')
        print(f"\n✓ Opened browser at http://localhost:{HTTP_PORT}")
    
    print("\n" + "-"*60)
    print("Server is running!")
    print(f"  → Web Interface: http://localhost:{HTTP_PORT}")
    print(f"  → WebSocket: ws://{WEBSOCKET_HOST}:{WEBSOCKET_PORT}")
    print("  → Press Ctrl+C to stop")
    print("-"*60 + "\n")
    
    # Blocks on the WebSocket server.
    if bus:
        asyncio.run(start_websocket_server(bus))
    else:
        # No SocketCAN interface; still serve the page and WebSocket.
        async def dummy_server():
            async with websockets.serve(
                websocket_handler,
                WEBSOCKET_HOST,
                WEBSOCKET_PORT,
                origins=WEBSOCKET_ALLOWED_ORIGINS,
            ):
                print("Running in simulation mode...")
                await asyncio.Future()
        
        asyncio.run(dummy_server())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n✓ Server stopped by user")
    except Exception as e:
        print(f"\n✗ Error: {e}")
        import traceback
        traceback.print_exc()
