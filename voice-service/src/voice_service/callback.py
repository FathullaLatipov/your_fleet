"""Result callback to the YourFleet backend."""

import re
from pathlib import Path

import httpx


async def post_result(callback_url: str, token: str, body: dict) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            callback_url, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        resp.raise_for_status()


async def put_recording(callback_url: str, token: str, path: str | Path) -> None:
    """Upload the call recording to the backend. The recording endpoint is the result
    endpoint with its trailing /result swapped for /recording; the file rides as the
    multipart `file` field (backend: PUT .../recording, UploadFile `file`)."""
    url = re.sub(r"/result$", "/recording", callback_url)
    async with httpx.AsyncClient(timeout=60) as client:
        with open(path, "rb") as f:
            resp = await client.put(
                url, files={"file": f}, headers={"Authorization": f"Bearer {token}"}
            )
        resp.raise_for_status()
