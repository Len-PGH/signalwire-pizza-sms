# signalwire-pizza-sms

<p align="center">
  <img src="web/logo.png" alt="Gino's Pizza" width="280">
</p>

> A three-channel SignalWire demo in a single container: **voice AI agent** with a live visual pizza-builder UI, **SMS** ordering with images and an order lifecycle, and **inbound + outbound fax** with OCR-driven order entry. Plus a runtime-editable admin panel for menu, promo codes, templates, and timings.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Built with: SignalWire Agents](https://img.shields.io/badge/Built%20with-signalwire--agents-0066cc.svg)](https://github.com/signalwire/signalwire-agents)

## What it does

The same FastAPI app handles three customer channels. All three drop into the same order pipeline (`/api/orders`), so an SMS order, a voice order from the AI agent, and a faxed-in order form all produce the same record and the same SMS lifecycle updates.

| Channel | How customers use it |
|---|---|
| 🎙️ **Voice (AI agent)** | Customer calls in, talks to an AI agent powered by the [SignalWire Agents SDK][sdk]. A web canvas builds their pizza in real time as they order — crust, sauce, cheese, toppings, finish. 14-step state machine, 30 SWAIG tools. |
| 💬 **SMS / MMS** | Customer texts `MENU`, gets an image carousel of specialties. Replies with `ORDER 1+3 PIZZA10 DELIVERY 123 Main St`. Order lifecycle (placed → preparing → ready → delivered) drives outbound SMS notifications. Click-to-call (`CALL` keyword) originates a callback that runs `detect_machine` and either transfers to the AI agent or leaves a voicemail. |
| 📠 **Fax** | The fax tone is detected on the CALL flow. Caller receives `menu.pdf` — a fillable order form. They mark items, write quantities and a phone number, fax the form back. The container OCRs the response and places the order, then originates an outbound fax with a confirmation receipt. |

Plus a 🛠️ **runtime admin panel** at `/admin` for editing the menu, promo codes, SMS reply templates, lifecycle timings, and store hours — all without a redeploy.

## Quickstart

```bash
git clone <this repo>
cd signalwire-pizza-sms

cp .env.example .env
# Fill in SIGNALWIRE_SPACE_NAME, SIGNALWIRE_PROJECT_ID, SIGNALWIRE_TOKEN,
# SMS_FROM_NUMBER, SWML_BASIC_AUTH_PASSWORD, and PUBLIC_BASE_URL.

docker compose up -d --build
```

The container must be reachable from SignalWire's network. For local testing, tunnel it (`cloudflared tunnel`, `ngrok http`, `tailscale funnel`) and set `PUBLIC_BASE_URL` to the public scheme+host the tunnel exposes.

Then, in the SignalWire dashboard for your number:

| Capability | URL to set |
|---|---|
| **Voice (script type: SWML)** | `https://signalwire:****@<host>/swml` |
| **Messaging (script type: SWML)** | `https://signalwire:****@<host>/swml-message` |
| **Fax** | `https://signalwire:****@<host>/inbound-fax` |

Replace `****` with the value of `SWML_BASIC_AUTH_PASSWORD`. Embedded credentials are how SignalWire's executor authenticates against the gated webhooks.

## Try it

1. Text `MENU` from any phone to your `SMS_FROM_NUMBER`.
2. Text `ORDER 1+3 PIZZA10 PICKUP`.
3. Watch the placed-order reply land with subtotal, discount, and ETA.
4. Roughly 30 seconds later you'll get "your order is in the oven", then "ready for pickup", then "delivered".
5. Text `CALL` — your phone will ring in a few seconds. Answer it to talk to the AI agent.
6. Open `https://<host>/admin` with the credentials from `.env` to edit the menu live and watch the next inbound SMS reflect the change.

## SMS keywords

| Keyword | Effect |
|---|---|
| `MENU` | Send the specialty list + an MMS carousel of pizza images (first time per number per 2h window; text-only after). |
| `ORDER <#>` | Place an order. Supports `1+3` (combo), `2 x2` (qty), `PICKUP`, `DELIVERY <address>`, and any active promo code mentioned in the text. |
| `STATUS` | Look up the latest order's lifecycle state and ETA. |
| `CANCEL` | Cancel the most recent placed order (only valid before `ready`). |
| `AGAIN` | Re-order the previous order. |
| `HOURS` | Reply the configured open hours. |
| `PROMO` | List every active promo code with its discount. |
| `CALL` | Originate a callback. AMD routes the call: HUMAN → AI agent, MACHINE → voicemail TTS, FAX → faxes the order form. |
| `AGENT` | Notify a human team member (if `AGENT_PHONE` is configured) and reply to the customer that someone will follow up. |
| `HELP` / `STOP` / `START` | Standard 10DLC compliance. STOP / START are enforced at the SWML precheck before any other handler runs. |

## Admin panel

`https://<host>/admin` — HTTP Basic Auth, gated by `ADMIN_PASSWORD`. Returns `503` if `ADMIN_PASSWORD` is unset (admin is opt-in).

| Tab | What you can change |
|---|---|
| Menu items | Add / remove pizzas, change price, swap image URL, toggle each item's image inclusion in MMS, set position. Per-item **Pricing rules** modal lets you stack day-of-week + time-window overrides (e.g. "Mon–Fri 10:00–13:00 → $5.99, label `Lunch special`"). |
| Promo codes | Multiple active codes, each `percent` or `flat` discount, optional label. Customers apply by mentioning the code in their ORDER text. |
| Templates | Every SMS body the system sends — help, stop, start, promo, agent fallback, closed, voicemail. Edits land on the next inbound SMS. |
| Settings | Store hours, lifecycle timings, MMS cooldown, AMD knobs. |

Screenshots and a deep-dive walkthrough live in `web/about.html` (served at `/about.html` once the container is up).

## Architecture

```
                                                +-------------------+
                                                |   SignalWire      |
                                                |     Platform      |
                                                +-------------------+
                                                   |       |     |
                          inbound SMS              |       |     |  inbound voice / fax
                +--------------------+             |       |     +---------------+
                |                    v             v       v                     v
                |  POST /swml-message      POST /swml-message            /swml  (AI agent)
                |  POST /inbound-fax       (SWML keyword router)         /inbound-fax
                |  POST /call-status       reply / send / transfer       (SWML receive_fax)
                |  POST /sms-status                |       |
                |  POST /amd-status                v       v
                |  POST /fax-status      Internal /api/* endpoints  <----- /api/orders is the
                |                          (auth-gated)                    single order entrypoint
                |
                v
   /admin           +-------------+
   /admin/api/*  -> | config_store|  SQLite tables: orders, config_menu_items,
                   |  (SQLite)   |   config_templates, config_settings, config_promos
                   +-------------+

   Outbound:  signalwire-agents SDK  ->  Relay REST
                                          POST /api/messaging/messages  (SMS / MMS)
                                          POST /api/calling/calls       (voice, fax origination)
```

Everything is one container running gunicorn with two uvicorn workers. A background asyncio task — the *lifecycle ticker* — polls SQLite every few seconds and advances orders through their state machine, firing the templated SMS at each transition.

## File map

```
.
├── app.py                 # AgentBase voice agent + AgentServer wiring + lifecycle ticker
├── admin.py               # /admin HTML + /admin/api/* JSON endpoints (auth-gated)
├── sms_handler.py         # /swml-message + every /api/* internal route + lifecycle SMS callers
├── messaging.py           # Relay REST clients (send_sms, send_mms, originate_call, originate_fax_call)
├── menu.py                # Menu data / pricing model used by the voice agent
├── menu_sms.py            # SMS-side menu rendering + parse_picks order parser
├── menu_pdf.py            # ReportLab confirmation-receipt PDF
├── fax_form.py            # Fax order-form PDF generator + form-geometry source-of-truth
├── fax_ocr.py             # Tesseract pipeline that turns inbound faxes back into order text
├── config_store.py        # SQLite-backed runtime config (menu, promos, templates, settings)
├── orders_store.py        # SQLite orders table + lifecycle helpers
├── pizza_builder.py       # Asset path resolution + price math used by the voice agent UI
├── security.py            # E.164 helpers, mask_phone, basic_auth_required, rate limiter
├── Dockerfile             # python:3.11-slim base + tesseract + poppler + tzdata
├── docker-compose.yml     # Single-service compose for local + small-prod use
└── web/
    ├── index.html             # Voice-agent pizza builder canvas
    ├── about.html             # Technical writeup of the demo (serves at /about.html)
    ├── admin.html             # Admin SPA (vanilla JS over /admin/api/*)
    ├── app.js, style.css      # Voice-agent UI
    ├── pizza-renderer.js      # Real-time pizza layer compositor
    ├── images/                # Pizza specialty photos (used in MMS)
    ├── assets/                # Pizza-builder PNG layers
    ├── admin-*.png            # Screenshots of the admin panel (used by about.html)
    └── img/_capture.py        # Playwright script for refreshing those screenshots
```

## Known SignalWire bugs hit during the build

Documented in `web/about.html` with stack traces and workarounds:

1. **YAML aliases in SWML** — `yaml.safe_dump` emits `&id001`/`*id001` when two SWML branches share a Python list reference. The Relay executor rejects the document with `relay_script_method_parameter_invalid_value` against an unrelated downstream verb. Workaround: `NoAliasDumper`.
2. **`detect_machine` schema vs. runtime** — `initial_timeout`, `end_silence_timeout`, `machine_voice_threshold`, and `timeout` are all documented as `number` with sane float defaults, but the runtime rejects every value we tried. Ship without the timing overrides and rely on platform defaults.
3. **`detect_result` casing** — the `calling.call.detect` trigger event emits `MACHINE` (uppercase), the wrap-up event emits `machine`. Match both cases in your `switch.case`.

## Stack

- [`signalwire-agents`](https://pypi.org/project/signalwire-agents/) 1.1.0 — `AgentBase`, `SWMLService`, SWML schema validator
- FastAPI + gunicorn + uvicorn
- SQLite (WAL mode) — orders, opt-outs, and runtime config in one DB
- ReportLab — PDF generation (menu, order form, confirmation)
- Tesseract + pdf2image + OpenCV (headless) — fax OCR
- Tested on Linux/x86_64 with Docker Compose v2

## License

MIT — see [LICENSE](LICENSE).

This is a demo. It is not a production e-commerce platform. Sanitize and threat-model before adapting any of it for a real menu and real customer money.

[sdk]: https://github.com/signalwire/signalwire-agents
