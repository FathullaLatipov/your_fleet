"""Result callback to the YourFleet backend."""

import httpx


async def post_result(callback_url: str, token: str, body: dict) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            callback_url, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        resp.raise_for_status()
