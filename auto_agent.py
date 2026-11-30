#!/usr/bin/env python3
"""
Autonomní sázkový agent – pobíhá 24/7 přes GitHub Actions.
Používá pouze standardní knihovny Pythonu (žádné externí závislosti).
Zdroj dat: veřejné ESPN JSON endpointy.
Hodnocení kandidátů: Gemini REST API (gemini-3.8-flash + zálohy).
"""

import urllib.request
import urllib.error
import json
import os
import re
import time
import datetime
import unicodedata
from typing import List, Dict, Any, Optional, Tuple
from zoneinfo import ZoneInfo

# ──────────────────────────────────────────────────────────────────────
# KONFIGURACE
# ──────────────────────────────────────────────────────────────────────
HISTORY_FILE = "tickets_history.json"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# Odstraníme vše kromě alfanumerických znaků, tečky, podtržítka a pomlčky
# (zachová tečku v klíčích typu AQ.Ab8...)
GEMINI_API_KEY = re.sub(r"[^A-Za-z0-9_.\-]", "", GEMINI_API_KEY)

# ESPN endpointy: sport/liga -> (sport, league, název pro logy)
# Pozn.: Fotbal je u ESPN pod 'soccer', ne 'football'
ESPN_LEAGUES = {
    # Fotbal – top ligy (soccer)
    "eng.1": ("soccer", "eng.1", "Premier League"),
    "esp.1": ("soccer", "esp.1", "La Liga"),
    "ger.1": ("soccer", "ger.1", "Bundesliga"),
    "ita.1": ("soccer", "ita.1", "Serie A"),
    "fra.1": ("soccer", "fra.1", "Ligue 1"),
    "ned.1": ("soccer", "ned.1", "Eredivisie"),
    "por.1": ("soccer", "por.1", "Primeira Liga"),
    "uefa.champions": ("soccer", "uefa.champions", "Liga mistrů"),
    "uefa.europa": ("soccer", "uefa.europa", "Evropská liga"),
    # Tenis
    "atp": ("tennis", "atp", "ATP"),
    "wta": ("tennis", "wta", "WTA"),
    # Basketbal
    "nba": ("basketball", "nba", "NBA"),
    "euroleague": ("basketball", "euroleague", "Euroleague"),
}

# Parametry výběru
MIN_ODDS = 1.32
MAX_ODDS = 1.72
LOOKAHEAD_HOURS = 6
LOOKAHEAD_MIN_MINUTES = 10
FOOTBALL_MARGIN = 0.94  # konzervativní marže pro dvojtipy
MAX_CANDIDATES_FOR_GEMINI = 20
MAX_SUGGESTIONS = 5
PRAGUE = ZoneInfo("Europe/Prague")
STAKE_PLAN = "bank_500_v1"
TARGET_TOTAL_ODDS = 1.80
BASE_STAKE = 1000
SUGGESTIONS_FILE = "candidate_suggestions.json"

# ──────────────────────────────────────────────────────────────────────
# POMOCNÉ FUNKCE
# ──────────────────────────────────────────────────────────────────────

def http_get(url: str, timeout: int = 15) -> Optional[Dict]:
    """Stáhne JSON z URL, vrátí dict nebo None při chybě."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; SazkyAgent/1.0)"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[HTTP] Chyba při {url}: {e}")
    return None


def normalize_team_name(name: str) -> str:
    """Normalizuje název týmu pro porovnávání (odstraní diakritiku, malá písmena, alfanumerické)."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = name.lower()
    # odstraní běžné suffixy
    for suffix in [" fc", " cf", " ssc", " ss", " ac", " sc", " 1907", " de", " hove & albion", " &", " united", " city", " town", " athletic", " atletico", " madrid", " barcelona", " munich", " munchen"]:
        name = name.replace(suffix, "")
    return "".join(c for c in name if c.isalnum())


def parse_espn_event(event: Dict, sport: str, league_name: str) -> Optional[Dict]:
    """Převede ESPN event na jednotný formát."""
    try:
        competitions = event.get("competitions", [])
        if not competitions:
            return None
        comp = competitions[0]
        competitors = comp.get("competitors", [])
        if len(competitors) != 2:
            return None

        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            return None

        home_name = home.get("team", {}).get("displayName", "")
        away_name = away.get("team", {}).get("displayName", "")
        status = comp.get("status", {}).get("type", {}).get("name", "").lower()
        completed = status in ("finished", "final", "completed")

        # čas začátku
        start_str = comp.get("date", "")
        try:
            start_dt = datetime.datetime.fromisoformat(start_str.replace("Z", "+00:00"))
        except Exception:
            start_dt = None

        # skóre
        home_score = int(home.get("score", "0")) if home.get("score") else None
        away_score = int(away.get("score", "0")) if away.get("score") else None

        # kurzy (ESPN někdy vrací odds v competitors nebo v odds[])
        odds_data = {}
        for odd in comp.get("odds", []):
            provider = odd.get("provider", {}).get("name", "").lower()
            if provider in ("draftkings", "fanduel", "betmgm", "caesars", "espn_bet"):
                items = odd.get("items", [])
                for item in items:
                    label = item.get("label", "").lower()
                    val = float(item.get("value", 0))
                    if label in ("1", "home", "home win") and "home_1" not in odds_data:
                        odds_data["home_1"] = val
                    elif label in ("x", "draw") and "draw_x" not in odds_data:
                        odds_data["draw_x"] = val
                    elif label in ("2", "away", "away win") and "away_2" not in odds_data:
                        odds_data["away_2"] = val
                    elif label in ("1x", "home_draw") and "home_draw" not in odds_data:
                        odds_data["home_draw"] = val
                    elif label in ("x2", "draw_away") and "draw_away" not in odds_data:
                        odds_data["draw_away"] = val

        # fallback: pokud ESPN nedává přímé kurzy, odhadneme z implicitních pravděpodobností
        # (pro tenista/basketbal není draw)
        if sport in ("tennis", "basketball") and "home_1" not in odds_data:
            # zkusíme moneyline z competitors
            home_ml = home.get("moneyline")
            away_ml = away.get("moneyline")
            if home_ml:
                odds_data["home_1"] = float(home_ml)
            if away_ml:
                odds_data["away_2"] = float(away_ml)

        return {
            "match": f"{home_name} vs {away_name}",
            "home": home_name,
            "away": away_name,
            "league": league_name,
            "sport": sport,
            "start_time": start_dt,
            "status": status,
            "completed": completed,
            "home_score": home_score,
            "away_score": away_score,
            "odds": odds_data,
            "event_id": event.get("id", ""),
        }
    except Exception as e:
        print(f"[PARSE] Chyba při parsování eventu: {e}")
        return None


def fetch_espn_scoreboard(sport: str, league: str, dates: str = "") -> List[Dict]:
    """Stáhne scoreboard pro ligu v požadovaném dvoudenním okně."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
    if dates:
        url += f"?dates={dates}"
    data = http_get(url)
    if not data:
        return []
    results = []
    for ev in data.get("events", []):
        parsed = parse_espn_event(ev, sport, league)
        if parsed:
            results.append(parsed)
    return results

def load_history() -> List[Dict]:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_history(history: List[Dict]) -> None:
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def get_used_matches(history: List[Dict]) -> set:
    """Vrátí sadu normalizovaných názvů zápasů, které už byly v historii (jakýkoliv stav)."""
    used = set()
    for t in history:
        for item in t.get("ticket", []):
            match_name = item.get("match", "")
            used.add(normalize_team_name(match_name))
    return used


def is_match_finished(match: Dict) -> bool:
    return match.get("completed", False)


def evaluate_selection(selection: str, home_score: Optional[int], away_score: Optional[int]) -> bool:
    """Vyhodnotí, zda daný tip vyhrál."""
    if home_score is None or away_score is None:
        return False
    sel = selection.lower()
    if "výhra domácích" in sel or sel.strip() == "1" or "home" in sel:
        return home_score > away_score
    if "výhra hostů" in sel or sel.strip() == "2" or "away" in sel:
        return away_score > home_score
    if "1x" in sel or "neprohra domácích" in sel:
        return home_score >= away_score
    if "x2" in sel or "neprohra hostů" in sel:
        return away_score >= home_score
    if "over 1.5" in sel:
        return (home_score + away_score) >= 2
    return False


def check_pending_tickets(history: List[Dict], all_matches: List[Dict]) -> bool:
    """Uzavře tiket hned při prohře jedné nohy, jinak po dokončení obou."""
    match_lookup = {normalize_team_name(m["match"]): m for m in all_matches}
    changed = False
    for ticket in history:
        if ticket.get("status") != "pending":
            continue
        all_finished = True
        ticket_lost = False
        details = []
        for item in ticket.get("ticket", []):
            m = match_lookup.get(normalize_team_name(item.get("match", "")))
            if not m or not is_match_finished(m):
                all_finished = False
                continue
            hs, aws = m.get("home_score"), m.get("away_score")
            if hs is None or aws is None:
                all_finished = False
                continue
            won = evaluate_selection(item.get("selection", ""), hs, aws)
            details.append({"match": item.get("match"), "home_score": hs, "away_score": aws, "won": won})
            if not won:
                ticket_lost = True
        if ticket_lost or (all_finished and len(details) == 2):
            ticket["status"] = "lost" if ticket_lost else "won"
            ticket["evaluation_detail"] = details
            changed = True
            print(f"[TICKET] ID {ticket.get('id')} uzavřen jako {ticket['status']}")
    return changed

def calculate_implied_odds(home: float, draw: float, away: float) -> Tuple[float, float, float]:
    """Vrátí (1X, X2, 1) s aplikovanou marží 0.94."""
    # Implicitní pravděpodobnosti
    p_h = 1.0 / home if home > 0 else 0
    p_d = 1.0 / draw if draw > 0 else 0
    p_a = 1.0 / away if away > 0 else 0
    total = p_h + p_d + p_a
    if total == 0:
        return (0.0, 0.0, 0.0)
    # Normalizované + marže
    margin = FOOTBALL_MARGIN
    odds_1x = margin / (p_h + p_d) if (p_h + p_d) > 0 else 0
    odds_x2 = margin / (p_d + p_a) if (p_d + p_a) > 0 else 0
    odds_1 = margin / p_h if p_h > 0 else 0
    return (round(odds_1x, 2), round(odds_x2, 2), round(odds_1, 2))


def get_session_window(now_utc: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Určí pevné pražské okno pro ranní, odpolední nebo večerní běh."""
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    local_now = now_utc.astimezone(PRAGUE)
    day = local_now.date()
    hour = local_now.hour
    if 6 <= hour < 12:
        session_id, label = "morning", "Dopolední"
        start = datetime.datetime.combine(day, datetime.time(6, 0), PRAGUE)
        end = datetime.datetime.combine(day, datetime.time(12, 0), PRAGUE)
    elif 12 <= hour < 20:
        session_id, label = "afternoon", "Odpolední"
        start = datetime.datetime.combine(day, datetime.time(12, 0), PRAGUE)
        end = datetime.datetime.combine(day, datetime.time(20, 0), PRAGUE)
    else:
        session_id, label = "evening", "Večerní a noční"
        start_day = day if hour >= 20 else day - datetime.timedelta(days=1)
        end_day = start_day + datetime.timedelta(days=1)
        start = datetime.datetime.combine(start_day, datetime.time(20, 0), PRAGUE)
        end = datetime.datetime.combine(end_day, datetime.time(6, 0), PRAGUE)
    lo = max(now_utc + datetime.timedelta(minutes=LOOKAHEAD_MIN_MINUTES), start.astimezone(datetime.timezone.utc))
    return {
        "id": session_id, "label": label,
        "window_start": start.astimezone(datetime.timezone.utc),
        "window_end": end.astimezone(datetime.timezone.utc),
        "from_utc": lo,
        "dates": f"{start:%Y%m%d}-{end:%Y%m%d}",
    }


def select_candidates(all_matches: List[Dict], used_matches: set, window: Dict[str, Any]) -> List[Dict]:
    """Vybere až 20 nepoužitých utkání v právě běžícím časovém okně."""
    lo, hi = window["from_utc"], window["window_end"]
    candidates = []
    for m in all_matches:
        start = m.get("start_time")
        if m.get("completed") or not start or not (lo <= start <= hi):
            continue
        if normalize_team_name(m.get("match", "")) in used_matches:
            continue
        sport = m.get("sport")
        options = ["1X", "X2", "1"] if sport == "soccer" else ["1", "2"]
        candidates.append({
            "event_id": m.get("event_id", ""), "match": m["match"],
            "home": m["home"], "away": m["away"], "league": m["league"],
            "sport": sport, "sport_key": m.get("sport_key", ""),
            "start_time": start.isoformat(), "selection_options": options,
            "session_id": window["id"], "session_label": window["label"]
        })
    candidates.sort(key=lambda c: c["start_time"])
    return candidates[:MAX_CANDIDATES_FOR_GEMINI]

def build_gemini_prompt(candidates: List[Dict]) -> str:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return f"""Jsi sportovní analytik. Aktuální čas UTC: {now}.
Pomocí Google Search vyhledej pro každý zápas dostupné aktuální informace: formu a výsledky, absenci/zranění, očekávané sestavy, vzájemné zápasy a kontext soutěže. Nevymýšlej fakta ani kurzy; pokud je důležitých informací málo, keep=false.
Dodrž nabídku selection_options u každého zápasu. Fotbal: 1X/X2 pro dvojtip, případně 1 pouze pro silného domácího favorita. Tenis/basketbal: pouze 1 nebo 2. Kurz v Tipsportu uživatel ověří ručně a musí být 1.32–1.72.
Vrať pouze JSON object: {{"evaluations":[{{"event_id":"...","score":1,"keep":false,"selection":"1X","reason":"česky"}}]}}. score 1–10, česky zdůvodni stručně, zahrň nejistotu. Ohodnoť všechny zápasy, ale vrať nejvýše 5 nejpravděpodobnějších tipů v sestupném pořadí score.
Kandidáti: {json.dumps(candidates, ensure_ascii=False)}"""

def call_gemini(prompt: str) -> Optional[Dict]:
    models = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-4-hydrogen"]
    if not GEMINI_API_KEY:
        print("[GEMINI] Chybí GEMINI_API_KEY")
        return None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2, "maxOutputTokens": 4000},
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                text = result.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                if text:
                    parsed = json.loads(text)
                    print(f"[GEMINI] Úspěch s modelem {model}")
                    return parsed
        except urllib.error.HTTPError as e:
            print(f"[GEMINI] {model} HTTP chyba: {e.code} {e.reason}")
        except Exception as e:
            print(f"[GEMINI] {model} výjimka: {e}")
    return None

def evaluate_gemini_suggestions(candidates: List[Dict], result: Optional[Dict]) -> List[Dict]:
    if not result or not isinstance(result.get("evaluations"), list):
        return []
    by_id = {str(c.get("event_id")): c for c in candidates}
    output = []
    for e in result["evaluations"]:
        c = by_id.get(str(e.get("event_id")))
        if not c or e.get("keep") is not True:
            continue
        selection = str(e.get("selection", "")).upper()
        if selection not in c["selection_options"]:
            continue
        try:
            score = max(1, min(10, int(e.get("score", 0))))
        except (TypeError, ValueError):
            continue
        reason = str(e.get("reason", "")).strip()[:500]
        if not reason:
            continue
        output.append({**c, "selection": selection, "score": score, "keep": True, "reason": reason})
    output.sort(key=lambda x: (-x["score"], x["start_time"]))
    return output[:MAX_SUGGESTIONS]

def save_suggestions(suggestions: List[Dict], error: str = "", window: Optional[Dict[str, Any]] = None) -> None:
    window = window or get_session_window()
    data = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "session": {
            "id": window["id"], "label": window["label"],
            "window_start": window["window_start"].isoformat(),
            "window_end": window["window_end"].isoformat(),
        },
        "candidate_count": window.get("candidate_count", 0),
        "odds_band": [MIN_ODDS, MAX_ODDS],
        "total_odds_minimum": TARGET_TOTAL_ODDS,
        "manual_odds_source": "Tipsport",
        "suggestions": suggestions[:MAX_SUGGESTIONS],
        "error": error,
    }
    with open(SUGGESTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def build_double_aku(evaluations: List[Dict]) -> Optional[Dict]:
    """Z vyhodnocených kandidátů (keep=true) sestaví nejlepší Double AKU (2 zápasy, celkový kurz >= 1.80)."""
    kept = [e for e in evaluations if e.get("keep") and e.get("score", 0) >= 5]
    if len(kept) < 2:
        return None

    # seřadíme podle score sestupně
    kept.sort(key=lambda x: x.get("score", 0), reverse=True)

    best_pair = None
    best_score = -1

    for i in range(len(kept)):
        for j in range(i + 1, len(kept)):
            a, b = kept[i], kept[j]
            # musí být různé zápasy
            if a["match"] == b["match"]:
                continue
            total_odds = round(a["odds"] * b["odds"], 2)
            if total_odds >= TARGET_TOTAL_ODDS:
                pair_score = a.get("score", 0) + b.get("score", 0)
                if pair_score > best_score:
                    best_score = pair_score
                    best_pair = (a, b, total_odds)

    if not best_pair:
        return None

    a, b, total_odds = best_pair
    return {
        "ticket": [
            {
                "match": a["match"],
                "league": a["league"],
                "selection": a["selection"],
                "odds": a["odds"],
                "confidence_reason": a["reason"],
            },
            {
                "match": b["match"],
                "league": b["league"],
                "selection": b["selection"],
                "odds": b["odds"],
                "confidence_reason": b["reason"],
            },
        ],
        "total_odds": total_odds,
        "analysis_summary": f"Double AKU z {len(kept)} doporučených kandidátů. Celkový kurz {total_odds} splňuje cíl ≥ {TARGET_TOTAL_ODDS}.",
    }


def add_ticket_to_history(history: List[Dict], ticket_data: Dict) -> None:
    """Přidá nový tiket do historie."""
    new_id = max([t.get("id", 0) for t in history], default=0) + 1
    entry = {
        "id": new_id,
        "date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "total_odds": ticket_data["total_odds"],
        "status": "pending",
        "ticket": ticket_data["ticket"],
        "summary": ticket_data["analysis_summary"],
        "base_stake": BASE_STAKE,
    }
    history.append(entry)


# ──────────────────────────────────────────────────────────────────────
# HLAVNÍ LOGIKA
# ──────────────────────────────────────────────────────────────────────

def main():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    window = get_session_window(now_utc)
    print(f"=== Sazky Agent – {window['label']} ({window['window_start'].astimezone(PRAGUE):%H:%M}–{window['window_end'].astimezone(PRAGUE):%H:%M} Praha) ===")
    history = load_history()
    all_matches = []
    for sport, league, league_name in ESPN_LEAGUES.values():
        print(f"[ESPN] {league_name} ({sport}/{league})")
        matches = fetch_espn_scoreboard(sport, league, window["dates"])
        for match in matches:
            match["sport_key"] = f"{sport}/{league}"
        all_matches.extend(matches)
        time.sleep(0.2)
    print(f"[ESPN] Načteno {len(all_matches)} událostí.")
    if check_pending_tickets(history, all_matches):
        print("[TIKETY] Aktualizovány výsledky ručně potvrzených tiketů.")
    save_history(history)

    candidates = select_candidates(all_matches, get_used_matches(history), window)
    window["candidate_count"] = len(candidates)
    print(f"[NÁVRHY] {len(candidates)} kandidátů v okně {window['label']} ({window['from_utc'].astimezone(PRAGUE):%H:%M}–{window['window_end'].astimezone(PRAGUE):%H:%M}).")
    if candidates and GEMINI_API_KEY:
        result = call_gemini(build_gemini_prompt(candidates))
        suggestions = evaluate_gemini_suggestions(candidates, result)
        error = "" if result else "Gemini analýza se nezdařila; zkuste další běh."
    else:
        suggestions = []
        error = "Chybí GEMINI_API_KEY." if not GEMINI_API_KEY else ""
    save_suggestions(suggestions, error, window)
    print(f"[GEMINI] Zveřejněno {len(suggestions)} nejlépe hodnocených tipů.")
    print("[TIKET] Tiket se ukládá až po výběru dvou tipů a ručním potvrzení v aplikaci.")
    print("=== Konec ===")


if __name__ == "__main__":
    main()
