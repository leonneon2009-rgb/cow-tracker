"""
Call of War Tracker (Telegram bot with buttons).

Hosting: Render (free web service) + Upstash Redis (free storage).
All settings come from environment variables - see the steps in the chat.
"""
import os
import re
import json
import time
import hashlib
import secrets
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from bs4 import BeautifulSoup

# ---------------- SETTINGS ----------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
REDIS_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
OWNER_ENV = os.getenv("OWNER_CHAT_ID", "").strip()          # optional
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL_MINUTES", "30")) * 60

BASE_URL = "https://kr-cowstats.com"
GAMES_URL = f"{BASE_URL}/games_list"
REQUEST_TIMEOUT = 20
REQUEST_DELAY_SECONDS = 0.8
MAX_GAMES_PER_SCAN = int(os.getenv("MAX_GAMES_PER_SCAN", "400"))
# Which maps to scan. Several filters separated by "|"; "all" scans everything.
_filter_raw = os.getenv("SCENARIO_FILTER", "World at War [x4]").strip()
SCENARIO_FILTERS = (
    [] if _filter_raw.lower() in ("", "all", "*")
    else [s.strip().casefold() for s in _filter_raw.split("|") if s.strip()]
)
HEADERS = {"User-Agent": "CallOfWarTracker/2.0 (personal tracking bot)"}

# Games (by scenario text) whose appearance in the list should trigger a notification, e.g. x24 speed.
WATCH_PATTERNS = [s.strip().casefold() for s in os.getenv("WATCH_PATTERN", "[x24]").split("|") if s.strip()]
WATCH_INTERVAL = int(os.getenv("WATCH_INTERVAL_MINUTES", "5")) * 60
# What counts as "x4 games" in the "Игры сейчас" counter (same as the scan filter by default).
X4_PATTERNS = SCENARIO_FILTERS or ["world at war [x4]"]
WATCH_LABEL = " | ".join(s.strip() for s in os.getenv("WATCH_PATTERN", "[x24]").split("|") if s.strip())
X4_LABEL = (" | ".join(s.strip() for s in _filter_raw.split("|") if s.strip())
            if SCENARIO_FILTERS else "World at War [x4]")

GAME_CAPACITY = int(os.getenv("GAME_CAPACITY", "100"))             # default players per game, for the "N/100" display
# Different player limits per map: "pattern=number | pattern=number" (matched against the scenario name)
CAPACITY_RULES = []
for _part in os.getenv("CAPACITY_RULES", "[x24]=22").split("|"):
    _pat, _, _num = _part.rpartition("=")
    if _pat.strip() and _num.strip().isdigit():
        CAPACITY_RULES.append((_pat.strip().casefold(), int(_num)))
FORCE_COOLDOWN = int(os.getenv("FORCE_COOLDOWN_SECONDS", "120"))   # min pause between manual scans
MAX_USERS = int(os.getenv("MAX_USERS", "20"))                       # invited people, besides the owner

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
# Spare models (stable Gemini IDs from Google's model list), used when the main one is overloaded or unavailable.
GEMINI_FALLBACKS = ([m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()]
                    or ["gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash"])
CALC_COOLDOWN = int(os.getenv("CALC_COOLDOWN_SECONDS", "30"))      # pause between calculations in one chat
CALC_DAILY_LIMIT = int(os.getenv("CALC_DAILY_LIMIT", "40"))        # calculations per chat per day (free Gemini limits)
DEFAULT_SPEED = int(os.getenv("DEFAULT_GAME_SPEED", "4"))

try:
    import calc
except Exception:          # the bot still works without the calculator file
    calc = None

WEBHOOK_PATH = "/tg"
SECRET = hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()[:40]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cow_tracker")

SCAN_LOCK = threading.Lock()
FORCE_SCAN = threading.Event()


# ---------------- SITE PARSER ----------------

def normalize_nickname(value: str) -> str:
    return " ".join(value.strip().split()).casefold()


def fetch_html(url: str) -> str:
    response = requests.get(
        url,
        headers=HEADERS,
        timeout=REQUEST_TIMEOUT
    )
    if response.status_code == 429:
        raise RuntimeError("Сайт вернул HTTP 429 (слишком частые запросы).")
    response.raise_for_status()
    return response.text


GAME_LINK = re.compile(r"/(\d{8})/?$")
DATE_TIME = r"\d{2}-\d{2}-\d{4}\s+\d{2}:\d{2}:\d{2}"


def _row_text(anchor) -> str:
    """Text of the widest container that still holds exactly this one game link (a table row / list item / div row)."""
    best = anchor
    node = anchor
    while node.parent is not None and node.parent.name not in ("[document]", "html", "body"):
        node = node.parent
        ids = {
            m.group(1)
            for x in node.find_all("a", href=True)
            for m in [GAME_LINK.search(x["href"].strip())]
            if m
        }
        if len(ids) > 1:
            break
        best = node
    return best.get_text(" ", strip=True)


def parse_games_list(html: str):
    """Return game records (id, server, scenario) from the Games List page."""
    soup = BeautifulSoup(html, "html.parser")
    games = {}
    for a in soup.find_all("a", href=True):
        m = GAME_LINK.search(a["href"].strip())
        if not m:
            continue
        gid = m.group(1)
        text = _row_text(a)
        text = text.split(gid, 1)[1] if gid in text else text

        server, scenario = "Unknown", "Unknown scenario"
        day = start = slots = power = None
        # table layout: <scrap date> <server> <scenario> <game day> <start date> <open slots> <avg power>
        t = re.search(
            DATE_TIME + r"\s+(\S+)\s+(.+?)\s+(\d+)\s+(" + DATE_TIME + r")(?:\s+(\d+))?(?:\s+(\d+(?:\.\d+)?))?",
            text,
        )
        if t:
            server, scenario = t.group(1), t.group(2).strip()
            day, start = int(t.group(3)), t.group(4)
            slots = int(t.group(5)) if t.group(5) else None
            power = t.group(6)
        else:
            # labelled layout: "server: EN - game day: 1, Scenario: X. Start Date: ..."
            s1 = re.search(r"server:\s*(\S+)", text)
            s2 = re.search(r"Scenario:\s*(.+?)\.\s*Start Date", text)
            if s1:
                server = s1.group(1)
            if s2:
                scenario = s2.group(1).strip()
        games[gid] = {"id": gid, "server": server, "scenario": scenario,
                      "day": day, "start": start, "slots": slots, "power": power}
    return list(games.values())


def parse_game_players(html: str):
    """
    Read the map's participant table by column names, not fixed positions.
    Relevant columns: PlayerID, Name, Nation Name, Alliance ("N/A" means no alliance).
    """
    soup = BeautifulSoup(html, "html.parser")

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue

        header_cells = rows[0].find_all(["th", "td"])
        headers = [
            re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).casefold()
            for cell in header_cells
        ]

        if "name" not in headers or "playerid" not in headers:
            continue

        name_index = headers.index("name")
        nation_index = headers.index("nation name") if "nation name" in headers else None
        alliance_index = headers.index("alliance") if "alliance" in headers else None

        players = []
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if len(cells) <= name_index:
                continue

            nickname = cells[name_index].get_text(" ", strip=True)
            if not nickname or nickname.casefold() == "ai":
                continue

            nation = ""
            if nation_index is not None and len(cells) > nation_index:
                nation = cells[nation_index].get_text(" ", strip=True)

            alliance = ""
            if alliance_index is not None and len(cells) > alliance_index:
                alliance = cells[alliance_index].get_text(" ", strip=True)
                if alliance.strip().casefold() in ("n/a", "-", "none"):
                    alliance = ""

            players.append({
                "nickname": nickname,
                "nickname_key": normalize_nickname(nickname),
                "nation": nation,
                "alliance": alliance,
                "alliance_key": normalize_nickname(alliance) if alliance else "",
            })

        return players

    raise ValueError("Таблица игроков не найдена на странице игры.")


# ---------------- STORAGE (Upstash Redis over HTTPS) ----------------

def r(*cmd):
    resp = requests.post(
        REDIS_URL,
        headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
        json=[str(c) for c in cmd],
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(data["error"])
    return data.get("result") if isinstance(data, dict) else data


def hgetall(key):
    res = r("HGETALL", key)
    if isinstance(res, dict):
        return res
    res = res or []
    return {res[i]: res[i + 1] for i in range(0, len(res) - 1, 2)}


def nick_id(nickname: str) -> str:
    return hashlib.sha1(normalize_nickname(nickname).encode("utf-8")).hexdigest()[:10]


def alliance_id(name: str) -> str:
    return hashlib.sha1(("a|" + normalize_nickname(name)).encode("utf-8")).hexdigest()[:10]


# ---------------- TELEGRAM ----------------

def tg(method, **params):
    params = {k: v for k, v in params.items() if v is not None}
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            json=params,
            timeout=40,
        )
        data = resp.json()
        if not data.get("ok"):
            log.warning("Telegram %s failed: %s", method, data)
            return None
        return data.get("result")
    except Exception:
        log.exception("Telegram %s error", method)
        return None


def send(chat_id, text, markup=None):
    return tg(
        "sendMessage",
        chat_id=chat_id,
        text=text[:4000],
        reply_markup=markup,
        disable_web_page_preview=True,
    )


BTN_ADD = "➕ Добавить ник"
BTN_DEL = "➖ Удалить ник"
BTN_ADD_ALLY = "🛡 Добавить альянс"
BTN_DEL_ALLY = "🗑 Удалить альянс"
BTN_GAMES = "📊 Игры сейчас"
BTN_WATCH = "🔔 Новые игры x24"
BTN_LIST = "📋 Мои цели"
BTN_MAPS = "🗺 Карты"
BTN_SCAN = "🔄 Проверить сейчас"
BTN_STATUS = "ℹ️ Статус"
BTN_ACCESS = "👥 Доступ"
BTN_CALC = "⚔️ Калькулятор боя"

# старые названия кнопок (чтобы прежняя клавиатура продолжала работать)
LEGACY_BUTTONS = {"📋 Мои ники": BTN_LIST, "🗺 Карты игрока": BTN_MAPS}

MENU = {
    "keyboard": [
        [{"text": BTN_ADD}, {"text": BTN_DEL}],
        [{"text": BTN_ADD_ALLY}, {"text": BTN_DEL_ALLY}],
        [{"text": BTN_GAMES}, {"text": BTN_WATCH}],
        [{"text": BTN_LIST}, {"text": BTN_MAPS}],
        [{"text": BTN_CALC}],
        [{"text": BTN_SCAN}, {"text": BTN_STATUS}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def menu(chat_id):
    """The owner gets one extra button for managing access."""
    if is_owner(chat_id):
        return {**MENU, "keyboard": MENU["keyboard"] + [[{"text": BTN_ACCESS}]]}
    return MENU


def target_buttons(nicks=None, allis=None, prefix_nick="maps", icon_nick="👤",
                   prefix_ally="mapsa", icon_ally="🛡"):
    rows = []
    for nid, display in sorted((nicks or {}).items(), key=lambda kv: kv[1].casefold()):
        rows.append([{"text": f"{icon_nick} {display}"[:60], "callback_data": f"{prefix_nick}:{nid}"}])
    for aid, display in sorted((allis or {}).items(), key=lambda kv: kv[1].casefold()):
        rows.append([{"text": f"{icon_ally} {display}"[:60], "callback_data": f"{prefix_ally}:{aid}"}])
    return {"inline_keyboard": rows}


def ago(ts):
    if not ts:
        return "ещё не было"
    minutes = int((time.time() - float(ts)) // 60)
    if minutes < 1:
        return "только что"
    if minutes < 60:
        return f"{minutes} мин назад"
    return f"{minutes // 60} ч {minutes % 60} мин назад"


# ---------------- SCANNER ----------------

_OWNER_CACHE = {}
_BOT_NAME = {}


def get_owner():
    if OWNER_ENV:
        return OWNER_ENV
    if "v" not in _OWNER_CACHE:
        val = r("GET", "cow:owner")
        if val is None:
            return None
        _OWNER_CACHE["v"] = val
    return _OWNER_CACHE["v"]


def is_owner(uid):
    owner = get_owner()
    return owner is not None and str(owner) == str(uid)


def is_authorized(uid):
    return is_owner(uid) or bool(r("HEXISTS", "cow:users", str(uid)))


def K(uid, name):
    """Redis key for one person's own data. The owner keeps the original keys (cow:nicks ...)."""
    return f"cow:{name}" if is_owner(uid) else f"cow:u{uid}:{name}"


def all_users():
    owner = get_owner()
    users = [str(owner)] if owner else []
    users += [u for u in hgetall("cow:users") if u != str(owner)]
    return users


def user_label(user):
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    username = user.get("username")
    if name and username:
        return f"{name} (@{username})"
    return name or (f"@{username}" if username else str(user.get("id", "?")))


def bot_username():
    if "v" not in _BOT_NAME:
        me = tg("getMe")
        if not me or not me.get("username"):
            return None
        _BOT_NAME["v"] = me["username"]
    return _BOT_NAME["v"]


def remove_user(uid):
    uid = str(uid)
    if is_owner(uid):
        return
    for hash_name in ("nicks", "allis"):
        for tid in hgetall(K(uid, hash_name)):
            r("DEL", K(uid, f"seen:{tid}"))
    for name in ("nicks", "allis", "cur", "pending"):
        r("DEL", K(uid, name))
    r("SREM", "cow:watchers", uid)
    r("HDEL", "cow:users", uid)


def register_failure(reason):
    log.warning("Scan failed: %s", reason)
    fails = int(r("INCR", "cow:fails") or 0)
    r("SET", "cow:last_error", reason[:200])
    if fails == 3:
        owner = get_owner()
        if owner:
            send(owner, "⚠️ Три проверки подряд не удались: не могу прочитать сайт kr-cowstats.com.\n"
                        f"Причина: {reason[:150]}\nБот продолжит пробовать.")


def notify_match(owner, display, game, item):
    send(
        owner,
        "🚨 Игрок найден в карте!\n\n"
        f"👤 {display}\n"
        f"🗺 Карта: {item['scenario']}\n"
        f"🌐 Сервер: {item['server']}\n"
        f"🏳 Страна: {item['nation'] or 'не указана'}\n"
        f"🆔 Game ID: {item['id']}\n\n"
        f"🔗 {BASE_URL}/{item['id']}",
    )


def notify_alliance(owner, display, item, new_members):
    members = item.get("members", [])
    lines = [
        "• " + m["nickname"] + (f" ({m['nation']})" if m.get("nation") else "")
        for m in new_members[:15]
    ]
    if len(new_members) > 15:
        lines.append(f"…и ещё {len(new_members) - 15}")
    send(
        owner,
        "🛡 Альянс найден в карте!\n\n"
        f"Альянс: {display}\n"
        f"🗺 Карта: {item['scenario']}\n"
        f"🌐 Сервер: {item['server']}\n"
        f"🆔 Game ID: {item['id']}\n"
        f"👥 Игроков альянса в карте: {len(members)}\n\n"
        "Новые игроки:\n" + "\n".join(lines) + "\n\n"
        f"🔗 {BASE_URL}/{item['id']}",
    )


def _scan():
    targets = {}
    for uid in all_users():
        nicks, allis = hgetall(K(uid, "nicks")), hgetall(K(uid, "allis"))
        if nicks or allis:
            targets[uid] = (nicks, allis)
    if not targets:
        return

    wanted_nick, wanted_ally = {}, {}
    for uid, (nicks, allis) in targets.items():
        for nid, display in nicks.items():
            wanted_nick.setdefault(normalize_nickname(display), []).append((uid, nid))
        for aid, display in allis.items():
            wanted_ally.setdefault(normalize_nickname(display), []).append((uid, aid))

    try:
        all_games = parse_games_list(fetch_html(GAMES_URL))
        if not all_games:
            raise RuntimeError("На странице Games List не найдено игр (возможно, сменилась разметка).")
        if SCENARIO_FILTERS:
            if all(g["scenario"] == "Unknown scenario" for g in all_games):
                raise RuntimeError("Не удалось прочитать названия карт в списке игр (возможно, сменилась разметка).")
            games = [g for g in all_games
                     if any(f in g["scenario"].casefold() for f in SCENARIO_FILTERS)]
        else:
            games = all_games
        games = games[:MAX_GAMES_PER_SCAN]
    except Exception as exc:
        register_failure(str(exc))
        return

    found_n = {(uid, nid): {} for uid, (nicks, _) in targets.items() for nid in nicks}
    found_a = {(uid, aid): {} for uid, (_, allis) in targets.items() for aid in allis}
    failed = set()
    read = 0
    for index, game in enumerate(games):
        players = []
        try:
            players = parse_game_players(fetch_html(f"{BASE_URL}/{game['id']}"))
            read += 1
        except Exception as exc:
            failed.add(game["id"])
            log.warning("Игра %s не прочитана: %s", game["id"], exc)
        for p in players:
            for key in wanted_nick.get(p["nickname_key"], []):
                found_n[key][game["id"]] = {
                    "id": game["id"],
                    "scenario": game["scenario"],
                    "server": game["server"],
                    "nation": p["nation"],
                }
            if p["alliance_key"]:
                for key in wanted_ally.get(p["alliance_key"], []):
                    item = found_a[key].setdefault(game["id"], {
                        "id": game["id"],
                        "scenario": game["scenario"],
                        "server": game["server"],
                        "members": [],
                    })
                    item["members"].append({"nickname": p["nickname"], "nation": p["nation"]})
        if index < len(games) - 1:
            time.sleep(REQUEST_DELAY_SECONDS)

    if read == 0 and games:
        register_failure("Не удалось прочитать ни одной страницы игры.")
        return

    new_matches = 0
    for uid in targets:
        if not is_authorized(uid):      # доступ могли отозвать во время проверки
            continue
        cur_key = K(uid, "cur")
        for nid, display in hgetall(K(uid, "nicks")).items():
            key = (uid, nid)
            if key not in found_n:
                continue  # добавлен во время проверки: попадёт в следующую
            items = found_n[key]
            if failed:
                for it in json.loads(r("HGET", cur_key, nid) or "[]"):
                    if it["id"] in failed and it["id"] not in items:
                        items[it["id"]] = it
            r("HSET", cur_key, nid, json.dumps(list(items.values()), ensure_ascii=False))
            for gid, item in items.items():
                if r("SADD", K(uid, f"seen:{nid}"), gid) == 1:
                    new_matches += 1
                    notify_match(uid, display, gid, item)
        for aid, display in hgetall(K(uid, "allis")).items():
            key = (uid, aid)
            if key not in found_a:
                continue
            items = found_a[key]
            if failed:
                for it in json.loads(r("HGET", cur_key, aid) or "[]"):
                    if it["id"] in failed and it["id"] not in items:
                        items[it["id"]] = it
            r("HSET", cur_key, aid, json.dumps(list(items.values()), ensure_ascii=False))
            for gid, item in items.items():
                new_members = []
                for mem in item.get("members", []):
                    if r("SADD", K(uid, f"seen:{aid}"), f"{gid}|{normalize_nickname(mem['nickname'])}") == 1:
                        new_members.append(mem)
                if new_members:
                    new_matches += 1
                    notify_alliance(uid, display, item, new_members)

    r("SET", "cow:fails", "0")
    r("SET", "cow:last_ok", str(time.time()))
    r("SET", "cow:stats", json.dumps({"listed": len(games), "total": len(all_games), "read": read, "errors": len(failed)}))
    log.info("Scan ok: users=%s listed=%s read=%s errors=%s new=%s",
             len(targets), len(games), read, len(failed), new_matches)


def run_scan():
    if not SCAN_LOCK.acquire(blocking=False):
        return False
    got_lock = False
    try:
        got_lock = r("SET", "cow:lock", "1", "NX", "EX", "1200") == "OK"
        if not got_lock:
            return False
        r("SET", "cow:last_scan", str(time.time()))
        _scan()
        return True
    except Exception:
        log.exception("Scan crashed")
        return False
    finally:
        if got_lock:
            try:
                r("DEL", "cow:lock")
            except Exception:
                pass
        SCAN_LOCK.release()


def scan_loop():
    while True:
        try:
            last = float(r("GET", "cow:last_scan") or 0)
            now = time.time()
            due = now - last >= SCAN_INTERVAL
            if FORCE_SCAN.is_set() and not due and now - last < FORCE_COOLDOWN:
                # слишком рано для внеплановой проверки: подождём и запустим
                time.sleep(min(FORCE_COOLDOWN - (now - last) + 1, 60))
                continue
            if FORCE_SCAN.is_set() or due:
                FORCE_SCAN.clear()
                run_scan()
        except Exception:
            log.exception("scan_loop error")
        FORCE_SCAN.wait(timeout=60)


# ---------------- BOT LOGIC ----------------

# ---------------- GAMES COUNTER AND NEW-GAME WATCH ----------------

def game_matches(game, patterns):
    scenario = game["scenario"].casefold()
    return any(p in scenario for p in patterns)


def server_code(server: str) -> str:
    m = re.match(r"[A-Za-z]+", server or "")
    return m.group(0) if m else (server or "?")


def fetch_games_live():
    games = parse_games_list(fetch_html(GAMES_URL))
    if not games:
        raise RuntimeError("на странице списка игр ничего не найдено")
    if all(g["scenario"] == "Unknown scenario" for g in games):
        raise RuntimeError("не удалось прочитать названия карт (возможно, сменилась разметка сайта)")
    return games


def capacity_for(g):
    """Player limit of a game: from CAPACITY_RULES by map name, otherwise GAME_CAPACITY."""
    scenario = g["scenario"].casefold()
    for pattern, cap in CAPACITY_RULES:
        if pattern in scenario:
            return cap
    return GAME_CAPACITY


def players_text(g):
    """'N/100': players in the game = capacity - open slots."""
    slots = g.get("slots")
    cap = capacity_for(g)
    if slots is None:
        return f"?/{cap}"
    cap = max(cap, slots)
    return f"{cap - slots}/{cap}"


def section_text(title, games):
    if not games:
        return f"{title}: сейчас игр нет."
    open_games = [g for g in games if (g.get("slots") or 0) > 0]
    caps = [max(capacity_for(g), g.get("slots") or 0) for g in games]
    players = sum(c - (g.get("slots") or 0) for c, g in zip(caps, games))
    counts = {}
    for g in games:
        code = server_code(g["server"])
        counts[code] = counts.get(code, 0) + 1
    servers = ", ".join(f"{c} {n}" for c, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8])
    return (f"{title}: {len(games)} игр\n"
            f"   игроков всего: {players} из {sum(caps)}, игр со свободными местами: {len(open_games)}\n"
            f"   серверы: {servers}")


def games_now_text():
    try:
        games = fetch_games_live()
    except Exception as exc:
        return f"Не удалось получить список игр с сайта: {str(exc)[:150]}", None
    x4 = [g for g in games if game_matches(g, X4_PATTERNS)]
    x24 = [g for g in games if game_matches(g, WATCH_PATTERNS)]
    text = (
        f"📊 Игры сейчас (в списке сайта всего {len(games)})\n\n"
        + section_text(f"⚔️ {X4_LABEL}", x4) + "\n\n"
        + section_text(f"⏩ {WATCH_LABEL}", x24) + "\n\n"
        "Список сайта обновляется с задержкой."
    )
    markup = {"inline_keyboard": [[
        {"text": "📋 Список x4", "callback_data": "g:x4"},
        {"text": "📋 Список x24", "callback_data": "g:watch"},
    ]]}
    return text, markup


def games_list_text(kind):
    patterns = X4_PATTERNS if kind == "x4" else WATCH_PATTERNS
    title = X4_LABEL if kind == "x4" else WATCH_LABEL
    try:
        games = [g for g in fetch_games_live() if game_matches(g, patterns)]
    except Exception as exc:
        return f"Не удалось получить список игр с сайта: {str(exc)[:150]}"
    if not games:
        return f"{title}: сейчас игр нет."
    games.sort(key=lambda g: (-(g.get("slots") or 0), g["id"]))
    lines = []
    for g in games[:30]:
        day = f"день {g['day']}" if g.get("day") is not None else "день ?"
        lines.append(f"{g['id']} · {server_code(g['server'])} · {day} · игроков {players_text(g)}")
    extra = f"\n…и ещё {len(games) - 30}" if len(games) > 30 else ""
    return f"📋 {title}: {len(games)} игр (сначала с наименьшим числом игроков)\n\n" + "\n".join(lines) + extra


def watch_enabled(uid):
    return r("SISMEMBER", "cow:watchers", str(uid)) == 1


def watch_panel(uid, extra=""):
    on = watch_enabled(uid)
    label = WATCH_LABEL
    text = (f"🔔 Новые игры {label}\n\n"
            f"Уведомления: {'ВКЛЮЧЕНЫ ✅' if on else 'выключены'}\n"
            f"Список игр проверяется раз в {WATCH_INTERVAL // 60} мин. "
            "Когда в списке сайта появляется новая такая игра, я пришлю сообщение." + extra)
    markup = {"inline_keyboard": [
        [{"text": "🔕 Выключить" if on else "✅ Включить", "callback_data": "w:off" if on else "w:on"}],
        [{"text": "📋 Показать игры сейчас", "callback_data": "g:watch"}],
    ]}
    return text, markup


def notify_new_games(owner, games):
    if len(games) <= 5:
        for g in games:
            send(
                owner,
                "⏩ Новая игра в списке!\n\n"
                f"🗺 Карта: {g['scenario']}\n"
                f"🌐 Сервер: {g['server']}\n"
                f"👥 Игроков: {players_text(g)}\n"
                f"🕒 Старт: {g.get('start') or '—'}\n"
                f"🆔 Game ID: {g['id']}\n\n"
                f"🔗 {BASE_URL}/{g['id']}",
            )
    else:
        lines = [f"• {g['id']} · {server_code(g['server'])} · {g['scenario']} · игроков {players_text(g)}"
                 for g in games[:25]]
        send(owner, f"⏩ Новых игр в списке: {len(games)}\n\n" + "\n".join(lines))


def check_new_games(silent=False):
    """Compare the list with what was already seen. silent=True only remembers current games."""
    games = [g for g in fetch_games_live() if game_matches(g, WATCH_PATTERNS)]
    new = [g for g in games if r("SADD", "cow:seen_games", g["id"]) == 1]
    if not silent and new:
        for uid in r("SMEMBERS", "cow:watchers") or []:
            if is_authorized(uid):
                notify_new_games(uid, new)
    return len(games)


def watch_loop():
    while True:
        try:
            if r("SCARD", "cow:watchers"):
                last = float(r("GET", "cow:last_watch") or 0)
                if time.time() - last >= WATCH_INTERVAL:
                    r("SET", "cow:last_watch", str(time.time()))
                    check_new_games()
        except Exception:
            log.exception("watch_loop error")
        time.sleep(60)


def maps_text(uid, nid, display):
    items = json.loads(r("HGET", K(uid, "cur"), nid) or "[]")
    last_ok = r("GET", "cow:last_ok")
    head = f"🗺 Карты игрока {display}\nПроверено: {ago(last_ok)}\n\n"
    if not last_ok:
        return head + "Первая проверка ещё не завершилась. Подождите пару минут."
    if not items:
        return head + "Сейчас в отслеживаемых играх сайта не найден."
    lines = []
    for n, it in enumerate(items, 1):
        lines.append(
            f"{n}. {it['scenario']}\n"
            f"   🌐 {it['server']}  🏳 {it['nation'] or '—'}\n"
            f"   🆔 {it['id']}  {BASE_URL}/{it['id']}"
        )
    return head + "\n\n".join(lines) + "\n\nДанные сайта могут отставать от игры."


def alliance_maps_text(uid, aid, display):
    items = json.loads(r("HGET", K(uid, "cur"), aid) or "[]")
    last_ok = r("GET", "cow:last_ok")
    head = f"🛡 Карты альянса {display}\nПроверено: {ago(last_ok)}\n\n"
    if not last_ok:
        return head + "Первая проверка ещё не завершилась. Подождите пару минут."
    if not items:
        return head + "Сейчас в отслеживаемых играх сайта игроков этого альянса не найдено."
    lines = []
    for n, it in enumerate(items, 1):
        members = it.get("members", [])
        names = ", ".join(
            m["nickname"] + (f" ({m['nation']})" if m.get("nation") else "") for m in members[:8]
        )
        if len(members) > 8:
            names += f" и ещё {len(members) - 8}"
        lines.append(
            f"{n}. {it['scenario']}\n"
            f"   🌐 {it['server']}  👥 {len(members)}\n"
            f"   {names}\n"
            f"   🆔 {it['id']}  {BASE_URL}/{it['id']}"
        )
    return head + "\n\n".join(lines) + "\n\nДанные сайта могут отставать от игры."


def status_text(uid):
    stats = json.loads(r("GET", "cow:stats") or "{}")
    nicks = hgetall(K(uid, "nicks"))
    allis = hgetall(K(uid, "allis"))
    last_ok = r("GET", "cow:last_ok")
    error = r("GET", "cow:last_error")
    text = (
        "ℹ️ Статус трекера\n\n"
        f"Ваших ников: {len(nicks)}, альянсов: {len(allis)}\n"
        f"Последняя успешная проверка: {ago(last_ok)}\n"
        f"Фильтр карт: {' | '.join(SCENARIO_FILTERS) if SCENARIO_FILTERS else 'все карты'}\n"
        f"Игр в списке сайта: {stats.get('total', '—')}, проверяется: {stats.get('listed', '—')}\n"
        f"Прочитано: {stats.get('read', '—')}, ошибок: {stats.get('errors', '—')}\n"
        f"Интервал проверки: {SCAN_INTERVAL // 60} мин\n"
        f"Уведомления о новых играх {WATCH_LABEL}: {'вкл' if watch_enabled(uid) else 'выкл'}"
    )
    if is_owner(uid):
        text += f"\nЛюдей с доступом (кроме вас): {len(hgetall('cow:users'))}"
    if SCAN_LOCK.locked():
        text += "\n⏳ Сейчас идёт проверка"
    if error and int(r("GET", "cow:fails") or 0) > 0:
        text += f"\n⚠️ Последняя ошибка: {error}"
    return text


def add_targets(chat_id, raw_text, kind):
    """kind: 'nick' or 'ally'"""
    is_ally = kind == "ally"
    hash_key = K(chat_id, "allis" if is_ally else "nicks")
    make_id = alliance_id if is_ally else nick_id
    names = [" ".join(line.split()) for line in raw_text.splitlines()]
    names = [n for n in names if n][:20]
    r("DEL", K(chat_id, "pending"))
    if not names:
        send(chat_id, "Пусто. Нажмите кнопку добавления и отправьте название ещё раз.", menu(chat_id))
        return
    added, existed, rejected = [], [], []
    for name in names:
        if len(name) > 60 or (is_ally and name.casefold() in ("n/a", "none", "-")):
            rejected.append(name[:20] + ("…" if len(name) > 20 else ""))
            continue
        tid = make_id(name)
        if r("HEXISTS", hash_key, tid):
            existed.append(name)
        else:
            r("HSET", hash_key, tid, name)
            added.append(name)
    parts = []
    if added:
        what = "альянс" if is_ally else "ник"
        parts.append(f"✅ Добавлен {what}: " + ", ".join(added) +
                     "\nПроверяю карты (около 2–3 минут). Если найду, пришлю уведомление.")
        FORCE_SCAN.set()
    if existed:
        parts.append("Уже отслеживается: " + ", ".join(existed))
    if rejected:
        parts.append("Не подходит (слишком длинное или пустое значение): " + ", ".join(rejected))
    send(chat_id, "\n\n".join(parts), menu(chat_id))


def access_panel():
    users = hgetall("cow:users")
    if users:
        listing = "\n".join(f"• {label}" for label in sorted(users.values(), key=str.casefold))
        text = f"👥 Доступ к боту\n\nСейчас доступ есть у:\n{listing}\n\nУ каждого свои ники, альянсы и уведомления."
    else:
        text = ("👥 Доступ к боту\n\nПока доступ есть только у вас. "
                "Нажмите «Пригласить», чтобы получить ссылку для человека.")
    rows = [[{"text": "➕ Пригласить человека", "callback_data": "inv:new"}]]
    for uid, label in sorted(users.items(), key=lambda kv: kv[1].casefold()):
        rows.append([{"text": f"❌ Убрать: {label}"[:60], "callback_data": f"ru:{uid}"}])
    return text, {"inline_keyboard": rows}


def redeem_invite(chat_id, user, code):
    """Return True if the message was handled as an invitation."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", code):
        return False
    if r("GETDEL", f"cow:invite:{code}") is None:
        send(chat_id, "Приглашение недействительно или уже использовано. Попросите владельца прислать новую ссылку.")
        return True
    label = user_label(user)[:80]
    r("HSET", "cow:users", str(chat_id), label)
    send(chat_id,
         "✅ Доступ открыт!\n\n"
         "Здесь можно следить за игроками по нику и за альянсами и получать уведомления, когда они "
         "появляются в новых картах. Список у вас свой, чужие ники вы не увидите.\n\n"
         "Нажмите «➕ Добавить ник» или «🛡 Добавить альянс».",
         menu(chat_id))
    owner = get_owner()
    if owner:
        send(owner, f"✅ {label} получил(а) доступ к боту.")
    return True


WELCOME = (
    "⚔️ Call of War Tracker\n\n"
    "Я слежу за игроками (по нику) и за альянсами и присылаю уведомление, когда они появляются "
    "в новой карте. Кнопка «📊 Игры сейчас» показывает, сколько игр x4 и x24 в списке, а «🔔 Новые игры x24» "
    "включает уведомления о появлении новых игр.\n\n"
    "Кнопка «⚔️ Калькулятор боя» считает исход боя по скриншотам двух стеков.\n\n"
    "Пользуйтесь кнопками внизу. Чтобы добавить ник или альянс, нажмите нужную кнопку и отправьте "
    "название (несколько: каждое с новой строки). Альянс пишите так же, как в колонке Alliance на сайте."
)


# ---------------- BATTLE CALCULATOR (screenshots -> Gemini -> simulation) ----------------

CALC_HELP = (
    "Условия (необязательно) пишите в сообщении «готово …», например: готово x4 родина d+10\n"
    "• x4 / x24 / x1: скорость игры (по умолчанию x4)\n"
    "• родина: защитник у себя дома (+15% силы и −15% входящего урона), родина_а: то же для нападающего\n"
    "• a+10 / d-20: доп. изменение силы нападающего / защитника, %\n"
    "• ap15 / dp15: доп. защита от урона нападающего / защитника, %\n"
    "Бонусы, которые видны на скриншотах («Combat influences»), уже учтены в цифрах."
)


def calc_key(chat_id, user_id):
    return f"cow:calc:{chat_id}:{user_id}"


def calc_get(chat_id, user_id):
    raw = r("GET", calc_key(chat_id, user_id))
    return json.loads(raw) if raw else None


def calc_put(chat_id, user_id, state):
    r("SET", calc_key(chat_id, user_id), json.dumps(state), "EX", "900")


def calc_buttons():
    return {"inline_keyboard": [[
        {"text": "✅ Готово", "callback_data": "calc:done"},
        {"text": "✖ Отмена", "callback_data": "calc:cancel"},
    ]]}


def calc_prompt(step):
    if step == "A":
        return ("⚔️ Калькулятор боя, шаг 1/2\n\n"
                "Пришлите скриншоты НАПАДАЮЩЕГО стека:\n"
                "• панель армии (с юнитами и HP)\n"
                "• окно «Army Details»: таблица «Damage against type» (Attack / Defense) и раздел Units\n"
                "Можно несколько фото, лучше файлом (без сжатия). Затем нажмите «✅ Готово».")
    return ("⚔️ Калькулятор боя, шаг 2/2\n\n"
            "Теперь скриншоты ЗАЩИЩАЮЩЕГОСЯ стека (те же два окна). Затем «✅ Готово».\n\n" + CALC_HELP)


def calc_available(chat_id):
    if calc is None:
        send(chat_id, "Файл calc.py не найден рядом с main.py. Загрузите его в репозиторий на GitHub.")
        return False
    if not GEMINI_API_KEY:
        send(chat_id, "Для чтения скриншотов нужен ключ Gemini: добавьте GEMINI_API_KEY в Render → Environment.")
        return False
    return True


def calc_start(chat_id, user_id, rest=""):
    if not calc_available(chat_id):
        return
    calc_put(chat_id, user_id, {"step": "A", "A": [], "B": [], "opts": rest or ""})
    send(chat_id, calc_prompt("A"), calc_buttons())


def calc_on_photo(chat_id, user_id, msg, private):
    state = calc_get(chat_id, user_id)
    if state is None:
        if private:
            send(chat_id, "Чтобы посчитать бой, нажмите «⚔️ Калькулятор боя».", menu(chat_id))
        return
    photos, doc = msg.get("photo"), msg.get("document") or {}
    if photos:
        item = {"id": photos[-1]["file_id"], "mime": "image/jpeg"}
    elif str(doc.get("mime_type", "")).startswith("image/"):
        item = {"id": doc["file_id"], "mime": doc["mime_type"]}
    else:
        return
    step = state["step"]
    if len(state[step]) >= 5:
        send(chat_id, "Достаточно: на один стек принимаю до 5 изображений. Нажмите «✅ Готово».", calc_buttons())
        return
    state[step].append(item)
    caption = (msg.get("caption") or "").strip()
    if caption:
        state["opts"] = (state.get("opts", "") + " " + caption).strip()
    calc_put(chat_id, user_id, state)
    send(chat_id, f"📷 Принято: {len(state[step])} (шаг {'1' if step == 'A' else '2'}/2). "
                  "Ещё фото или «✅ Готово».", calc_buttons())


def tg_download(file_id):
    info = tg("getFile", file_id=file_id)
    if not info or not info.get("file_path"):
        raise RuntimeError("Telegram не отдал файл")
    resp = requests.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{info['file_path']}", timeout=60)
    resp.raise_for_status()
    return resp.content


def calc_done(chat_id, user_id, extra=""):
    state = calc_get(chat_id, user_id)
    if state is None:
        send(chat_id, "Нет начатого расчёта. Нажмите «⚔️ Калькулятор боя» или отправьте /calc.")
        return
    if extra:
        state["opts"] = (state.get("opts", "") + " " + extra).strip()
    step = state["step"]
    if not state[step]:
        send(chat_id, "Пока нет ни одного скриншота этого стека. Пришлите фото и нажмите «✅ Готово».",
             calc_buttons())
        return
    if step == "A":
        state["step"] = "B"
        calc_put(chat_id, user_id, state)
        send(chat_id, calc_prompt("B"), calc_buttons())
        return
    calc_run(chat_id, user_id, state)


def calc_run(chat_id, user_id, state):
    if r("SET", f"cow:calc_cd:{chat_id}", "1", "NX", "EX", str(CALC_COOLDOWN)) != "OK":
        send(chat_id, f"Подождите около {CALC_COOLDOWN} секунд между расчётами и нажмите «✅ Готово» ещё раз.",
             calc_buttons())
        return
    day_key = f"cow:calc_day:{chat_id}:{time.strftime('%Y%m%d', time.gmtime())}"
    used = int(r("INCR", day_key) or 0)
    if used == 1:
        r("EXPIRE", day_key, "90000")
    if used > CALC_DAILY_LIMIT:
        send(chat_id, f"На сегодня лимит расчётов в этом чате исчерпан ({CALC_DAILY_LIMIT}). Он нужен, чтобы не "
                      "упереться в бесплатный лимит Gemini. Попробуйте завтра.")
        r("DEL", calc_key(chat_id, user_id))
        return
    send(chat_id, "⏳ Читаю скриншоты и считаю бой (до минуты)…")
    sides = {}
    try:
        for label, title in (("A", "нападающего"), ("B", "защищающегося")):
            images = [(tg_download(item["id"]), item["mime"]) for item in state[label]]
            try:
                raw = calc.extract_side(images, GEMINI_API_KEY, GEMINI_MODEL, GEMINI_FALLBACKS)
                sides[label] = calc.normalize_side(raw)
            except calc.GeminiError as exc:
                send(chat_id, f"⚠️ Ошибка Gemini: {exc}", calc_buttons())
                state["step"] = label
                calc_put(chat_id, user_id, state)
                return
            except calc.CalcError as exc:
                send(chat_id, f"⚠️ По скриншотам {title} не хватает данных: {exc}.\n"
                              "Нажмите «✅ Готово» после добавления нужных скриншотов или начните заново: /calc.",
                     calc_buttons())
                state["step"] = label
                calc_put(chat_id, user_id, state)
                return
        opts = calc.parse_options(state.get("opts", ""))
        calc.apply_options(sides["A"], sides["B"], opts)
        result = calc.simulate(sides["A"], sides["B"])
        speed = opts["speed"] or DEFAULT_SPEED
        send(chat_id, calc.format_result(sides["A"], sides["B"], result, speed))
        r("DEL", calc_key(chat_id, user_id))
    except calc.CalcError as exc:
        send(chat_id, f"⚠️ {exc}")
    except Exception:
        log.exception("calc failed")
        send(chat_id, "⚠️ Не получилось посчитать бой (ошибка бота). Попробуйте ещё раз: /calc.")


def handle_calc_callback(cb, action):
    message = cb.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    user_id = (cb.get("from") or {}).get("id")
    if chat_id is None or user_id is None:
        return
    group = chat.get("type") in ("group", "supergroup")
    if not (group_allowed(chat_id) if group else is_authorized(chat_id)):
        return
    if action == "done":
        calc_done(chat_id, user_id)
    elif action == "cancel":
        r("DEL", calc_key(chat_id, user_id))
        tg("editMessageText", chat_id=chat_id, message_id=message.get("message_id"), text="✖ Расчёт отменён.")


# ---------------- GROUPS ----------------

def group_allowed(chat_id):
    return r("SISMEMBER", "cow:groups", str(chat_id)) == 1


def handle_group_message(msg):
    chat = msg["chat"]
    chat_id = chat["id"]
    user = msg.get("from") or {}
    uid = user.get("id")
    me = (bot_username() or "").lower()

    for member in msg.get("new_chat_members") or []:
        if member.get("is_bot") and (member.get("username") or "").lower() == me:
            if uid is not None and is_owner(uid):
                r("SADD", "cow:groups", str(chat_id))
                send(chat_id, "✅ Группа подключена. Калькулятор боя: /calc\n"
                              "Если бот не видит ваши фото, отправляйте их ответом (Reply) на его сообщение "
                              "или отключите режим приватности бота в BotFather (/setprivacy → Disable).")
            else:
                send(chat_id, "Привет! Чтобы я работал в этой группе, владелец бота должен отправить здесь /allow.")
            return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    command, rest = "", ""
    if text.startswith("/"):
        head, _, rest = text.partition(" ")
        name, _, target = head[1:].partition("@")
        if target and target.lower() != me:
            return                       # the command is addressed to another bot
        command = name.lower()

    if command in ("allow", "deny"):
        if uid is None or not is_owner(uid):
            send(chat_id, "Это может сделать только владелец бота.")
            return
        if command == "allow":
            r("SADD", "cow:groups", str(chat_id))
            send(chat_id, "✅ Группа подключена. Калькулятор боя: /calc")
        else:
            r("SREM", "cow:groups", str(chat_id))
            send(chat_id, "Группа отключена.")
        return

    if not group_allowed(chat_id):
        if command in ("calc", "start", "menu"):
            send(chat_id, "Эта группа не подключена. Владелец бота: отправьте здесь /allow.")
        return
    if uid is None:
        return

    if command == "calc":
        calc_start(chat_id, uid, rest)
    elif msg.get("photo") or str((msg.get("document") or {}).get("mime_type", "")).startswith("image/"):
        calc_on_photo(chat_id, uid, msg, private=False)
    elif text.lower().startswith("готово") and calc_get(chat_id, uid):
        calc_done(chat_id, uid, text[len("готово"):].strip())


def handle_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") in ("group", "supergroup"):
        handle_group_message(msg)
        return
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    has_image = bool(msg.get("photo")) or str((msg.get("document") or {}).get("mime_type", "")).startswith("image/")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text and not has_image:
        return
    text = LEGACY_BUTTONS.get(text, text)

    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if get_owner() is None:
        if command == "/start":
            r("SET", "cow:owner", str(chat_id), "NX")
            if get_owner() is None:
                return
        else:
            send(chat_id, "Отправьте /start, чтобы начать.")
            return
    if not is_authorized(chat_id):
        parts = text.split()
        if command == "/start" and len(parts) > 1 and redeem_invite(chat_id, msg.get("from") or {}, parts[1]):
            return
        send(chat_id, "Это личный бот. Доступ закрыт.\n"
                      "Если он вам нужен, попросите владельца прислать ссылку-приглашение.")
        return

    if has_image:
        calc_on_photo(chat_id, chat_id, msg, private=True)
        return
    if command == "/calc" or text == BTN_CALC:
        calc_start(chat_id, chat_id, text.partition(" ")[2] if command == "/calc" else "")
        return
    if text.lower().startswith("готово") and calc_get(chat_id, chat_id):
        calc_done(chat_id, chat_id, text[len("готово"):].strip())
        return

    pend_key = K(chat_id, "pending")
    if command in ("/start", "/menu", "/help"):
        r("DEL", pend_key)
        send(chat_id, WELCOME, menu(chat_id))
        return

    if text == BTN_ACCESS and is_owner(chat_id):
        r("DEL", pend_key)
        body_text, markup = access_panel()
        send(chat_id, body_text, markup)
        return

    if text == BTN_ADD:
        r("SET", pend_key, "add", "EX", "900")
        send(chat_id, "Отправьте ник игрока одним сообщением (точно как в игре).\n"
                      "Несколько ников: каждый с новой строки.")
        return

    if text == BTN_ADD_ALLY:
        r("SET", pend_key, "add_ally", "EX", "900")
        send(chat_id, "Отправьте название альянса одним сообщением, точно как оно написано "
                      "в колонке Alliance на странице игры на kr-cowstats.com.\n"
                      "Несколько альянсов: каждый с новой строки.")
        return

    if text == BTN_DEL:
        r("DEL", pend_key)
        nicks = hgetall(K(chat_id, "nicks"))
        if not nicks:
            send(chat_id, "Ников в списке нет.", menu(chat_id))
        else:
            send(chat_id, "Какой ник удалить?", target_buttons(nicks=nicks, prefix_nick="del", icon_nick="❌"))
        return

    if text == BTN_DEL_ALLY:
        r("DEL", pend_key)
        allis = hgetall(K(chat_id, "allis"))
        if not allis:
            send(chat_id, "Альянсов в списке нет.", menu(chat_id))
        else:
            send(chat_id, "Какой альянс удалить?", target_buttons(allis=allis, prefix_ally="dela", icon_ally="❌"))
        return

    if text == BTN_LIST:
        r("DEL", pend_key)
        nicks = hgetall(K(chat_id, "nicks"))
        allis = hgetall(K(chat_id, "allis"))
        if not nicks and not allis:
            send(chat_id, "Список пуст. Добавьте ник или альянс кнопками внизу.", menu(chat_id))
        else:
            parts = []
            if nicks:
                parts.append("👤 Игроки:\n" + "\n".join(f"• {n}" for n in sorted(nicks.values(), key=str.casefold)))
            if allis:
                parts.append("🛡 Альянсы:\n" + "\n".join(f"• {n}" for n in sorted(allis.values(), key=str.casefold)))
            send(chat_id, "📋 Что отслеживается\n\n" + "\n\n".join(parts), menu(chat_id))
        return

    if text == BTN_MAPS:
        r("DEL", pend_key)
        nicks = hgetall(K(chat_id, "nicks"))
        allis = hgetall(K(chat_id, "allis"))
        if not nicks and not allis:
            send(chat_id, "Список пуст. Добавьте ник или альянс кнопками внизу.", menu(chat_id))
        elif len(nicks) + len(allis) == 1:
            if nicks:
                nid, display = next(iter(nicks.items()))
                send(chat_id, maps_text(chat_id, nid, display), menu(chat_id))
            else:
                aid, display = next(iter(allis.items()))
                send(chat_id, alliance_maps_text(chat_id, aid, display), menu(chat_id))
        else:
            send(chat_id, "Чьи карты показать?", target_buttons(nicks=nicks, allis=allis))
        return

    if text == BTN_GAMES:
        r("DEL", pend_key)
        body_text, markup = games_now_text()
        send(chat_id, body_text, markup)
        return

    if text == BTN_WATCH:
        r("DEL", pend_key)
        body_text, markup = watch_panel(chat_id)
        send(chat_id, body_text, markup)
        return

    if text == BTN_SCAN:
        r("DEL", pend_key)
        if SCAN_LOCK.locked():
            send(chat_id, "⏳ Проверка уже идёт, результаты придут уведомлениями.", menu(chat_id))
        else:
            FORCE_SCAN.set()
            send(chat_id, "🔄 Проверка запущена (она начнётся в течение пары минут, не чаще одного раза в "
                          f"{FORCE_COOLDOWN // 60 or 1} мин). Новые находки придут уведомлениями, "
                          "а список карт можно посмотреть кнопкой «🗺 Карты».", menu(chat_id))
        return

    if text == BTN_STATUS:
        r("DEL", pend_key)
        send(chat_id, status_text(chat_id), menu(chat_id))
        return

    if command:
        send(chat_id, "Пользуйтесь кнопками внизу или отправьте /menu.", menu(chat_id))
        return

    pending = r("GET", pend_key)
    if pending == "add":
        add_targets(chat_id, text, "nick")
        return
    if pending == "add_ally":
        add_targets(chat_id, text, "ally")
        return

    send(chat_id, "Не понял. Чтобы добавить ник или альянс, нажмите кнопку внизу.", menu(chat_id))


def handle_callback(cb):
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    tg("answerCallbackQuery", callback_query_id=cb.get("id"))
    data = cb.get("data") or ""
    if data.startswith("calc:"):
        handle_calc_callback(cb, data[5:])
        return
    if chat_id is None or not is_authorized(chat_id):
        return
    kind, _, tid = (cb.get("data") or "").partition(":")
    message_id = message.get("message_id")

    if kind in ("inv", "ru"):
        if not is_owner(chat_id):
            return
        if kind == "inv":
            if len(hgetall("cow:users")) >= MAX_USERS:
                send(chat_id, f"Достигнут лимит: {MAX_USERS} человек. Уберите кого-нибудь или увеличьте "
                              "MAX_USERS в настройках Render.", menu(chat_id))
                return
            username = bot_username()
            if not username:
                send(chat_id, "Не удалось получить имя бота у Telegram. Попробуйте ещё раз через минуту.", menu(chat_id))
                return
            code = secrets.token_urlsafe(9)
            r("SET", f"cow:invite:{code}", "1", "EX", "86400")
            send(chat_id, "🔗 Ссылка-приглашение (действует 24 часа и срабатывает один раз):\n\n"
                          f"https://t.me/{username}?start={code}\n\n"
                          "Перешлите её человеку. Когда он откроет ссылку и нажмёт Start, у него появится доступ, "
                          "а мне придёт сообщение. Для следующего человека создайте новую ссылку.", menu(chat_id))
        else:
            label = hgetall("cow:users").get(tid)
            if label is None:
                text = "Этот человек уже убран."
            else:
                remove_user(tid)
                send(tid, "Ваш доступ к боту закрыт владельцем.")
                text = f"🗑 Доступ закрыт: {label}"
            tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
        return

    if kind in ("del", "dela"):
        hash_key = K(chat_id, "allis" if kind == "dela" else "nicks")
        display = hgetall(hash_key).get(tid)
        if display is None:
            text = "Уже удалено."
        else:
            r("HDEL", hash_key, tid)
            r("HDEL", K(chat_id, "cur"), tid)
            r("DEL", K(chat_id, f"seen:{tid}"))
            text = f"🗑 Удалено: {display}"
        tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
    elif kind == "w":
        extra = ""
        if tid == "on":
            try:
                n = check_new_games(silent=True)
                extra = f"\n\nСейчас в списке таких игр: {n}. О них уведомлять не буду, только о новых."
            except Exception as exc:
                extra = f"\n\n⚠️ Не удалось прочитать список игр сейчас ({str(exc)[:100]}), попробую позже."
            r("SADD", "cow:watchers", str(chat_id))
            r("SET", "cow:last_watch", str(time.time()))
        elif tid == "off":
            r("SREM", "cow:watchers", str(chat_id))
        text, markup = watch_panel(chat_id, extra)
        tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup)
    elif kind == "g":
        send(chat_id, games_list_text("x4" if tid == "x4" else "watch"), menu(chat_id))
    elif kind in ("maps", "mapsa"):
        hash_key = K(chat_id, "allis" if kind == "mapsa" else "nicks")
        display = hgetall(hash_key).get(tid)
        if display is None:
            send(chat_id, "Уже удалено.", menu(chat_id))
        elif kind == "mapsa":
            send(chat_id, alliance_maps_text(chat_id, tid, display), menu(chat_id))
        else:
            send(chat_id, maps_text(chat_id, tid, display), menu(chat_id))


def handle_update(update):
    if "message" in update:
        handle_message(update["message"])
    elif "callback_query" in update:
        handle_callback(update["callback_query"])


def safe_handle(update):
    try:
        handle_update(update)
    except Exception:
        log.exception("Ошибка при обработке сообщения")


# ---------------- WEB SERVER / WEBHOOK ----------------

class Handler(BaseHTTPRequestHandler):
    def _reply(self, code=200, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):  # health check / keep-alive pings
        self._reply()

    def do_HEAD(self):
        self._reply()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if self.path != WEBHOOK_PATH or self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
            self._reply(403, b"forbidden")
            return
        self._reply()
        try:
            safe_handle(json.loads(body.decode("utf-8")))
        except Exception:
            log.exception("Bad update")

    def log_message(self, *args):
        pass


def setup_webhook():
    for attempt in range(8):
        res = tg(
            "setWebhook",
            url=PUBLIC_URL + WEBHOOK_PATH,
            secret_token=SECRET,
            allowed_updates=["message", "callback_query"],
            max_connections=5,
        )
        if res:
            log.info("Webhook set: %s", PUBLIC_URL + WEBHOOK_PATH)
            return
        time.sleep(10)
    log.error("Не удалось установить webhook")


def poll_loop():
    """Fallback when there is no public URL (e.g. running on a phone)."""
    tg("deleteWebhook")
    offset = None
    while True:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                json={"timeout": 30, "offset": offset, "allowed_updates": ["message", "callback_query"]},
                timeout=45,
            )
            for update in resp.json().get("result", []):
                offset = update["update_id"] + 1
                safe_handle(update)
        except Exception:
            log.exception("poll error")
            time.sleep(5)


def main():
    missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("UPSTASH_REDIS_REST_URL", REDIS_URL),
                              ("UPSTASH_REDIS_REST_TOKEN", REDIS_TOKEN)) if not v]
    if missing:
        raise RuntimeError("Не заданы переменные окружения: " + ", ".join(missing))
    try:  # старый флаг уведомлений x24 (до появления нескольких пользователей) -> новый набор
        if r("GET", "cow:watch24") == "1" and get_owner():
            r("SADD", "cow:watchers", str(get_owner()))
        r("DEL", "cow:watch24")
    except Exception:
        log.exception("migration")
    threading.Thread(target=scan_loop, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    if PUBLIC_URL:
        threading.Thread(target=setup_webhook, daemon=True).start()
    else:
        threading.Thread(target=poll_loop, daemon=True).start()
    log.info("Call of War Tracker started on port %s", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
