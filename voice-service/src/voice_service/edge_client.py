"""Client for the Node edge that places the RingCentral call."""

import httpx


async def dial(edge_dial_url: str, call_id: str, phone: str) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(edge_dial_url, json={"call_id": call_id, "phone": phone})
        resp.raise_for_status()
