"""BetOracle Board: backend.

No SportyBet. Matches, form, H2H and tables come from sportapi.ai (goal-api.com is the backup for
the match list). Every pick is saved BEFORE kickoff and is never changed; after the match the final
score marks it Won or Lost. Run: uvicorn main:app --host 0.0.0.0 --port $PORT

Environment variables (Render -> Environment):
  SPORTAPI_KEY                 your sportapi.ai key
  GOALAPI_KEY                  your goal-api.com key (backup for the match list)
  UPSTASH_REDIS_REST_URL       Upstash database REST URL
  UPSTASH_REDIS_REST_TOKEN     Upstash database REST token
  ADMIN_KEY                    any secret word; lets you open /api/debug/... (optional)
  MAX_PICKS_PER_RUN            matches analysed per cycle (default 30; lower it to save API calls)
  ANALYSE_DAYS                 how many days ahead get picks (default 2: today and tomorrow)
  LOOP_MINUTES                 background cycle length (default 20)
"""
import os
import re
import json
import time
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

import engine

# ===========================================================================
# SETTINGS
# ===========================================================================
SA_BASE = "https://sportapi.ai/api"
GA_BASE = "https://api.goal-api.com/v1"
STATS_TTL = 21600            # team results and tables are reused for 6 hours
H2H_TTL = 604800             # head-to-head is reused for 7 days
DOC_TTL = 120 * 86400        # saved days are kept for 120 days
MAX_PICKS_PER_RUN = int(os.getenv("MAX_PICKS_PER_RUN", "30"))
ANALYSE_DAYS = int(os.getenv("ANALYSE_DAYS", "2"))
LOOP_SECONDS = int(os.getenv("LOOP_MINUTES", "20")) * 60
ADMIN_KEY = os.getenv("ADMIN_KEY", "")

WAT = timezone(timedelta(hours=1))       # Nigeria time
http = httpx.Client(timeout=20)


# ===========================================================================
# TIME
# ===========================================================================
def now_wat():
    return datetime.now(WAT)


def today_wat():
    return now_wat().strftime("%Y-%m-%d")


def parse_iso(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def wat_of(kick):
    d = parse_iso(kick)
    return d.astimezone(WAT) if d else None


def utc_day():
    return time.strftime("%Y-%m-%d", time.gmtime())


# ===========================================================================
# STORAGE: Upstash Redis (survives restarts), or memory when it is not set up
# ===========================================================================
U_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
U_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
PERSISTENT = bool(U_URL and U_TOKEN)
_MEM = {}
_MEM_LOCK = threading.Lock()


def _redis(*cmd):
    r = http.post(U_URL, headers={"Authorization": "Bearer " + U_TOKEN}, json=list(cmd), timeout=10)
    r.raise_for_status()
    return r.json().get("result")


def store_get(key):
    if PERSISTENT:
        try:
            v = _redis("GET", key)
            return json.loads(v) if v else None
        except Exception as e:
            print("STORE GET ERROR:", key, type(e).__name__, e, flush=True)
            return None
    with _MEM_LOCK:
        h = _MEM.get(key)
    if not h or (h[0] and h[0] < time.time()):
        return None
    return json.loads(h[1])


def store_set(key, value, ttl=None):
    s = json.dumps(value)
    if PERSISTENT:
        try:
            if ttl:
                _redis("SET", key, s, "EX", int(ttl))
            else:
                _redis("SET", key, s)
        except Exception as e:
            print("STORE SET ERROR:", key, type(e).__name__, e, flush=True)
        return
    with _MEM_LOCK:
        _MEM[key] = ((time.time() + ttl) if ttl else 0, s)


_L1 = {}   # tiny in-process layer in front of the store, so repeat reads cost nothing


def cached(key, ttl, fn):
    h = _L1.get(key)
    if h and h[0] > time.time():
        return h[1]
    v = store_get("c:" + key)
    if v is None:
        v = fn()
        store_set("c:" + key, v, ttl)
    if len(_L1) > 3000:
        _L1.clear()
    _L1[key] = (time.time() + min(ttl, 600), v)
    return v


# ===========================================================================
# STATS APIs
# ===========================================================================
class Limit(Exception):
    """sportapi.ai says the daily limit is reached."""


_LIM = {"day": None}


def sa_raw(path):
    r = http.get(SA_BASE + path, headers={"X-Api-Key": os.getenv("SPORTAPI_KEY", "")})
    if r.status_code == 429:
        raise Limit()
    if r.status_code == 404:
        return {"_missing": True}
    r.raise_for_status()
    return r.json()


def sa(path, ttl):
    return cached("sa:" + path, ttl, lambda: sa_raw(path))


def ga_get(path, params=None):
    key = os.getenv("GOALAPI_KEY", "")
    if not key:
        raise RuntimeError("no backup key set (GOALAPI_KEY)")
    r = http.get(GA_BASE + path, headers={"Authorization": "Bearer " + key}, params=params)
    if r.status_code == 429:
        raise RuntimeError("backup API limit reached")
    r.raise_for_status()
    return r.json()


def num(v):
    try:
        return int(v)
    except Exception:
        return None


def norm_sa(f):
    return {
        "src": "sa", "rid": str(f.get("id") or ""),
        "home": f.get("home_team") or "", "away": f.get("away_team") or "",
        "home_id": f.get("home_id"), "away_id": f.get("away_id"),
        "kick": f.get("kickoff_utc") or "",
        "league_id": f.get("league_id"), "league": f.get("league_name") or "",
        "country": f.get("country") or f.get("country_name") or f.get("league_country") or "",
        "raw_status": str(f.get("status") or ""),
        "hs": num(f.get("home_score")), "as": num(f.get("away_score")),
    }


def _gscore(f, side):
    v = f.get(f"{side}TeamFtScore")
    if v in (None, ""):
        v = f.get(f"{side}TeamScore")
    return num(v)


def ga_fixtures(day):
    rows, off = [], 0
    for _ in range(15):
        j = ga_get(f"/fixtures/date/{day}", {"limit": 100, "offset": off})
        part = j.get("data") or []
        rows += part
        if not part or not (j.get("pagination") or {}).get("hasMore"):
            break
        off += 100
    out = []
    for f in rows:
        if not f.get("kickoffUtc") or not f.get("homeTeamName") or not f.get("awayTeamName"):
            continue
        out.append({
            "src": "ga", "rid": str(f.get("id") or ""),
            "home": f["homeTeamName"], "away": f["awayTeamName"],
            "home_id": f.get("homeTeamId"), "away_id": f.get("awayTeamId"),
            "kick": f["kickoffUtc"],
            "league_id": f.get("leagueId"), "league": f.get("leagueName") or "",
            "country": f.get("countryName") or f.get("country") or "",
            "raw_status": str(f.get("matchStatus") or ""),
            "hs": _gscore(f, "home"), "as": _gscore(f, "away"),
        })
    return out


def fixtures_utc(day, ttl):
    """Normalized fixtures of one UTC day. None when no API could answer (the old data is kept)."""
    if _LIM["day"] != utc_day() and os.getenv("FORCE_BACKUP") != "1":
        try:
            raw = sa(f"/fixtures/date/{day}", ttl).get("data") or []
            return [norm_sa(f) for f in raw]
        except Limit:
            _LIM["day"] = utc_day()
            print("SPORTAPI LIMIT REACHED: using goal-api for the match list", flush=True)
        except Exception as e:
            print("SPORTAPI ERROR:", type(e).__name__, e, flush=True)
    try:
        return cached("ga:fixtures:" + day, ttl, lambda: ga_fixtures(day))
    except Exception as e:
        print("BACKUP API ERROR:", type(e).__name__, e, flush=True)
        return None


# ===========================================================================
# STATUS
# ===========================================================================
FINISHED = {"ft", "aet", "pens", "aot", "finished", "after_et", "after_pen", "ended", "full time",
            "final", "after extra time", "after penalties", "after_extra_time"}
SCHEDULED = {"scheduled", "ns", "not started", "tbd", "upcoming", "fixture", "timed", "not_started", "sched", "tba"}
LIVE = {"live", "inplay", "in play", "in_play", "1h", "2h", "ht", "half time", "halftime", "half_time",
        "et", "pen", "break", "first_half", "second_half", "extra_time", "penalties"}


def norm_status(raw, kick, hs, as_):
    """scheduled | live | finished | postponed (cancelled and abandoned matches are shown as postponed)."""
    s = str(raw or "").strip().lower()
    if any(k in s for k in ("postp", "cancel", "abandon", "suspend", "delay", "interrupt")):
        return "postponed"
    if s in FINISHED or s.startswith("finish"):
        return "finished"
    if s in SCHEDULED:
        return "scheduled"
    if s in LIVE or "live" in s or "half" in s or re.match(r"^\d", s):
        return "live"
    # an unknown word: decide from the clock and the score
    k = parse_iso(kick)
    if not k:
        return "scheduled"
    since = (datetime.now(timezone.utc) - k).total_seconds()
    if since < 0:
        return "scheduled"
    if since > 3 * 3600:
        return "finished"
    return "live" if (hs is not None and as_ is not None) else "scheduled"


# ===========================================================================
# SAVED DAYS
# ===========================================================================
_LOCK = threading.RLock()


def mid_for(date, f):
    k = engine.slugify(f["home"]) + "|" + engine.slugify(f["away"]) + "|" + engine.slugify(f["league"])
    return date + "-" + hashlib.md5(k.encode()).hexdigest()[:8]


def settle_pick(m):
    p = m.get("pick")
    if not p:
        return
    st = m.get("status")
    for it in [p] + list(p.get("others") or []):
        if st == "postponed":
            it["result"] = "void"
        elif st == "finished" and m.get("score"):
            try:
                hs, as_ = [int(x) for x in m["score"].split("-")]
                it["result"] = engine.settle(it["key"], hs, as_)
            except Exception:
                pass
        elif st in ("scheduled", "live") and it.get("result") == "void":
            it["result"] = None


def merge(doc, fixtures):
    date, ms = doc["date"], doc["matches"]
    for f in fixtures:
        k = wat_of(f["kick"])
        if not k or k.strftime("%Y-%m-%d") != date or not f["home"] or not f["away"]:
            continue
        mid = mid_for(date, f)
        st = norm_status(f["raw_status"], f["kick"], f["hs"], f["as"])
        m = ms.get(mid)
        if m is None:
            m = {"id": mid, "src": f["src"], "country": f["country"], "league": f["league"],
                 "league_id": f["league_id"], "home": f["home"], "away": f["away"],
                 "home_id": f["home_id"], "away_id": f["away_id"], "pick": None, "analysed": False}
            ms[mid] = m
        m["kick"] = f["kick"]
        m["time"] = k.strftime("%H:%M")
        m["status"] = st
        has = f["hs"] is not None and f["as"] is not None
        m["score"] = f"{f['hs']}-{f['as']}" if has and st in ("live", "finished") else None
        settle_pick(m)


def note_leagues(doc):
    known = store_get("leagues") or {}
    changed = False
    for m in doc["matches"].values():
        k = m["country"] + "|" + m["league"]
        if k not in known:
            known[k] = {"country": m["country"], "name": m["league"]}
            changed = True
    if changed:
        store_set("leagues", known)


def refresh_day(date):
    """Fetch the day's fixtures and merge them into the saved day. Returns the doc, or None if no API answered."""
    with _LOCK:
        doc = store_get("day:" + date) or {"date": date, "matches": {}}
        d = datetime.strptime(date, "%Y-%m-%d").date()
        ttl = 1800 if date > today_wat() else 600
        got = False
        for u in (d - timedelta(days=1), d):
            fx = fixtures_utc(u.isoformat(), ttl)
            if fx is None:
                continue
            got = True
            merge(doc, fx)
        if not got:
            return None
        note_leagues(doc)
        doc["built"] = time.time()
        store_set("day:" + date, doc, DOC_TTL)
        return doc


def needs_refresh(doc, date):
    if not doc:
        return True
    age = time.time() - doc.get("built", 0)
    today = today_wat()
    if date > today:
        return age > 1800
    if date == today:
        return age > 300
    open_ = any(m.get("status") in ("scheduled", "live") or
                (m.get("status") == "finished" and m.get("pick") and m["pick"].get("result") is None)
                for m in doc["matches"].values())
    days_ago = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(date, "%Y-%m-%d")).days
    return open_ and age > 900 and days_ago <= 3


def get_day(date):
    doc = store_get("day:" + date)
    if needs_refresh(doc, date):
        new = refresh_day(date)
        if new:
            doc = new
            start_analysis()
    return doc


# ===========================================================================
# PICKS: made once, before kickoff, never changed
# ===========================================================================
_AN = {"running": False}


def standings_rows(league_id):
    if league_id is None:
        return []
    j = sa(f"/standings/{league_id}", STATS_TTL)
    return j.get("data") or [] if not j.get("_missing") else []


def team_form(m, side, table):
    name, tid = m[side], m[side + "_id"]
    slug = None
    for r in table:
        t = r.get("team") or {}
        if str(t.get("id")) == str(tid):
            slug = t.get("slug")
            break
    for s in dict.fromkeys(x for x in (slug, engine.slugify(name)) if x):
        j = sa(f"/teams/slug/{s}", STATS_TTL)
        res = [] if j.get("_missing") else (j.get("results") or [])
        if res:
            return engine.form_from_results(res, s, name)
    return None


def analyse_one(m):
    """('pick', pick) | ('none', None) | raises on API trouble (the match is tried again later)."""
    table = standings_rows(m.get("league_id"))
    h = team_form(m, "home", table)
    a = team_form(m, "away", table)
    if h is None or a is None:
        return "none", None
    p = engine.make_pick(m["home"], m["away"], h, a)
    return ("pick", p) if p else ("none", None)


def analysis_cycle():
    today = datetime.strptime(today_wat(), "%Y-%m-%d").date()
    todo = []
    for i in range(ANALYSE_DAYS):
        date = (today + timedelta(days=i)).isoformat()
        doc = store_get("day:" + date)
        if not doc:
            continue
        for m in doc["matches"].values():
            k = parse_iso(m.get("kick"))
            if (m.get("status") == "scheduled" and m.get("src") == "sa" and not m.get("pick")
                    and not m.get("analysed") and k and k > datetime.now(timezone.utc)):
                todo.append((date, m["id"], k))
    todo.sort(key=lambda x: x[2])
    todo = todo[:MAX_PICKS_PER_RUN]
    if not todo:
        return 0

    docs = {}
    for date, mid, _ in todo:
        docs.setdefault(date, store_get("day:" + date))

    def work(item):
        date, mid, _ = item
        m = docs[date]["matches"][mid]
        try:
            return item, analyse_one(m)
        except Limit:
            return item, "limit"
        except Exception as e:
            print("ANALYSE ERROR:", m.get("home"), "v", m.get("away"), type(e).__name__, e, flush=True)
            return item, "retry"

    made = 0
    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(work, todo))

    with _LOCK:
        fresh = {d: (store_get("day:" + d) or docs[d]) for d in docs}
        for (date, mid, k), res in results:
            if res == "limit":
                _LIM["day"] = utc_day()
                continue
            if res == "retry":
                continue
            m = fresh[date]["matches"].get(mid)
            if not m or m.get("pick") or datetime.now(timezone.utc) >= parse_iso(m["kick"]):
                continue            # already has a pick, or kickoff passed: never made after the start
            kind, pick = res
            if kind == "pick":
                pick["made"] = now_wat().strftime("%Y-%m-%dT%H:%M")
                m["pick"] = pick
                made += 1
            m["analysed"] = True
        for d, doc in fresh.items():
            store_set("day:" + d, doc, DOC_TTL)
    print(f"PICKS: {made} new picks from {len(todo)} matches", flush=True)
    return made


def start_analysis():
    if _AN["running"]:
        return

    def go():
        _AN["running"] = True
        try:
            analysis_cycle()
        except Exception as e:
            print("ANALYSIS ERROR:", type(e).__name__, e, flush=True)
        finally:
            _AN["running"] = False

    threading.Thread(target=go, daemon=True).start()


def background_loop():
    time.sleep(20)
    while True:
        try:
            t = datetime.strptime(today_wat(), "%Y-%m-%d").date()
            for i in (-1, 0, 1, 2):
                get_day((t + timedelta(days=i)).isoformat())
            if not _AN["running"]:
                _AN["running"] = True
                try:
                    analysis_cycle()
                finally:
                    _AN["running"] = False
        except Exception as e:
            print("LOOP ERROR:", type(e).__name__, e, flush=True)
        time.sleep(LOOP_SECONDS)


# ===========================================================================
# RECORD (last 30 days, settled picks only; losses are counted)
# ===========================================================================
def record_all():
    def build():
        out, lg = [0, 0], {}
        t = datetime.strptime(today_wat(), "%Y-%m-%d").date()
        for i in range(30):
            doc = store_get("day:" + (t - timedelta(days=i)).isoformat())
            if not doc:
                continue
            for m in doc["matches"].values():
                p = m.get("pick")
                if p and p.get("result") in ("won", "lost"):
                    k = m["country"] + "|" + m["league"]
                    row = lg.setdefault(k, [0, 0])
                    out[1] += 1
                    row[1] += 1
                    if p["result"] == "won":
                        out[0] += 1
                        row[0] += 1
        return {"all": out, "lg": lg}
    return cached("record:v1", 600, build)


# ===========================================================================
# MATCH DETAIL
# ===========================================================================
def pub_pick(m, full=False):
    p = m.get("pick")
    if not p:
        return None
    d = {"label": p["label"], "level": p["level"], "reason": p["reason"], "result": p.get("result")}
    if full:
        d["made"] = p.get("made")
    return d


def zones_for(n):
    """Approximate zones. The API does not tell us, so this is a guess based on the size of the league."""
    if n >= 16:
        return {"qual": 4, "play": 2, "rel": 3}
    if n >= 10:
        return {"qual": 2, "play": 1, "rel": 2}
    return {"qual": 1, "play": 0, "rel": 0}


def _fin_rows(results):
    out = [r for r in results if r.get("status") in engine.FIN
           and r.get("home_score") is not None and r.get("away_score") is not None]
    out.sort(key=lambda r: r.get("date", ""), reverse=True)
    return out


def _comp(r):
    return r.get("league_name") or r.get("competition") or r.get("comp") or ""


def form_rows(results, slug, team_name, limit=20):
    out = []
    for r in _fin_rows(results):
        home, away = r.get("home_slug") == slug, r.get("away_slug") == slug
        if not (home or away):
            continue
        out.append({"date": str(r.get("date", ""))[:10],
                    "home": team_name if home else r.get("home_team", ""),
                    "away": team_name if away else r.get("away_team", ""),
                    "score": f"{r['home_score']}-{r['away_score']}", "ht": None, "comp": _comp(r)})
        if len(out) >= limit:
            break
    return out


def detail(m):
    date = m["id"][:10]
    d = {"id": m["id"], "country": m["country"], "league": m["league"], "date": date, "time": m.get("time", ""),
         "home": m["home"], "away": m["away"], "status": m.get("status", "scheduled"), "score": m.get("score"),
         "ht": None, "pick": pub_pick(m, True),
         "others": [{"label": o["label"], "level": o["level"], "reason": o["reason"], "result": o.get("result")}
                    for o in ((m.get("pick") or {}).get("others") or [])],
         "leagueRecord": {"won": 0, "total": 0}, "h2h": [], "form": {"home": [], "away": []},
         "table": [], "zones": {"qual": 4, "play": 2, "rel": 3}}

    rec = (record_all().get("lg") or {}).get(m["country"] + "|" + m["league"])
    if rec:
        d["leagueRecord"] = {"won": rec[0], "total": rec[1]}

    if m.get("src") != "sa" or m.get("home_id") is None or m.get("away_id") is None:
        return d            # the backup API only gives the match list, so no H2H, form or table

    table = []
    try:
        table = standings_rows(m.get("league_id"))
    except Exception as e:
        print("TABLE ERROR:", type(e).__name__, e, flush=True)

    slugs = {}
    for side in ("home", "away"):
        slug = None
        for r in table:
            t = r.get("team") or {}
            if str(t.get("id")) == str(m[side + "_id"]):
                slug = t.get("slug")
        slugs[side] = slug or engine.slugify(m[side])
        try:
            j = sa(f"/teams/slug/{slugs[side]}", STATS_TTL)
            d["form"][side] = [] if j.get("_missing") else form_rows(j.get("results") or [], slugs[side], m[side])
        except Exception as e:
            print("FORM ERROR:", m[side], type(e).__name__, e, flush=True)

    try:
        j = sa(f"/fixtures/h2h/{m['home_id']}/{m['away_id']}", H2H_TTL)
        names = {engine.slugify(m["home"]): m["home"], engine.slugify(m["away"]): m["away"]}
        rows = []
        for r in _fin_rows([] if j.get("_missing") else (j.get("data") or [])):
            hn, an = r.get("home_team", ""), r.get("away_team", "")
            rows.append({"date": str(r.get("date", ""))[:10],
                         "home": names.get(engine.slugify(hn), hn), "away": names.get(engine.slugify(an), an),
                         "score": f"{r['home_score']}-{r['away_score']}", "comp": _comp(r)})
        d["h2h"] = rows[:10]
    except Exception as e:
        print("H2H ERROR:", type(e).__name__, e, flush=True)

    tb = []
    for r in sorted(table, key=lambda r: r.get("position") or 999):
        t = r.get("team") or {}
        name = m["home"] if str(t.get("id")) == str(m["home_id"]) else (
            m["away"] if str(t.get("id")) == str(m["away_id"]) else t.get("name", ""))
        w, dr = r.get("won") or 0, r.get("draw") or 0
        tb.append({"team": name, "p": r.get("played") or 0, "w": w, "d": dr, "l": r.get("lost") or 0,
                   "gf": r.get("goals_for") or 0, "ga": r.get("goals_against") or 0,
                   "pts": r.get("points") if r.get("points") is not None else w * 3 + dr})
    d["table"] = tb
    if tb:
        d["zones"] = zones_for(len(tb))
    return d


# ===========================================================================
# API ROUTES
# ===========================================================================
app = FastAPI()
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_date(s):
    if not DATE_RE.match(s or ""):
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except ValueError:
        return None


@app.on_event("startup")
def startup():
    if not PERSISTENT:
        print("WARNING: Upstash is not set. Picks are kept in memory and are lost on every restart.", flush=True)
    threading.Thread(target=background_loop, daemon=True).start()


@app.get("/api/matches")
def api_matches(date: str = ""):
    date = _valid_date(date) or today_wat()
    doc = get_day(date)
    if doc is None:
        raise HTTPException(502, "Could not load matches right now. Try again in a minute.")
    rec = record_all().get("all") or [0, 0]
    leagues = list((store_get("leagues") or {}).values())
    matches = []
    for m in doc["matches"].values():
        matches.append({"id": m["id"], "country": m["country"], "league": m["league"], "time": m.get("time", ""),
                        "home": m["home"], "away": m["away"], "status": m.get("status", "scheduled"),
                        "score": m.get("score"), "pick": pub_pick(m)})
    return {"record": {"won": rec[0], "total": rec[1]}, "leagues": leagues, "matches": matches}


@app.get("/api/match/{mid}")
def api_match(mid: str):
    mm = re.match(r"^(\d{4}-\d{2}-\d{2})-[0-9a-f]{8}$", mid)
    if not mm:
        raise HTTPException(404, "match not found")
    doc = get_day(mm.group(1))
    m = (doc or {}).get("matches", {}).get(mid)
    if not m:
        raise HTTPException(404, "match not found")
    return detail(m)


@app.get("/health")
def health():
    return {"ok": True, "storage": "upstash" if PERSISTENT else "memory (picks are lost on restart)"}


def _admin(key):
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(404, "not found")


@app.get("/api/debug/status")
def debug_status(key: str = ""):
    _admin(key)
    today = today_wat()
    doc = store_get("day:" + today) or {"matches": {}}
    ms = list(doc["matches"].values())
    return {"storage": "upstash" if PERSISTENT else "memory", "today": today, "matches_today": len(ms),
            "with_pick": sum(1 for m in ms if m.get("pick")),
            "analysed_no_pick": sum(1 for m in ms if m.get("analysed") and not m.get("pick")),
            "sportapi_limit_day": _LIM["day"], "analysis_running": _AN["running"],
            "has_sportapi_key": bool(os.getenv("SPORTAPI_KEY")), "has_goalapi_key": bool(os.getenv("GOALAPI_KEY"))}


@app.get("/api/debug/raw")
def debug_raw(key: str = "", date: str = "", path: str = ""):
    """Shows what sportapi.ai really returns, so field names can be checked. Example:
    /api/debug/raw?key=ADMIN&date=2026-12-07   (fixtures of that UTC day)
    /api/debug/raw?key=ADMIN&path=/standings/123"""
    _admin(key)
    p = path or f"/fixtures/date/{_valid_date(date) or utc_day()}"
    j = sa_raw(p)
    data = j.get("data") if isinstance(j, dict) else None
    out = {"path": p, "keys": list(j.keys()) if isinstance(j, dict) else None}
    if isinstance(data, list):
        out["count"] = len(data)
        out["sample"] = data[:3]
        out["status_values"] = sorted({str(x.get("status")) for x in data if isinstance(x, dict)})
    else:
        out["sample"] = j
    return out


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"), html=True))
