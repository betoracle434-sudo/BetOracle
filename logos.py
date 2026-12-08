"""Country flags, competition logos and club logos for BetOracle Board.

Flags: small images from flagcdn.com, chosen by ISO code (England, Scotland, Wales have their own).
Competition logos, in this order:
  1. a logo URL that the stats API sends with the fixture, if it sends one;
  2. the logo sportapi.ai serves for the competition, downloaded once through /api/leaguelogo/<league id>;
  3. a file you add yourself: static/logos/<slug>.png (the slug is sent to the page as "lslug" only when
     that file really exists, so the page never requests files that are not there);
  4. a clean badge with the competition's letters (UCL, PL, LL ...).
Club logos: sportapi.ai needs the API key to download a logo, so the browser cannot load it directly. The page
asks our own route /api/teamlogo/<team id>, which downloads the logo once with the key and keeps it. A club
only gets a logo link when the API says it has one (its logo field is not empty); otherwise the page shows a
badge with the club's initials instead of the name.
Official logos are trademarks, so this module never downloads or links to them from third-party sites.
"""
import os
import re

from engine import slugify

COUNTRY_ISO = {
    "afghanistan": "af", "albania": "al", "algeria": "dz", "andorra": "ad", "angola": "ao", "argentina": "ar",
    "armenia": "am", "australia": "au", "austria": "at", "azerbaijan": "az", "bahrain": "bh", "bangladesh": "bd",
    "belarus": "by", "belgium": "be", "benin": "bj", "bolivia": "bo", "bosnia and herzegovina": "ba",
    "bosnia & herzegovina": "ba", "botswana": "bw", "brazil": "br", "bulgaria": "bg", "burkina faso": "bf",
    "burundi": "bi", "cambodia": "kh", "cameroon": "cm", "canada": "ca", "cape verde": "cv", "chad": "td",
    "chile": "cl", "china": "cn", "colombia": "co", "congo": "cg", "dr congo": "cd", "congo dr": "cd",
    "costa rica": "cr", "croatia": "hr", "cuba": "cu", "cyprus": "cy", "czech republic": "cz", "czechia": "cz",
    "denmark": "dk", "dominican republic": "do", "ecuador": "ec", "egypt": "eg", "el salvador": "sv",
    "england": "gb-eng", "equatorial guinea": "gq", "eritrea": "er", "estonia": "ee", "ethiopia": "et",
    "faroe islands": "fo", "finland": "fi", "france": "fr", "gabon": "ga", "gambia": "gm", "georgia": "ge",
    "germany": "de", "ghana": "gh", "gibraltar": "gi", "greece": "gr", "guatemala": "gt", "guinea": "gn",
    "haiti": "ht", "honduras": "hn", "hong kong": "hk", "hungary": "hu", "iceland": "is", "india": "in",
    "indonesia": "id", "iran": "ir", "iraq": "iq", "ireland": "ie", "republic of ireland": "ie", "israel": "il",
    "italy": "it", "ivory coast": "ci", "cote d'ivoire": "ci", "jamaica": "jm", "japan": "jp", "jordan": "jo",
    "kazakhstan": "kz", "kenya": "ke", "kosovo": "xk", "kuwait": "kw", "kyrgyzstan": "kg", "latvia": "lv",
    "lebanon": "lb", "lesotho": "ls", "liberia": "lr", "libya": "ly", "liechtenstein": "li", "lithuania": "lt",
    "luxembourg": "lu", "madagascar": "mg", "malawi": "mw", "malaysia": "my", "mali": "ml", "malta": "mt",
    "mauritania": "mr", "mauritius": "mu", "mexico": "mx", "moldova": "md", "mongolia": "mn", "montenegro": "me",
    "morocco": "ma", "mozambique": "mz", "myanmar": "mm", "namibia": "na", "nepal": "np", "netherlands": "nl",
    "new zealand": "nz", "nicaragua": "ni", "niger": "ne", "nigeria": "ng", "north macedonia": "mk",
    "northern ireland": "gb-nir", "norway": "no", "oman": "om", "pakistan": "pk", "palestine": "ps",
    "panama": "pa", "paraguay": "py", "peru": "pe", "philippines": "ph", "poland": "pl", "portugal": "pt",
    "qatar": "qa", "romania": "ro", "russia": "ru", "rwanda": "rw", "san marino": "sm", "saudi arabia": "sa",
    "scotland": "gb-sct", "senegal": "sn", "serbia": "rs", "sierra leone": "sl", "singapore": "sg",
    "slovakia": "sk", "slovenia": "si", "somalia": "so", "south africa": "za", "south korea": "kr",
    "korea republic": "kr", "south sudan": "ss", "spain": "es", "sri lanka": "lk", "sudan": "sd",
    "suriname": "sr", "sweden": "se", "switzerland": "ch", "syria": "sy", "tajikistan": "tj", "tanzania": "tz",
    "thailand": "th", "togo": "tg", "trinidad and tobago": "tt", "tunisia": "tn", "turkey": "tr",
    "turkiye": "tr", "turkmenistan": "tm", "uganda": "ug", "ukraine": "ua", "united arab emirates": "ae",
    "uae": "ae", "united kingdom": "gb", "uruguay": "uy", "usa": "us", "united states": "us",
    "uzbekistan": "uz", "venezuela": "ve", "vietnam": "vn", "wales": "gb-wls", "yemen": "ye", "zambia": "zm",
    "zimbabwe": "zw", "europe": "eu",
}

# letters shown in the badge when there is no logo
ABBR = {
    "uefa-champions-league": "UCL", "uefa-europa-league": "UEL", "uefa-conference-league": "UECL",
    "afc-champions-league-elite": "ACL", "afc-champions-league-two": "ACL2", "caf-champions-league": "CAF",
    "caf-confederation-cup": "CCC", "copa-libertadores": "LIB", "copa-sudamericana": "SUD",
    "premier-league": "EPL", "championship": "EFL", "fa-cup": "FAC", "carabao-cup": "EFL",
    "la-liga": "LL", "bundesliga": "BL", "serie-a": "SA", "ligue-1": "L1", "eredivisie": "ERE",
    "primeira-liga": "PRI", "super-lig": "SL", "mls": "MLS", "liga-mx": "MX",
}
STOP = {"the", "of", "de", "fc", "sc"}

def geo_code(g):
    """The API's own country code (NL, NG, EU, GB-ENG, GB-SCT ...) as a flagcdn.com code, or ''."""
    g = str(g or "").strip()
    return g.lower() if re.fullmatch(r"[A-Za-z]{2}(-[A-Za-z]{2,3})?", g) else ""


def flag_code(country):
    """ISO code for flagcdn.com, or '' (international and continental competitions have no flag)."""
    n = re.sub(r"\s+", " ", slugify(country).replace("-", " ")).strip()
    words = n.split()
    for i in range(len(words), 0, -1):          # 'England Amateur' -> England
        iso = COUNTRY_ISO.get(" ".join(words[:i]))
        if iso:
            return iso
    return ""


def comp_slug(country, league):
    """A stable name for a competition, used for the logo file: static/logos/<slug>.png"""
    c, n = slugify(country), slugify(league)
    cont = c in ("europe", "world", "international", "uefa", "")
    if "afc-champions-league-elite" in n or ("afc" in n and "champions-league" in n and "two" not in n):
        return "afc-champions-league-elite"
    if "afc-champions-league-two" in n:
        return "afc-champions-league-two"
    if "caf-champions-league" in n or (c == "africa" and "champions-league" in n):
        return "caf-champions-league"
    if "caf-confederation" in n:
        return "caf-confederation-cup"
    if "libertadores" in n:
        return "copa-libertadores"
    if "sudamericana" in n:
        return "copa-sudamericana"
    if "conference-league" in n and cont:
        return "uefa-conference-league"
    if "europa-league" in n and cont:
        return "uefa-europa-league"
    if "champions-league" in n and (cont or n.startswith("uefa")):
        return "uefa-champions-league"
    big = {("england", "premier-league"): "premier-league", ("england", "championship"): "championship",
           ("england", "fa-cup"): "fa-cup", ("england", "league-cup"): "carabao-cup",
           ("england", "efl-cup"): "carabao-cup", ("england", "carabao-cup"): "carabao-cup",
           ("spain", "la-liga"): "la-liga", ("spain", "laliga"): "la-liga",
           ("germany", "bundesliga"): "bundesliga", ("italy", "serie-a"): "serie-a",
           ("france", "ligue-1"): "ligue-1", ("netherlands", "eredivisie"): "eredivisie",
           ("portugal", "primeira-liga"): "primeira-liga", ("usa", "mls"): "mls"}
    hit = big.get((c, n))
    if hit:
        return hit
    return (c + "-" + n).strip("-") or "unknown"


def abbr_for(slug, league):
    """Letters for the badge. Known competitions have fixed codes; others use the initials of the name."""
    if slug in ABBR:
        return ABBR[slug]
    raw = [w for w in re.findall(r"[A-Za-z0-9]+", league or "") if w.lower() not in STOP]
    if len(raw) == 1:
        w = raw[0]
        return w.upper() if (w.isupper() and len(w) <= 5) else w[:3].upper()
    return ("".join(w[0].upper() for w in raw)[:3]) or (league or "?")[:2].upper()


def team_logo(team_id, f):
    """Link the page uses for a club logo, or '' when the club has none (the page then shows initials)."""
    if not f:
        return ""
    f = str(f).strip()
    if f.startswith("http://") or f.startswith("https://"):
        return f
    try:
        return "/api/teamlogo/%d" % int(team_id)
    except (TypeError, ValueError):
        return ""


def league_logo(league_id):
    """Link for a competition logo downloaded through our own route, or ''."""
    try:
        return "/api/leaguelogo/%d" % int(league_id)
    except (TypeError, ValueError):
        return ""


def team_abbr(name):
    """Up to three initials of a club name, for the badge."""
    words = [w for w in re.findall(r"[A-Za-z0-9]+", name or "") if w.lower() not in STOP]
    return ("".join(w[0] for w in words)[:3] or (name or "?")[:2]).upper()


_AVAILABLE = {"set": None}


def available(static_dir):
    """Slugs that have a file in static/logos (read once at startup)."""
    if _AVAILABLE["set"] is None:
        d = os.path.join(static_dir, "logos")
        try:
            _AVAILABLE["set"] = {f[:-4] for f in os.listdir(d) if f.lower().endswith(".png")}
        except OSError:
            _AVAILABLE["set"] = set()
    return _AVAILABLE["set"]


def meta(m, static_dir):
    slug = comp_slug(m.get("country", ""), m.get("league", ""))
    cc = geo_code(m.get("geo")) or flag_code(m.get("country", ""))
    if cc == "eu":
        cc = ""            # the EU flag is not shown: European competitions show their own logo in the badge
    return {"cc": cc, "abbr": abbr_for(slug, m.get("league", "")),
            "lslug": slug if slug in available(static_dir) else "", "logo": m.get("logo") or "",
            "home_logo_url": team_logo(m.get("home_id"), m.get("home_logo")),
            "away_logo_url": team_logo(m.get("away_id"), m.get("away_logo")),
            "home_abbr": team_abbr(m.get("home_team") or m.get("home")),
            "away_abbr": team_abbr(m.get("away_team") or m.get("away"))}
