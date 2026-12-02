# Telegram PTI — walk-around video via the bot (design)

**Date:** 2026-12-03
**Status:** approved (user chose bot route + bot-only, 2026-12-03)

## Intent & why

Drivers record one walk-around video for a video-mode inspection. The mini-app
is served over HTTPS (Vercel) while the backend is plain HTTP on the VPS
(`:8010`, no TLS), so a browser upload straight to the VPS is blocked as mixed
content, and routing the upload through the Vercel proxy hits its ~4.5 MB body
cap. The robust path — and the one RaiseDash uses — is to have the driver send
the clip to the bot as a normal Telegram message; the bot (on the VPS,
server-to-server with Telegram, no browser, no Vercel) downloads it and attaches
it to the pending inspection.

## Goals

- Video-mode inspection is created at "Finish" with no file (links driver/truck/
  trailer like photo mode); `video_path` stays NULL = *awaiting video*.
- Driver sends the clip to the bot chat; the bot correlates it to that chat's
  most-recent awaiting-video inspection, downloads via `getFile`, stores it on
  the shared media volume, and posts the result + report link to the chat.
- The result is posted **once**, after the video lands (not at submit time).

## Non-goals / anti-goals

- No in-page upload fallback (bot-only, per user).
- No self-hosted Telegram Bot API server yet — so bot downloads are capped at
  Telegram's 20 MB cloud limit; oversize clips get a friendly "send a shorter
  clip" reply rather than a silent failure.
- No per-sender binding in v1: correlation is most-recent-awaiting-in-this-chat.
  Two drivers filming in the same group at the same second could cross; rare,
  tightened later by storing the submitter's Telegram user id.

## Approach

1. **Submit (video mode, no file):** create the inspection, defer the result
   post when `mode == "video" and video_path is None`.
2. **Bot video handler:** intercept `message.video` (and `document` with a
   `video/*` mime) before command parsing. Reject > 20 MB up front using the
   message's `file_size`. `getFile` → download → sniff container (`_video_ext`)
   → write to `<media>/pti/<id>/<uuid>.<ext>` → set `video_path` → post result.
3. **Correlation:** `find_awaiting_video(chat_id)` = most recent
   `PreTripInspection` with `chat_id`, `mode == "video"`, `video_path IS NULL`,
   `created_at` within 30 min.
4. **Infra:** the `telegram-bot` compose service must mount the shared
   `yourfleet_media` volume and set `MEDIA_DIR=/app/media` so the api serves what
   the bot writes.

## Left to the builder

Message copy; exact 30-min TTL; whether to also accept `video_note`.
