# Brand Voice Enforcer

Enforce your brand guidelines automatically across Gmail, Google Docs, Notion, Slack, and every tool your team uses.

## What it is

Three parts working together:

1. **Admin Dashboard** — configure your brand kit (tone, banned words, terminology, visual identity, legal rules)
2. **REST API** — single `/v1/enforce` endpoint that flags violations and rewrites text using Claude AI
3. **Chrome Extension** — sits inside Gmail, Google Docs, Notion, HubSpot, etc. and flags violations inline as employees type

## Quick Start

### 1. Backend

```bash
cd backend
pip install -r requirements.txt
cp .env.example .env
# Edit .env and add your ANTHROPIC_API_KEY
uvicorn main:app --reload
```

Backend runs at `http://localhost:8000`. Swagger docs at `http://localhost:8000/docs`.

### 2. Frontend

Open `frontend/login.html` directly in your browser, or serve the folder:

```bash
cd frontend
npx serve .
```

Create an account → configure your brand kit → test in the sandbox.

### 3. Chrome Extension

1. Open Chrome → `chrome://extensions/`
2. Enable **Developer Mode** (top right)
3. Click **Load unpacked** → select the `extension/` folder
4. Click the extension icon → enter your API key from the dashboard
5. Open Gmail or Google Docs and start typing

## File Structure

```
brand-voice-enforcer/
├── backend/
│   ├── main.py              # FastAPI app, all routes
│   ├── models.py            # SQLAlchemy models
│   ├── database.py          # DB connection (SQLite)
│   ├── enforcer.py          # Claude API logic
│   ├── stripe_handler.py    # Placeholder (Stripe logic in main.py)
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   ├── index.html           # Landing page
│   ├── login.html           # Login/signup
│   ├── dashboard.html       # Brand kit config + sandbox
│   ├── analytics.html       # Violation analytics
│   └── assets/
│       ├── style.css        # Global design system
│       └── app.js           # Shared JS utilities
├── extension/
│   ├── manifest.json        # Chrome MV3 manifest
│   ├── content.js           # Injected into pages
│   ├── background.js        # Service worker, API calls
│   ├── popup.html           # Extension popup
│   ├── popup.js
│   └── style.css            # Injected styles
└── README.md
```

## Environment Variables

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Your Claude API key (required) |
| `STRIPE_SECRET_KEY` | Stripe secret key for payments |
| `STRIPE_WEBHOOK_SECRET` | Stripe webhook signing secret |
| `STRIPE_PRICE_ID_STARTER` | Stripe price ID for Starter plan |
| `STRIPE_PRICE_ID_GROWTH` | Stripe price ID for Growth plan |
| `JWT_SECRET` | Random secret for JWT signing |
| `DATABASE_URL` | SQLite URL (default: `sqlite:///./brandvoice.db`) |
| `FRONTEND_URL` | Frontend URL for Stripe redirects |

## API Reference

### Public endpoints (require `X-API-Key` header)

**POST /v1/enforce**
```json
{
  "text": "Hey! Just wanted to circle back and leverage our synergy.",
  "context": "email_external",
  "mode": "both"
}
```

Response:
```json
{
  "brand_score": 45,
  "violations": [
    {
      "id": "v1",
      "type": "banned_word",
      "severity": "medium",
      "original_text": "circle back",
      "message": "'circle back' is a banned phrase.",
      "suggestion": "follow up"
    }
  ],
  "rewritten": "Hey. Just wanted to follow up and use our collaboration.",
  "summary": "2 banned phrases found."
}
```

### Auth endpoints

- `POST /auth/signup` — create account
- `POST /auth/login` — get JWT token
- `GET /auth/me` — current user info

### Brand kit endpoints (require JWT)

- `GET /brand-kit` — list kits
- `PUT /brand-kit/{id}` — update kit
- `POST /sandbox` — test kit against sample text

### Analytics

- `GET /analytics/overview` — violation stats and daily counts

## Deployment

### Backend → Railway

```bash
cd backend
railway login && railway init && railway up
railway variables set ANTHROPIC_API_KEY=sk-ant-...
railway variables set JWT_SECRET=$(openssl rand -hex 32)
# Set all other env vars
```

### Frontend → Vercel

```bash
cd frontend
npx vercel --prod
```

### After deploy

1. Update `API_BASE` in `frontend/assets/app.js` to your Railway URL
2. Update the API Base URL in `extension/popup.html` default placeholder
3. Set `FRONTEND_URL` in Railway to your Vercel URL

## Pricing

- **Trial** — 14 days free, no credit card
- **Starter** — £199/month (1 brand kit, up to 10 users)
- **Growth** — £499/month (multiple brand kits, unlimited users)

## Tech Stack

- **Backend**: Python, FastAPI, SQLAlchemy, SQLite
- **AI**: Anthropic Claude (`claude-sonnet-4-6`)
- **Payments**: Stripe Checkout
- **Frontend**: Vanilla HTML/CSS/JS (no framework)
- **Extension**: Chrome Manifest V3
- **Fonts**: DM Mono + DM Sans
