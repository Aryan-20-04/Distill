"""
ActionExtract Backend — FastAPI + asyncpg + Groq
Production-complete: auth, Stripe payments, password reset, rate limiting, export, admin.
"""

import os, json, secrets, time, re, hashlib
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from typing import Optional
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv()

import asyncpg
import httpx
from fastapi import FastAPI, HTTPException, Depends, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, EmailStr, field_validator
from passlib.context import CryptContext
import jwt
from youtube_transcript_api import YouTubeTranscriptApi, NoTranscriptFound, TranscriptsDisabled


# ─── CONFIG ──────────────────────────────────────────────────────────────────
GROQ_API_KEY    = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL      = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
DATABASE_URL    = os.getenv("DATABASE_URL", "postgresql://user:pass@localhost/actionextract")
JWT_SECRET      = os.environ["JWT_SECRET"]
JWT_ALGO        = "HS256"
JWT_EXPIRE_H    = 24 * 7

FREE_DAILY      = 5
CORS_ORIGIN     = os.getenv("CORS_ORIGIN", "*")
APP_URL         = os.getenv("APP_URL", "http://localhost:3000")

STRIPE_SECRET_KEY      = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET  = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRO_PRICE_ID    = os.getenv("STRIPE_PRO_PRICE_ID", "")

SMTP_HOST       = os.getenv("SMTP_HOST", "")
SMTP_PORT       = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER       = os.getenv("SMTP_USER", "")
SMTP_PASS       = os.getenv("SMTP_PASS", "")
FROM_EMAIL      = os.getenv("FROM_EMAIL", "noreply@actionextract.app")

ADMIN_SECRET    = os.getenv("ADMIN_SECRET", "")

pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

# ─── RATE LIMITER (in-memory, per IP) ────────────────────────────────────────
_rate_buckets: dict[str, list[float]] = defaultdict(list)

def rate_limit(request: Request, max_calls: int = 20, window_s: int = 60):
    ip = request.headers.get("x-forwarded-for", request.client.host).split(",")[0].strip()
    now = time.time()
    _rate_buckets[ip] = [t for t in _rate_buckets[ip] if now - t < window_s]
    if len(_rate_buckets[ip]) >= max_calls:
        raise HTTPException(429, "Too many requests — slow down.")
    _rate_buckets[ip].append(now)

# ─── DB POOL ─────────────────────────────────────────────────────────────────
db_pool: Optional[asyncpg.Pool] = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_pool
    db_pool = await asyncpg.create_pool(
        DATABASE_URL, min_size=2, max_size=10,
        max_inactive_connection_lifetime=300, command_timeout=10,
    )
    yield
    await db_pool.close()

app = FastAPI(title="ActionExtract API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware, allow_origins=[CORS_ORIGIN],
    allow_methods=["*"], allow_headers=["*"],
)
security = HTTPBearer(auto_error=False)

# ─── MODELS ──────────────────────────────────────────────────────────────────
class AuthBody(BaseModel):
    email: EmailStr
    password: str
    @field_validator("password")
    @classmethod
    def password_min_length(cls, v):
        if len(v) < 8: raise ValueError("Password must be at least 8 characters")
        return v

class ExtractBody(BaseModel):
    content: str
    type: str = "text"

class ForgotPasswordBody(BaseModel):
    email: EmailStr

class ResetPasswordBody(BaseModel):
    token: str
    password: str
    @field_validator("password")
    @classmethod
    def password_min_length(cls, v):
        if len(v) < 8: raise ValueError("Password must be at least 8 characters")
        return v

class AdminGrantProBody(BaseModel):
    email: EmailStr
    is_pro: bool = True

# ─── AUTH HELPERS ─────────────────────────────────────────────────────────────
def hash_pw(pw): return pwd_ctx.hash(pw)
def verify_pw(plain, hashed): return pwd_ctx.verify(plain, hashed)

def make_token(user_id, email):
    return jwt.encode(
        {"sub": user_id, "email": email,
         "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_H)},
        JWT_SECRET, algorithm=JWT_ALGO
    )

def decode_token(token):
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])

async def current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    if not creds: return None
    try:
        data = decode_token(creds.credentials)
        return {"id": data["sub"], "email": data["email"]}
    except Exception:
        return None

async def require_user(user=Depends(current_user)):
    if not user: raise HTTPException(401, "Authentication required")
    return user

def require_admin(request: Request):
    if not ADMIN_SECRET: raise HTTPException(503, "Admin access not configured")
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or auth[7:] != ADMIN_SECRET:
        raise HTTPException(403, "Forbidden")

# ─── AUTH ENDPOINTS ───────────────────────────────────────────────────────────
@app.post("/auth/signup")
async def signup(body: AuthBody, request: Request):
    rate_limit(request, max_calls=10, window_s=60)
    async with db_pool.acquire() as conn:
        if await conn.fetchrow("SELECT id FROM users WHERE email = $1", body.email):
            raise HTTPException(400, "Email already registered")
        row = await conn.fetchrow(
            "INSERT INTO users (email, password_hash) VALUES ($1, $2) RETURNING id, email, is_pro",
            body.email, hash_pw(body.password),
        )
    user = dict(row)
    return {"token": make_token(user["id"], user["email"]), "user": user}

@app.post("/auth/login")
async def login(body: AuthBody, request: Request):
    rate_limit(request, max_calls=10, window_s=60)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, is_pro, password_hash FROM users WHERE email = $1", body.email
        )
    if not row or not verify_pw(body.password, row["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    user = {"id": row["id"], "email": row["email"], "is_pro": row["is_pro"]}
    return {"token": make_token(user["id"], user["email"]), "user": user}

# ─── PASSWORD RESET ──────────────────────────────────────────────────────────
@app.post("/auth/forgot-password")
async def forgot_password(body: ForgotPasswordBody, background_tasks: BackgroundTasks, request: Request):
    rate_limit(request, max_calls=5, window_s=300)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM users WHERE email = $1", body.email)
        if row:
            token = secrets.token_urlsafe(32)
            expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
            await conn.execute(
                """INSERT INTO password_resets (user_id, token_hash, expires_at)
                   VALUES ($1, $2, $3)
                   ON CONFLICT (user_id) DO UPDATE
                     SET token_hash = EXCLUDED.token_hash,
                         expires_at = EXCLUDED.expires_at,
                         used = false""",
                row["id"], hashlib.sha256(token.encode()).hexdigest(), expires_at,
            )
            reset_url = f"{APP_URL}/reset-password.html?token={token}"
            background_tasks.add_task(send_reset_email, body.email, reset_url)
    return {"message": "If that email exists, a reset link has been sent."}

@app.post("/auth/reset-password")
async def reset_password(body: ResetPasswordBody, request: Request):
    rate_limit(request, max_calls=10, window_s=60)
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT pr.user_id FROM password_resets pr
               WHERE pr.token_hash = $1 AND pr.expires_at > NOW() AND pr.used = false""",
            token_hash,
        )
        if not row: raise HTTPException(400, "Reset token is invalid or expired.")
        await conn.execute("UPDATE users SET password_hash = $1 WHERE id = $2",
                           hash_pw(body.password), row["user_id"])
        await conn.execute("UPDATE password_resets SET used = true WHERE user_id = $1", row["user_id"])
    return {"message": "Password updated. You can now log in."}

async def send_reset_email(to_email: str, reset_url: str):
    if not SMTP_HOST or not SMTP_USER:
        print(f"[RESET EMAIL — no SMTP] {reset_url}")
        return
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    msg = MIMEMultipart("alternative")
    msg["Subject"] = "Reset your ActionExtract password"
    msg["From"] = FROM_EMAIL
    msg["To"] = to_email
    html = f"""<div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:40px 20px">
      <h2 style="font-weight:800">Reset your password</h2>
      <p style="color:#666;margin-bottom:24px">This link expires in 1 hour.</p>
      <a href="{reset_url}" style="background:#c2ff4d;color:#080808;font-weight:700;padding:12px 24px;
         border-radius:8px;text-decoration:none;display:inline-block">Reset password</a>
    </div>"""
    msg.attach(MIMEText(f"Reset your password: {reset_url}\n\nExpires in 1 hour.", "plain"))
    msg.attach(MIMEText(html, "html"))
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls(); s.login(SMTP_USER, SMTP_PASS); s.sendmail(FROM_EMAIL, to_email, msg.as_string())
    except Exception as e:
        print(f"[SMTP ERROR] {e}")

# ─── QUOTA ───────────────────────────────────────────────────────────────────
async def check_quota(conn, user_id):
    return int(await conn.fetchval(
        "SELECT COUNT(*) FROM extractions WHERE user_id = $1 AND created_at > NOW() - INTERVAL '1 day'",
        user_id,
    ))

# ─── EXTRACT ─────────────────────────────────────────────────────────────────
@app.post("/extract")
async def extract(body: ExtractBody, request: Request, user=Depends(current_user)):
    rate_limit(request, max_calls=30, window_s=60)
    if not user: raise HTTPException(401, "Login to extract")
    user_id = user["id"]
    async with db_pool.acquire() as conn:
        user_row = await conn.fetchrow("SELECT is_pro FROM users WHERE id = $1", user_id)
        is_pro = user_row["is_pro"]
        quota_used = await check_quota(conn, user_id)
        if not is_pro and quota_used >= FREE_DAILY:
            raise HTTPException(402, f"Daily limit of {FREE_DAILY} reached. Upgrade to Pro.")
    content = body.content.strip()
    if body.type == "yt":
        content = await fetch_youtube_transcript(content)
    content = content[:8000]
    result = await call_groq(content, body.type)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO extractions (user_id, input_snippet, result_json) VALUES ($1, $2, $3)",
            user_id, content[:200], json.dumps(result),
        )
    return {**result, "quota_used": quota_used + 1}

# ─── EXPORT ──────────────────────────────────────────────────────────────────
@app.get("/export/{extraction_id}")
async def export_extraction(extraction_id: int, fmt: str = "md", user=Depends(require_user)):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT input_snippet, result_json, created_at FROM extractions WHERE id = $1 AND user_id = $2",
            extraction_id, user["id"],
        )
    if not row: raise HTTPException(404, "Extraction not found")
    data = json.loads(row["result_json"])
    if fmt == "json": return data
    ts = row["created_at"].strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# ActionExtract — {ts}\n", f"**Source:** {row['input_snippet'][:120]}...\n",
             "## Key Points\n"]
    for kp in data.get("key_points", []):
        lines.append(f"- {kp}")
    lines.append("\n## Action Steps\n")
    for i, a in enumerate(data.get("actions", []), 1):
        lines.append(f"**{i}. {a.get('step','')}** — _{a.get('time','')}_")
    lines.append("\n---\n*Exported from ActionExtract*")
    return PlainTextResponse("\n".join(lines), media_type="text/markdown")

# ─── HISTORY ─────────────────────────────────────────────────────────────────
@app.get("/history")
async def history(user=Depends(require_user)):
    async with db_pool.acquire() as conn:
        user_row = await conn.fetchrow("SELECT is_pro FROM users WHERE id = $1", user["id"])
        limit = 100 if user_row["is_pro"] else 5
        rows = await conn.fetch(
            "SELECT id, input_snippet, result_json, created_at FROM extractions WHERE user_id = $1 ORDER BY created_at DESC LIMIT $2",
            user["id"], limit,
        )
    return [{"id": r["id"], "snippet": r["input_snippet"],
             "data": json.loads(r["result_json"]), "created_at": r["created_at"].isoformat()}
            for r in rows]

@app.get("/quota")
async def quota(user=Depends(require_user)):
    async with db_pool.acquire() as conn:
        used = await check_quota(conn, user["id"])
        user_row = await conn.fetchrow("SELECT is_pro FROM users WHERE id=$1", user["id"])
    return {"used": used, "limit": None if user_row["is_pro"] else FREE_DAILY, "is_pro": user_row["is_pro"]}

# ─── STRIPE CHECKOUT ─────────────────────────────────────────────────────────
@app.post("/stripe/checkout")
async def stripe_checkout(user=Depends(require_user)):
    if not STRIPE_SECRET_KEY or not STRIPE_PRO_PRICE_ID:
        raise HTTPException(503, "Payments not configured")
    async with httpx.AsyncClient() as client:
        res = await client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(STRIPE_SECRET_KEY, ""),
            data={
                "mode": "subscription",
                "customer_email": user["email"],
                "line_items[0][price]": STRIPE_PRO_PRICE_ID,
                "line_items[0][quantity]": "1",
                "success_url": f"{APP_URL}/app.html?upgraded=1",
                "cancel_url": f"{APP_URL}/app.html",
                "metadata[user_id]": str(user["id"]),
            },
        )
    if res.status_code != 200: raise HTTPException(503, "Could not create checkout session")
    return {"url": res.json()["url"]}

# ─── STRIPE WEBHOOK ──────────────────────────────────────────────────────────
@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    if STRIPE_WEBHOOK_SECRET:
        import hmac as hmaclib
        try:
            parts = {k: v for part in sig_header.split(",") for k, v in [part.split("=", 1)]}
            ts = parts.get("t", "0")
            expected = hmaclib.new(
                STRIPE_WEBHOOK_SECRET.encode(),
                f"{ts}.{payload.decode()}".encode(), "sha256"
            ).hexdigest()
            if not hmaclib.compare_digest(expected, parts.get("v1", "")):
                raise HTTPException(400, "Invalid webhook signature")
        except HTTPException: raise
        except Exception: raise HTTPException(400, "Webhook verification failed")
    try:
        event = json.loads(payload)
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    event_type = event.get("type")
    if event_type == "checkout.session.completed":
        s = event["data"]["object"]
        user_id = s.get("metadata", {}).get("user_id")
        if user_id:
            async with db_pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET is_pro = true, stripe_cus_id = $1 WHERE id = $2",
                    s.get("customer"), int(user_id),
                )
    elif event_type == "customer.subscription.deleted":
        cid = event["data"]["object"].get("customer")
        if cid:
            async with db_pool.acquire() as conn:
                await conn.execute("UPDATE users SET is_pro = false WHERE stripe_cus_id = $1", cid)
    return {"status": "ok"}

# ─── ADMIN ───────────────────────────────────────────────────────────────────
@app.post("/admin/grant-pro")
async def admin_grant_pro(body: AdminGrantProBody, request: Request):
    require_admin(request)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE users SET is_pro = $1 WHERE email = $2 RETURNING id, email, is_pro",
            body.is_pro, body.email,
        )
    if not row: raise HTTPException(404, "User not found")
    return dict(row)

@app.get("/admin/stats")
async def admin_stats(request: Request):
    require_admin(request)
    async with db_pool.acquire() as conn:
        total   = await conn.fetchval("SELECT COUNT(*) FROM users")
        pro     = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_pro")
        exts    = await conn.fetchval("SELECT COUNT(*) FROM extractions")
        today   = await conn.fetchval("SELECT COUNT(*) FROM extractions WHERE created_at > NOW() - INTERVAL '1 day'")
        new_7d  = await conn.fetchval("SELECT COUNT(*) FROM users WHERE created_at > NOW() - INTERVAL '7 days'")
    return {"total_users": total, "pro_users": pro, "free_users": total - pro,
            "total_extractions": exts, "extractions_today": today, "new_users_7d": new_7d}

@app.get("/admin/users")
async def admin_list_users(request: Request, limit: int = 50, offset: int = 0):
    require_admin(request)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, email, is_pro, created_at,
                      (SELECT COUNT(*) FROM extractions e WHERE e.user_id = u.id) AS extraction_count
               FROM users u ORDER BY created_at DESC LIMIT $1 OFFSET $2""",
            limit, offset,
        )
    return [dict(r) for r in rows]

# ─── YOUTUBE / GROQ ──────────────────────────────────────────────────────────
def extract_video_id(url):
    short = re.match(r"youtu\.be/([A-Za-z0-9_-]{11})", url)
    if short: return short.group(1)
    parsed = urlparse(url)
    if "youtube.com" in parsed.netloc:
        qs = parse_qs(parsed.query)
        if "v" in qs: return qs["v"][0]
        m = re.match(r"/(shorts|embed|v)/([A-Za-z0-9_-]{11})", parsed.path)
        if m: return m.group(2)
    return None

async def fetch_youtube_transcript(url):
    video_id = extract_video_id(url)
    if not video_id: raise HTTPException(400, "Invalid YouTube URL.")
    try:
        ytt = YouTubeTranscriptApi()
        try:
            transcript = ytt.fetch(video_id, languages=["en"])
        except NoTranscriptFound:
            first = next(iter(ytt.list(video_id)), None)
            if not first: raise HTTPException(400, "No transcript found.")
            transcript = first.fetch()
        text = " ".join(s.text for s in transcript)
        if not text.strip(): raise HTTPException(400, "Transcript is empty.")
        return text
    except TranscriptsDisabled: raise HTTPException(400, "Transcripts are disabled for this video.")
    except HTTPException: raise
    except Exception as e: raise HTTPException(400, f"Could not fetch transcript: {e}")

async def call_groq(content, input_type):
    prompt = f"""Extract from the following content. Return ONLY valid JSON:
{{"key_points":["string"],"actions":[{{"step":"string","time":"string"}}]}}
Rules: 4-6 key_points (max 15 words each), 4-7 actions starting with a verb, realistic times.
Content:\n{content}"""
    async with httpx.AsyncClient(timeout=20) as client:
        res = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={"model": GROQ_MODEL, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.3, "max_tokens": 700, "response_format": {"type": "json_object"}},
        )
    if res.status_code != 200: raise HTTPException(503, "AI service unavailable.")
    try: return json.loads(res.json()["choices"][0]["message"]["content"])
    except: raise HTTPException(500, "Failed to parse AI response.")

@app.get("/transcript")
async def get_transcript(url: str, user=Depends(require_user)):
    text = await fetch_youtube_transcript(url)
    return {"transcript": text, "length": len(text), "words": len(text.split())}

@app.get("/health")
async def health():
    return {"status": "ok", "time": datetime.utcnow().isoformat()}
