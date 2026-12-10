"""BetOracle accounts: sign up with an emailed code (Brevo), log in, saved email preferences, change password.

Users are saved in your Upstash Redis (same store as the picks), passwords are hashed with PBKDF2, and no new
packages are needed. Environment variables (Render -> Environment):
  BREVO_API_KEY    your Brevo API key (Brevo -> SMTP & API -> API keys)
  SENDER_EMAIL     a sender you verified in Brevo (Brevo -> Senders, domains)
  BREVO_LIST_ID    number of the Brevo contact list for daily-picks emails (optional)
  AUTH_SECRET      a long random secret, 40+ characters; signs the login tokens
"""
import re
import time
import json
import hmac
import base64
import hashlib
import secrets
import functools
import traceback
import html as _html

from fastapi import APIRouter, HTTPException, Request, Header

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
PBKDF2_ROUNDS = 310000
CODE_MINUTES = 10
TOKEN_DAYS = 30


def safe(fn):
    """Any unexpected crash is logged with its full traceback and answered with a clean JSON message."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except HTTPException:
            raise
        except Exception as e:
            traceback.print_exc()
            print("AUTH ERROR in", fn.__name__, ":", type(e).__name__, e, flush=True)
            raise HTTPException(500, "Server error. Please try again in a moment.")
    return wrapper


def make_router(store_get, store_set, store_incr, env, http):
    r = APIRouter()
    SECRET = env("AUTH_SECRET")
    BREVO = "https://api.brevo.com/v3"
    if len(SECRET) < 20:
        print("AUTH WARNING: AUTH_SECRET is missing or too short; sign in is switched off.", flush=True)
    if not env("BREVO_API_KEY") or not env("SENDER_EMAIL"):
        print("AUTH WARNING: BREVO_API_KEY or SENDER_EMAIL is missing; codes cannot be emailed.", flush=True)

    # ---------------- helpers ----------------
    def b64(b):
        return base64.urlsafe_b64encode(b).decode().rstrip("=")

    def unb64(s):
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    def make_token(email):
        if len(SECRET) < 20:
            raise HTTPException(503, "Accounts are not set up yet.")
        p = b64(json.dumps({"e": email, "x": int(time.time()) + TOKEN_DAYS * 86400}).encode())
        return p + "." + b64(hmac.new(SECRET.encode(), p.encode(), hashlib.sha256).digest())

    def read_token(t):
        try:
            p, s = (t or "").replace("Bearer ", "").strip().split(".")
            ok = hmac.compare_digest(s, b64(hmac.new(SECRET.encode(), p.encode(), hashlib.sha256).digest()))
            d = json.loads(unb64(p))
            return d["e"] if ok and d["x"] > time.time() else None
        except Exception:
            return None

    def hash_pw(pw, salt):
        return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ROUNDS).hex()

    def limit(key, mx, ttl):
        try:
            n = store_incr("rl:" + key, ttl)
        except Exception as e:                       # a store hiccup must not break sign in
            print("RATE LIMIT STORE ERROR:", type(e).__name__, e, flush=True)
            return
        if n and n > mx:
            raise HTTPException(429, "Too many tries. Please wait a few minutes and try again.")

    def ip_of(req):
        return (req.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (req.client.host if req.client else "?"))

    def get_user(email):
        return store_get("user:" + email)

    def save(u):
        store_set("user:" + u["email"], u, None if u.get("verified") else 7 * 86400)

    def has_login(u):
        return bool(u and u.get("salt") and u.get("pw"))

    def brevo(path, body):
        key = env("BREVO_API_KEY")
        if not key:
            raise HTTPException(503, "Email is not set up yet.")
        try:
            resp = http.post(BREVO + path, headers={"api-key": key, "content-type": "application/json"}, json=body)
        except Exception as e:
            print("BREVO NETWORK ERROR:", path, type(e).__name__, e, flush=True)
            raise HTTPException(502, "Could not reach the email service. Please try again in a minute.")
        if resp.status_code >= 300:
            print("BREVO ERROR:", path, resp.status_code, resp.text[:300], flush=True)
        return resp

    def send_mail(email, name, subject, body_html):
        sender = env("SENDER_EMAIL")
        if not sender:
            raise HTTPException(503, "Email is not set up yet.")
        resp = brevo("/smtp/email", {"sender": {"email": sender, "name": "BetOracle"},
                                     "to": [{"email": email, "name": name}], "subject": subject,
                                     "htmlContent": body_html})
        if resp.status_code >= 300:
            raise HTTPException(502, "Could not send the email. Please try again in a minute.")

    def send_code(u):
        code = f"{secrets.randbelow(10 ** 6):06d}"
        u.update({"ch": hashlib.sha256(code.encode()).hexdigest(), "exp": time.time() + CODE_MINUTES * 60,
                  "tries": 0, "sent": time.time()})
        save(u)
        send_mail(u["email"], u["name"], f"Your BetOracle code: {code}",
                  f'<div style="font-family:Arial,sans-serif"><p>Your BetOracle verification code is</p>'
                  f'<h1 style="letter-spacing:8px;font-size:34px">{code}</h1>'
                  f'<p>It expires in {CODE_MINUTES} minutes. If you did not ask for it, ignore this email.</p></div>')

    def user_pub(u):
        return {"name": u["name"], "email": u["email"]}

    def brevo_list(u, on):
        lid = env("BREVO_LIST_ID")
        if not lid.isdigit():
            return
        try:
            if on:
                brevo("/contacts", {"email": u["email"], "attributes": {"FIRSTNAME": u["name"]},
                                    "listIds": [int(lid)], "updateEnabled": True})
            else:
                brevo(f"/contacts/lists/{lid}/contacts/remove", {"emails": [u["email"]]})
        except Exception as e:
            print("BREVO LIST ERROR:", type(e).__name__, e, flush=True)

    def clean_email(v):
        e = str(v or "").strip().lower()
        if len(e) > 254 or not EMAIL_RE.match(e):
            raise HTTPException(400, "Enter a valid email address.")
        return e

    def current_user(authorization):
        email = read_token(authorization)
        u = get_user(email) if email else None
        if not u or not u.get("verified"):
            raise HTTPException(401, "Please sign in again.")
        return u

    # ---------------- routes (plain def, so the slow hashing runs in a thread) ----------------
    @r.post("/api/auth/signup")
    @safe
    def signup(body: dict, req: Request):
        limit("su:ip:" + ip_of(req), 15, 3600)
        email = clean_email(body.get("email"))
        name = str(body.get("name") or "").strip()[:60]
        pw = str(body.get("password") or "")
        if not name or not 8 <= len(pw) <= 128:
            raise HTTPException(400, "Check your details and try again.")
        limit("su:em:" + email, 5, 3600)
        old = get_user(email)
        # a half-made or old-format record (no password saved) can be replaced by signing up again
        if old and old.get("verified") and has_login(old):
            raise HTTPException(409, "An account with this email already exists. Try signing in.")
        salt = secrets.token_bytes(16)
        u = {"email": email, "name": name, "salt": salt.hex(), "pw": hash_pw(pw, salt),
             "marketing": bool(body.get("marketing")), "verified": False, "created": time.time()}
        send_code(u)
        return {"needsVerify": True}

    @r.post("/api/auth/login")
    @safe
    def login(body: dict, req: Request):
        limit("li:ip:" + ip_of(req), 30, 600)
        email = clean_email(body.get("email"))
        limit("li:em:" + email, 10, 600)
        u = get_user(email)
        bad = HTTPException(401, "Wrong email or password.")
        if not has_login(u):
            hash_pw("x", b"0" * 16)                 # same time as a real check
            if u:
                raise HTTPException(401, "This account was made with an older version. Tap Sign up with the same email to set it up again.")
            raise bad
        if not hmac.compare_digest(u["pw"], hash_pw(str(body.get("password") or ""), bytes.fromhex(u["salt"]))):
            raise bad
        if not u.get("verified"):
            send_code(u)
            return {"needsVerify": True}
        return {"token": make_token(email), "user": user_pub(u)}

    @r.post("/api/auth/resend")
    @safe
    def resend(body: dict, req: Request):
        limit("rs:ip:" + ip_of(req), 20, 3600)
        email = clean_email(body.get("email"))
        limit("rs:em:" + email, 5, 3600)
        u = get_user(email)
        if u and not u.get("verified"):
            if time.time() - u.get("sent", 0) < 25:
                raise HTTPException(429, "Please wait a few seconds before asking for another code.")
            send_code(u)
        return {"ok": True}                          # same answer whether the email exists or not

    @r.post("/api/auth/verify")
    @safe
    def verify(body: dict, req: Request):
        limit("vf:ip:" + ip_of(req), 40, 600)
        email = clean_email(body.get("email"))
        u = get_user(email)
        expired = HTTPException(400, "That code has expired. Tap Resend code.")
        if not u or u.get("verified") or not u.get("ch") or time.time() > u.get("exp", 0):
            raise expired
        if u.get("tries", 0) >= 5:
            raise HTTPException(400, "Too many wrong codes. Tap Resend code to get a new one.")
        code = re.sub(r"\D", "", str(body.get("code") or ""))
        if not hmac.compare_digest(hashlib.sha256(code.encode()).hexdigest(), u["ch"]):
            u["tries"] = u.get("tries", 0) + 1
            save(u)
            raise HTTPException(400, "Wrong code. Check your email and try again.")
        u["verified"] = True
        u.pop("ch", None)
        save(u)                                      # no expiry once verified
        if u.get("marketing"):
            brevo_list(u, True)
        try:
            send_mail(email, u["name"], "Welcome to BetOracle",
                      f'<p>Hi {_html.escape(u["name"])}, welcome to BetOracle.</p>'
                      f'<p>Picks come from team form and head-to-head stats. Bet responsibly, 18+ only.</p>')
        except Exception as e:
            print("WELCOME EMAIL ERROR:", type(e).__name__, e, flush=True)
        return {"token": make_token(email), "user": user_pub(u)}

    @r.get("/api/me")
    @safe
    def me(authorization: str = Header("")):
        u = current_user(authorization)
        return {"user": user_pub(u), "dailyPicks": bool(u.get("marketing")), "results": bool(u.get("results"))}

    @r.put("/api/me/prefs")
    @safe
    def prefs(body: dict, authorization: str = Header("")):
        u = current_user(authorization)
        if "dailyPicks" in body:
            on = bool(body["dailyPicks"])
            if on != bool(u.get("marketing")):
                u["marketing"] = on
                brevo_list(u, on)
        if "results" in body:
            u["results"] = bool(body["results"])
        save(u)
        return {"ok": True}

    @r.put("/api/me/password")
    @safe
    def change_password(body: dict, authorization: str = Header("")):
        u = current_user(authorization)
        limit("cp:em:" + u["email"], 8, 600)
        cur = str(body.get("current") or "")
        new = str(body.get("new") or "")
        if not has_login(u) or not hmac.compare_digest(u["pw"], hash_pw(cur, bytes.fromhex(u["salt"]))):
            raise HTTPException(400, "Your current password is wrong.")
        if not 8 <= len(new) <= 128:
            raise HTTPException(400, "New password must be 8 to 128 characters.")
        if new == cur:
            raise HTTPException(400, "Choose a password different from the current one.")
        salt = secrets.token_bytes(16)
        u["salt"] = salt.hex()
        u["pw"] = hash_pw(new, salt)
        save(u)
        return {"ok": True}

    return r
