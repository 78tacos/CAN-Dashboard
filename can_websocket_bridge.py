#!/usr/bin/env python3
import asyncio
import json
import os
import can
import websockets

bus = None
clients = set()


def _parse_allowed_origins():
    raw = os.environ.get('WEBSOCKET_ALLOWED_ORIGINS')
    if raw is not None and raw.strip():
        return [
            None if item.strip().lower() == 'none' else item.strip()
            for item in raw.split(',')
            if item.strip()
        ]
    return [
        'http://localhost:3000',
        'http://127.0.0.1:3000',
        'http://[::1]:3000',
        'http://localhost',
        'http://127.0.0.1',
        'http://[::1]',
        None,
    ]


def parse_can_tx_message(message: str) -> can.Message:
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

    return can.Message(
        arbitration_id=arb_id,
        data=payload,
        is_extended_id=is_extended
    )


async def can_reader():
    """Read CAN messages and broadcast to all WebSocket clients"""
    loop = asyncio.get_event_loop()

    while True:
        # Read CAN message (non-blocking)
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


async def websocket_handler(websocket, path=None):
    """Handle WebSocket connections"""
    clients.add(websocket)
    print(f"Client connected. Total clients: {len(clients)}")

    try:
        async for message in websocket:
            if bus is None:
                continue
            try:
                can_msg = parse_can_tx_message(message)
                bus.send(can_msg)
                print(f"Sent CAN message: ID=0x{can_msg.arbitration_id:X}")

            except json.JSONDecodeError:
                print("Invalid JSON received")
            except Exception as e:
                print(f"Error sending CAN message: {e}")

    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        clients.discard(websocket)
        print(f"Client disconnected. Total clients: {len(clients)}")


async def main():
    global bus
    channel = os.environ.get('CAN_INTERFACE', '').strip() or 'vcan0'
    host = os.environ.get('WEBSOCKET_HOST', '').strip() or '127.0.0.1'
    port = int(os.environ.get('WEBSOCKET_PORT', '8080').strip() or '8080')
    origins = _parse_allowed_origins()
    bus = can.interface.Bus(channel=channel, interface='socketcan')
    asyncio.create_task(can_reader())

    async with websockets.serve(websocket_handler, host, port, origins=origins):
        print(f"WebSocket server started on ws://{host}:{port}")
        print(f"Connected to CAN interface: {channel}")
        await asyncio.Future()  # Run forever


if __name__ == "__main__":
    asyncio.run(main())
