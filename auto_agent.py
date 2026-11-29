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
MAX_CANDIDATES_FOR_GEMINI = 8
TARGET_TOTAL_ODDS = 1.80
BASE_STAKE = 1000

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


def fetch_espn_scoreboard(sport: str, league: str) -> List[Dict]:
    """Stáhne scoreboard pro danou ligu."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
    data = http_get(url)
    if not data:
        return []
    events = data.get("events", [])
    results = []
    for ev in events:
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
    """Kontroluje pending tikety a uzavírá je, pokud jsou obě zápasy dohrané (nebo jeden prohraný).
    Vrací True, pokud historie byla změněna."""
    match_lookup = {}
    for m in all_matches:
        key = normalize_team_name(m["match"])
        match_lookup[key] = m

    changed = False
    for ticket in history:
        if ticket.get("status") != "pending":
            continue

        all_finished = True
        ticket_won = True
        details = []

        for item in ticket.get("ticket", []):
            match_name = item.get("match", "")
            selection = item.get("selection", "")
            key = normalize_team_name(match_name)
            m = match_lookup.get(key)

            if not m or not is_match_finished(m):
                all_finished = False
                break

            home_s = m.get("home_score")
            away_s = m.get("away_score")
            item_won = evaluate_selection(selection, home_s, away_s)
            if not item_won:
                ticket_won = False

        if all_finished:
            ticket["status"] = "won" if ticket_won else "lost"
            ticket["evaluation_detail"] = details
            changed = True
            print(f"[TICKET] ID {ticket['id']} uzavřen jako {ticket['status']}")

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


def select_candidates(all_matches: List[Dict], used_matches: set) -> List[Dict]:
    """Vybere kandidáty z nadcházejících zápasů v časovém okně a kurzu 1.32–1.72."""
    now = datetime.datetime.now(datetime.timezone.utc)
    min_start = now + datetime.timedelta(minutes=LOOKAHEAD_MIN_MINUTES)
    max_start = now + datetime.timedelta(hours=LOOKAHEAD_HOURS)

    candidates = []

    for m in all_matches:
        if m.get("completed", False):
            continue
        start = m.get("start_time")
        if not start:
            continue
        if not (min_start <= start <= max_start):
            continue
        if normalize_team_name(m["match"]) in used_matches:
            continue

        odds = m.get("odds", {})
        sport = m.get("sport")
        selections = []

        if sport == "football":
            home = odds.get("home_1", 0)
            draw = odds.get("draw_x", 0)
            away = odds.get("away_2", 0)
            if home and draw and away:
                odds_1x, odds_x2, odds_1 = calculate_implied_odds(home, draw, away)
                # 1X
                if MIN_ODDS <= odds_1x <= MAX_ODDS:
                    selections.append(("1X (neprohra domácích)", odds_1x))
                # X2
                if MIN_ODDS <= odds_x2 <= MAX_ODDS:
                    selections.append(("X2 (neprohra hostů)", odds_x2))
                # silný domácí favorit 1
                if MIN_ODDS <= odds_1 <= MAX_ODDS and home < 1.6:  # silný favorit
                    selections.append(("Výhra domácích (1)", odds_1))
        else:
            # tenis, basketbal – čistá výhra 1 nebo 2
            home_ml = odds.get("home_1", 0)
            away_ml = odds.get("away_2", 0)
            if home_ml and MIN_ODDS <= home_ml <= MAX_ODDS:
                selections.append(("Výhra domácích (1)", home_ml))
            if away_ml and MIN_ODDS <= away_ml <= MAX_ODDS:
                selections.append(("Výhra hostů (2)", away_ml))

        for sel_name, sel_odds in selections:
            candidates.append({
                "match": m["match"],
                "league": m["league"],
                "sport": sport,
                "start_time": start.isoformat(),
                "selection": sel_name,
                "odds": sel_odds,
                "home": m["home"],
                "away": m["away"],
            })

    # seřadíme podle kurzu (blíže k 1.5 = bezpečnější) a limitujeme
    candidates.sort(key=lambda c: abs(c["odds"] - 1.5))
    return candidates[:20]  # vrátíme top 20 pro Gemini výběr


def build_gemini_prompt(candidates: List[Dict]) -> str:
    """Sestaví prompt pro Gemini."""
    today = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    cand_json = json.dumps(candidates, ensure_ascii=False, indent=2)

    return f"""Dnešní datum a čas: {today} (UTC).

Máš k dispozici {len(candidates)} kandidátů na sázku (všechny v kurzu 1.32–1.72, start za 10 min až 6 hodin).
Tvým úkolem je vyhodnotit každého kandidáta a vrátit JSON s hodnocením.

Kandidáti:
{cand_json}

Pravidla hodnocení:
- Fotbal: preferuj 1X/X2 u rovnocenných týmů, "Výhra domácích (1)" u jasných favoritů.
- Tenis/Basketbal: preferuj jasné favority s dobrým momentem.
- Penalizuj: nedostatek dat, néstabilní forma, chybějící klíčoví hráči, derby.
- Bonus: silná domácí forma, slabý hostitel, dobrá H2H historie.

Vrať VÝHRADNĚ platný JSON v této struktuře (žádný extra text, žádné markdown):
{{
  "evaluations": [
    {{
      "match": "Tým A vs Tým B",
      "selection": "1X (neprohra domácích)",
      "odds": 1.45,
      "score": 8,
      "keep": true,
      "reason": "Silná domácí forma, hosté bez výhry 5 kol."
    }},
    ...
  ]
}}

Hodnocení `score` 1–10 (10 = nejlepší). `keep` = true pokud je kandidát doporučen k tiketu. Maximálně 8 kandidátů s `keep: true`. Jazyk zdůvodnění: čeština."""


def call_gemini(prompt: str) -> Optional[Dict]:
    """Zavolá Gemini REST API s fallback modely."""
    models = [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
    ]

    if not GEMINI_API_KEY:
        print("[GEMINI] Chybí GEMINI_API_KEY")
        return None

    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.2,
                "maxOutputTokens": 2000,
            },
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status == 200:
                    result = json.loads(resp.read().decode("utf-8"))
                    text = result.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    if text:
                        parsed = json.loads(text)
                        print(f"[GEMINI] Úspěch s modelem {model}")
                        return parsed
                else:
                    err = resp.read().decode("utf-8")
                    print(f"[GEMINI] {model} vrátil {resp.status}: {err[:200]}")
        except urllib.error.HTTPError as e:
            print(f"[GEMINI] {model} HTTP chyba: {e.code} {e.reason}")
        except Exception as e:
            print(f"[GEMINI] {model} výjimka: {e}")
    return None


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
    print("=== Sazky Agent – start ===")
    print(f"[{datetime.datetime.now().isoformat()}] Načítám historii...")
    history = load_history()

    # 1. Stáhni všechny zápasy z ESPN
    print("[1/5] Stahuji zapasy z ESPN...")
    all_matches = []
    for league_key, (sport, league, league_name) in ESPN_LEAGUES.items():
        print(f"       {league_name} ({sport}/{league})...")
        matches = fetch_espn_scoreboard(sport, league)
        all_matches.extend(matches)
        time.sleep(0.2)  # být slušní k ESPN
    print(f"       Celkem načteno: {len(all_matches)} zápasů")

    # 2. Zkontroluj pending tikety
    print("[2/5] Kontroluji pending tikety...")
    if check_pending_tickets(history, all_matches):
        save_history(history)
        print("       Historie aktualizována (uzavřeny tikety).")

    # 3. Pokud žádný pending, vytvoří nový
    pending_exists = any(t.get("status") == "pending" for t in history)
    if pending_exists:
        print("[3/5] Existuje pending tiket – nový nevytvářím.")
    else:
        print("[3/5] Žádný pending tiket – hledám kandidáty...")
        used = get_used_matches(history)
        candidates = select_candidates(all_matches, used)
        print(f"       Nalezeno {len(candidates)} kandidátů v kurzu {MIN_ODDS}–{MAX_ODDS}")

        if candidates:
            print("[4/5] Posílám kandidáty do Gemini...")
            prompt = build_gemini_prompt(candidates[:MAX_CANDIDATES_FOR_GEMINI])
            gemini_result = call_gemini(prompt)

            if gemini_result and "evaluations" in gemini_result:
                evaluations = gemini_result["evaluations"]
                kept = [e for e in evaluations if e.get("keep")]
                print(f"       Gemini doporučilo {len(kept)} z {len(evaluations)} kandidátů")

                ticket_data = build_double_aku(evaluations)
                if ticket_data:
                    print("[5/5] Vytvářím nový Double AKU tiket...")
                    add_ticket_to_history(history, ticket_data)
                    save_history(history)
                    print(f"       Nový tiket ID {history[-1]['id']} uložen (kurz {ticket_data['total_odds']}).")
                    for item in ticket_data["ticket"]:
                        print(f"         • {item['match']} – {item['selection']} @ {item['odds']}")
                else:
                    print("       Nepodařilo se sestavit validní Double AKU (celkový kurz < 1.80 nebo málo kandidátů).")
            else:
                print("       Gemini nevrátilo použitelné výsledky.")
        else:
            print("       Žádní kandidáti nevyhovují kritériím.")

    # Ulož finální historii
    save_history(history)
    print("=== Sazky Agent – konec ===")


if __name__ == "__main__":
    main()