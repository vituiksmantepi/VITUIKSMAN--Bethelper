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
MIN_PROB = float(os.environ.get("BET_MIN_PROB", "45.0"))
MIN_EDGE = float(os.environ.get("BET_MIN_EDGE", "1.0"))
PICKS_PER_RUN = 3

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "agent_daily_state.json"

BLOCKED_BOOKMAKERS = [
    "1xbet", "1x_bet", "1xbit", "melbet", "22bet", "mostbet", "parimatch",
    "betwinner", "stake", "bovada", "draftkings", "fanduel", "betmgm",
    "caesars", "pointsbet", "espnbet", "sportsbet", "tab", "neds",
    "betfair_ex_eu", "betfair_ex_uk", "betfair_ex_au", "betfair_ex_us",
    "smarkets", "matchbook", "betdaq"
]

ALLOWED_ETA_KEYWORDS = [
    "coolbet", "unibet", "betsson", "nordicbet", "betsafe", "leovegas",
    "marathonbet", "epicbet", "mrgreen", "mr_green", "paf", "veikkaus",
    "williamhill_eu", "expekt", "rizk", "guts", "kambi"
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


def is_allowed_eta(bm: dict) -> bool:
    key = (bm.get("key") or "").lower()
    title = (bm.get("title") or "").lower()
    if any(b in key or b in title for b in BLOCKED_BOOKMAKERS):
        return False
    return any(k in key or k in title for k in ALLOWED_ETA_KEYWORDS)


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
    if full_kelly <= 0:
        return 0.0
    raw = bankroll * full_kelly * risk_mult
    capped = min(raw, bankroll * 0.05)
    return max(1.0, round(capped, 2))


def fetch_upcoming_odds() -> list:
    query = urllib.parse.urlencode({
        "regions": "eu",
        "markets": "h2h",
        "oddsFormat": "decimal",
        "apiKey": API_KEY,
    })
    url = f"https://api.the-odds-api.com/v4/sports/upcoming/odds/?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "VITUIKSMAN-BETHELPER/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_daily_picks(events: list, today_str: str, sent_ids: set) -> list:
    candidates_by_event = {}

    for ev in events:
        ev_id = ev.get("id")
        if not ev_id or ev_id in sent_ids:
            continue
        if not is_same_day_local(ev.get("commence_time", ""), today_str):
            continue

        bms = [bm for bm in (ev.get("bookmakers") or []) if is_allowed_eta(bm)]
        if not bms:
            continue

        odds_map = {}
        best_offer = {}

        for bm in bms:
            for mkt in (bm.get("markets") or []):
                if mkt.get("key") != "h2h":
                    continue
                for out in (mkt.get("outcomes") or []):
                    name = out.get("name")
                    price = float(out.get("price") or 0)
                    if not name or price <= 1.05 or price > 5.0:
                        continue
                    odds_map.setdefault(name, []).append(price)
                    if name not in best_offer or price > best_offer[name]["odds"]:
                        best_offer[name] = {
                            "odds": price,
                            "bookmaker": f"{bm.get('title')} (ETA)",
                        }

        if len(odds_map) < 2:
            continue

        implied = {name: 1.0 / statistics.median(prices) for name, prices in odds_map.items()}
        total_imp = sum(implied.values())
        if total_imp <= 0:
            continue

        match_label = f"{ev.get('away_team', 'Vieras')} - {ev.get('home_team', 'Koti')}"
        league = ev.get("sport_title") or ev.get("sport_key") or "Urheilu"

        for name, offer in best_offer.items():
            true_prob = round((implied[name] / total_imp) * 100.0, 1)
            edge_pct = round(((true_prob / 100.0) * offer["odds"] - 1.0) * 100.0, 1)
            if true_prob < MIN_PROB or edge_pct < MIN_EDGE:
                continue

            stake = compute_stake(offer["odds"], true_prob, BANKROLL, RISK_MULTIPLIER)
            item = {
                "event_id": ev_id,
                "league": league,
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

    ranked = sorted(candidates_by_event.values(), key=lambda x: x["edge_pct"], reverse=True)
    return ranked[:PICKS_PER_RUN]


def format_message(picks: list, now_local: datetime) -> str:
    slot_label = now_local.strftime("%H:%M")
    today_label = now_local.strftime("%d.%m.%Y")
    if not picks:
        return (
            f"VITUIKSMÄN -BETHELPER ({today_label} klo {slot_label})\n"
            f"Tälle erälle ei löytynyt uusia ehtojen mukaisia ETA-matseja."
        )

    lines = [
        f"VITUIKSMÄN -BETHELPER ({today_label} klo {slot_label})",
        f"Päivän erä – {len(picks)} uutta matsia (ETA verovapaa):",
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

    endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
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

    events = fetch_upcoming_odds()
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
