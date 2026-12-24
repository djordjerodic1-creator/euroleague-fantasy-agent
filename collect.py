"""EuroLeague Fantasy evidence collector.

Pulls raw data from basketballstats.eu and writes a compact, analyst-ready digest
(data/<date>/digest.md + digest.json). It does NOT make the decisions: the daily
agent reads the digest together with PLAYBOOK.md and does the actual thinking.

Usage:  python collect.py            (uses my_team.json next to this file)
"""
from __future__ import annotations

import datetime as dt
import difflib
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = "https://basketballstats.eu"
UA = "Mozilla/5.0 (fantasy-research-script)"
TODAY = dt.date.today()
from paths import TEAM, data_dir, load_team, team_file
OUT = data_dir(TODAY.isoformat())
CACHE = ROOT / "data" / "players_cache.json"

TEAMS = {
    "ASV": ("ASVEL", "LNB Élite (France)"), "BAR": ("Barcelona", "Liga ACB (Spain)"),
    "BAS": ("Baskonia", "Liga ACB (Spain)"), "BES": ("Besiktas", "BSL (Turkey)"),
    "DUB": ("Dubai Basketball", "ABA League"), "HTA": ("Hapoel Tel Aviv", "Winner League (Israel)"),
    "IST": ("Anadolu Efes", "BSL (Turkey)"), "MAD": ("Real Madrid", "Liga ACB (Spain)"),
    "MIL": ("Olimpia Milano", "LBA (Italy)"), "MUN": ("Bayern Munich", "BBL (Germany)"),
    "OLY": ("Olympiacos", "GBL (Greece)"), "PAM": ("Valencia Basket", "Liga ACB (Spain)"),
    "PAN": ("Panathinaikos", "GBL (Greece)"), "PAR": ("Partizan", "ABA League"),
    "PRS": ("Paris Basketball", "LNB Élite (France)"), "RED": ("Crvena Zvezda", "ABA League"),
    "TEL": ("Maccabi Tel Aviv", "Winner League (Israel)"), "ULK": ("Fenerbahce", "BSL (Turkey)"),
    "VIR": ("Virtus Bologna", "LBA (Italy)"), "ZAL": ("Zalgiris", "LKL (Lithuania)"),
}
NAME2CODE = {v[0].lower(): k for k, v in TEAMS.items()}
ROSTER = {"Guard": 4, "Forward": 4, "Center": 2}
MAX_PER_TEAM, CAP = 6, 100.0
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec"], 1)}


# ---------------------------------------------------------------- fetching
def get(path: str, delay: float = 0.4) -> str:
    url = path if path.startswith("http") else BASE + path
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception as e:  # keep going; a missing page should not kill the run
        print(f"  ! {url}: {e}", file=sys.stderr)
        body = ""
    time.sleep(delay)
    return body


def text_of(page: str) -> str:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return html.unescape(re.sub(r"\s+", " ", t)).strip()


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", "", s).strip()


def num(s):
    try:
        return float(str(s).replace("+", "").replace("%", ""))
    except ValueError:
        return None


# ---------------------------------------------------------------- parsers
def parse_calendar(txt: str):
    rounds = {}
    for m in re.finditer(r"Round (\d+)(?: · next)? (\d+) (\w+) – (\d+) (\w+) (\d) ((?:Double week )?)"
                         r"(♾ Unlimited trades \(([^)]*)\)|4 trades)", txt):
        r = int(m.group(1))
        def d(day, mon):
            mo = MONTHS.get(mon[:4] if mon.startswith("Sept") else mon[:3], 0)
            return dt.date(2026 if mo >= 8 else 2027, mo, int(day)) if mo else None
        rounds[r] = {"start": d(m.group(2), m.group(3)), "end": d(m.group(4), m.group(5)),
                     "double_week": bool(m.group(7)), "unlimited_before": bool(m.group(9)),
                     "unlimited_window": m.group(9)}
    return rounds


def parse_prices(page: str):
    """'All players' table: every player incl. teams already done this round."""
    i = page.find("<h2>All players")
    out = {}
    if i < 0:
        return out
    seg = page[i:page.find("</table>", i)]
    # columns by header name (the site dropped "Owned" in Nov 2026, which shifted every index)
    heads = [text_of(h).strip().lower() for h in re.findall(r"<th(?:\s[^>]*)?>(.*?)(?=<th|</tr>)", seg, flags=re.S)]
    idx = {h: j for j, h in enumerate(heads)}
    if "price" not in idx:
        idx = {"player": 0, "price": 1, "since start": 2, "owned": 3, "pir ≥ price": 4, "proj. change": 5}
    for row in re.findall(r"<tr>(.*?)</tr>", seg, flags=re.S):
        m = re.search(r'href="/en/player/([^/]+)/">([^<]+)</a>\s*<small>([^<]+)</small>', row)
        if not m:
            continue
        cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
        team, pos = [x.strip() for x in m.group(3).split("·")]

        def col(name, conv=num):
            j = idx.get(name)
            return conv(cells[j]) if j is not None and j < len(cells) else None
        out[m.group(1)] = {
            "slug": m.group(1), "name": html.unescape(m.group(2)), "team_name": team,
            "t": NAME2CODE.get(team.lower()), "pos": {"G": "Guard", "F": "Forward", "C": "Center"}.get(pos, pos),
            "price": col("price"), "since_start": col("since start"), "owned": col("owned"),
            "pir_ge_price": col("pir ≥ price", lambda x: x),
            "proj_price_change": col("proj. change"),
        }
    return out


def parse_coach_prices(page: str):
    """'Coaches' table on the prices page: official coach prices by club code."""
    i = page.find("<h2>Coaches")
    out = {}
    if i < 0:
        return out
    seg = page[i:page.find("</table>", i)]
    for row in re.findall(r"<tr>(.*?)</tr>", seg, flags=re.S):
        cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
        if len(cells) >= 2 and NAME2CODE.get(cells[0].lower()) and num(cells[1]) is not None:
            out[NAME2CODE[cells[0].lower()]] = num(cells[1])
    return out


def parse_game(r):
    """One row of the site's game log (index layout taken from the site's own renderer)."""
    return {"rd": r[0], "date": r[1], "opp": r[2], "home": bool(r[3]),
            "res": f"{'W' if r[4] > r[5] else 'L'} {r[4]}-{r[5]}", "start": bool(r[6]),
            "min": round(r[7] / 60, 1), "pts": r[8], "reb": r[15] + r[16], "ast": r[17],
            "stl": r[18], "to": r[19], "blk": r[20], "pm": r[24], "pir": r[25]}


def parse_schedule(page: str):
    """Full season schedule from /en/schedule/: results for played games, win % and projection for the rest."""
    games = []
    for rd, body in re.findall(r'<details class="schr" id="r(\d+)".*?>(.*?)</details>', page, flags=re.S):
        for g in re.findall(r'<div class="tdg"[^>]*>(.*?)</div></div>(?=<div class="tdg"|$)', body, flags=re.S):
            t = re.search(r'<div class="tdt">([\d:]+)<small>([^<]+)</small>', g)
            n = re.search(r'<a href="/en/game/[^"]+">([^<]+?) – ([^<]+?)</a>', g)
            if not (t and n):
                continue
            fin = re.search(r'class="tdfin">(\d+)-(\d+)<', g)
            pw = re.search(r'<b>(\d+)%</b> – <b>(\d+)%</b>', g)
            pj = re.search(r'projected (\d+)-(\d+)', g)
            tv = re.search(r'class="tvch">📺 ([^<]+)<', g)
            games.append({"rd": int(rd), "day": html.unescape(t.group(2)).strip(), "time": t.group(1),
                          "h": NAME2CODE.get(html.unescape(n.group(1)).strip().lower()),
                          "a": NAME2CODE.get(html.unescape(n.group(2)).strip().lower()),
                          "res": [int(fin.group(1)), int(fin.group(2))] if fin else None,
                          "pw": int(pw.group(1)) / 100 if pw else None,
                          "proj": [int(pj.group(1)), int(pj.group(2))] if pj else None,
                          "tv": tv.group(1).strip() if tv else None})
    return sorted(games, key=lambda g: g["rd"])


def parse_round_log(page: str):
    txt = text_of(page)
    return [(int(r), int(p), float(m)) for r, p, m in re.findall(r"Round (\d+): (-?\d+) PIR, ([\d.]+)'", txt)]


def parse_preview(page: str):
    txt = text_of(page)
    a = txt.find("Preview ")
    b = txt.find("Scenario simulator")
    core = txt[a:b if b > a else a + 1500]
    km = txt.find("Key matchups")
    extra = txt[km:km + 900] if km > 0 else ""
    fav = re.search(r"Favourite: (.+?), with a (\d+)% chance", txt)
    hc = re.search(r"Coaches: (.+?) [–-] (.+?) Players to watch", txt)
    teams = re.search(r"Preview (.+?) vs (.+?): ", txt)
    when = re.search(r"tips off \w+ (\d+) (\w+) at ([\d:]+)", txt)
    score = re.search(r"projects (\d+)-(\d+)", txt)
    w = txt.find("Projected PIR", txt.find("Players to watch", txt.find("Coaches:")))
    proj = {n.strip(): float(v) for n, v in
            re.findall(r"([A-Z][\w'.\- ]+?) (-?\d+\.\d) PIR", txt[w + 14:w + 900])} if w > 0 else {}
    return {"summary": core[:1400], "key_matchups": extra,
            "favourite": fav.group(1) if fav else None, "fav_pct": int(fav.group(2)) if fav else None,
            "home": NAME2CODE.get(teams.group(1).lower()) if teams else None,
            "away": NAME2CODE.get(teams.group(2).lower()) if teams else None,
            "fav_code": NAME2CODE.get(fav.group(1).lower()) if fav else None,
            "date": f"{when.group(1)} {when.group(2)[:3]}" if when else None, "time": when.group(3) if when else None,
            "score": [int(score.group(1)), int(score.group(2))] if score else None, "player_proj": proj,
            "coaches": [hc.group(1).strip(), hc.group(2).strip()] if hc else None}


# ---------------------------------------------------------------- helpers
def match_player(name, pool):
    key = norm(name)
    by = {}
    for p in pool.values():
        by.setdefault(norm(p["name"]), p)
        if p.get("n"):  # "VEZENKOV, SASHA"
            last, _, first = p["n"].partition(",")
            by.setdefault(norm(f"{first} {last}"), p)
    if key in by:
        return by[key]
    hit = difflib.get_close_matches(key, list(by), n=1, cutoff=0.72)
    if hit:
        return by[hit[0]]
    # last-name only
    cands = [p for k, p in by.items() if k.split()[-1:] == key.split()[-1:]]
    return cands[0] if len(cands) == 1 else None


def round_proj(p, r):
    for e in (p.get("nx") or []) + (p.get("nxe") or []):
        if e[0] == r:
            return {"round": r, "opp": e[1], "home": bool(e[2]), "proj": e[3], "difficulty": e[4], "b2b": bool(e[5])}
    return None


def status_factor(s):
    return {"injured": 0.0, "out": 0.0, "rest": 0.0, "doubtful": 0.5}.get(s, 1.0)


def window_score(p, rounds):
    s, w = 0.0, 1.0
    for r in rounds:
        rp = round_proj(p, r)
        if rp:
            s += w * rp["proj"]
        w *= 0.7
    return round(s * status_factor(p.get("status")) if rounds and rounds[0] else s, 2)


# ---------------------------------------------------------------- main
def _fs_value(v):
    """Decode one Firestore REST value."""
    if "stringValue" in v:
        return v["stringValue"]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "timestampValue" in v:
        return v["timestampValue"]
    if "arrayValue" in v:
        return [_fs_value(x) for x in v["arrayValue"].get("values", [])]
    if "nullValue" in v:
        return None
    return None


def sync_page_team():
    """If the owner saved a team on the report page (Firebase), copy it into my_team.json.
    Only when it changed since the last sync, so Variation A auto-apply still works when the user didn't touch it."""
    cfg_f = ROOT / "firebase-web.json"
    if TEAM or not cfg_f.exists():  # the page sync is for the main team only
        return
    cfg = json.loads(cfg_f.read_text(encoding="utf-8"))
    pid, uid = (cfg.get("config") or {}).get("projectId"), cfg.get("owner_uid")
    if not (pid and uid):
        return
    url = f"https://firestore.googleapis.com/v1/projects/{pid}/databases/(default)/documents/teams/{uid}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "elf-analyst"}), timeout=20) as r:
            docj = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"Page team: none saved yet (HTTP {e.code})" if e.code == 404 else f"! page team fetch failed: HTTP {e.code}")
        return
    except Exception as e:
        print(f"! page team fetch failed ({e}); is firestore.googleapis.com allowed in this environment?")
        return
    d = {k: _fs_value(v) for k, v in (docj.get("fields") or {}).items()}
    upd = d.get("updated") or docj.get("updateTime")
    tf = team_file()
    team = json.loads(tf.read_text(encoding="utf-8"))
    tr = team.setdefault("tracking", {})
    if tr.get("page_updated") == upd:
        print("Page team: unchanged since last sync")
        return
    team.update({
        "players": d["players"], "captain": d["captain"],
        "lineup": {"starters": d["starters"], "sixth": d["sixth"], "bench": d["bench"]},
        "coach": TEAMS.get(d["coach"], (d["coach"],))[0], "bank": d["bank"], "bank_known": True,
        "target_points": d.get("target", team.get("target_points", 200)),
    })
    tr.update({"source": "page (user)", "updated": str(upd)[:10], "page_updated": upd})
    tf.write_text(json.dumps(team, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Page team: applied the team saved on the page at {upd}")


ODDS_ALIASES = {"olympiacos": "OLY", "panathinaikos": "PAN", "real madrid": "MAD", "barcelona": "BAR", "fc barcelona": "BAR",
                "fenerbahce": "ULK", "anadolu efes": "IST", "efes": "IST", "zalgiris": "ZAL", "bayern": "MUN",
                "maccabi": "TEL", "hapoel": "HTA", "crvena": "RED", "zvezda": "RED", "red star": "RED", "partizan": "PAR",
                "paris": "PRS", "asvel": "ASV", "villeurbanne": "ASV", "virtus": "VIR", "bologna": "VIR", "milano": "MIL",
                "milan": "MIL", "olimpia": "MIL", "baskonia": "BAS", "vitoria": "BAS", "valencia": "PAM", "dubai": "DUB",
                "besiktas": "BES"}


def _odds_code(name):
    n = norm(name)
    for k, c in ODDS_ALIASES.items():
        if k in n:
            return c
    return None


def add_market_lines(schedule):
    """Bookmaker spread and total for upcoming games (The Odds API), if ODDS_API_KEY is set. Adds g['mkt']."""
    import os
    import statistics
    key = os.environ.get("ODDS_API_KEY")
    if not key:
        return "no ODDS_API_KEY"
    url = ("https://api.the-odds-api.com/v4/sports/basketball_euroleague/odds?regions=eu,uk&markets=spreads,totals"
           f"&oddsFormat=decimal&apiKey={key}")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "elf-analyst"}), timeout=25) as r:
            events = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return f"odds fetch failed: {e}"
    n = 0
    for ev in events:
        h, a = _odds_code(ev.get("home_team", "")), _odds_code(ev.get("away_team", ""))
        if not (h and a):
            continue
        spreads, totals = [], []
        for bk in ev.get("bookmakers", []):
            for mk in bk.get("markets", []):
                for o in mk.get("outcomes", []):
                    if mk["key"] == "spreads" and _odds_code(o.get("name", "")) == h and o.get("point") is not None:
                        spreads.append(o["point"])
                    if mk["key"] == "totals" and o.get("name") == "Over" and o.get("point") is not None:
                        totals.append(o["point"])
        g = next((g for g in schedule if g["h"] == h and g["a"] == a and not g.get("res")), None)
        if g and spreads:
            g["mkt"] = {"spread": statistics.median(spreads), "total": statistics.median(totals) if totals else None,
                        "books": len(spreads)}
            n += 1
    return f"market lines for {n} games"


def role_jumps(pool, max_price=9.0, top=12):
    """Cheap players whose role just grew: minutes up over the last 2 games, or a same-position teammate
    who plays real minutes is injured/out. These are where the projections miss upside most often."""
    out = {}
    by_team = {}
    for p in pool.values():
        by_team.setdefault(p.get("t"), []).append(p)
    for p in pool.values():
        g = p.get("gl") or []
        if len(g) < 3 or (p.get("price") or 99) > max_price or p.get("status") in ("injured", "out"):
            continue
        last2, prior = g[-2:], g[-8:-2]
        m2 = sum(r[7] for r in last2) / 2
        mp = sum(r[7] for r in prior) / len(prior) if prior else 0
        pir2 = sum(r[15] for r in last2) / 2
        tot_min = sum(r[7] for r in g) or 1
        ppm = sum(r[15] for r in g) / tot_min
        reasons = []
        if m2 >= 18 and m2 >= mp + 6:
            reasons.append(f"minutes {mp:.0f} → {m2:.0f} over the last 2 games")
        for q in by_team.get(p.get("t"), []):
            if q is p or q.get("pos") != p.get("pos") or q.get("status") not in ("injured", "out"):
                continue
            qg = q.get("gl") or []
            qm = sum(r[7] for r in qg[-6:]) / len(qg[-6:]) if qg else 0
            if qm >= 18:
                reasons.append(f"{q['name']} ({q.get('status')}) was playing {qm:.0f} min at {q.get('pos', '').lower()}")
        if not reasons:
            continue
        est = round(ppm * max(m2, mp), 1)
        out[p["name"]] = {"name": p["name"], "t": p.get("t"), "pos": p.get("pos"), "price": p.get("price"),
                          "owned": p.get("owned"), "min_last2": round(m2, 1), "min_before": round(mp, 1),
                          "pir_last2": pir2, "pir_per_min": round(ppm, 2), "est_pir_if_role_holds": est,
                          "reasons": reasons}
    ranked = sorted(out.values(), key=lambda x: -x["est_pir_if_role_holds"])[:top]
    for r in ranked:
        for q in pool.values():
            if q["name"] == r["name"]:
                q["rj"] = "; ".join(r["reasons"])
    return ranked


def apply_overrides(pool, target, app):
    """overrides.json: the user's / analyst's fixes for news the sources haven't caught up with
    (a return from injury, a transfer to another club). With `pir`, the player's round projections are
    rebuilt on his (new) club's schedule, using the club's most-used player as the opponent/home template."""
    f = ROOT / "overrides.json"
    ov = (json.loads(f.read_text(encoding="utf-8")).get("players") or {}) if f.exists() else {}
    by_name = {norm(p["name"]): p for p in pool.values()}
    n = 0
    for nm, o in ov.items():
        if o.get("until_round") and o["until_round"] < target:
            continue
        p = by_name.get(norm(nm))
        if not p:
            slug = re.sub(r"[^a-z0-9]+", "-", norm(nm)).strip("-")
            inf = (app.get("info") or {}).get(nm) or {}
            p = pool[slug] = {"name": nm, "s": slug, "slug": slug, "owned": inf.get("owned")}
        if o.get("club"):
            p["t"] = o["club"]
        if o.get("pos"):
            p["pos"] = o["pos"]
        if o.get("price"):
            p["price"], p["price_src"] = float(o["price"]), p.get("price_src") or "app"
        if o.get("status"):
            p["status"] = None if o["status"] == "ok" else o["status"]
        if o.get("pir"):
            mates = [q for q in pool.values() if q.get("t") == p.get("t") and q is not p and q.get("nx")]
            tpl = max(mates, key=lambda q: sum(e[3] for e in q["nx"]), default=None)
            if tpl:
                base = sum(e[3] for e in tpl["nx"] + (tpl.get("nxe") or [])) / max(1, len(tpl["nx"]) + len(tpl.get("nxe") or []))
                k = o["pir"] / base if base else 1
                p["nx"] = [[e[0], e[1], e[2], round(e[3] * k, 1)] + list(e[4:]) for e in tpl["nx"]]
                p["nxe"] = [[e[0], e[1], e[2], round(e[3] * k, 1)] + list(e[4:]) for e in (tpl.get("nxe") or [])]
                p["p10"], p["p90"] = round(o["pir"] * 0.35, 1), round(o["pir"] * 1.75, 1)
        p["override"] = o.get("why", "manual override")
        n += 1
    if n:
        print(f"  overrides.json: {n} players adjusted ({', '.join(k for k, o in ov.items() if not o.get('until_round') or o['until_round'] >= target)})")
    return n


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    sync_page_team()
    team_cfg = load_team()

    print("Fetching projections, news, calendar, injuries, prices…")
    proj = json.loads(get("/api/fantasy/projections/latest.json") or "{}")
    if not proj.get("players"):
        sys.exit("FATAL: basketballstats.eu unreachable or returned no projections "
                 "(in a cloud run: allow basketballstats.eu in the environment's network settings). "
                 "Nothing written.")
    news = json.loads(get("/api/fantasy/news.json") or "{}")
    cal_txt = text_of(get("/en/fantasy/calendar/"))
    inj_txt = text_of(get("/en/injury-report/"))
    hub = get("/en/fantasy/")
    pr_link = re.search(r'href="(/en/fantasy/round-\d+/player-prices/)"', hub)
    pr_page = get(pr_link.group(1)) if pr_link else ""
    prices = parse_prices(pr_page)
    prices_round = int(re.search(r"round-(\d+)", pr_link.group(1)).group(1)) if pr_link and prices else None
    tm = {m.group(1): m.groupdict() for m in re.finditer(
        r'data-c="(?P<c>\d+)"[^>]*?data-d3="(?P<d3>[^"]*)" data-d5="(?P<d5>[^"]*)" data-d10="(?P<d10>[^"]*)"',
        get("/en/fantasy/transfer-market/"))}
    (OUT / "projections.json").write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
    (OUT / "news.json").write_text(json.dumps(news, ensure_ascii=False), encoding="utf-8")

    rounds = parse_calendar(cal_txt)
    # a round starting today is still the target until its first tip-off (earliest EuroLeague tip ~16:00 UTC)
    before_tip = dt.datetime.now(dt.timezone.utc).hour < 16 and TODAY == dt.date.today()
    upcoming = [r for r, v in sorted(rounds.items())
                if v["start"] and (v["start"] > TODAY or (before_tip and v["start"] == TODAY))]
    target = upcoming[0] if upcoming else proj.get("round", 0) + 1
    # trades can be redone until the first tip-off, so the round stays the target until it starts
    # (then `upcoming` moves on by itself). Trades already made are judged against the pre-round squad.
    target_note = None
    rs = team_cfg.get("round_start") or {}
    if rs.get("round") == target:
        target_note = f"R{target} trades already made can still be changed until the deadline: planning from your pre-R{target} squad"
    in_progress = [r for r, v in rounds.items() if v["start"] and v["start"] <= TODAY <= v["end"]]
    if not prices:  # hub link missing (e.g. between rounds): use the latest published official prices page
        for r in range(target, max(target - 4, 0), -1):
            pr_page = get(f"/en/fantasy/round-{r}/player-prices/")
            prices = parse_prices(pr_page)
            if prices:
                prices_round = r
                break
    if not prices:
        print("  ! no official prices page found: prices are the site's PIR-based estimates", file=sys.stderr)
    else:
        print(f"  official prices from round-{prices_round} page")
    coach_official = parse_coach_prices(pr_page)
    if coach_official:  # the projections feed carries the site's own coach price estimates
        for c in proj.get("coaches", []):
            if c.get("t") in coach_official:
                c["price"] = coach_official[c["t"]]
        (OUT / "projections.json").write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
    # horizon: target round up to the round right before the next unlimited-trade window
    horizon = [target]
    for r in range(target + 1, target + 4):
        if r not in rounds or rounds[r]["unlimited_before"]:
            break
        horizon.append(r)

    # merge projection players into a persistent cache (teams that already played drop out of latest.json)
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    for p in proj.get("players", []):
        p["_seen"] = TODAY.isoformat()
        if p["c"] in tm:
            p["price_d3"], p["price_d5"], p["price_d10"] = (num(tm[p["c"]][k]) for k in ("d3", "d5", "d10"))
        cache[p["s"]] = p
    CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    pool = {}
    for slug, pr in prices.items():
        pool[slug] = {**pr, **cache.get(slug, {}), "name": pr["name"], "owned": pr["owned"],
                      "since_start": pr["since_start"], "proj_price_change": pr["proj_price_change"],
                      "price_official": pr["price"], "pir_ge_price": pr["pir_ge_price"]}
        if pr.get("t") and not pool[slug].get("t"):
            pool[slug]["t"] = pr["t"]
    for slug, p in cache.items():
        pool.setdefault(slug, {**p, "name": p.get("dn", slug)})
    for p in pool.values():
        p["price"] = p.get("price_official") or p.get("price")
    # remember each round's projected price changes while the site still shows them (they vanish once the
    # round ends), so prices can be estimated when the site hasn't published the next round's page yet
    pc_path = ROOT / "data" / "price_changes.json"
    pcs = json.loads(pc_path.read_text(encoding="utf-8")) if pc_path.exists() else {}
    if prices_round:
        seen = {p["name"]: p["proj_price_change"] for p in pool.values() if p.get("proj_price_change") is not None}
        if seen:
            pcs.setdefault(str(prices_round), {}).update(seen)
            pc_path.write_text(json.dumps(pcs, ensure_ascii=False, indent=0, sort_keys=True), encoding="utf-8")
    est_n = 0
    if prices_round and prices_round < target:
        ch = pcs.get(str(prices_round), {})
        for p in pool.values():
            if p["name"] in ch and p.get("price_official"):
                p["price"], p["price_src"] = round(p["price_official"] + ch[p["name"]], 1), "est"
                est_n += 1
    # prices typed in from the official app (app_prices.json, shared by all teams) beat the site's page,
    # which only shows the prices from before the last round until the site publishes the new round's page
    app = json.loads((ROOT / "app_prices.json").read_text(encoding="utf-8")) if (ROOT / "app_prices.json").exists() else {}
    app_n = 0
    if app.get("round") == target:
        by_name = {norm(p["name"]): p for p in pool.values()}
        by_last = {}
        for p in pool.values():  # fallback: same club + same surname (spellings differ, e.g. Olek/Aleksander)
            by_last.setdefault((p.get("t"), norm(p["name"]).split()[-1] if p["name"].split() else ""), []).append(p)
        missed = []
        for nm, val in (app.get("prices") or {}).items():
            q = by_name.get(norm(nm))
            inf =(app.get("info") or {}).get(nm) or {}
            if not q and inf.get("t") and inf.get("last"):
                cand = by_last.get((inf["t"], norm(inf["last"]).split()[-1] if norm(inf["last"]) else ""), [])
                q = cand[0] if len(cand) == 1 else None
            if q and val:
                q["price"], q["price_src"] = float(val), "app"
                if inf.get("pos") in ("Guard", "Forward", "Center"):  # the official game's position beats the site's
                    q["pos"] = inf["pos"]
                app_n += 1
            else:
                missed.append(nm)
        print(f"  app prices: {app_n} players matched" + (f", {len(missed)} not in the site's pool (e.g. {missed[:3]})" if missed else ""))
        if app.get("coaches"):
            for c in proj.get("coaches", []):
                if c.get("t") in app["coaches"]:
                    c["price"] = app["coaches"][c["t"]]
            (OUT / "projections.json").write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
    elif app.get("info"):  # older prices, but positions don't change between rounds: keep the game's
        by_name = {norm(p["name"]): p for p in pool.values()}
        pos_n = 0
        for nm, inf in app["info"].items():
            q = by_name.get(norm(nm))
            if q and inf.get("pos") in ("Guard", "Forward", "Center") and q.get("pos") != inf["pos"]:
                q["pos"] = inf["pos"]
                pos_n += 1
        print(f"  app prices are for round {app.get('round')} (target {target}): prices from the site, {pos_n} official positions applied")
    ov_n = apply_overrides(pool, target, app)
    for p in pool.values():
        p["score"] = window_score(p, horizon) if p.get("nx") else None
        p["fresh"] = p.get("_seen") == TODAY.isoformat()

    # news indexed by player code
    news_by = {}
    for it in news.get("items", []):
        news_by.setdefault(it.get("c"), []).append(
            {k: it.get(k) for k in ("ts", "kind", "tag", "title", "before", "after", "source", "detail", "link")})

    code2name = {p.get("c"): p["name"] for p in pool.values() if p.get("c")}
    for p in pool.values():
        if p.get("vx") and p["vx"].get("a"):
            p["vx"]["absent_names"] = [code2name.get(c, c) for c in p["vx"]["a"]]

    # ----- my team
    mine, missing = [], []
    for nm in team_cfg.get("players", []):
        p = match_player(nm, pool)
        (mine.append(p) if p else missing.append(nm))
    coach_code = NAME2CODE.get(str(team_cfg.get("coach", "")).lower(), team_cfg.get("coach"))
    coaches = {c["t"]: c for c in proj.get("coaches", [])}
    coach_price = (coaches.get(coach_code) or {}).get("price", 0) or 0
    cost = sum(p.get("price") or 0 for p in mine) + coach_price
    bank = team_cfg.get("bank")
    bank = round(CAP - cost, 1) if bank in (None, "") else float(bank)
    club_count = {}
    for p in mine:
        club_count[p.get("t")] = club_count.get(p.get("t"), 0) + 1

    # ----- full game logs for every player, from the site's own data file (one request)
    print("Fetching game logs (site data file)…")
    try:
        site = json.loads(get("/assets/data.json"))
        logs = {sp.get("s"): sp.get("g") or [] for sp in site.get("players", [])}
        bio = {sp.get("s"): {"age": sp.get("age"), "h": sp.get("h"), "no": sp.get("no"), "ct": sp.get("ct")}
               for sp in site.get("players", [])}
        standings = (site.get("league") or {}).get("stand") or []
    except Exception as e:  # keep running without logs rather than abort
        print(f"! game logs unavailable: {e}")
        logs, bio, standings = {}, {}, []
    for p in pool.values():
        g = logs.get(p.get("slug") or p.get("s"))
        if g:
            p["g5"] = [[r[0], r[25], round(r[7] / 60, 1)] for r in g[-5:]]  # round, PIR, minutes
            # compact full log for the report's player cards:
            # rd, date, opp, home, team score, opp score, start, min, pts, reb, ast, stl, to, blk, +/-, PIR, 2PM, 2PA, 3PM, 3PA, FTM, FTA
            p["gl"] = [[r[0], r[1], r[2], r[3], r[4], r[5], r[6], round(r[7] / 60, 1), r[8], r[15] + r[16], r[17], r[18],
                        r[19], r[20], r[24], r[25], r[9], r[10], r[11], r[12], r[13], r[14]] for r in g]
        if bio.get(p.get("slug") or p.get("s")):
            p["bio"] = bio[p.get("slug") or p.get("s")]
    # ----- our projection model (long memory + opponent defence + head-to-head; model.py) replaces most of the
    # site's numbers, which lean on the last few games. Manual overrides still win, so they're applied again after.
    import model
    mdl = model.apply(list(pool.values()))
    apply_overrides(pool, target, app)
    for p in pool.values():
        p["score"] = window_score(p, horizon) if p.get("nx") else None
    for p in mine:
        g = logs.get(p.get("slug") or p.get("s")) or []
        p["round_log"] = [parse_game(r) for r in g]
        if g:
            p["season_summary"] = (f"{len(g)} games, {sum(r[25] for r in g) / len(g):.1f} PIR per game, "
                                   f"{sum(r[7] for r in g) / 60 / len(g):.1f} min")
        else:
            p["season_summary"] = "no data"
    rj = role_jumps(pool)
    # domestic-league last game straight from league sites (ACB, Greek league); ABA comes from the site's alerts
    print("Fetching domestic box scores (ACB, GBL)…")
    import domestic
    dom, dom_err = domestic.collect(pool.values(), TODAY.year if TODAY.month >= 8 else TODAY.year - 1)
    for p in pool.values():
        if p["name"] in dom:
            p["dom"] = dom[p["name"]]
    for e in dom_err:
        print("! domestic:", e)

    # ----- next-round game previews (matchup / coach view)
    print(f"Fetching Round {target} game previews…")
    sched_page = get("/en/schedule/")
    schedule = parse_schedule(sched_page)
    print("Betting lines:", add_market_lines(schedule))
    (OUT / "schedule.json").write_text(json.dumps({"games": schedule, "standings": standings}, ensure_ascii=False),
                                       encoding="utf-8")
    links = set(re.findall(rf'href="(/en/game/[a-z0-9-]+-{target}/)"', sched_page + hub + get("/en/")))
    previews = {}
    for ln in sorted(links):
        pv = parse_preview(get(ln))
        pv["url"] = BASE + ln
        previews[ln.split("/")[3]] = pv

    # ----- head coach names (from the previews), cached so a missing preview keeps the last known name
    cpath = ROOT / "data" / "coaches.json"
    coach_names = json.loads(cpath.read_text(encoding="utf-8")) if cpath.exists() else {}
    for pv in previews.values():
        for code, nm in zip((pv.get("home"), pv.get("away")), pv.get("coaches") or []):
            if code and nm:
                coach_names[code] = nm
    cpath.write_text(json.dumps(dict(sorted(coach_names.items())), ensure_ascii=False, indent=1), encoding="utf-8")

    # ----- mechanical baseline: candidate replacements (the analyst decides)
    def feasible(cand, out_p):
        if cand.get("pos") != out_p.get("pos") or cand in mine:
            return False
        if (cand.get("price") or 99) > bank + (out_p.get("price") or 0):
            return False
        cc = club_count.get(cand.get("t"), 0) - (1 if out_p.get("t") == cand.get("t") else 0)
        return cc < MAX_PER_TEAM
    avail = [p for p in pool.values() if p.get("score") is not None and p.get("status") not in ("injured", "out")]
    swaps = []
    for o in mine:
        best = sorted((c for c in avail if feasible(c, o)), key=lambda c: -(c["score"] or 0))[:5]
        swaps.append({"out": o["name"], "out_score": o.get("score"), "options": [
            {"name": c["name"], "team": c.get("t"), "price": c.get("price"), "score": c["score"],
             "gain": round((c["score"] or 0) - (o.get("score") or 0), 1), "owned": c.get("owned")} for c in best]})

    shortlists = {}
    for pos in ROSTER:
        lst = sorted((p for p in avail if p.get("pos") == pos), key=lambda p: -(p["score"] or 0))
        shortlists[pos] = {"top": lst[:12],
                           "value": sorted((p for p in lst if (p.get("price") or 0) <= 9 and (p["score"] or 0) > 0),
                                           key=lambda p: -(p["score"] / max(p["price"], 1)))[:8],
                           "differentials": [p for p in lst if (p.get("owned") or 100) < 5][:6]}

    digest = {
        "generated": dt.datetime.now().isoformat(timespec="minutes"),
        "today": TODAY.isoformat(), "source_round": proj.get("round"), "rounds_in_progress": in_progress,
        "target_round": target, "target_note": target_note, "horizon": horizon,
        "prices": {"round": prices_round, "stale": bool(prices_round and prices_round < target), "app_prices": app_n,
                   "estimated": est_n,
                   "app_updated": app.get("updated") if app_n else None},
        "calendar": {r: {k: (str(v) if isinstance(v, dt.date) else v) for k, v in rounds[r].items()}
                     for r in range(target - 1, target + 4) if r in rounds},
        "team": {"players": [p["name"] for p in mine], "unmatched": missing, "coach": coach_code,
                 "captain": team_cfg.get("captain"), "cost": round(cost, 1), "bank": bank, "club_count": club_count},
        "swaps": swaps, "previews": previews, "role_jumps": rj,
        # opponent x position defence on top of the team factor (model.py _defence_pos; information, not in projections)
        "def_pos": {t: {ps: round(mdl.defpos_f.get((t, ps), 1.0) * mdl.def_f.get(t, 1.0), 3) for ps in "GFC"}
                    for t in sorted(mdl.def_f)},
    }
    keep = ("name", "slug", "s", "c", "t", "pos", "price", "status", "owned", "l3", "l5", "l10", "m3", "m10",
            "nx", "nxe", "sig", "p10", "p90", "pwin", "proj_price_change", "price_d3", "season_summary", "g5", "gl", "bio", "since_start", "pirpm", "start", "grade", "rj", "dom", "price_official", "price_src", "override", "model", "nx_site")
    slim = [{k: p.get(k) for k in keep if p.get(k) is not None} for p in pool.values()]
    (OUT / "pool.json").write_text(json.dumps(slim, ensure_ascii=False), encoding="utf-8")
    (OUT / "digest.json").write_text(json.dumps({**digest, "roster": mine}, ensure_ascii=False, default=str, indent=1),
                                     encoding="utf-8")
    write_markdown(digest, mine, shortlists, coaches, news_by, inj_txt, pool, news)
    print(f"Done → {OUT / 'digest.md'}")


def fmt_p(p, rounds):
    rp = [round_proj(p, r) for r in rounds]
    sched = " | ".join(f"R{x['round']} {'vs' if x['home'] else '@'}{x['opp']} {x['proj']} (diff {x['difficulty']}/5{', B2B' if x['b2b'] else ''})"
                       for x in rp if x) or "no projection"
    return sched


def write_markdown(dg, mine, shortlists, coaches, news_by, inj_txt, pool, news):
    H = dg["horizon"]
    L = [f"# Evidence digest — {dg['today']}",
         f"Target round: **R{dg['target_round']}**{' (' + dg['target_note'] + ')' if dg.get('target_note') else ''} · decision horizon: {', '.join('R'+str(r) for r in H)} "
         f"· rounds in progress today: {dg['rounds_in_progress'] or 'none'} · projections file is for R{dg['source_round']}",
         "", "## Calendar"]
    for r, v in dg["calendar"].items():
        L.append(f"- R{r}: {v['start']} → {v['end']}{' · DOUBLE WEEK' if v['double_week'] else ''}"
                 f"{' · UNLIMITED trades before it (' + v['unlimited_window'] + ')' if v['unlimited_before'] else ' · 4 trades'}")
    t = dg["team"]
    L += ["", "## My team", f"Cost {t['cost']} · bank {t['bank']} · coach {t['coach']} · captain {t['captain']} · clubs {t['club_count']}"]
    if t["unmatched"]:
        L.append(f"**Could not match:** {t['unmatched']} — check spelling in my_team.json")
    if t["bank"] < 0:
        L.append(f"**WARNING: squad costs {t['cost']} > 100 — prices in my_team.json or roster are wrong; set 'bank' explicitly.**")
    for p in mine:
        L += ["", f"### {p['name']} — {TEAMS.get(p.get('t'), (p.get('t'),))[0]} · {p.get('pos')} · {p.get('price')} cr · owned {p.get('owned')}%",
              f"- Status: **{p.get('status', '?')}** · site signal {p.get('sig')} ({', '.join(p.get('why') or [])}) · grade {p.get('grade')} · data fresh today: {p.get('fresh')}",
              f"- Form PIR L3/L5/L10: {p.get('l3')}/{p.get('l5')}/{p.get('l10')} · minutes L3 {p.get('m3')} vs L10 {p.get('m10')} · PIR/min {p.get('pirpm')} · starts {int((p.get('start') or 0)*100)}%",
              f"- Season: {p.get('season_summary')}",
              (f"- Domestic last game (auto, {p['dom']['league']}): {p['dom']['date']} {p['dom']['opp']}: {p['dom']['min']}' "
               f"{p['dom']['pts']} pts {p['dom']['reb']} reb {p['dom']['ast']} ast, league PIR {p['dom']['pir']}"
               f"{'' if p['dom'].get('start', True) else ' (bench)'} · {p['dom']['url']}" if p.get("dom") else
               ("- Domestic last game: ABA League, see the domestic alerts section" if p.get("t") in ("PAR", "RED", "DUB")
                else "- Domestic last game: not auto-covered (research it)")),
              "- Last 5 games: " + (" · ".join(
                  f"R{x['rd']} {'vs' if x['home'] else '@'} {x['opp']} {x['res']}: {x['pir']} PIR, {x['min']} min, "
                  f"{x['pts']}p {x['reb']}r {x['ast']}a{' (start)' if x['start'] else ' (bench)'}"
                  for x in (p.get('round_log') or [])[-5:]) or "none"),
              f"- Price Δ last 3/5/10 rounds: {p.get('price_d3')}/{p.get('price_d5')}/{p.get('price_d10')} · since start {p.get('since_start')} · projected change after round {p.get('proj_price_change')} · PIR≥price {p.get('pir_ge_price')}",
              f"- Schedule: {fmt_p(p, H)}",
              f"- Window score (site proj, weighted): {p.get('score')} · P10–P90 this round {p.get('p10')}–{p.get('p90')} · win prob {p.get('pwin')}"]
        if p.get("vx"):
            v = p["vx"]
            L.append(f"- When {', '.join(v.get('absent_names', []))} out ({v.get('n')} games): minutes {v.get('dm'):+}, PIR {v.get('dp'):+} (avg min then {v.get('m')})")
        L.append(f"- Domestic league: {TEAMS.get(p.get('t'), ('', '?'))[1]}")
        for n in news_by.get(p.get("c"), [])[:5]:
            L.append(f"  - news [{n['kind']}] {n['ts'][:10]}: {n['title'] or ''} {json.dumps(n['detail'], ensure_ascii=False) if n.get('detail') else ''}")

    L += ["", "## Mechanical swap baseline (same position, budget & 6-per-club feasible — NOT advice)"]
    for s in dg["swaps"]:
        opts = "; ".join(f"{o['name']} ({o['team']}, {o['price']}cr, score {o['score']}, gain {o['gain']:+}, own {o['owned']}%)" for o in s["options"][:4])
        L.append(f"- OUT {s['out']} (score {s['out_score']}): {opts}")

    for pos, sl in shortlists.items():
        L += ["", f"## {pos}s — market"]
        for label, lst in (("Top window score", sl["top"]), ("Cheap value (≤9 cr)", sl["value"]), ("Differentials (<5% owned)", sl["differentials"])):
            L.append(f"**{label}:**")
            for p in lst:
                L.append(f"- {p['name']} ({p.get('t')}) {p.get('price')}cr own {p.get('owned')}% · {p.get('status')} · Δ3 {p.get('price_d3')} · L3/L10 {p.get('l3')}/{p.get('l10')} · min {p.get('m3')}/{p.get('m10')} · {fmt_p(p, H)} · Δprice {p.get('proj_price_change')} · sig {p.get('sig')}")

    L += ["", f"## Round {dg['target_round']} game previews (site model)"]
    for k, v in dg["previews"].items():
        L += [f"### {k}", v["summary"], v["key_matchups"], v["url"], ""]

    L += ["", "## Coaches (current-round projections)"]
    cpath = ROOT / "data" / "coaches.json"
    hc = json.loads(cpath.read_text(encoding="utf-8")) if cpath.exists() else {}
    for c in sorted(coaches.values(), key=lambda c: -c.get("exp", 0)):
        L.append(f"- {hc.get(c['t'], '?')} ({c['t']}) {c['price']}cr exp {c['exp']} · win {c.get('pwin')} · vs {c.get('opp')} {'home' if c.get('home') else 'away'}")

    L += ["", "## Domestic-league alerts (ABA only from site; other leagues → research)"]
    for it in news.get("items", []):
        if str(it.get("kind", "")).startswith("dom_"):
            L.append(f"- {it['n']} ({it['t']}) {it['kind']} {json.dumps(it.get('detail'), ensure_ascii=False)}")
    L += ["", "## Cheap upside watch: role just grew (price ≤ 9)",
          "Projections lag role changes; these are the likeliest upside misses. Consider them for the 6th-man and bench slots."]
    for r in dg.get("role_jumps", []):
        L.append(f"- {r['name']} ({r['t']}, {r['pos']}, {r['price']} cr, owned {r['owned']}%): {'; '.join(r['reasons'])} · "
                 f"PIR last 2: {r['pir_last2']} · {r['pir_per_min']} PIR/min → ~{r['est_pir_if_role_holds']} if the role holds")
    dp = dg.get("def_pos") or {}
    if dp:
        L += ["", "## Defence by position (PIR allowed vs the scorers' own averages; 1.10 = 10% more)",
              "Team defence x the position factor. Centres and forwards are fairly stable across the season, guards much "
              "less. Information only: the backtest found no gain from putting it in the projections."]
        for ps, lab in (("C", "centres"), ("F", "forwards"), ("G", "guards")):
            o = sorted(dp.items(), key=lambda kv: -kv[1][ps])
            L.append(f"- vs {lab}: most generous " + ", ".join(f"{t} {v[ps]:.2f}" for t, v in o[:4])
                     + " · toughest " + ", ".join(f"{t} {v[ps]:.2f}" for t, v in o[-4:][::-1]))
    L += ["", "## Minutes / role changes flagged by site model"]
    for it in news.get("items", []):
        if it.get("kind") in ("minutes_up", "minutes_drop", "return", "transfer", "projection_change"):
            L.append(f"- {it['n']} ({it['t']}) {it['kind']}: {it.get('before')} → {it.get('after')}")
    L += ["", "## Press items"]
    for it in news.get("items", []):
        if it.get("kind") == "press":
            L.append(f"- {it['ts'][:10]} {it['n']} [{it.get('tag')}] {it['title']} — {it.get('link')}")
    i = inj_txt.find("Latest updates")
    L += ["", "## Injury report (raw)", inj_txt[i:i + 6000] if i > 0 else inj_txt[:6000]]
    (OUT / "digest.md").write_text("\n".join(str(x) for x in L), encoding="utf-8")


if __name__ == "__main__":
    main()
