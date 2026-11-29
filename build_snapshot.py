import os
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import requests

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
GEMINI_MODEL = "gemini-3.8-flash"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

CUP_COMPETITIONS = [
    ("uefa.champions", "UCL"),
    ("uefa.europa", "UEL"),
    ("uefa.europa.conf", "UECL"),
    ("eng.league_cup", "EFL Cup"),
    ("eng.fa", "FA Cup"),
]

NEWS_RSS_FEEDS = [
    "https://feeds.bbci.co.uk/sport/football/premier-league/rss.xml",
    "https://www.skysports.com/rss/12040",
]

def safe_float(val, default=0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default

def match_pl_club(espn_name: str, pl_teams: list[dict]) -> str | None:
    name = espn_name.lower()
    aliases = {
        "manchester city": "MCI", "manchester united": "MUN", "tottenham": "TOT",
        "nottingham": "NFO", "brighton": "BHA", "bournemouth": "BOU",
        "west ham": "WHU", "wolverhampton": "WOL", "wolves": "WOL",
        "newcastle": "NEW", "crystal palace": "CRY", "aston villa": "AVL",
        "coventry": "COV", "ipswich": "IPS", "leeds": "LEE",
        "hull": "HUL", "sunderland": "SUN",
    }
    for k, v in aliases.items():
        if k in name:
            return v
    for t in pl_teams:
        if t["name"].lower() in name:
            return t["short_name"]
    return None

def fetch_cups(now_utc: datetime, deadline_utc: datetime, pl_teams: list[dict]):
    start_dt = (now_utc - timedelta(days=3)).strftime("%Y%m%d")
    end_dt = (now_utc + timedelta(days=7)).strftime("%Y%m%d")
    pre_deadline_cups = {t["short_name"]: [] for t in pl_teams}
    recent_cups = {t["short_name"]: [] for t in pl_teams}
    digest_lines = []

    for slug, label in CUP_COMPETITIONS:
        url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard?dates={start_dt}-{end_dt}"
        try:
            r = requests.get(url, timeout=15, headers=HEADERS)
            if r.status_code != 200:
                continue
            for ev in r.json().get("events", []):
                comp = (ev.get("competitions") or [{}])[0]
                competitors = comp.get("competitors") or []
                if len(competitors) != 2:
                    continue
                home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
                away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
                h_short = match_pl_club(home.get("team", {}).get("displayName", ""), pl_teams)
                a_short = match_pl_club(away.get("team", {}).get("displayName", ""), pl_teams)
                if not h_short and not a_short:
                    continue

                ev_dt = datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
                state = comp.get("status", {}).get("type", {}).get("state", "pre")
                tag = f"{label} {ev_dt:%a %d %b}"
                line = f"[{label}] {ev_dt:%a %d %b %H:%M UTC}: {home.get('team',{}).get('displayName','')} vs {away.get('team',{}).get('displayName','')}"
                digest_lines.append(line)

                for tm in (h_short, a_short):
                    if not tm:
                        continue
                    if state == "pre" and now_utc <= ev_dt < deadline_utc:
                        pre_deadline_cups[tm].append(label)
                    elif ev_dt < now_utc:
                        recent_cups[tm].append(tag)
        except Exception:
            continue

    return pre_deadline_cups, recent_cups, digest_lines[:12]

def compute_turnarounds(gw_fixtures_map: dict[int, list[dict]], teams: dict[int, str], curr_gw_num: int, next_gw_num: int) -> dict[str, dict]:
    """
    Measures shortest PL recovery gap (hours) across GW_curr -> GW_next -> GW_next+1.
    Flags compressed midweek PL turnarounds (<76h) when cup_overlap is empty.
    """
    window_gws = sorted({gw for gw in (curr_gw_num, next_gw_num, next_gw_num + 1) if gw in gw_fixtures_map})
    team_kickoffs = {tm: [] for tm in teams.values()}

    for gw in window_gws:
        for f in gw_fixtures_map[gw]:
            ko = f.get("kickoff_time")
            if not ko:
                continue
            dt = datetime.fromisoformat(ko.replace("Z", "+00:00"))
            for side in ("team_h", "team_a"):
                tm = teams.get(f[side])
                if tm:
                    team_kickoffs[tm].append(dt)

    out = {}
    for tm, dts in team_kickoffs.items():
        dts.sort()
        gaps = [
            round((dts[i + 1] - dts[i]).total_seconds() / 3600.0, 1)
            for i in range(len(dts) - 1)
        ]
        min_gap = min(gaps) if gaps else 168.0
        out[tm] = {
            "min_turnaround_hrs": min_gap,
            "short_turnaround": min_gap < 76.0,
        }
    return out

def fetch_headlines(max_items=16) -> list[str]:
    out = []
    for url in NEWS_RSS_FEEDS:
        try:
            r = requests.get(url, timeout=15, headers=HEADERS)
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:8]:
                title = (item.findtext("title") or "").strip()
                if title:
                    out.append(f"- {title}")
        except Exception:
            continue
    return out[:max_items]

def build_digest(now_utc: datetime, next_gw: dict, flagged_players: list[dict], cup_lines: list[str], turnaround_lines: list[str], headlines: list[str]) -> list[dict]:
    prompt = f"""
Create exactly 4 concise FPL Moneyball alerts for GW{next_gw['id']} (deadline {next_gw['deadline_time']}) as a JSON array.
Each object must have keys: "tag" (one of "CUP ROTATION", "INJURY", "SUSPENSION", "PRESSER"), "clubs" (e.g. "ARS / MCI"), "time_utc" (ISO string like "{now_utc.isoformat()}"), "title" (max 8 words), "summary" (max 22 words).
Base strictly on this real data:
Flagged/Hot Players: {json.dumps(flagged_players[:18])}
Cup/Europe Matches: {chr(10).join(cup_lines) if cup_lines else "None in current window"}
Short PL Turnarounds (<76h): {chr(10).join(turnaround_lines) if turnaround_lines else "None"}
Headlines: {chr(10).join(headlines)}
Return ONLY valid JSON array, no markdown fences.
"""
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}",
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=35,
        )
        r.raise_for_status()
        txt = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        txt = txt.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(txt)
        if isinstance(parsed, list) and parsed:
            return parsed[:4]
    except Exception as e:
        print("Digest fallback used:", e)

    return [{
        "tag": "PRESSER",
        "clubs": "PL",
        "time_utc": now_utc.isoformat(),
        "title": f"GW{next_gw['id']} market data synced",
        "summary": "Live FPL prices, flags, 4-yellow traps, and turnaround risks updated from official feeds.",
    }]

def main():
    now_utc = datetime.now(timezone.utc)
    bs = requests.get("https://fantasy.premierleague.com/api/bootstrap-static/", timeout=25, headers=HEADERS).json()
    events = bs["events"]
    next_gw = next((e for e in events if e.get("is_next")), events[-1])
    curr_gw = next((e for e in events if e.get("is_current")), None)
    curr_gw_num = curr_gw["id"] if curr_gw else max(1, next_gw["id"] - 1)
    deadline_utc = datetime.fromisoformat(next_gw["deadline_time"].replace("Z", "+00:00"))

    teams = {t["id"]: t["short_name"] for t in bs["teams"]}
    pos_map = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}

    upcoming_gws = [e["id"] for e in events if e["id"] >= next_gw["id"]][:4]
    gws_to_fetch = sorted(set(upcoming_gws + [curr_gw_num]))
    gw_fixtures_map = {}
    for gw_id in gws_to_fetch:
        gw_fixtures_map[gw_id] = requests.get(
            f"https://fantasy.premierleague.com/api/fixtures/?event={gw_id}",
            timeout=20,
            headers=HEADERS,
        ).json()

    team_fixtures = {t["short_name"]: [] for t in bs["teams"]}
    for gw_id in upcoming_gws:
        for f in gw_fixtures_map[gw_id]:
            h, a = teams[f["team_h"]], teams[f["team_a"]]
            team_fixtures[h].append({"gw": gw_id, "label": f"{a} H", "fdr": f.get("team_h_difficulty", 3)})
            team_fixtures[a].append({"gw": gw_id, "label": f"{h} A", "fdr": f.get("team_a_difficulty", 3)})

    turnaround_map = compute_turnarounds(gw_fixtures_map, teams, curr_gw_num, next_gw["id"])
    turnaround_lines = [
        f"- {tm}: {info['min_turnaround_hrs']}h min recovery"
        for tm, info in sorted(turnaround_map.items(), key=lambda kv: kv[1]["min_turnaround_hrs"])
        if info["short_turnaround"]
    ]

    pre_cups, recent_cups, cup_lines = fetch_cups(now_utc, deadline_utc, bs["teams"])

    elements_out = []
    flagged_for_digest = []
    max_possible_mins = max(90, curr_gw_num * 90)
    min_reliable_mins = min(270, max(90, curr_gw_num * 30))

    for p in bs["elements"]:
        mins = int(p.get("minutes") or 0)
        price = round(p["now_cost"] / 10.0, 1)
        total_pts = int(p.get("total_points") or 0)
        tm = teams[p["team"]]
        ep_1gw = safe_float(p.get("ep_next"), 0.0)
        form = safe_float(p.get("form"), 0.0)
        next4 = team_fixtures.get(tm, [])
        avg_fdr = sum(x["fdr"] for x in next4) / len(next4) if next4 else 3.0
        fdr_mult = max(0.75, min(1.22, 1.0 + (3.0 - avg_fdr) * 0.16))
        xpts_4gw = round(ep_1gw * 4.0 * fdr_mult, 1)

        pts_per_m = round(total_pts / price, 1) if price > 0 else 0.0
        mins_pct = min(100, round((mins / max_possible_mins) * 100))

        # Suppress noisy small-sample per-90 rates below min_reliable_mins
        if mins >= min_reliable_mins:
            defcon_raw = p.get("defensive_contribution_per_90")
            if defcon_raw is not None:
                defcon_90 = round(safe_float(defcon_raw), 1)
            else:
                dc_tot = safe_float(p.get("defensive_contribution"), 0.0)
                defcon_90 = round((dc_tot * 90.0 / mins), 1)
            xgi_90 = round(safe_float(p.get("expected_goal_involvements_per_90"), 0.0), 2)
        else:
            defcon_90 = 0.0
            xgi_90 = 0.0

        yellows = int(p.get("yellow_cards") or 0)
        price_pct = round(safe_float(p.get("price_change_percent"), 0.0))

        # FDR-rebalanced Moneyball Score (0-100) with sample-size gate
        if mins < min_reliable_mins:
            mb_score = max(10, min(40, round(15 + (mins_pct * 0.6) + (form * 2.0))))
        else:
            dc_contrib = min(defcon_90, 10.0) * 0.85 * fdr_mult
            xgi_contrib = min(xgi_90, 1.2) * 34.0 * fdr_mult
            value_contrib = min(pts_per_m, 16.0) * 2.1 * (0.65 + 0.35 * fdr_mult)
            fdr_bonus = (3.0 - avg_fdr) * 6.5
            raw_mb = value_contrib + dc_contrib + xgi_contrib + (form * 2.4) + (mins_pct * 0.14) + fdr_bonus
            if yellows == 4:
                raw_mb -= 4.0
            if mins_pct < 50:
                raw_mb *= (0.65 + 0.7 * (mins_pct / 100.0))
            mb_score = max(15, min(99, round(raw_mb)))

        cup_overlap = pre_cups.get(tm, [])
        t_info = turnaround_map.get(tm, {"min_turnaround_hrs": 168.0, "short_turnaround": False})
        congestion_risk = bool(cup_overlap) or t_info["short_turnaround"]

        item = {
            "id": p["id"],
            "name": p["web_name"],
            "full_name": f"{p['first_name']} {p['second_name']}",
            "team": tm,
            "pos": pos_map[p["element_type"]],
            "price": price,
            "total_pts": total_pts,
            "form": form,
            "ep_next": ep_1gw,
            "xpts_4gw": xpts_4gw,
            "pts_per_m": pts_per_m,
            "defcon_90": defcon_90,
            "xgi_90": xgi_90,
            "minutes": mins,
            "mins_pct": mins_pct,
            "yellows": yellows,
            "chance": p.get("chance_of_playing_next_round"),
            "news": p.get("news") or "",
            "price_pct": price_pct,
            "selected_by": safe_float(p.get("selected_by_percent"), 0.0),
            "next_4": next4,
            "cup_overlap": cup_overlap,
            "cup_recent": recent_cups.get(tm, []),
            "min_turnaround_hrs": t_info["min_turnaround_hrs"],
            "short_turnaround": t_info["short_turnaround"],
            "congestion_risk": congestion_risk,
            "mb_score": mb_score,
        }
        elements_out.append(item)

        if item["news"] or yellows == 4 or form >= 6.5:
            flagged_for_digest.append({
                "name": item["name"], "team": tm, "news": item["news"],
                "yellows": yellows, "form": form, "cup": item["cup_overlap"],
                "turnaround_hrs": item["min_turnaround_hrs"],
            })

    headlines = fetch_headlines()
    digest = build_digest(now_utc, next_gw, flagged_for_digest, cup_lines, turnaround_lines, headlines)

    snapshot = {
        "generated_at_utc": now_utc.isoformat(),
        "current_gw": curr_gw_num,
        "next_gw": next_gw["id"],
        "deadline_utc": next_gw["deadline_time"],
        "digest": digest,
        "players": sorted(elements_out, key=lambda x: x["mb_score"], reverse=True),
    }

    with open("market_snapshot.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False)
    print(f"Saved market_snapshot.json with {len(elements_out)} players for GW{next_gw['id']}.")

if __name__ == "__main__":
    main()
