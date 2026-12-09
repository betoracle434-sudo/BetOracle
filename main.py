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
  MAX_PICKS_PER_RUN            matches analysed per cycle (default 40; lower it to save API calls)
  ANALYSE_DAYS                 how many days ahead get picks (default 7: a whole week)
  LOOP_MINUTES                 background cycle length (default 10)
  LOGO_DAILY_MAX               new club logos downloaded per day (default 60); saved in Redis, so each costs one call ever
  BACKFILL_DAYS                past days of results collected into each team's history (default 120; 0 = off)
  SPORTAPI_DAILY_LIMIT         your sportapi.ai plan's daily call limit (default 1000); checks stop at 80% of it
"""
import os
import re
import json
import time
import base64
import hashlib
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

import engine
import logos
import auth


def env(name, default=""):
    """Environment value with hidden spaces and new lines removed (they break URLs and headers)."""
    return (os.getenv(name, default) or "").strip()


# ===========================================================================
# SETTINGS
# ===========================================================================
SA_BASE = "https://sportapi.ai/api"
GA_BASE = "https://api.goal-api.com/v1"
STATS_TTL = 21600            # team results and tables are reused for 6 hours
H2H_TTL = 604800             # head-to-head is reused for 7 days
DOC_TTL = 120 * 86400        # saved days are kept for 120 days
MAX_PICKS_PER_RUN = int(env("MAX_PICKS_PER_RUN", "40"))
ANALYSE_DAYS = int(env("ANALYSE_DAYS", "7"))
LOOP_SECONDS = int(env("LOOP_MINUTES", "10")) * 60
ADMIN_KEY = env("ADMIN_KEY")
SPORTAPI_DAILY_LIMIT = int(env("SPORTAPI_DAILY_LIMIT", "1000"))   # set this to your plan's daily limit
BACKFILL_DAYS = int(env("BACKFILL_DAYS", "120"))      # how many past days of results are collected for team history (0 = off)
BACKFILL_PER_RUN = int(env("BACKFILL_PER_RUN", "4"))  # old days collected per cycle (about 1 API call each)
HIST_KEEP = 40                                       # matches kept in each team's saved history
LOGO_DAILY_MAX = int(env("LOGO_DAILY_MAX", "60"))   # new logos downloaded per day (they are saved in Redis for good)
API_RESERVE = 0.2            # keep 20% of the daily limit free for visitors and match details
ENGINE_V = 3                 # raise this to make every no-pick match be checked again with new logic
MAX_NODATA_TRIES = 2         # a match with missing data is retried at most this many times
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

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
U_URL = env("UPSTASH_REDIS_REST_URL").rstrip("/")
U_TOKEN = env("UPSTASH_REDIS_REST_TOKEN")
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


def store_incr(key, ttl=172800):
    """Counter that survives restarts (used to count real sportapi.ai calls per day)."""
    if PERSISTENT:
        try:
            n = _redis("INCR", key)
            if n == 1:
                _redis("EXPIRE", key, ttl)
            return int(n)
        except Exception as e:
            print("STORE INCR ERROR:", key, type(e).__name__, e, flush=True)
            return 0
    with _MEM_LOCK:
        h = _MEM.get(key)
        n = (int(json.loads(h[1])) if h else 0) + 1
        _MEM[key] = (time.time() + ttl, json.dumps(n))
    return n


def calls_today():
    return int(store_get("calls:" + utc_day()) or 0)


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
    store_incr("calls:" + utc_day())      # only real calls get here; cache hits do not
    r = http.get(SA_BASE + path, headers={"X-Api-Key": env("SPORTAPI_KEY")})
    if r.status_code == 429:
        raise Limit()
    if r.status_code == 404:
        return {"_missing": True}
    r.raise_for_status()
    return r.json()


def sa(path, ttl):
    return cached("sa:" + path, ttl, lambda: sa_raw(path))


def ga_get(path, params=None):
    key = env("GOALAPI_KEY")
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


def _logo_url(f):
    for k in ("league_logo", "league_logo_url", "competition_logo", "logo"):
        v = f.get(k)
        if isinstance(v, str) and v.startswith("https://"):
            return v
    return ""


def norm_sa(f):
    return {
        "src": "sa", "rid": str(f.get("id") or ""),
        "home": f.get("home_team") or "", "away": f.get("away_team") or "",
        "home_id": f.get("home_id"), "away_id": f.get("away_id"),
        "home_slug": f.get("home_slug") or "", "away_slug": f.get("away_slug") or "",
        "logo": _logo_url(f),
        "home_logo": f.get("home_logo") or "", "away_logo": f.get("away_logo") or "",
        "kick": f.get("kickoff_utc") or "",
        "league_id": f.get("league_id"), "league": f.get("league_name") or "",
        "country": (f.get("country") or f.get("country_name") or f.get("league_country")
                    or f.get("league_zone") or f.get("league_geo") or ""),
        "geo": f.get("league_geo") or "",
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
            "home_slug": "", "away_slug": "", "logo": "", "geo": "",
            "home_logo": "", "away_logo": "",
            "kick": f["kickoffUtc"],
            "league_id": f.get("leagueId"), "league": f.get("leagueName") or "",
            "country": f.get("countryName") or f.get("country") or "",
            "raw_status": str(f.get("matchStatus") or ""),
            "hs": _gscore(f, "home"), "as": _gscore(f, "away"),
        })
    return out


def fixtures_utc(day, ttl):
    """Normalized fixtures of one UTC day. None when no API could answer (the old data is kept)."""
    if (_LIM["day"] != utc_day() and env("FORCE_BACKUP") != "1"
            and calls_today() < SPORTAPI_DAILY_LIMIT * 0.95):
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
                 "home_id": f["home_id"], "away_id": f["away_id"], "pick": None}
            ms[mid] = m
        if f.get("country"):
            m["country"] = f["country"]          # matches saved earlier had no country; fill it in
        if f.get("league_id") is not None:
            m["league_id"] = f["league_id"]
        m["geo"] = f.get("geo", "")
        m["home_slug"], m["away_slug"] = f.get("home_slug", ""), f.get("away_slug", "")
        m["logo"] = f.get("logo", "")
        m["home_logo"], m["away_logo"] = f.get("home_logo", ""), f.get("away_logo", "")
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
    def _codey(c):
        return not c or bool(re.fullmatch(r"[A-Z]{2}(-[A-Z]{2,3})?", c))
    named = {v["name"] for v in known.values() if not _codey(v.get("country"))}
    for k in [k for k, v in known.items() if _codey(v.get("country")) and v["name"] in named]:
        del known[k]                              # old entries saved without a country
        changed = True
    if changed:
        store_set("leagues", known)


def refresh_day(date):
    """Fetch the day's fixtures and merge them into the saved day. Returns the doc, or None if no API answered."""
    with _LOCK:
        doc = store_get("day:" + date) or {"date": date, "matches": {}}
        d = datetime.strptime(date, "%Y-%m-%d").date()
        ahead = (d - datetime.strptime(today_wat(), "%Y-%m-%d").date()).days
        ttl = 900 if ahead <= 0 else (3600 if ahead == 1 else 21600)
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
        tomorrow = (datetime.strptime(today, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
        return age > (1800 if date == tomorrow else 21600)
    if date == today:
        return age > 300
    open_ = any(m.get("status") in ("scheduled", "live") or
                (m.get("status") == "finished" and m.get("pick") and m["pick"].get("result") is None)
                for m in doc["matches"].values())
    days_ago = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(date, "%Y-%m-%d")).days
    return open_ and age > 900 and days_ago <= 3


def get_day(date, refresh=True):
    """A saved day. Visitors pass refresh=False: they only read what the background loop saved, so browsing
    other days never spends API calls (a day is fetched by a visitor only if it was never saved)."""
    doc = store_get("day:" + date)
    if doc is None or (refresh and needs_refresh(doc, date)):
        new = refresh_day(date)
        if new:
            doc = new
    return doc


# ===========================================================================
# PICKS: made once, before kickoff, never changed
# ===========================================================================
# ===========================================================================
# TEAM HISTORY: the stats API only returns each team's last 10 matches, so every finished match seen in the
# daily match lists is also saved in both teams' own history (kept in Redis). Past days are collected a few
# per cycle, once, while there is plenty of daily budget left. The match page merges both sources.
# ===========================================================================
def _redis_pipe(cmds):
    r = http.post(U_URL + "/pipeline", headers={"Authorization": "Bearer " + U_TOKEN}, json=cmds, timeout=20)
    r.raise_for_status()
    out = []
    for x in r.json():
        if x.get("error"):
            raise RuntimeError(x["error"])
        out.append(x.get("result"))
    return out


def store_mget(keys):
    if PERSISTENT:
        return [json.loads(v) if v else None for v in _redis_pipe([["GET", k] for k in keys])]
    return [store_get(k) for k in keys]


def store_mset(items, ttl):
    if PERSISTENT:
        _redis_pipe([["SET", k, json.dumps(v), "EX", int(ttl)] for k, v in items])
        return
    for k, v in items:
        store_set(k, v, ttl)


def hist_add(rows):
    """Add finished matches (dicts with d, h, a, hn, an, hs, as, c) to both teams' saved history. True if all saved."""
    by = {}
    for r in rows:
        by.setdefault(r["h"], []).append(r)
        by.setdefault(r["a"], []).append(r)
    slugs = list(by)
    try:
        for i in range(0, len(slugs), 40):
            chunk = slugs[i:i + 40]
            cur = store_mget(["th:" + s for s in chunk])
            out = []
            for s, lst in zip(chunk, cur):
                lst = lst or []
                seen = {(x["d"], x["h"], x["a"]) for x in lst}
                for r in by[s]:
                    k = (r["d"], r["h"], r["a"])
                    if k not in seen:
                        lst.append(r)
                        seen.add(k)
                lst.sort(key=lambda x: x["d"], reverse=True)
                out.append(("th:" + s, lst[:HIST_KEEP]))
            store_mset(out, 200 * 86400)
        return True
    except Exception as e:
        print("HISTORY SAVE ERROR:", type(e).__name__, e, flush=True)
        return False


def archive_utc_day(u, ttl):
    """Save the finished matches of one UTC day in the teams' histories. True when the day is done."""
    fx = fixtures_utc(u, ttl)
    if fx is None:
        return False
    done = set(store_get("ad:" + u) or [])
    rows = []
    for f in fx:
        if f.get("src") != "sa" or not f.get("home_slug") or not f.get("away_slug") or f["hs"] is None or f["as"] is None:
            continue
        if norm_status(f["raw_status"], f["kick"], f["hs"], f["as"]) != "finished":
            continue
        k = f["home_slug"] + "|" + f["away_slug"]
        if k in done:
            continue
        rows.append((k, {"d": u, "h": f["home_slug"], "a": f["away_slug"], "hn": f["home"], "an": f["away"],
                         "hs": f["hs"], "as": f["as"], "c": f["league"]}))
    if rows:
        if not hist_add([r for _, r in rows]):
            return False
        done.update(k for k, _ in rows)
        store_set("ad:" + u, sorted(done), 200 * 86400)
        print(f"HISTORY: saved {len(rows)} finished matches of {u}", flush=True)
    return True


def history_cycle():
    today_u = datetime.now(timezone.utc).date()
    for k in (0, 1):                                   # today and yesterday: same lists the day pages use
        archive_utc_day((today_u - timedelta(days=k)).isoformat(), 900)
    if BACKFILL_DAYS <= 0:
        return
    cur = store_get("bf:cursor")
    try:
        nxt = datetime.strptime(cur, "%Y-%m-%d").date() if cur else today_u - timedelta(days=2)
    except Exception:
        nxt = today_u - timedelta(days=2)
    oldest = today_u - timedelta(days=BACKFILL_DAYS)
    n = 0
    while n < BACKFILL_PER_RUN and nxt >= oldest:
        if _LIM["day"] == utc_day() or calls_today() >= SPORTAPI_DAILY_LIMIT * 0.5:
            break                                      # old days only use the budget that is clearly spare
        if not archive_utc_day(nxt.isoformat(), 604800):
            break
        nxt -= timedelta(days=1)
        store_set("bf:cursor", nxt.isoformat(), 400 * 86400)
        n += 1


def hist_as_results(rows):
    """Saved history rows in the same shape as the stats API's results."""
    return [{"date": r["d"], "home_score": r["hs"], "away_score": r["as"], "status": "FT",
             "home_team": r["hn"], "home_slug": r["h"], "away_team": r["an"], "away_slug": r["a"],
             "league_name": r["c"]} for r in rows]


def _day_gap(a, b):
    try:
        return abs((datetime.strptime(str(a)[:10], "%Y-%m-%d") - datetime.strptime(str(b)[:10], "%Y-%m-%d")).days)
    except Exception:
        return 99


def merge_results(res, extra):
    """The API's results plus saved history, without the same match twice (same teams, dates 1 day apart or less)."""
    out = list(res)
    for x in extra:
        if not any(r.get("home_slug") == x["home_slug"] and r.get("away_slug") == x["away_slug"]
                   and _day_gap(r.get("date"), x["date"]) <= 1 for r in res):
            out.append(x)
    return out


_AN = {"running": False}


def standings_rows(m):
    """League table (sportapi.ai ids only). Never fatal: team slugs also come from the fixture itself."""
    if m.get("src") != "sa" or m.get("league_id") is None:
        return []
    try:
        j = sa(f"/standings/{m['league_id']}", STATS_TTL)
    except Limit:
        raise
    except Exception as e:
        print("STANDINGS ERROR:", m.get("league"), type(e).__name__, e, flush=True)
        return []
    return [] if j.get("_missing") else (j.get("data") or [])


def slug_candidates(m, side, table):
    """Slugs to try for a team, best first: the fixture's own slug (what BetOracle uses), then the slug in the
    league table (matched by team id), then a slug made from the name."""
    out = []

    def add(src, s):
        if s and s not in [x[1] for x in out]:
            out.append((src, s))

    add("fixture", m.get(side + "_slug"))
    tid = m.get(side + "_id")
    if tid is not None:
        for r in table:
            t = r.get("team") or {}
            if str(t.get("id")) == str(tid):
                add("standings", t.get("slug"))
    add("name", engine.slugify(m[side]))
    return out


def find_results(m, side, table):
    """A team's results from sportapi.ai. Returns (slug, results, tried); tried says what happened to each slug."""
    tried = []
    for src, s in slug_candidates(m, side, table):
        j = sa(f"/teams/slug/{s}", STATS_TTL)
        if j.get("_missing"):
            tried.append({"slug": s, "from": src, "outcome": "not found (404)"})
            continue
        res = j.get("results") or []
        if not res:
            tried.append({"slug": s, "from": src, "outcome": "no results returned"})
            continue
        info = engine.results_debug(res, s, m[side])
        tried.append({"slug": s, "from": src, "outcome": "ok", **info})
        if info["usable"] > 0:
            return s, res, tried
    return None, [], tried


def team_form(m, side, table):
    """(form, code, why, tried). form is None when the data is missing or too thin, and why says exactly why."""
    name = m[side]
    slug, res, tried = find_results(m, side, table)
    if slug is None:
        seen = [t for t in tried if t["outcome"] == "ok"]
        if seen:
            t = seen[0]
            if t["finished"] == 0:
                return None, "no_finished", (f"{name}: results came back but none is finished with a score "
                                             f"(statuses seen: {', '.join(t['statuses']) or 'none'})"), tried
            return None, "slug_mismatch", f"{name}: results came back but none belong to this team (slug {t['slug']})", tried
        return None, "team_not_found", (f"{name} was not found on sportapi.ai "
                                        f"(tried: {', '.join(x['slug'] for x in tried) or 'no slug'})"), tried
    f = engine.form_from_results(res, slug, name)
    if f is None:
        n = next((t.get("usable", 0) for t in tried if t.get("slug") == slug), 0)
        return None, "too_little_data", f"{name} has only {n} finished matches with a score (need {engine.MIN_FORM})", tried
    return f, "ok", "", tried


def get_h2h(m):
    """Head-to-head of the two teams (cached 7 days). None when it is missing; it never stops a pick."""
    if m.get("src") != "sa" or m.get("home_id") is None or m.get("away_id") is None:
        return None
    try:
        j = sa(f"/fixtures/h2h/{m['home_id']}/{m['away_id']}", H2H_TTL)
    except Limit:
        raise
    except Exception as e:
        print("H2H ERROR:", m.get("home"), "v", m.get("away"), type(e).__name__, e, flush=True)
        return None
    if j.get("_missing"):
        return None
    return engine.h2h_from_rows(j.get("data") or [], m["home"], m["away"])


def analyse_one(m, trace=None):
    """('pick'|'nopick'|'nodata', code, why, pick). Raises on API trouble, so the match is tried again later.
    A match only gets a pick when BOTH teams have enough reliable data."""
    table = standings_rows(m)
    got = {side: team_form(m, side, table) for side in ("home", "away")}
    if trace is not None:
        trace["table_rows"] = len(table)
        for side in ("home", "away"):
            f, code, why, tried = got[side]
            trace[side] = {"team": m[side], "slugs_tried": tried, "result": code, "why": why,
                           "form": None if f is None else {"matches_used": f["n"], "over15": round(f["o15"], 2),
                                                          "over25": round(f["o25"], 2), "btts": round(f["btts"], 2),
                                                          "scored": round(f["scored"], 2), "conceded": round(f["conceded"], 2)}}
    bad = [got[x] for x in ("home", "away") if got[x][0] is None]
    if bad:
        return "nodata", bad[0][1], " | ".join(b[2] for b in bad), None
    h, a = got["home"][0], got["away"][0]
    h2h = get_h2h(m)
    if trace is not None:
        trace["h2h"] = h2h
        trace["decision"] = engine.market_table(h, a, h2h)
    p = engine.make_pick(m["home"], m["away"], h, a, h2h)
    return "pick", "ok", "", p


def pending_matches():
    """Matches that still need a stats check, and how many fixtures are at each stage."""
    today = datetime.strptime(today_wat(), "%Y-%m-%d").date()
    now = datetime.now(timezone.utc)
    todo = []
    st = {"fixtures": 0, "scheduled_future": 0, "by_source": {}, "have_pick": 0, "settled_nopick": 0,
          "waiting_retry": 0}
    for i in range(ANALYSE_DAYS):
        date = (today + timedelta(days=i)).isoformat()
        doc = store_get("day:" + date)
        if not doc:
            continue
        for m in doc["matches"].values():
            st["fixtures"] += 1
            k = parse_iso(m.get("kick"))
            if m.get("status") != "scheduled" or not k or k <= now:
                continue
            st["scheduled_future"] += 1
            st["by_source"][m.get("src", "?")] = st["by_source"].get(m.get("src", "?"), 0) + 1
            if m.get("pick"):
                st["have_pick"] += 1
                continue
            an = m.get("an") or {}
            if an.get("v") == ENGINE_V:
                if an.get("state") == "nopick":
                    st["settled_nopick"] += 1
                    continue
                if an.get("state") == "nodata" and (an.get("tries", 1) >= MAX_NODATA_TRIES
                                                    or time.time() - an.get("ts", 0) < STATS_TTL):
                    st["waiting_retry"] += 1
                    continue
            todo.append((date, m["id"], k))
    return todo, st


def analysis_cycle():
    todo, st = pending_matches()
    cap = int(SPORTAPI_DAILY_LIMIT * (1 - API_RESERVE))
    used = calls_today()
    st.update({"at": now_wat().strftime("%Y-%m-%dT%H:%M"), "needs_check": len(todo), "api_calls_today": used,
               "api_cap_for_checks": cap, "picks": 0, "nopick": 0, "nodata": 0, "api_error": 0, "reasons": {}})
    todo.sort(key=lambda x: x[2])
    if _LIM["day"] == utc_day():
        st["blocked"] = "sportapi.ai daily limit reached; checks resume after 00:00 UTC"
        todo = []
    else:
        allowed = max(0, (cap - used) // 6)       # a match costs 2 to 6 calls (most cost 2: teams are cached for 6 hours)
        if allowed < len(todo) and allowed < MAX_PICKS_PER_RUN:
            st["blocked"] = f"keeping the daily API budget: only {allowed} more matches can be checked today"
        todo = todo[:min(MAX_PICKS_PER_RUN, allowed)]
    st["checked_this_run"] = len(todo)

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
            print("STATS-CHECK ERROR:", m.get("home"), "v", m.get("away"), type(e).__name__, e, flush=True)
            return item, "retry"

    if todo:
        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(work, todo))
        with _LOCK:
            fresh = {d: (store_get("day:" + d) or docs[d]) for d in docs}
            for (date, mid, k), res in results:
                if res == "limit":
                    _LIM["day"] = utc_day()
                    continue
                if res == "retry":
                    st["api_error"] += 1
                    continue
                m = fresh[date]["matches"].get(mid)
                if not m or m.get("pick") or datetime.now(timezone.utc) >= parse_iso(m["kick"]):
                    continue          # already has a pick, or kickoff passed: never made after the start
                state, code, why, pick = res
                if state == "pick":
                    pick["made"] = now_wat().strftime("%Y-%m-%dT%H:%M")
                    m["pick"] = pick
                prev = m.get("an") or {}
                m["an"] = {"v": ENGINE_V, "state": state, "code": code, "why": why, "ts": time.time(),
                           "tries": (prev.get("tries", 0) + 1) if state == "nodata" else 1}
                st["picks" if state == "pick" else state] += 1
                st["reasons"][code] = st["reasons"].get(code, 0) + 1
                print(f"STATS-CHECK {m['home']} v {m['away']} [{m['league']}]: {state} / {code} {why}", flush=True)
            for d, doc in fresh.items():
                store_set("day:" + d, doc, DOC_TTL)
    store_set("pipeline:last", st, 7 * 86400)
    print("PIPELINE:", json.dumps(st), flush=True)
    return st["picks"]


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
            for i in range(-3, ANALYSE_DAYS):
                get_day((t + timedelta(days=i)).isoformat())
            if not _AN["running"]:
                _AN["running"] = True
                try:
                    analysis_cycle()
                finally:
                    _AN["running"] = False
            try:
                history_cycle()
            except Exception as e:
                print("HISTORY ERROR:", type(e).__name__, e, flush=True)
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


def _is_team(r, side, slug, team_name):
    """Does this result row's home/away side belong to the team? Slug first, then the name."""
    return (r.get(side + "_slug") == slug or engine.slugify(r.get(side + "_team")) == slug
            or r.get(side + "_team") == team_name)


def form_rows(results, slug, team_name, limit=20):
    out = []
    for r in _fin_rows(results):
        home, away = _is_team(r, "home", slug, team_name), _is_team(r, "away", slug, team_name)
        if not (home or away):
            continue
        out.append({"date": str(r.get("date", ""))[:10],
                    "home": team_name if home else r.get("home_team", ""),
                    "away": team_name if away else r.get("away_team", ""),
                    "score": f"{r['home_score']}-{r['away_score']}", "ht": None, "comp": _comp(r)})
        if len(out) >= limit:
            break
    return out


def note_for(m):
    """The text shown when a match has no pick: it says whether the check is still queued, short of data, or failed."""
    if m.get("pick"):
        return ""
    st = m.get("status")
    if st == "postponed":
        return "Match postponed"
    if st in ("live", "finished"):
        return "No pick was made before kickoff"
    an = m.get("an") or {}
    if an.get("v") != ENGINE_V:
        if _LIM["day"] == utc_day():
            return "Stats check waiting: the stats API daily limit was reached. It resets at 00:00 UTC."
        return "Stats check queued. Check back soon."
    if an.get("state") == "nodata":
        return "No pick: not enough reliable data. " + (an.get("why") or "")
    return "No pick: nothing passed the stats checks. " + (an.get("why") or "")


def detail(m):
    date = m["id"][:10]
    d = {"id": m["id"], "country": m["country"], "league": m["league"], "date": date, "time": m.get("time", ""),
         "home": m["home"], "away": m["away"], "status": m.get("status", "scheduled"), "score": m.get("score"),
         "ht": None, "pick": pub_pick(m, True), "note": note_for(m),
         "others": [{"label": o["label"], "level": o["level"], "reason": o["reason"], "result": o.get("result")}
                    for o in ((m.get("pick") or {}).get("others") or [])],
         "leagueRecord": {"won": 0, "total": 0}, "h2h": [], "form": {"home": [], "away": []},
         "table": [], "zones": {"qual": 4, "play": 2, "rel": 3}}
    d.update(logos.meta(m, STATIC_DIR))

    rec = (record_all().get("lg") or {}).get(m["country"] + "|" + m["league"])
    if rec:
        d["leagueRecord"] = {"won": rec[0], "total": rec[1]}

    table = []
    try:
        table = standings_rows(m)
    except Exception as e:
        print("TABLE ERROR:", type(e).__name__, e, flush=True)

    for side in ("home", "away"):
        try:
            slug, res, _ = find_results(m, side, table)
            if slug:
                saved = store_get("th:" + (m.get(side + "_slug") or slug)) or []
                d["form"][side] = form_rows(merge_results(res, hist_as_results(saved)), slug, m[side], limit=HIST_KEEP)
        except Exception as e:
            print("FORM ERROR:", m[side], type(e).__name__, e, flush=True)

    if m.get("src") != "sa" or m.get("home_id") is None or m.get("away_id") is None:
        return d            # H2H and the table need sportapi.ai ids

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
app.include_router(auth.make_router(store_get, store_set, store_incr, env, http))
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
    doc = get_day(date, refresh=False)
    if doc is None:
        raise HTTPException(502, "Could not load matches right now. Try again in a minute.")
    rec = record_all().get("all") or [0, 0]
    leagues = list((store_get("leagues") or {}).values())
    matches = []
    for m in doc["matches"].values():
        matches.append({"id": m["id"], "country": m["country"], "league": m["league"], "time": m.get("time", ""),
                        "home": m["home"], "away": m["away"], "status": m.get("status", "scheduled"),
                        "score": m.get("score"), "pick": pub_pick(m), "note": note_for(m),
                        **logos.meta(m, STATIC_DIR)})
    return {"record": {"won": rec[0], "total": rec[1]}, "leagues": leagues, "matches": matches}


@app.get("/api/match/{mid}")
def api_match(mid: str):
    mm = re.match(r"^(\d{4}-\d{2}-\d{2})-[0-9a-f]{8}$", mid)
    if not mm:
        raise HTTPException(404, "match not found")
    doc = get_day(mm.group(1), refresh=False)
    m = (doc or {}).get("matches", {}).get(mid)
    if not m:
        raise HTTPException(404, "match not found")
    return detail(m)


# ---------------------------------------------------------------------------
# CLUB LOGOS: sportapi.ai needs the API key, so the page asks us and we download each logo once.
# Logos are also saved in Redis, so a redeploy does not download them again.
# ---------------------------------------------------------------------------
LOGO_DIR = os.path.join(tempfile.gettempdir(), "betoracle_logos")
_LOGO_MEM = {}          # ("teams", 311) -> (bytes, content type)
_LOGO_MISS = {}         # ("teams", 311) -> time of the last failed try (not asked again for a day)
_LOGO_STAT = {"teams": {"ok": 0, "fail": 0, "off": 0}, "leagues": {"ok": 0, "fail": 0, "off": 0}}


def _sniff(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:4] == b"GIF8":
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b.lstrip()[:5] == b"<?xml" or b.lstrip()[:4] == b"<svg":
        return "image/svg+xml"
    return None


def logo_bytes(kind, rid):
    """(bytes, content type) for a team or league logo, or None. Memory, then disk, then Redis, then one call to
    sportapi.ai. If the first 6 tries of a kind all fail, that kind is switched off for a day so no calls are wasted."""
    key = (kind, rid)
    if key in _LOGO_MEM:
        return _LOGO_MEM[key]
    path = os.path.join(LOGO_DIR, kind[0] + str(rid))
    try:
        with open(path, "rb") as fh:
            b = fh.read()
        ct = _sniff(b)
        if ct:
            _LOGO_MEM[key] = (b, ct)
            return _LOGO_MEM[key]
    except OSError:
        pass
    # saved in Redis by an earlier run (survives redeploys)
    v = store_get(f"logo:{kind}:{rid}")
    if v:
        try:
            _LOGO_MEM[key] = (base64.b64decode(v["b"]), v["ct"])
            return _LOGO_MEM[key]
        except Exception:
            pass
    if store_get(f"logomiss:{kind}:{rid}"):
        return None
    if time.time() - _LOGO_MISS.get(key, 0) < 86400:
        return None
    st = _LOGO_STAT[kind]
    if st["off"] and time.time() < st["off"]:
        return None
    if _LIM["day"] == utc_day() or calls_today() >= SPORTAPI_DAILY_LIMIT * 0.95:
        return None                       # keep the daily budget for picks; the badge is shown instead
    if PERSISTENT and store_incr("logodl:" + utc_day()) > LOGO_DAILY_MAX:
        return None                       # daily cap for new logos reached: the letters badge shows instead
    store_incr("calls:" + utc_day())
    try:
        r = http.get(f"{SA_BASE}/{kind}/{rid}/logo", headers={"X-Api-Key": env("SPORTAPI_KEY")})
    except Exception as e:
        print("LOGO ERROR:", kind, rid, type(e).__name__, e, flush=True)
        return None
    if r.status_code == 429:
        _LIM["day"] = utc_day()
        return None
    ct = _sniff(r.content) if r.status_code == 200 else None
    if not ct:
        _LOGO_MISS[key] = time.time()
        store_set(f"logomiss:{kind}:{rid}", 1, 86400)
        st["fail"] += 1
        if st["ok"] == 0 and st["fail"] >= 6:
            st["off"] = time.time() + 86400
            print(f"LOGO: {kind} logos switched off for a day (6 tries failed, last status {r.status_code})", flush=True)
        return None
    st["ok"] += 1
    if len(r.content) < 600000:
        store_set(f"logo:{kind}:{rid}", {"ct": ct, "b": base64.b64encode(r.content).decode()})
    else:
        print("LOGO: too big for Redis, kept on disk only:", kind, rid, len(r.content), flush=True)
    _LOGO_MEM[key] = (r.content, ct)
    try:
        os.makedirs(LOGO_DIR, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(r.content)
    except OSError:
        pass
    return _LOGO_MEM[key]


def _logo_response(kind, rid):
    got = logo_bytes(kind, rid) if 0 < rid < 10**10 else None
    if not got:
        raise HTTPException(404, "no logo")
    return Response(content=got[0], media_type=got[1],
                    headers={"Cache-Control": "public, max-age=2592000",
                             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


@app.get("/api/teamlogo/{tid}")
def api_team_logo(tid: int):
    return _logo_response("teams", tid)


@app.get("/api/leaguelogo/{lid}")
def api_league_logo(lid: int):
    return _logo_response("leagues", lid)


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
            "checked_no_pick": sum(1 for m in ms if (m.get("an") or {}).get("v") == ENGINE_V and not m.get("pick")),
            "sportapi_limit_day": _LIM["day"], "analysis_running": _AN["running"],
            "has_sportapi_key": bool(env("SPORTAPI_KEY")), "has_goalapi_key": bool(env("GOALAPI_KEY"))}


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


@app.get("/api/debug/logos")
def debug_logos(key: str = "", date: str = "", league_id: int = 0):
    """Why a country flag or competition logo is missing. Example:
    /api/debug/logos?key=ADMIN                      (country and logo fields of today's leagues)
    /api/debug/logos?key=ADMIN&league_id=68084      (also tries the logo address for that league)"""
    _admin(key)
    j = sa(f"/fixtures/date/{_valid_date(date) or utc_day()}", 900)
    seen = {}
    for x in (j.get("data") or []):
        if isinstance(x, dict) and x.get("league_id") not in seen and len(seen) < 25:
            seen[x.get("league_id")] = {
                "league_id": x.get("league_id"), "name": x.get("league_name"), "league_geo": x.get("league_geo"),
                "league_zone": x.get("league_zone"), "country_we_use": norm_sa(x)["country"],
                "flag_code": logos.geo_code(x.get("league_geo")) or logos.flag_code(norm_sa(x)["country"]),
                "logo_fields": {k: v for k, v in x.items() if "logo" in k and not k.startswith(("home", "away"))}}
    out = {"leagues": list(seen.values())}
    if league_id:
        tests = []
        for path in (f"/leagues/{league_id}", f"/leagues/{league_id}/logo", f"/leagues/{league_id}/image",
                     f"/leagues/{league_id}/icon", "/leagues"):
            try:
                r = http.get(SA_BASE + path, headers={"X-Api-Key": env("SPORTAPI_KEY")})
                tests.append({"path": path, "status": r.status_code, "type": r.headers.get("content-type"),
                              "bytes": len(r.content), "image": logos_sniff(r.content),
                              "start": r.text[:700] if "json" in (r.headers.get("content-type") or "") else None})
            except Exception as e:
                tests.append({"path": path, "error": f"{type(e).__name__}: {e}"})
        out["logo_address_tests"] = tests
    return out


def logos_sniff(b):
    return _sniff(b)


@app.get("/api/debug/pipeline")
def debug_pipeline(key: str = ""):
    """How many matches are at each stage, and why matches have no pick (last cycle plus the saved days)."""
    _admin(key)
    today = datetime.strptime(today_wat(), "%Y-%m-%d").date()
    states, by_src, codes, samples = {}, {}, {}, []
    for i in range(ANALYSE_DAYS):
        doc = store_get("day:" + (today + timedelta(days=i)).isoformat())
        for m in ((doc or {}).get("matches") or {}).values():
            if m.get("status") != "scheduled":
                continue
            an = m.get("an") or {}
            k = "pick" if m.get("pick") else (an.get("state") if an.get("v") == ENGINE_V else "not_checked_yet")
            states[k] = states.get(k, 0) + 1
            by_src[m.get("src", "?")] = by_src.get(m.get("src", "?"), 0) + 1
            if k in ("nodata", "nopick"):
                codes[an.get("code")] = codes.get(an.get("code"), 0) + 1
                if len(samples) < 15:
                    samples.append({"match": f"{m['home']} v {m['away']}", "league": m["league"], "state": k,
                                    "why": an.get("why")})
    return {"scheduled_by_state": states, "scheduled_by_source": by_src, "reasons": codes, "examples": samples,
            "last_cycle": store_get("pipeline:last"), "sportapi_calls_today": calls_today(),
            "daily_limit_setting": SPORTAPI_DAILY_LIMIT, "sportapi_limit_hit_today": _LIM["day"] == utc_day()}


@app.get("/api/debug/trace")
def debug_trace(key: str = "", home: str = "", away: str = "", date: str = ""):
    """Runs the whole stats check for one match and shows every step. Not saved.
    Example: /api/debug/trace?key=ADMIN&home=Al Gharafa&away=Al Nassr"""
    _admin(key)
    hs, as_ = engine.slugify(home), engine.slugify(away)
    today = datetime.strptime(today_wat(), "%Y-%m-%d").date()
    days = [_valid_date(date)] if _valid_date(date) else [(today + timedelta(days=i)).isoformat() for i in range(3)]
    for dd in days:
        doc = get_day(dd) or {"matches": {}}
        for m in doc["matches"].values():
            if hs in engine.slugify(m["home"]) and as_ in engine.slugify(m["away"]):
                trace = {}
                try:
                    state, code, why, pick = analyse_one(m, trace)
                except Limit:
                    return {"error": "sportapi.ai daily limit reached"}
                return {"match": f"{m['home']} v {m['away']}", "league": m["league"], "source": m.get("src"),
                        "ids": {"home": m.get("home_id"), "away": m.get("away_id"), "league": m.get("league_id")},
                        "fixture_slugs": {"home": m.get("home_slug"), "away": m.get("away_slug")},
                        "state": state, "code": code, "why": why,
                        "pick": None if not pick else {"label": pick["label"], "level": pick["level"]},
                        "trace": trace, "sportapi_calls_today": calls_today()}
    return {"error": "match not found in the saved days; check the names and the date"}


@app.get("/api/debug/redis")
def debug_redis(key: str = ""):
    """Is Redis really saving? Also how many logos are saved and how many were downloaded today."""
    _admin(key)
    out = {"persistent": PERSISTENT}
    if PERSISTENT:
        try:
            t = time.time()
            _redis("SET", "debug:ping", "ok", "EX", 60)
            out["ping"] = _redis("GET", "debug:ping")
            out["ms"] = round((time.time() - t) * 1000)
            _redis("SET", "debug:big", "x" * 300000, "EX", 60)
            out["can_save_300kb"] = len(_redis("GET", "debug:big") or "") == 300000
            cur, n = "0", 0
            for _ in range(60):
                res = _redis("SCAN", cur, "MATCH", "logo:*", "COUNT", 500)
                cur = str(res[0])
                n += len(res[1])
                if cur == "0":
                    break
            out["logos_saved_in_redis"] = n
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
    out["logo_downloads_today"] = int(store_get("logodl:" + utc_day()) or 0)
    out["logo_daily_max"] = LOGO_DAILY_MAX
    out["history_backfill_cursor"] = store_get("bf:cursor")
    out["sportapi_calls_today"] = calls_today()
    out["logo_status"] = _LOGO_STAT
    return out


@app.get("/api/debug/form")
def debug_form(key: str = "", home: str = "", away: str = "", date: str = ""):
    """Which competitions a match's two teams have in their results, split home and away.
    Example: /api/debug/form?key=ADMIN&home=Stuttgart&away=Lille"""
    _admin(key)
    hs, as_ = engine.slugify(home), engine.slugify(away)
    today = datetime.strptime(today_wat(), "%Y-%m-%d").date()
    days = [_valid_date(date)] if _valid_date(date) else [(today + timedelta(days=i)).isoformat() for i in range(-1, ANALYSE_DAYS)]
    for dd in days:
        doc = get_day(dd, refresh=False) or {"matches": {}}
        for m in doc["matches"].values():
            if hs in engine.slugify(m["home"]) and as_ in engine.slugify(m["away"]):
                table = standings_rows(m)
                out = {"match": f"{m['home']} v {m['away']}", "league": m["league"]}
                for side in ("home", "away"):
                    slug, res, tried = find_results(m, side, table)
                    saved = (store_get("th:" + (m.get(side + "_slug") or slug)) or []) if slug else []
                    rows = form_rows(merge_results(res, hist_as_results(saved)), slug, m[side], limit=200) if slug else []
                    comps = {}
                    for r in rows:
                        c = comps.setdefault(r["comp"], {"home": 0, "away": 0})
                        c["home" if r["home"] == m[side] else "away"] += 1
                    out[side] = {"team": m[side], "slug": slug, "rows_in_results": len(res), "saved_history_rows": len(saved),
                                 "finished_rows_used": len(rows), "by_competition": comps, "newest": rows[:5]}
                return out
    return {"error": "match not found in the saved days; check the names and the date"}


@app.middleware("http")
async def cache_logos(request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/logos/") and resp.status_code == 200:
        resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True))
