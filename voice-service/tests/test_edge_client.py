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


SIP = {
    "domain": "sip.ringcentral.com",
    "outbound_proxy": "sip10.ringcentral.com:5096",
    "username": "16505550123",
    "password": "pw-SECRET-9f8e7d",
    "authorization_id": "802398123",
}


async def test_dial_adds_camelcase_sip_when_given():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(202, json={"accepted": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await edge_client.dial(
        "http://edge.test/dial", "tok123", "call-1", "+15551234567", client=client, sip=SIP
    )
    assert seen[0] == {
        "call_id": "call-1",
        "phone": "+15551234567",
        "sip": {
            "domain": "sip.ringcentral.com",
            "outboundProxy": "sip10.ringcentral.com:5096",
            "username": "16505550123",
            "password": "pw-SECRET-9f8e7d",
            "authorizationId": "802398123",
        },
    }


async def test_dial_omits_sip_key_when_none():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(202)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await edge_client.dial(
        "http://edge.test/dial", "t", "call-1", "+15551234567", client=client, sip=None
    )
    assert "sip" not in seen[0]


async def test_dial_error_raises_without_leaking_sip():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(502)))
    try:
        await edge_client.dial(
            "http://edge.test/dial", "t", "call-1", "+15551234567", client=client, sip=SIP
        )
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == 502
        for value in SIP.values():
            assert value not in str(exc) and value not in repr(exc)
    else:
        raise AssertionError("expected HTTPStatusError")
