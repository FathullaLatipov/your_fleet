# Per-user RingCentral connection for AI shop calling — design

Date: 2026-12-22 · Status: approach chosen by owner (B: "Sign in with RingCentral"), owner said "do it" (no further questions).

## Intent

Today the AI shop-calling voice edge registers ONE SIP line from server env (`SIP_INFO_*` in
`/opt/yourfleet/.env`) and every carrier's calls would go out through it. The owner wants
self-service instead: any YourFleet user (carrier account) signs in with **their own RingCentral**
from Profile → Integrations, and AI calls for that carrier's work orders go out through **their**
line — their number is the caller ID shops see, their RingCentral bills the minutes. "So it's easier":
nobody hand-edits the server `.env` per customer.

## Hard constraint (surfaced to owner)

`ringcentral-softphone` (the edge SDK) only works with an **Existing Phone** device
(`OtherPhone` in the REST API). RingCentral App (`SoftPhone`) and WebRTC devices cannot be used.
So the connecting user's RingCentral must already have an Existing Phone device on their
extension. Wolf City itself has 0 free DigitalLine licenses, so this does not unblock Wolf City
without a license — it does work for any customer that has such a device.

RingCentral facts (from RingCentral API docs via Context7):
- Auth-code flow: `GET {server}/restapi/oauth/authorize?response_type=code&client_id&redirect_uri&state`
  → redirect `?code&state&expires_in=60` (code lives **60 s**). Exchange:
  `POST {server}/restapi/oauth/token`, `Authorization: Basic base64(client_id:client_secret)`,
  form `grant_type=authorization_code&code&redirect_uri`.
- `GET /restapi/v1.0/account/~/extension/~/device` → `{records:[{id,type,name,status,phoneLines:[{phoneInfo:{phoneNumber}}]}]}`.
- `GET /restapi/v1.0/account/~/device/{deviceId}/sip-info` → `{domain, outboundProxies:[{region, proxy, proxyTLS}], userName, password, authorizationId}`.
  Needs app scope **ReadAccounts** and the signed-in user's **ReadAccountDevices** permission
  (in practice an admin role) → a 403 here must become a clear "sign in as a RingCentral admin" message.
- SDK format: domain **without** port; outbound proxy = regional **proxyTLS with port** (prefer region `NA`).

## Goals / non-goals / anti-goals

Goals: one-click connect in Profile; SIP creds fetched automatically and stored encrypted per carrier;
per-call SIP line selection in the voice stack; disconnect; clear errors (no Existing Phone device,
no permission, RingCentral not configured).

Non-goals: storing OAuth access/refresh tokens (used once at connect, then discarded); parallel calls
per line (voice-service stays one-call-at-a-time); a DB migration (reuse `integrations`).

Anti-goals: any secret (SIP password, OAuth tokens, client secret) in logs, exception messages,
API responses or the browser; any change that starts real dialing on deploy — prod stays
`SHOP_CALL_ENGINE=mock`; the allowlist/calling-hours gate (`_dialable`) is untouched.

## Approaches considered

- A. Paste 5 SIP fields — simplest, works with the edge as-is; clunky UX.
- **B. Sign in with RingCentral (chosen)** — best UX; needs a RingCentral developer app (server-side
  auth code flow, client secret, `ReadAccounts`, redirect URI) and RingCentral's approval to let
  other companies' accounts sign in.
- C. Paste a JWT — no easier than A for customers (they'd create a developer app themselves).

## Design

### Storage (backend, no migration)
`Integration` row, `provider="ringcentral"`, `owner_user_id` = carrier user (same id as
`WorkOrder.owner_user_id`). `token_encrypted` = `crypto.encrypt(json.dumps({domain, outbound_proxy,
username, password, authorization_id, device_id}))`; `label` = device name (≤64);
`token_last4` = last 4 digits of the device's phone number (or of userName); `status`
connected|error|disconnected; `last_error`, `connected_at`, `last_checked_at` as for Samsara.
The generic catalog entry `PROVIDERS["ringcentral"]` stays `available: False` so the generic
`PUT /api/integrations/ringcentral` token endpoint keeps rejecting raw tokens.

### Backend config (`app/config.py`, compose `api` passthrough, `backend/.env.example`)
`ringcentral_client_id=""`, `ringcentral_client_secret=""`,
`ringcentral_server_url="https://platform.ringcentral.com"`, `ringcentral_redirect_uri=""`
(empty → `f"{frontend_url}/integrations/ringcentral/callback"`). Configured = id+secret non-empty.

### Backend API (all `owner_user` auth, router `/api/integrations`)
- `GET  /ringcentral/line` → `RingCentralLineOut`
- `POST /ringcentral/oauth/start` → `{"authorize_url": str}`; 503 if not configured.
  `state` = HS256 JWT signed with `jwt_secret + ":rc-oauth"`, claims `{sub: user id, purpose:
  "rc-oauth", exp: now+10min, nonce}`.
- `POST /ringcentral/oauth/callback` body `{code, state}` → `RingCentralLineOut`.
  Verify state (signature, exp, purpose, `sub == current user`) else 400. Exchange code → list
  extension devices → first `type == "OtherPhone"` (none → 400 "No Existing Phone device…") →
  sip-info (403 → 400 "sign in as an admin…") → normalize (strip domain port; proxyTLS of region NA,
  else first proxyTLS, else proxy) → upsert row → best-effort `POST /restapi/oauth/revoke`.
  RingCentral HTTP errors are mapped to short user messages; never echo response bodies.
- `DELETE /ringcentral/line` → 204 (delete the row).

`RingCentralLineOut = {configured: bool, status: "connected"|"error"|"disconnected",
device_name: str|null, phone_last4: str|null, last_error: str|null, connected_at: datetime|null}`.

### Dispatch (orchestrator `_dispatch_to_candidates`)
Load the work order owner's connected RingCentral line once per dispatch; pass
`sip={domain, outbound_proxy, username, password, authorization_id}` to `dispatch_call`, which
adds it to the `POST /calls` payload only when present. No line → no `sip` key → the edge uses its
env default line if it has one, else the dial fails and the existing manual-fallback path runs.
Mock engine path (`run_quote_calls`) is unchanged.

### voice-service (Python)
- `CallIn.sip: SipInfo | None = None`, `SipInfo{domain, outbound_proxy, username, password, authorization_id}`
  (strings, bounded length).
- `Job.sip: dict | None = field(default=None, repr=False)` — secret, never logged.
- `jobs.process_next` → `edge_client.dial(..., sip=job.sip)`; `edge_client.dial` adds
  `"sip": {"domain","outboundProxy","username","password","authorizationId"}` (camelCase = SDK
  option names) to the `/dial` body only when sip is given.

### voice edge (Node, `voice-service/edge`)
- `SIP_INFO_*` env becomes optional: all 5 set → "default line" registered at startup (log
  `sip registered` as before); registration failure is logged, not fatal. Missing → no default line.
  `VOICE_SERVICE_WS` / `VOICE_SERVICE_TOKEN` stay required.
- `validateDialBody` accepts optional `sip` (domain `^[A-Za-z0-9.-]{1,253}$` — no port;
  outboundProxy `^[A-Za-z0-9.-]{1,253}:\d{2,5}$`; username / authorizationId `^[A-Za-z0-9+*#._-]{1,64}$`;
  password string 1–256). Invalid → 400.
- Line cache `Map<"username@domain", Softphone>`; `/dial`: busy → 409; resolve line
  (sip → get-or-register, awaited **before** replying; none → default line or 503); registration
  failure → 502 (voice-service then posts a failed result); else 202 and dial as today.
- Per-call lines (not the default) are revoked after 10 min idle. SIGINT/SIGTERM revoke all.
- Logs identify a line only by the last 4 of its username; never print sip fields.

### Frontend (Next.js)
- Profile → Integrations → "RingCentral — Calls" card keeps the browser phone widget toggle and gains
  an "AI shop calling line" block: not configured → muted "Not set up on this server yet";
  disconnected → one-line explainer (needs an Existing Phone device on your RingCentral user; sign in
  as a RingCentral admin) + **Connect with RingCentral** (POST start → `window.location = authorize_url`);
  connected → "Calls go out from ••••1234 · <device name>" + Reconnect + Disconnect; error → message +
  Reconnect.
- New page `/integrations/ringcentral/callback`: reads `code`, `state`, `error` from the URL, POSTs
  callback immediately (code lives 60 s), shows success/error, links back to Profile.

### Owner setup (outside the code)
Create a RingCentral developer app: REST API app, 3-legged OAuth auth-code flow, server-side web app
(client secret), redirect URI `https://your-fleet.vercel.app/integrations/ringcentral/callback`,
app scope **ReadAccounts**; put `RINGCENTRAL_CLIENT_ID/SECRET` in `/opt/yourfleet/.env`. For other
companies' accounts the app must be approved for production by RingCentral.

## Left to the builder
Exact copy/text, component structure, test layout — follow existing patterns (Samsara accounts in
`integrations.py` + `profile/page.tsx`; `test_integrations.py`, `test_shop_calling.py`,
`voice-service/tests`, `edge/test/*.test.ts`).
