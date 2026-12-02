# Telegram Join-Request Tracker (Meta Pixel + Conversions API)

Fires Meta's `Subscribe` event only when someone actually sends a join request
to your channel, not when they click the landing-page button.

## How it works
1. Visitor opens `/` (Pixel fires PageView, stores `_fbp` / `_fbc`).
2. Button tap -> `/api/link` creates a unique invite link (join-request mode)
   and saves the visitor's fbp/fbc/IP/user-agent against it.
3. Visitor lands in Telegram, taps "Request to Join".
4. Telegram sends `chat_join_request` to `/telegram/webhook`.
5. Server looks up the link and sends `Subscribe` to Meta's Conversions API.

## Setup
1. Create a bot in @BotFather. Add it as **admin** of your channel with
   the "Invite users via link" permission (and "Add members" if using auto-approve).
2. Get the channel ID (starts with `-100`).
3. Pixel ID + Conversions API token from Meta Events Manager.
4. `cp .env.example .env` and fill it in.
5. Deploy on any HTTPS host (Render, Railway, Fly.io, a VPS behind Caddy/nginx):
   `pip install -r requirements.txt`
   `gunicorn -w 1 -b 0.0.0.0:8000 app:app` (load .env first, e.g. `set -a; . ./.env; set +a`)
6. Open once: `https://yourdomain.com/setup?key=SETUP_KEY` -> should return `"ok": true`.
7. Test: set `TEST_EVENT_CODE`, open the landing page, tap the button,
   request to join, and watch Events Manager > Test Events for `Subscribe`.
8. Point your Meta ads at `https://yourdomain.com/` and optimize for Subscribe.

## Notes
- Keep one gunicorn worker, or move to Postgres (SQLite is fine for small scale).
- Telegram may rate-limit creating many invite links per minute at high traffic.
- Remove TEST_EVENT_CODE before going live.

## Using ANY landing page (WordPress, Elementor, Webflow, Systeme.io, plain HTML...)
1. Add your domain to `ALLOWED_ORIGINS` in `.env` and restart.
2. Make sure your **Meta Pixel is installed on that page**.
3. Paste this just before `</body>` (or in the builder's "custom code / footer scripts"):

       <script src="https://yourdomain.com/snippet.js" defer></script>

4. Mark your join button with ONE of these (no real Telegram link anywhere):
   - add the CSS class `tg-join`, or
   - add the attribute `data-tg-join`, or
   - set the button link to `#tg-join`
5. Publish, tap the button, request to join, and check Events Manager > Test Events.

If a builder forces you to fill the URL field, use `#tg-join`.

## Report: clicks vs real joins
Open `https://yourdomain.com/report?key=SETUP_KEY` to see button clicks, real join requests,
unique people, how many were sent to Meta, and the share of clicks that never joined.
JSON version: `/api/stats?key=SETUP_KEY&days=7`.

## Dashboard
Open `https://yourdomain.com/report?key=SETUP_KEY`.
Sections: top tabs (Total / Today / Yesterday / 7 Days / 30 Days) with join requests and outcomes,
funnel (page visits -> join button -> join request -> joined), member status cards,
Meta delivery (with retry), and members history in the footer (All / In Channel / Left / Removed / Pending).

IMPORTANT: after updating, open `/setup?key=SETUP_KEY` again. It now also subscribes to member
join/leave updates. The bot must be an admin of the channel to receive them.
History starts from the day this is switched on.
