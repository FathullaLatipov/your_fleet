# voice-service

YourFleet AI shop-calling voice service. Two processes:

- **Python service** (`voice_service.app:create_app`): conversation brain (Claude), speech
  (Azure/ElevenLabs), shop-quote tools, intake `POST /calls`, session `WS /stream`,
  `GET /health`, and the signed result callback to the YourFleet backend.
- **Node edge** (`edge/`): RingCentral SIP softphone bridged to the Python `WS /stream`;
  exposes bearer-authenticated `POST /dial`.

> **Shipped wired to a mock softphone. Running anything in this repo does not place a real
> call.** The backend defaults to `SHOP_CALL_ENGINE=mock` (no voice-service involved), the
> compose services are opt-in (`--profile voice`), and the edge has no SIP line unless the
> five `SIP_INFO_*` values (its optional default line, not in the repo) are set or the backend
> sends a carrier's own line in `POST /calls` `sip`. Real dialing is the rollout-2a gate
> below.

## Env vars

`./.env.example` is the authoritative list of every env **name** for both services
(with comments, no values). `edge/.env.example` lists the edge's subset. Never commit a real
`.env`. `VOICE_SERVICE_TOKEN` must be identical on the backend, the Python service and the edge.

## Local run (no real calls)

Python service and tests (keyless, no network):

    cd voice-service
    pip install -e ".[dev]"
    python -m pytest -q                       # fakes for STT/TTS/brain; no paid API
    VOICE_SERVICE_TOKEN=dev-token uvicorn voice_service.app:create_app --factory --port 8080
    curl http://127.0.0.1:8080/health

Edge tests (the SIP layer is faked in the tests):

    cd voice-service/edge
    npm ci
    npm test            # and: npm run typecheck

The edge process itself (`npm start`) registers a real SIP device as its default line when all
five `SIP_INFO_*` are set (a registration failure is logged, not fatal); without them it starts
with no default line and `/dial` answers 503 unless the request carries `sip` (a carrier's own
line, registered on demand, revoked after 10 min idle). To exercise the end-to-end flow
without telephony, leave the backend on `SHOP_CALL_ENGINE=mock`; the Python/edge test suites
cover the `/stream` session and the bridge against fakes.

## Docker / compose

Images: `voice-service/Dockerfile` (serves only `voice_service.app:create_app` on internal
port 8080; there is no Twilio/phone webhook app in the image) and
`voice-service/edge/Dockerfile` (runs the TS edge with tsx on 8787).

The repo-root `docker-compose.yml` adds two services behind the `voice` profile, so a plain
`docker compose up` does not start them:

    docker compose --profile voice up -d --build

| service | role | reachable from |
| --- | --- | --- |
| `yourfleet-voice` | Python service, port 8080 | `api` / `telegram-bot` at `http://yourfleet-voice:8080` (the backend's `VOICE_SERVICE_URL` default) |
| `yourfleet-voice-edge` | Node edge, port 8787 | only `yourfleet-voice`, over the private `voice` network |

Neither publishes a host port (the edge's `/dial` must never be internet-reachable: toll
fraud). `yourfleet-voice` joins both the default network (to talk to `api`) and `voice`; the
edge joins only `voice`. Recordings go to the `yourfleet_voice_recordings` volume.
The backend posts a `callback_url` built from its `PUBLIC_API_BASE`; set that to an address
`yourfleet-voice` can reach (e.g. `http://api:8000`).

Health check: `docker compose exec yourfleet-voice python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8080/health').read())"`
(the image also has a `HEALTHCHECK`).

## Rollout 2a: real-call gate

Nothing dials a real number until **all** of these are provided and signed off:

1. The five RingCentral `SIP_INFO_*` values (`DOMAIN`, `OUTBOUND_PROXY`, `USERNAME`,
   `PASSWORD`, `AUTHORIZATION_ID`), set **server-side only** (never committed).
2. The caller-ID number.
3. The ElevenLabs English voice id (`ELEVENLABS_VOICE_ID`) and API key.
4. The approved call-disclosure wording.
5. Owner sign-off to dial.

Then set `SHOP_CALL_ENGINE=ringcentral` on the backend. The first real dial targets **only**
`SHOP_CALL_ALLOWLIST` (the owner's test number). Rollback is instant: `SHOP_CALL_ENGINE=mock`.
