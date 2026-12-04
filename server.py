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


def load_config():
    return {
        'http_port': _parse_int_env('HTTP_PORT', 3000),
        'websocket_port': _parse_int_env('WEBSOCKET_PORT', 8080),
        'websocket_host': os.environ.get('WEBSOCKET_HOST', '').strip() or '127.0.0.1',
        'can_interface': os.environ.get('CAN_INTERFACE', '').strip() or 'vcan0',
        'auto_open_browser': _parse_bool_env('AUTO_OPEN_BROWSER', True),
    }


_config = load_config()
HTTP_PORT = _config['http_port']
WEBSOCKET_PORT = _config['websocket_port']
WEBSOCKET_HOST = _config['websocket_host']
CAN_INTERFACE = _config['can_interface']
AUTO_OPEN_BROWSER = _config['auto_open_browser']

clients = set()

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
            try:
                data = json.loads(message)
                
                can_msg = can.Message(
                    arbitration_id=data['id'],
                    data=data['data'],
                    is_extended_id=data.get('is_extended', False)
                )
                
                bus.send(can_msg)
                print(f"→ Sent CAN: ID=0x{data['id']:X}")
                
            except json.JSONDecodeError:
                print("✗ Invalid JSON received")
            except Exception as e:
                print(f"✗ Error sending CAN: {e}")
    
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        clients.remove(websocket)
        print(f"✗ WebSocket client disconnected (Total: {len(clients)})")


def start_http_server():
    """Start HTTP server in a separate thread"""
    handler = CORSHTTPRequestHandler
    
    with socketserver.TCPServer(("", HTTP_PORT), handler) as httpd:
        print(f"✓ HTTP Server running on http://localhost:{HTTP_PORT}")
        httpd.serve_forever()


async def start_websocket_server(bus):
    """Start WebSocket server for CAN communication"""
    
    asyncio.create_task(can_reader(bus))

    async with websockets.serve(websocket_handler, WEBSOCKET_HOST, WEBSOCKET_PORT):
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
            async with websockets.serve(websocket_handler, WEBSOCKET_HOST, WEBSOCKET_PORT):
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
