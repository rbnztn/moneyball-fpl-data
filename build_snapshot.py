import os
import json
import math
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
    pre_deadline_cups = {t["short_name"]: [] for t in pl_teams}
    recent_cups = {t["short_name"]: [] for t in pl_teams}
    digest_lines = []
    seen_events = set()
    sess = requests.Session()
    sess.headers.update(HEADERS)

    for day_offset in range(-2, 6):
        day_str = (now_utc + timedelta(days=day_offset)).strftime("%Y%m%d")
        for slug, label in CUP_COMPETITIONS:
            url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard?dates={day_str}"
            try:
                r = sess.get(url, timeout=12)
                if r.status_code != 200:
                    continue
                for ev in r.json().get("events", []):
                    ev_key = f"{slug}:{ev.get('id')}"
                    if ev_key in seen_events:
                        continue
                    seen_events.add(ev_key)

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
                            if label not in pre_deadline_cups[tm]:
                                pre_deadline_cups[tm].append(label)
                        elif ev_dt < now_utc and tag not in recent_cups[tm]:
                            recent_cups[tm].append(tag)
            except Exception:
                continue

    return pre_deadline_cups, recent_cups, digest_lines[:12]

def compute_turnarounds(gw_fixtures_map: dict[int, list[dict]], teams: dict[int, str], curr_gw_num: int, next_gw_num: int) -> dict[str, dict]:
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

def compute_team_xgc_90(elements: list[dict], teams: dict[int, str]) -> dict[str, float]:
    gk_stats = {tm: [0.0, 0] for tm in teams.values()}
    fallback_max = {tm: (0, 1.35) for tm in teams.values()}

    for p in elements:
        tm = teams.get(p["team"])
        if not tm:
            continue
        mins = int(p.get("minutes") or 0)
        xgc = safe_float(p.get("expected_goals_conceded"), 0.0)
        if p.get("element_type") == 1 and mins > 0:
            gk_stats[tm][0] += xgc
            gk_stats[tm][1] += mins
        if mins > fallback_max[tm][0]:
            xgc_90 = (xgc * 90.0 / mins) if mins > 0 else 1.35
            fallback_max[tm] = (mins, xgc_90)

    out = {}
    for tm in teams.values():
        tot_xgc, tot_mins = gk_stats[tm]
        if tot_mins >= 90:
            out[tm] = round(tot_xgc * 90.0 / tot_mins, 2)
        else:
            out[tm] = round(fallback_max[tm][1], 2)
    return out

def compute_approach_b_xpts(
    p: dict,
    tm: str,
    pos: str,
    mins: int,
    mins_pct: int,
    total_pts: int,
    form: float,
    xg_90: float,
    xa_90: float,
    xgi_90: float,
    defcon_90: float,
    next4: list[dict],
    team_xgc_90: dict[str, float],
    min_reliable_mins: int,
    last_gw_flag: str | None,
    is_talisman: bool,
) -> tuple[float, float, float, float]:
    first_label = next4[0]["label"] if next4 else ""
    first_opp = first_label.split()[0] if first_label else ""
    first_is_home = first_label.endswith(" H")
    opp_xgc_next = team_xgc_90.get(first_opp, 1.35)

    if mins <= 0:
        return 0.0, 0.0, opp_xgc_next, 0.0

    if (xg_90 + xa_90) <= 0 and xgi_90 > 0:
        if pos == "FWD":
            xg_90, xa_90 = xgi_90 * 0.72, xgi_90 * 0.28
        elif pos == "MID":
            xg_90, xa_90 = xgi_90 * 0.48, xgi_90 * 0.52
        else:
            xg_90, xa_90 = xgi_90 * 0.30, xgi_90 * 0.70

    if pos == "FWD":
        att_base = (xg_90 * 5.1) + (xa_90 * 3.25)
    elif pos == "MID":
        att_base = (xg_90 * 5.0) + (xa_90 * 3.0) + (0.45 * xgi_90)
    elif pos == "DEF":
        att_base = (xg_90 * 6.0) + (xa_90 * 3.0) + (0.35 * xgi_90)
    else:
        att_base = 0.0

    if not is_talisman and att_base > 2.2:
        att_base = 2.2 + (att_base - 2.2) * 0.72
    elif is_talisman and pos in ("MID", "FWD"):
        att_base += 0.22

    if defcon_90 <= 0 or pos == "GK":
        defcon_pts = 0.0
    else:
        threshold = 10.0 if pos == "DEF" else 12.0
        defcon_pts = 2.0 / (1.0 + math.exp(-(defcon_90 - threshold) * 0.55))

    own_xgc = max(0.75, team_xgc_90.get(tm, 1.35))
    team_cs_base = max(0.20, min(0.42, 0.30 * (1.35 / own_xgc)))

    pp90 = min(8.5, (total_pts * 90.0) / mins)
    capped_form = min(7.5, max(0.0, form))
    pp_anchor = (0.68 * pp90) + (0.32 * capped_form)
    sample_scale = 1.0 if mins >= min_reliable_mins else max(0.25, mins / max(min_reliable_mins, 1))
    rotation_scale = 1.0 if mins_pct >= 55 else (0.35 + 0.65 * (mins_pct / 55.0))

    chance = p.get("chance_of_playing_next_round")
    news = (p.get("news") or "").lower()
    is_short_ban = ("suspended" in news) and (chance == 0)

    if is_talisman:
        att_fdr_map = {1: 1.15, 2: 1.07, 3: 1.00, 4: 0.94, 5: 0.88}
        opp_floor, opp_ceil = 0.92, 1.18
    else:
        att_fdr_map = {1: 1.22, 2: 1.11, 3: 1.00, 4: 0.85, 5: 0.72}
        opp_floor, opp_ceil = 0.84, 1.22

    cs_fdr_adj_map = {1: 0.11, 2: 0.05, 3: 0.00, 4: -0.07, 5: -0.12}
    gw_xpts_list = []

    for idx, fx in enumerate(next4[:4]):
        fdr = int(fx.get("fdr", 3))
        label = fx.get("label", "")
        opp = label.split()[0] if label else ""
        is_home = label.endswith(" H")
        opp_xgc = team_xgc_90.get(opp, 1.35)

        att_fdr_mult = att_fdr_map.get(fdr, 1.0)
        att_venue_mult = 1.06 if is_home else 0.95
        opp_xgc_mult = max(opp_floor, min(opp_ceil, opp_xgc / 1.35))
        att_pts = att_base * att_fdr_mult * att_venue_mult * opp_xgc_mult

        p_cs = max(0.08, min(0.55, team_cs_base + cs_fdr_adj_map.get(fdr, 0.0) + (0.06 if is_home else -0.06)))
        if pos == "DEF":
            cs_pts = 4.0 * p_cs
        elif pos == "GK":
            cs_pts = (4.0 * p_cs) + 0.65
        elif pos == "MID":
            cs_pts = 1.0 * p_cs
        else:
            cs_pts = 0.0

        model_fx = 2.0 + att_pts + cs_pts + defcon_pts
        blended_fx = ((0.78 * model_fx) + (0.22 * pp_anchor * (0.95 + 0.05 * att_fdr_mult))) * sample_scale * rotation_scale

        if idx == 0 and chance is not None:
            blended_fx *= max(0.0, min(1.0, float(chance) / 100.0))
        elif idx > 0 and chance == 0 and not is_short_ban:
            blended_fx *= 0.65

        if last_gw_flag == "benched_fit":
            blended_fx *= 0.72 if idx == 0 else 0.82
        elif last_gw_flag == "cameo_gi" and idx == 0:
            blended_fx *= 0.92

        gw_xpts_list.append(round(blended_fx, 1))

    xpts_next = gw_xpts_list[0] if gw_xpts_list else round(2.0 * sample_scale * rotation_scale, 1)
    xpts_4gw = round(sum(gw_xpts_list), 1)

    first_opp_mult = max(opp_floor, min(opp_ceil, opp_xgc_next / 1.35))
    first_home_mult = 1.06 if first_is_home else 0.96
    ceiling_bonus = min(1.5, xgi_90 * 1.40 * first_opp_mult * first_home_mult) * sample_scale * rotation_scale
    if is_talisman:
        ceiling_bonus = min(1.6, ceiling_bonus + 0.20)
    if chance is not None:
        ceiling_bonus *= max(0.0, min(1.0, float(chance) / 100.0))
    if last_gw_flag == "benched_fit":
        ceiling_bonus *= 0.72
    captain_score = round(xpts_next + ceiling_bonus, 2)

    return xpts_next, xpts_4gw, opp_xgc_next, captain_score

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
    next_gw = next(
        (e for e in events if datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00")) > now_utc),
        events[-1],
    )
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

    team_finished_last_gw = set()
    for f in gw_fixtures_map.get(curr_gw_num, []):
        if f.get("finished") or f.get("finished_provisional"):
            team_finished_last_gw.add(teams[f["team_h"]])
            team_finished_last_gw.add(teams[f["team_a"]])

    last_gw_live = {}
    try:
        live_res = requests.get(
            f"https://fantasy.premierleague.com/api/event/{curr_gw_num}/live/",
            timeout=20,
            headers=HEADERS,
        ).json()
        for el in live_res.get("elements", []):
            st = el.get("stats") or {}
            last_gw_live[el["id"]] = {
                "mins": int(st.get("minutes") or 0),
                "gi": int(st.get("goals_scored") or 0) + int(st.get("assists") or 0),
            }
    except Exception as e:
        print("Live GW fetch fallback:", e)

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
    team_xgc_90 = compute_team_xgc_90(bs["elements"], teams)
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
        pos = pos_map[p["element_type"]]
        form = safe_float(p.get("form"), 0.0)
        next4 = team_fixtures.get(tm, [])

        # Blend 55% static FPL FDR + 45% live 2026/27 opponent xGC/90 for attackers
        if next4:
            fdr_vals = []
            for fx in next4:
                static_fdr = safe_float(fx.get("fdr"), 3.0)
                if pos in ("MID", "FWD"):
                    opp_tm = fx["label"].split()[0]
                    opp_xgc = team_xgc_90.get(opp_tm, 1.35)
                    live_fdr = max(1.0, min(5.0, 3.0 + (1.35 - opp_xgc) * 2.5))
                    fdr_vals.append((0.55 * static_fdr) + (0.45 * live_fdr))
                else:
                    fdr_vals.append(static_fdr)
            avg_fdr = sum(fdr_vals) / len(fdr_vals)
        else:
            avg_fdr = 3.0

        fdr_mult = max(0.72, min(1.25, 1.0 + (3.0 - avg_fdr) * 0.18))
        pts_per_m = round(total_pts / price, 1) if price > 0 else 0.0
        mins_pct = min(100, round((mins / max_possible_mins) * 100))

        if mins >= min_reliable_mins:
            defcon_raw = p.get("defensive_contribution_per_90")
            if defcon_raw is not None:
                defcon_90 = round(safe_float(defcon_raw), 1)
            else:
                dc_tot = safe_float(p.get("defensive_contribution"), 0.0)
                defcon_90 = round((dc_tot * 90.0 / mins), 1)
            xg_90 = round(safe_float(p.get("expected_goals_per_90"), 0.0), 2)
            xa_90 = round(safe_float(p.get("expected_assists_per_90"), 0.0), 2)
            xgi_90 = round(safe_float(p.get("expected_goal_involvements_per_90"), 0.0), 2)
        else:
            defcon_90 = 0.0
            xg_90 = 0.0
            xa_90 = 0.0
            xgi_90 = 0.0

        pen_taker = p.get("penalties_order") == 1
        bps_90 = (safe_float(p.get("bps"), 0.0) * 90.0 / mins) if mins > 0 else 0.0
        ict_90 = (safe_float(p.get("ict_index"), 0.0) * 90.0 / mins) if mins > 0 else 0.0
        talisman_signals = int(pen_taker) + int(xgi_90 >= 0.55 or ict_90 >= 7.5) + int(price >= 9.0 or bps_90 >= 22.0)
        is_talisman = (mins >= 540) and (mins_pct >= 70) and (talisman_signals >= 2) and (pen_taker or price >= 9.0)

        chance = p.get("chance_of_playing_next_round")
        is_fit = chance is None or safe_float(chance, 100.0) >= 75.0
        played_gw = tm in team_finished_last_gw
        lg = last_gw_live.get(p["id"])
        last_gw_mins = lg["mins"] if (lg is not None and played_gw) else None
        last_gw_gi = lg["gi"] if (lg is not None and played_gw) else 0

        if played_gw and lg is not None and is_fit and last_gw_mins < 20:
            last_gw_flag = "cameo_gi" if last_gw_gi >= 1 else "benched_fit"
        else:
            last_gw_flag = None

        xpts_next, xpts_4gw, opp_xgc_next, captain_score = compute_approach_b_xpts(
            p, tm, pos, mins, mins_pct, total_pts, form, xg_90, xa_90, xgi_90, defcon_90,
            next4, team_xgc_90, min_reliable_mins, last_gw_flag, is_talisman
        )

        yellows = int(p.get("yellow_cards") or 0)
        price_pct = round(safe_float(p.get("price_change_percent"), 0.0))

        # Compressed Moneyball Score (0-99): eliminates xGI triple-counting & top-end inflation
        if mins < min_reliable_mins:
            mb_score = max(10, min(40, round(15 + (mins_pct * 0.6) + (form * 2.0))))
        else:
            dc_contrib = min(defcon_90, 10.0) * 0.75 * fdr_mult
            xgi_contrib = min(xgi_90, 1.2) * 25.0 * fdr_mult
            value_contrib = min(pts_per_m, 12.5) * 1.40 * (0.65 + 0.35 * fdr_mult)
            fdr_weight = 4.5 if is_talisman else 10.5
            fdr_bonus = (3.0 - avg_fdr) * fdr_weight
            xpts_bonus = min(xpts_4gw, 30.0) * 0.85
            talisman_bonus = 7.0 if is_talisman else 0.0
            raw_mb = (
                value_contrib
                + dc_contrib
                + xgi_contrib
                + xpts_bonus
                + talisman_bonus
                + (min(form, 7.5) * 1.4)
                + (mins_pct * 0.12)
                + fdr_bonus
            )
            if yellows == 4:
                raw_mb -= 4.0
            if last_gw_flag == "benched_fit":
                raw_mb -= 5.0
            if mins_pct < 50:
                raw_mb *= (0.65 + 0.7 * (mins_pct / 100.0))
            if raw_mb > 82.0:
                raw_mb = 82.0 + (raw_mb - 82.0) * 0.70
            mb_score = max(15, min(99, round(raw_mb)))

        cup_overlap = pre_cups.get(tm, [])
        t_info = turnaround_map.get(tm, {"min_turnaround_hrs": 168.0, "short_turnaround": False})
        congestion_risk = bool(cup_overlap) or t_info["short_turnaround"]

        item = {
            "id": p["id"],
            "name": p["web_name"],
            "full_name": f"{p['first_name']} {p['second_name']}",
            "team": tm,
            "pos": pos,
            "price": price,
            "total_pts": total_pts,
            "form": form,
            "xpts_next": xpts_next,
            "xpts_4gw": xpts_4gw,
            "captain_score": captain_score,
            "team_xgc_90": team_xgc_90.get(tm, 1.35),
            "opp_xgc_90": opp_xgc_next,
            "pts_per_m": pts_per_m,
            "defcon_90": defcon_90,
            "xgi_90": xgi_90,
            "minutes": mins,
            "mins_pct": mins_pct,
            "last_gw_mins": last_gw_mins,
            "last_gw_gi": last_gw_gi,
            "last_gw_flag": last_gw_flag,
            "yellows": yellows,
            "chance": chance,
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

        if item["news"] or yellows == 4 or form >= 6.5 or last_gw_flag == "benched_fit":
            flagged_for_digest.append({
                "name": item["name"], "team": tm, "news": item["news"],
                "yellows": yellows, "form": form, "cup": item["cup_overlap"],
                "turnaround_hrs": item["min_turnaround_hrs"],
                "last_gw_flag": last_gw_flag,
            })

    headlines = fetch_headlines()
    digest = build_digest(now_utc, next_gw, flagged_for_digest, cup_lines, turnaround_lines, headlines)

    snapshot = {
        "generated_at_utc": now_utc.isoformat(),
        "current_gw": curr_gw_num,
        "next_gw": next_gw["id"],
        "deadline_utc": next_gw["deadline_time"],
        "upcoming_events": [
            {"id": e["id"], "deadline_utc": e["deadline_time"]}
            for e in events
            if e["id"] >= next_gw["id"]
        ][:3],
        "team_xgc_90": team_xgc_90,
        "digest": digest,
        "players": sorted(elements_out, key=lambda x: x["mb_score"], reverse=True),
    }

    with open("market_snapshot.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False)
    print(f"Saved market_snapshot.json with {len(elements_out)} players for GW{next_gw['id']}.")

if __name__ == "__main__":
    main()
