"""Client for the Node edge that places the RingCentral call."""

import httpx

# voice-service (snake_case, as the backend sends it) -> edge /dial (camelCase = the
# ringcentral-softphone Softphone constructor option names).
_SIP_KEYS = {
    "domain": "domain",
    "outbound_proxy": "outboundProxy",
    "username": "username",
    "password": "password",
    "authorization_id": "authorizationId",
}


async def dial(
    edge_dial_url: str,
    token: str,
    call_id: str,
    phone: str,
    client: httpx.AsyncClient | None = None,
    *,
    sip: dict | None = None,
) -> None:
    """POST the dial request. `sip` (the carrier's own SIP line; secret) is added to the
    body only when given; without it the edge uses its default line. Errors raise
    httpx.HTTPStatusError, whose message carries only the URL and status, never the body."""
    headers = {"Authorization": f"Bearer {token}"}
    body: dict = {"call_id": call_id, "phone": phone}
    if sip is not None:
        body["sip"] = {camel: sip[snake] for snake, camel in _SIP_KEYS.items()}
    if client is not None:
        resp = await client.post(edge_dial_url, json=body, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=15) as c:
            resp = await c.post(edge_dial_url, json=body, headers=headers)
    resp.raise_for_status()
