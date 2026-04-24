# ActionExtract — Deploy Guide

## What this is

ActionExtract turns any content (text, YouTube videos) into key points + action steps using Groq AI.

**Stack:** FastAPI · asyncpg · PostgreSQL · Groq · Stripe · Vanilla JS frontend


## 1. Environment variables

Copy `.env.example` → `.env` and fill in:

```
# Required
JWT_SECRET=          # python -c "import secrets; print(secrets.token_hex(32))"
GROQ_API_KEY=        # free at https://console.groq.com
DATABASE_URL=        # auto-set by Railway; see docker-compose for local

# App
APP_URL=             # your frontend URL, e.g. https://yourdomain.app
CORS_ORIGIN=         # same as APP_URL (use * for local dev)

# Stripe (optional — needed for paid upgrades)
STRIPE_SECRET_KEY=
STRIPE_WEBHOOK_SECRET=
STRIPE_PRO_PRICE_ID=

# Email / SMTP (optional — needed for password reset)
SMTP_HOST=           # e.g. smtp.resend.com (free tier at resend.com)
SMTP_PORT=587
SMTP_USER=
SMTP_PASS=
FROM_EMAIL=

# Admin (optional — for /admin/* endpoints)
ADMIN_SECRET=        # python -c "import secrets; print(secrets.token_hex(24))"
```


## 2. Local dev (Docker, recommended)

```bash
cp .env.example .env   # fill in JWT_SECRET and GROQ_API_KEY at minimum
docker compose up      # starts Postgres + API on :8000
```

Schema is auto-applied from `schema.sql` on first start.
Open `index.html` (or serve with `npx serve .`) and point `API_BASE` to `http://localhost:8000`.


## 3. Local dev (manual)

```bash
pip install -r requirements.txt
psql $DATABASE_URL < schema.sql
uvicorn main:app --reload --port 8000
```


## 4. Deploy backend on Railway (free → $5/mo)

```bash
npm install -g @railway/cli
railway login
railway init
railway add postgresql          # auto-provisions Postgres + sets DATABASE_URL
railway up
```

Set env vars in Railway dashboard → Variables tab.
Your API will be at: `https://your-app.up.railway.app`


## 5. Deploy frontend on Vercel (free)

```bash
npm install -g vercel
vercel --prod
```

Or drag-drop the folder at vercel.com/new.

Update `API_BASE` in `app.html` and `reset-password.html`:
```js
const API_BASE = 'https://your-app.up.railway.app';
```

Also update the `APP_URL` env var in Railway to your Vercel URL:
```
APP_URL=https://yourdomain.app
CORS_ORIGIN=https://yourdomain.app
```


## 6. Custom domain

- Point DNS A record → Vercel (frontend)
- Point `api.yourdomain.com` CNAME → Railway (backend)
- Update `CORS_ORIGIN` in Railway to `https://yourdomain.app`


## 7. Stripe payments setup

1. Create a product in [Stripe Dashboard](https://dashboard.stripe.com/products) — e.g. "Pro Plan" at $9/mo
2. Copy the **Price ID** (`price_xxx`) → `STRIPE_PRO_PRICE_ID`
3. Copy your **Secret key** → `STRIPE_SECRET_KEY`
4. In Stripe: Developers → Webhooks → Add endpoint:
   - URL: `https://your-api.up.railway.app/stripe/webhook`
   - Events to listen: `checkout.session.completed`, `customer.subscription.deleted`
5. Copy the **Signing secret** → `STRIPE_WEBHOOK_SECRET`

The webhook automatically sets `is_pro = true` on successful checkout
and reverts it if a subscription is cancelled.


## 8. Email / password reset setup

Password reset works without SMTP — reset URLs are printed to server logs instead.
For production, use [Resend](https://resend.com) (free: 3k emails/mo):

1. Sign up at resend.com, verify your domain
2. Create an API key
3. Set env vars:
   ```
   SMTP_HOST=smtp.resend.com
   SMTP_PORT=587
   SMTP_USER=resend
   SMTP_PASS=re_your_api_key
   FROM_EMAIL=noreply@yourdomain.app
   ```


## 9. Admin API

All admin routes require `Authorization: Bearer <ADMIN_SECRET>`.

| Endpoint | Method | Description |
|---|---|---|
| `/admin/stats` | GET | User counts, extraction counts |
| `/admin/users` | GET | Paginated user list with extraction counts |
| `/admin/grant-pro` | POST | Manually grant/revoke Pro `{"email":"x","is_pro":true}` |

Example:
```bash
curl -H "Authorization: Bearer $ADMIN_SECRET" https://your-api.up.railway.app/admin/stats
```


## 10. API reference

| Endpoint | Auth | Description |
|---|---|---|
| `POST /auth/signup` | — | Register `{email, password}` |
| `POST /auth/login` | — | Login → returns JWT |
| `POST /auth/forgot-password` | — | Send reset email `{email}` |
| `POST /auth/reset-password` | — | Set new password `{token, password}` |
| `POST /extract` | Bearer | Extract key points + actions |
| `GET /history` | Bearer | Past extractions (5 free / 100 pro) |
| `GET /quota` | Bearer | Daily usage |
| `GET /export/{id}?fmt=md` | Bearer | Export as markdown or JSON |
| `POST /stripe/checkout` | Bearer | Create Stripe checkout session |
| `POST /stripe/webhook` | Stripe sig | Handle payment events |
| `GET /health` | — | Health check |


## 11. Groq model options

| Model | Speed | Quality | Best for |
|---|---|---|---|
| llama-3.1-8b-instant | ~0.3s | Good | High volume |
| llama-3.3-70b-versatile | ~1.5s | Great | Default (recommended) |
| mixtral-8x7b-32768 | ~0.8s | Good | Long content |

Switch via `GROQ_MODEL` env var — no code change needed.


## 12. Cost at scale (rough)

| Users | Railway | Groq | Vercel | Total/mo |
|---|---|---|---|---|
| 0–100 | $0–5 | $0 | $0 | ~$5 |
| 100–1k | $5–10 | $0 | $0 | ~$10 |
| 1k–10k | $20 | $0–50 | $0 | ~$70 |

Groq free tier: 14,400 req/day. Paid: $0.59/M tokens.
A 500-token extraction costs ~$0.0003.


## 13. What's production-ready

- ✅ bcrypt password hashing
- ✅ JWT auth (7-day tokens, invalidated on server restart prevented)
- ✅ Rate limiting (per-IP, configurable)
- ✅ Stripe checkout + webhook with signature verification
- ✅ Subscription cancellation auto-downgrades user
- ✅ Password reset via email (SHA-256 hashed tokens, 1h expiry, single-use)
- ✅ Async DB pool (asyncpg, no ORM overhead)
- ✅ Partial index for quota checks (O(log n) on large tables)
- ✅ Groq called outside DB connection (no connection starvation)
- ✅ Export endpoint (markdown + JSON)
- ✅ Admin routes (stats, user list, manual Pro grant)
- ✅ Docker + docker-compose for local and self-hosted deploy
- ✅ CORS locked to your domain in production
