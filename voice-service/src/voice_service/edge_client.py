"""Client for the Node edge that places the RingCentral call."""

import httpx


async def dial(
    edge_dial_url: str,
    token: str,
    call_id: str,
    phone: str,
    client: httpx.AsyncClient | None = None,
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    body = {"call_id": call_id, "phone": phone}
    if client is not None:
        resp = await client.post(edge_dial_url, json=body, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=15) as c:
            resp = await c.post(edge_dial_url, json=body, headers=headers)
    resp.raise_for_status()
