"""Render uchun minimal health server (PORT eshitiladi)."""
import asyncio
import os


async def _handle(reader, writer):
    try:
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
    finally:
        writer.close()


async def start():
    port = int(os.environ.get("PORT", "10000"))
    return await asyncio.start_server(_handle, "0.0.0.0", port)
