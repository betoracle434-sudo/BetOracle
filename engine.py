"""BetOracle Board: prediction rules.

Every pick comes from the last 10 finished matches of each team plus their head-to-head (H2H).
No odds are used, so this works without SportyBet. Markets that need odds, half-time scores or
goal minutes (1UP, 2UP, win either half) are NOT used, because the board must be able to mark
every pick Won or Lost from the final score alone.

Every match with enough team data gets a pick:
  1. normal thresholds + the Over 1.5 check        -> Strong / Good
  2. normal thresholds, Over 1.5 check not needed   -> Strong / Good
  3. relaxed thresholds                             -> Risky
  4. nothing passes: the closest market             -> Risky (low confidence)
A team with fewer than THIN_N finished matches can only get a Risky pick.
"""
import re
import unicodedata

FORM_N = 10      # last N finished matches per team
MIN_FORM = 3     # need at least this many matches of data for each team
THIN_N = 5       # fewer matches than this: the pick is always Risky
MIN_H2H = 3      # need at least this many finished meetings to use H2H
H2H_WEIGHT = 0.2 # how much H2H counts in each market score (stats count the rest)
FIN = ("FT", "AET", "PENS", "AOT")   # finished statuses used by sportapi.ai team results

KEYS = ["gg", "over25", "over15", "under35", "win_home", "win_away",
        "dc_1x", "dc_x2", "dc_12", "ts_home", "ts_away"]


def slugify(name):
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def label(key, home, away):
    return {
        "gg": "GG (both teams to score)",
        "over25": "Over 2.5 goals",
        "over15": "Over 1.5 goals",
        "under35": "Under 3.5 goals",
        "win_home": f"{home} to win",
        "win_away": f"{away} to win",
        "dc_1x": f"{home} or draw",
        "dc_x2": f"{away} or draw",
        "dc_12": "Home or away (no draw)",
        "ts_home": f"{home} to score",
        "ts_away": f"{away} to score",
    }[key]


# ---------------------------------------------------------------------------
# TEAM FORM
# ---------------------------------------------------------------------------
def form_from_results(results, slug, name):
    """results = the 'results' list of sportapi.ai /teams/slug/{slug}. Returns the form dict or None."""
    fin = [m for m in results
           if m.get("status") in FIN and m.get("home_score") is not None and m.get("away_score") is not None]
    fin.sort(key=lambda m: m.get("date", ""), reverse=True)

    rows = []
    for m in fin[:FORM_N]:
        home = m.get("home_slug") == slug or m.get("home_team") == name or slugify(m.get("home_team")) == slug
        away = m.get("away_slug") == slug or m.get("away_team") == name or slugify(m.get("away_team")) == slug
        if not (home or away):
            continue
        gf, ga = (m["home_score"], m["away_score"]) if home else (m["away_score"], m["home_score"])
        rows.append((gf, ga, "H" if home else "A"))

    n = len(rows)
    if n < MIN_FORM:
        return None

    sc = sum(1 for gf, ga, _ in rows if gf > 0)
    co = sum(1 for gf, ga, _ in rows if ga > 0)
    bt = sum(1 for gf, ga, _ in rows if gf > 0 and ga > 0)
    o15 = sum(1 for gf, ga, _ in rows if gf + ga >= 2)
    o25 = sum(1 for gf, ga, _ in rows if gf + ga >= 3)
    o35 = sum(1 for gf, ga, _ in rows if gf + ga >= 4)

    def wdl(sub):
        w = sum(1 for gf, ga, _ in sub if gf > ga)
        d = sum(1 for gf, ga, _ in sub if gf == ga)
        return {"n": len(sub), "w": w, "d": d, "l": len(sub) - w - d}

    return {
        "n": n, "sc": sc, "co": co, "bt": bt, "o15c": o15, "o25c": o25,
        "scored": sc / n, "conceded": co / n, "btts": bt / n,
        "o15": o15 / n, "o25": o25 / n, "o35c": o35, "o35": o35 / n,
        "all": wdl(rows),
        "H": wdl([r for r in rows if r[2] == "H"]),
        "A": wdl([r for r in rows if r[2] == "A"]),
    }


def venue_record(form, venue):
    """Wins/draws/losses at home (H) or away (A); falls back to all matches if fewer than 3."""
    r = form[venue]
    return (r, True) if r["n"] >= 3 else (form["all"], False)


def o15_ok(h, a, loose=False):
    """Over 1.5 check."""
    r = 0.1 if loose else 0.0
    return min(h["o15"], a["o15"]) >= 0.6 - r and (h["o15"] + a["o15"]) / 2 >= 0.75 - r


# ---------------------------------------------------------------------------
# HEAD TO HEAD
# ---------------------------------------------------------------------------
def h2h_from_rows(rows, home, away):
    """rows = the 'data' list of sportapi.ai /fixtures/h2h. Results are seen from the point of view of the
    home team and away team of the match being predicted. Returns a dict, or None if fewer than MIN_H2H meetings."""
    hs, as_ = slugify(home), slugify(away)
    got = []
    for r in rows or []:
        if r.get("status") not in FIN or r.get("home_score") is None or r.get("away_score") is None:
            continue
        rh, ra = slugify(r.get("home_team")), slugify(r.get("away_team"))
        try:
            a, b = int(r["home_score"]), int(r["away_score"])
        except Exception:
            continue
        if rh == hs and ra == as_:
            gh, ga = a, b
        elif rh == as_ and ra == hs:
            gh, ga = b, a
        else:
            continue
        got.append((str(r.get("date", "")), gh, ga))
    got.sort(key=lambda t: t[0], reverse=True)
    got = got[:FORM_N]
    n = len(got)
    if n < MIN_H2H:
        return None
    hw = sum(1 for _, gh, ga in got if gh > ga)
    aw = sum(1 for _, gh, ga in got if ga > gh)
    return {
        "n": n, "hw": hw, "aw": aw, "d": n - hw - aw,
        "btts": sum(1 for _, gh, ga in got if gh > 0 and ga > 0) / n,
        "o15": sum(1 for _, gh, ga in got if gh + ga >= 2) / n,
        "o25": sum(1 for _, gh, ga in got if gh + ga >= 3) / n,
        "o35": sum(1 for _, gh, ga in got if gh + ga >= 4) / n,
        "hsc": sum(1 for _, gh, ga in got if gh > 0) / n,
        "asc": sum(1 for _, gh, ga in got if ga > 0) / n,
        "avg": sum(gh + ga for _, gh, ga in got) / n,
    }


def h2h_score(key, x):
    """How well the head-to-head supports a market (0 to 1)."""
    n = x["n"]
    return {
        "gg": x["btts"],
        "over25": x["o25"],
        "over15": x["o15"],
        "under35": 1 - x["o35"],
        "dc_12": 1 - x["d"] / n,
        "win_home": x["hw"] / n,
        "win_away": x["aw"] / n,
        "dc_1x": (x["hw"] + x["d"]) / n,
        "dc_x2": (x["aw"] + x["d"]) / n,
        "ts_home": x["hsc"],
        "ts_away": x["asc"],
    }[key]


def h2h_text(home, away, x):
    return (f" Head-to-head (last {x['n']} meetings): {home} won {x['hw']}, {x['d']} drawn, "
            f"{away} won {x['aw']}, {x['avg']:.1f} goals per game.")


# ---------------------------------------------------------------------------
# SCORING
# ---------------------------------------------------------------------------
def score_market(key, h, a, loose=False, x=None):
    r = 0.1 if loose else 0.0

    if key == "gg":
        est = ((h["scored"] + a["conceded"]) / 2) * ((a["scored"] + h["conceded"]) / 2)
        score = 0.5 * est + 0.5 * ((h["btts"] + a["btts"]) / 2)
        thr = 0.55 - r
        ok = min(h["btts"], a["btts"]) >= 0.5 - r
    elif key == "over25":
        score = (h["o25"] + a["o25"]) / 2
        thr = 0.60 - r
        ok = min(h["o25"], a["o25"]) >= 0.5 - r
    elif key == "over15":
        score = (h["o15"] + a["o15"]) / 2
        thr = 0.80 - r
        ok = min(h["o15"], a["o15"]) >= 0.7 - r
    elif key == "dc_12":
        dh = h["all"]["d"] / max(h["all"]["n"], 1)
        da = a["all"]["d"] / max(a["all"]["n"], 1)
        score = 1 - (dh + da) / 2
        thr = 0.75 - r
        ok = max(dh, da) <= 0.35 + r
    elif key == "under35":
        score = 1 - (h["o35"] + a["o35"]) / 2
        thr = 0.75 - r
        ok = max(h["o35"], a["o35"]) <= 0.35 + r
    elif key == "ts_home":
        score = (h["scored"] + a["conceded"]) / 2
        thr = 0.85 - r
        ok = h["scored"] >= 0.8 - r and a["conceded"] >= 0.6 - r
    elif key == "ts_away":
        score = (a["scored"] + h["conceded"]) / 2
        thr = 0.85 - r
        ok = a["scored"] >= 0.8 - r and h["conceded"] >= 0.6 - r
    else:
        hr, _ = venue_record(h, "H")
        ar, _ = venue_record(a, "A")
        hn, an = max(hr["n"], 1), max(ar["n"], 1)

        if key == "win_home":
            score = 0.5 * hr["w"] / hn + 0.5 * ar["l"] / an
            thr = 0.60 - r
            ok = hr["w"] / hn >= 0.5 - r
        elif key == "win_away":
            score = 0.5 * ar["w"] / an + 0.5 * hr["l"] / hn
            thr = 0.60 - r
            ok = ar["w"] / an >= 0.5 - r
        elif key == "dc_1x":
            score = 0.5 * (hr["w"] + hr["d"]) / hn + 0.5 * (ar["d"] + ar["l"]) / an
            thr = 0.80 - r
            ok = (hr["w"] + hr["d"]) / hn >= 0.7 - r
        else:  # dc_x2
            score = 0.5 * (ar["w"] + ar["d"]) / an + 0.5 * (hr["d"] + hr["l"]) / hn
            thr = 0.80 - r
            ok = (ar["w"] + ar["d"]) / an >= 0.7 - r

    if x:   # head-to-head counts for a part of the score
        score = (1 - H2H_WEIGHT) * score + H2H_WEIGHT * h2h_score(key, x)

    return {"score": score, "margin": score - thr, "strong": ok and score >= thr}


def reason_text(key, home, away, h, a):
    nh, na = h["n"], a["n"]

    if key == "gg":
        return (f"{home} scored in {h['sc']}/{nh} and conceded in {h['co']}/{nh} with BTTS in "
                f"{h['bt']}/{nh}; {away} scored in {a['sc']}/{na} and conceded in {a['co']}/{na} "
                f"with BTTS in {a['bt']}/{na}. Both sides score and concede regularly, which supports GG.")
    if key == "over25":
        return (f"{home} had 3+ goals in {h['o25c']}/{nh} of their last matches and {away} in "
                f"{a['o25c']}/{na}. Both teams are involved in high-scoring games, which supports Over 2.5.")
    if key == "over15":
        return (f"{home} had 2+ goals in {h['o15c']}/{nh} of their last matches and {away} in "
                f"{a['o15c']}/{na}. Both teams regularly play games with at least two goals, which supports Over 1.5.")
    if key == "under35":
        return (f"{home} had 4+ goals in {h['o35c']}/{nh} of their last matches and {away} in "
                f"{a['o35c']}/{na}. Neither side plays very open games, which supports Under 3.5.")
    if key == "ts_home":
        return (f"{home} scored in {h['sc']}/{nh} of their last matches and {away} conceded in "
                f"{a['co']}/{na}, which supports {home} to score.")
    if key == "ts_away":
        return (f"{away} scored in {a['sc']}/{na} of their last matches and {home} conceded in "
                f"{h['co']}/{nh}, which supports {away} to score.")

    hr, hv = venue_record(h, "H")
    ar, av = venue_record(a, "A")
    hw = "home games" if hv else "games"
    aw = "away games" if av else "games"

    if key == "dc_12":
        return (f"Draws are rare for both sides ({home} {h['all']['d']}/{h['all']['n']}, "
                f"{away} {a['all']['d']}/{a['all']['n']} of their recent matches), which supports Home or Away.")
    if key == "win_home":
        return (f"{home} won {hr['w']}/{hr['n']} of their last {hw} (D{hr['d']} L{hr['l']}), while {away} "
                f"lost {ar['l']}/{ar['n']} of their last {aw}. A strong host against a vulnerable visitor.")
    if key == "win_away":
        return (f"{away} won {ar['w']}/{ar['n']} of their last {aw} (D{ar['d']} L{ar['l']}), while {home} "
                f"lost {hr['l']}/{hr['n']} of their last {hw}. A strong visitor against a weak host.")
    if key == "dc_1x":
        return (f"{home} did not lose {hr['w'] + hr['d']}/{hr['n']} of their last {hw}, and {away} "
                f"failed to win {ar['d'] + ar['l']}/{ar['n']} of their last {aw}. That supports {home} or a draw.")
    return (f"{away} did not lose {ar['w'] + ar['d']}/{ar['n']} of their last {aw}, and {home} "
            f"failed to win {hr['d'] + hr['l']}/{hr['n']} of their last {hw}. That supports {away} or a draw.")


def _note(key, home, away, h, a):
    if key == "over15":
        return ""
    return (f" Over 1.5 check passed: {home} {h['o15c']}/{h['n']}, "
            f"{away} {a['o15c']}/{a['n']} games with 2+ goals.")


# ---------------------------------------------------------------------------
# PICKING AND SETTLING
# ---------------------------------------------------------------------------
def candidates(h, a, x=None, loose=False, gate=True):
    """Markets that pass their checks, best first. gate=True also needs the Over 1.5 check."""
    if gate and not o15_ok(h, a, loose):
        return []
    out = []
    for k in KEYS:
        r = score_market(k, h, a, loose, x)
        if r["strong"]:
            out.append({"key": k, **r})
    out.sort(key=lambda c: -c["margin"])
    return out


def make_pick(home, away, h, a, x=None):
    """Best pick for a match (plus up to 3 others), always. Needs team form for both teams (h and a);
    x is the head-to-head dict or None. Level: strong / good / risky."""
    stages = [
        (False, True, False),    # normal thresholds, Over 1.5 check passed
        (False, False, False),   # normal thresholds, Over 1.5 check not needed
        (True, False, True),     # relaxed thresholds: risky
    ]
    cands, gate_passed, risky, forced = [], False, False, False
    for loose, gate, rk in stages:
        cands = candidates(h, a, x, loose, gate)
        if cands:
            gate_passed, risky = gate, rk
            break
    if not cands:
        forced, risky = True, True
        allm = [{"key": k, **score_market(k, h, a, False, x)} for k in KEYS]
        allm.sort(key=lambda c: -c["margin"])
        cands = allm[:4]

    thin = min(h["n"], a["n"])
    is_thin = thin < THIN_N

    def pack(c):
        level = "risky" if (risky or is_thin) else ("strong" if c["margin"] >= 0.12 else "good")
        reason = reason_text(c["key"], home, away, h, a)
        if gate_passed:
            reason += _note(c["key"], home, away, h, a)
        elif not forced:
            reason += " The Over 1.5 check was not met, so this pick rests on the other stats and the head-to-head."
        if forced:
            reason += " No market met its normal threshold, so this is the closest lean. Low confidence."
        if x:
            reason += h2h_text(home, away, x)
        if is_thin:
            reason += f" One team has only {thin} recent matches of data."
        return {"key": c["key"], "label": label(c["key"], home, away), "level": level,
                "reason": reason, "result": None}

    best = pack(cands[0])
    best["others"] = [pack(c) for c in cands[1:4]]
    return best


def settle(key, hs, as_):
    """Won or lost, from the final score only."""
    t = hs + as_
    ok = {
        "gg": hs > 0 and as_ > 0,
        "over25": t >= 3,
        "over15": t >= 2,
        "under35": t <= 3,
        "win_home": hs > as_,
        "win_away": as_ > hs,
        "dc_1x": hs >= as_,
        "dc_x2": as_ >= hs,
        "dc_12": hs != as_,
        "ts_home": hs > 0,
        "ts_away": as_ > 0,
    }[key]
    return "won" if ok else "lost"


# ---------------------------------------------------------------------------
# DIAGNOSTICS (used by the debug pages and the logs)
# ---------------------------------------------------------------------------
def results_debug(results, slug, name):
    """What a team's results list really contains: how many rows, how many are finished with a score,
    how many of those belong to this team, and the status words seen."""
    statuses = sorted({str(m.get("status")) for m in results})
    fin = [m for m in results
           if m.get("status") in FIN and m.get("home_score") is not None and m.get("away_score") is not None]
    usable = 0
    for m in fin:
        if (m.get("home_slug") == slug or m.get("home_team") == name or slugify(m.get("home_team")) == slug
                or m.get("away_slug") == slug or m.get("away_team") == name or slugify(m.get("away_team")) == slug):
            usable += 1
    return {"results": len(results), "finished": len(fin), "usable": usable, "statuses": statuses[:6]}


def market_table(h, a, x=None):
    """Every market with its score and margin under the normal and the relaxed check (for the trace page)."""
    rows = []
    for k in KEYS:
        s, l = score_market(k, h, a, False, x), score_market(k, h, a, True, x)
        rows.append({"key": k, "score": round(s["score"], 3), "margin": round(s["margin"], 3), "pass": s["strong"],
                     "relaxed_pass": l["strong"]})
    return {"over15_gate": o15_ok(h, a, False), "over15_gate_relaxed": o15_ok(h, a, True),
            "h2h_used": bool(x), "markets": rows}


def explain_no_pick(home, away, h, a):
    """Kept for the logs. make_pick now always returns a pick when both teams have enough data."""
    if not o15_ok(h, a, True):
        return "over15_failed", (f"Over 1.5 check failed: {home} {h['o15c']}/{h['n']}, "
                                 f"{away} {a['o15c']}/{a['n']} games with 2+ goals")
    return "no_market_passed", "the Over 1.5 check passed, but no market met its threshold"
