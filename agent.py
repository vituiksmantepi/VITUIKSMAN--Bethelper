import json
import os
import statistics
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Helsinki")
API_KEY = os.environ.get("ODDS_API_KEY", "3bd0f0f6637d2e777be368822d8ad0c9")
BANKROLL = float(os.environ.get("BET_BANKROLL", "500.0"))
RISK_MULTIPLIER = float(os.environ.get("BET_RISK_MULTIPLIER", "0.25"))
MIN_ODDS = float(os.environ.get("BET_MIN_ODDS", "1.50"))
MAX_ODDS = float(os.environ.get("BET_MAX_ODDS", "12.0"))
MIN_PROB = float(os.environ.get("BET_MIN_PROB", "45.0"))
MIN_EDGE = float(os.environ.get("BET_MIN_EDGE", "0.0"))
PICKS_PER_RUN = int(os.environ.get("BET_PICKS_PER_RUN", "5"))

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "agent_daily_state.json"

# Vain tunnetut ETA-verovapaat bookkerit saa nimetä viestissä
TAX_FREE_ETA_KEYWORDS = [
    "coolbet", "unibet", "betsson", "nordicbet", "betsafe", "leovegas",
    "marathonbet", "epicbet", "mrgreen", "mr_green", "paf", "veikkaus",
    "williamhill_eu", "expekt", "rizk", "guts"
]


def load_daily_state(today_str: str) -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                return {
                    "date": today_str,
                    "sent_event_ids": list(dict.fromkeys(data.get("sent_event_ids", []))),
                }
        except Exception:
            pass
    return {"date": today_str, "sent_event_ids": []}


def save_daily_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_display_bookmaker_label(bm: dict) -> str:
    key = (bm.get("key") or "").lower()
    title = (bm.get("title") or "").strip()
    low_title = title.lower()
    if any(k in key or k in low_title for k in TAX_FREE_ETA_KEYWORDS):
        return f"{title} (ETA verovapaa)"
    # Ei-ETA-bookkereita ei koskaan nimetä viestissä
    return "ETA-verovapaa kasino"


def is_same_day_local(commence_iso: str, today_str: str) -> bool:
    if not commence_iso:
        return False
    try:
        dt = datetime.fromisoformat(commence_iso.replace("Z", "+00:00"))
        local_dt = dt.astimezone(TZ)
        return local_dt.strftime("%Y-%m-%d") == today_str
    except Exception:
        return False


def compute_stake(odds: float, prob_pct: float, bankroll: float, risk_mult: float) -> float:
    p = prob_pct / 100.0
    b = odds - 1.0
    if b <= 0 or p <= 0 or p >= 1:
        return 0.0
    full_kelly = (b * p - (1.0 - p)) / b
    stake_frac = full_kelly * risk_mult if full_kelly > 0 else 0.01
    raw = bankroll * stake_frac
    capped = min(raw, bankroll * 0.05)
    return max(1.0, round(capped, 2))


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "VITUIKSMAN-BETHELPER/1.3"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_all_sports() -> list:
    url = f"https://api.the-odds-api.com/v4/sports/?{urllib.parse.urlencode({'apiKey': API_KEY})}"
    data = fetch_json(url)
    return data if isinstance(data, list) else []


def fetch_odds_for_sport(sport_key: str) -> list:
    query = urllib.parse.urlencode({
        "regions": "eu,uk,us,au",
        "markets": "h2h",
        "oddsFormat": "decimal",
        "apiKey": API_KEY,
    })
    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/?{query}"
    data = fetch_json(url)
    return data if isinstance(data, list) else []


def collect_all_available_events() -> list:
    events = []
    seen_ids = set()

    # Haetaan ensin upcoming
    try:
        for ev in fetch_odds_for_sport("upcoming"):
            eid = ev.get("id")
            if eid and eid not in seen_ids:
                seen_ids.add(eid)
                events.append(ev)
    except Exception as e:
        print(f"Upcoming-haku epäonnistui: {e}")

    # Haetaan kaikki aktiiviset ei-outright-lajit kiertäen ryhmittäin (max 8 lisälajia per ajo kiintiön suojaamiseksi)
    try:
        sports = fetch_all_sports()
        active = [s for s in sports if s.get("active") and not s.get("has_outrights")]
        by_group = {}
        for s in active:
            grp = s.get("group") or "Muut"
            by_group.setdefault(grp, []).append(s.get("key"))

        selected_keys = []
        groups = list(by_group.keys())
        idx = 0
        while len(selected_keys) < 8 and any(by_group.values()):
            g = groups[idx % len(groups)]
            if by_group[g]:
                k = by_group[g].pop(0)
                if k and k != "upcoming" and k not in selected_keys:
                    selected_keys.append(k)
            idx += 1

        for skey in selected_keys:
            try:
                for ev in fetch_odds_for_sport(skey):
                    eid = ev.get("id")
                    if eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        events.append(ev)
            except Exception:
                continue
    except Exception as e:
        print(f"Lajien haku epäonnistui: {e}")

    return events


def build_daily_picks(events: list, today_str: str, sent_ids: set) -> list:
    candidates_by_event = {}

    for ev in events:
        ev_id = ev.get("id")
        if not ev_id or ev_id in sent_ids:
            continue
        if not is_same_day_local(ev.get("commence_time", ""), today_str):
            continue

        bms = ev.get("bookmakers") or []
        if not bms:
            continue

        odds_map = {}
        best_offer = {}

        for bm in bms:
            bm_label = get_display_bookmaker_label(bm)
            for mkt in (bm.get("markets") or []):
                if mkt.get("key") != "h2h":
                    continue
                for out in (mkt.get("outcomes") or []):
                    name = out.get("name")
                    price = float(out.get("price") or 0)
                    if not name or price < MIN_ODDS or price > MAX_ODDS:
                        continue
                    odds_map.setdefault(name, []).append(price)
                    if name not in best_offer or price > best_offer[name]["odds"]:
                        best_offer[name] = {
                            "odds": price,
                            "bookmaker": bm_label,
                        }

        if len(odds_map) < 2:
            continue

        implied = {name: 1.0 / statistics.median(prices) for name, prices in odds_map.items()}
        total_imp = sum(implied.values())
        if total_imp <= 0:
            continue

        match_label = f"{ev.get('away_team', 'Vieras')} - {ev.get('home_team', 'Koti')}"
        sport_label = ev.get("sport_title") or ev.get("sport_key") or "Urheilu"

        for name, offer in best_offer.items():
            true_prob = round((implied[name] / total_imp) * 100.0, 1)
            edge_pct = round(((true_prob / 100.0) * offer["odds"] - 1.0) * 100.0, 1)
            if true_prob < MIN_PROB or edge_pct < MIN_EDGE:
                continue

            stake = compute_stake(offer["odds"], true_prob, BANKROLL, RISK_MULTIPLIER)
            item = {
                "event_id": ev_id,
                "league": sport_label,
                "match": match_label,
                "selection": f"{name} voittaa",
                "bookmaker": offer["bookmaker"],
                "odds": round(offer["odds"], 2),
                "true_prob": true_prob,
                "edge_pct": edge_pct,
                "stake": stake,
            }

            if ev_id not in candidates_by_event or item["edge_pct"] > candidates_by_event[ev_id]["edge_pct"]:
                candidates_by_event[ev_id] = item

    all_cands = sorted(candidates_by_event.values(), key=lambda x: x["edge_pct"], reverse=True)
    picked = []
    used_events = set()
    used_leagues = set()

    # Ensin mahdollisimman monta eri lajia
    for c in all_cands:
        if len(picked) >= PICKS_PER_RUN:
            break
        if c["league"] not in used_leagues and c["event_id"] not in used_events:
            picked.append(c)
            used_leagues.add(c["league"])
            used_events.add(c["event_id"])

    # Täydennetään viiteen parhailla jäljellä olevilla saman päivän kohteilla
    for c in all_cands:
        if len(picked) >= PICKS_PER_RUN:
            break
        if c["event_id"] not in used_events:
            picked.append(c)
            used_events.add(c["event_id"])

    return picked


def format_message(picks: list, now_local: datetime) -> str:
    slot_label = now_local.strftime("%H:%M")
    today_label = now_local.strftime("%d.%m.%Y")
    if not picks:
        return (
            f"VITUIKSMÄN -BETHELPER ({today_label} klo {slot_label})\n"
            f"Tälle 2h erälle ei löytynyt uusia saman päivän kohteita (kerroin {MIN_ODDS:.2f}+, todnäk {MIN_PROB:.0f}%+)."
        )

    lines = [
        f"VITUIKSMÄN -BETHELPER ({today_label} klo {slot_label})",
        f"2h erä – {len(picks)} kohdetta (kerroin {MIN_ODDS:.2f}+, todnäk {MIN_PROB:.0f}%+):",
        ""
    ]

    for idx, p in enumerate(picks, start=1):
        lines.append(f"{idx}) {p['match']} [{p['league']}]")
        lines.append(f"   Valinta: {p['selection']} @ {p['odds']:.2f} ({p['bookmaker']})")
        lines.append(f"   Todnäk: {p['true_prob']:.1f} % | Etu: +{p['edge_pct']:.1f} % | Panos: {p['stake']:.2f} €")
        lines.append("")

    return "\n".join(lines).strip()


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram-ympäristömuuttujat puuttuvat – tulostetaan vain lokiin:")
        print(text)
        return

    chat_ids = [c.strip() for c in TELEGRAM_CHAT_ID.split(",") if c.strip()]
    endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    for cid in chat_ids:
        payload = urllib.parse.urlencode({
            "chat_id": cid,
            "text": text,
        }).encode("utf-8")
        req = urllib.request.Request(endpoint, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()


def main() -> None:
    now_local = datetime.now(timezone.utc).astimezone(TZ)
    today_str = now_local.strftime("%Y-%m-%d")
    state = load_daily_state(today_str)
    sent_set = set(state["sent_event_ids"])

    events = collect_all_available_events()
    picks = build_daily_picks(events, today_str, sent_set)

    msg = format_message(picks, now_local)
    send_telegram(msg)

    for p in picks:
        if p["event_id"] not in sent_set:
            state["sent_event_ids"].append(p["event_id"])
            sent_set.add(p["event_id"])

    save_daily_state(state)


if __name__ == "__main__":
    main()