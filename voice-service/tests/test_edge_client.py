import json

import httpx

from voice_service import edge_client


async def test_dial_sends_bearer_and_json_body():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202, json={"accepted": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await edge_client.dial("http://edge.test/dial", "tok123", "call-1", "+15551234567", client=client)
    assert seen[0].headers["authorization"] == "Bearer tok123"
    assert json.loads(seen[0].content) == {"call_id": "call-1", "phone": "+15551234567"}
