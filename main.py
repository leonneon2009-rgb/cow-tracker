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

# старые названия кнопок (чтобы прежняя клавиатура продолжала работать)
LEGACY_BUTTONS = {"📋 Мои ники": BTN_LIST, "🗺 Карты игрока": BTN_MAPS}

MENU = {
    "keyboard": [
        [{"text": BTN_ADD}, {"text": BTN_DEL}],
        [{"text": BTN_ADD_ALLY}, {"text": BTN_DEL_ALLY}],
        [{"text": BTN_GAMES}, {"text": BTN_WATCH}],
        [{"text": BTN_LIST}, {"text": BTN_MAPS}],
        [{"text": BTN_SCAN}, {"text": BTN_STATUS}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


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

def get_owner():
    return OWNER_ENV or r("GET", "cow:owner")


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
    nicks = hgetall("cow:nicks")
    allis = hgetall("cow:allis")
    if not nicks and not allis:
        return
    wanted = {normalize_nickname(display): nid for nid, display in nicks.items()}
    wanted_allis = {normalize_nickname(display): aid for aid, display in allis.items()}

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

    found = {nid: {} for nid in nicks}
    found_a = {aid: {} for aid in allis}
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
            nid = wanted.get(p["nickname_key"])
            if nid:
                found[nid][game["id"]] = {
                    "id": game["id"],
                    "scenario": game["scenario"],
                    "server": game["server"],
                    "nation": p["nation"],
                }
            aid = wanted_allis.get(p["alliance_key"]) if p["alliance_key"] else None
            if aid:
                item = found_a[aid].setdefault(game["id"], {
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

    owner = get_owner()
    current = hgetall("cow:nicks")  # ники могли измениться во время проверки
    new_matches = 0
    for nid, display in current.items():
        if nid not in found:
            continue  # добавлен во время проверки: попадёт в следующую
        items = found[nid]
        if failed:
            old = json.loads(r("HGET", "cow:cur", nid) or "[]")
            for it in old:
                if it["id"] in failed and it["id"] not in items:
                    items[it["id"]] = it
        r("HSET", "cow:cur", nid, json.dumps(list(items.values()), ensure_ascii=False))
        for gid, item in items.items():
            if r("SADD", f"cow:seen:{nid}", gid) == 1 and owner:
                new_matches += 1
                notify_match(owner, display, gid, item)

    current_allis = hgetall("cow:allis")
    for aid, display in current_allis.items():
        if aid not in found_a:
            continue
        items = found_a[aid]
        if failed:
            old = json.loads(r("HGET", "cow:cur", aid) or "[]")
            for it in old:
                if it["id"] in failed and it["id"] not in items:
                    items[it["id"]] = it
        r("HSET", "cow:cur", aid, json.dumps(list(items.values()), ensure_ascii=False))
        for gid, item in items.items():
            new_members = []
            for mem in item.get("members", []):
                if r("SADD", f"cow:seen:{aid}", f"{gid}|{normalize_nickname(mem['nickname'])}") == 1:
                    new_members.append(mem)
            if new_members and owner:
                new_matches += 1
                notify_alliance(owner, display, item, new_members)

    r("SET", "cow:fails", "0")
    r("SET", "cow:last_ok", str(time.time()))
    r("SET", "cow:stats", json.dumps({"listed": len(games), "total": len(all_games), "read": read, "errors": len(failed)}))
    log.info("Scan ok: listed=%s read=%s errors=%s new=%s", len(games), read, len(failed), new_matches)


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
        forced = False
        try:
            last = float(r("GET", "cow:last_scan") or 0)
            forced = FORCE_SCAN.is_set()
            if forced:
                FORCE_SCAN.clear()
            if forced or time.time() - last >= SCAN_INTERVAL:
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


def section_text(title, games):
    if not games:
        return f"{title}: сейчас игр нет."
    open_games = [g for g in games if (g.get("slots") or 0) > 0]
    free = sum(g.get("slots") or 0 for g in games)
    counts = {}
    for g in games:
        code = server_code(g["server"])
        counts[code] = counts.get(code, 0) + 1
    servers = ", ".join(f"{c} {n}" for c, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8])
    return (f"{title}: {len(games)} игр\n"
            f"   со свободными местами: {len(open_games)} (мест всего: {free})\n"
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
        free = g["slots"] if g.get("slots") is not None else "?"
        lines.append(f"{g['id']} · {server_code(g['server'])} · {day} · свободно {free}")
    extra = f"\n…и ещё {len(games) - 30}" if len(games) > 30 else ""
    return f"📋 {title}: {len(games)} игр (сначала с наибольшим числом свободных мест)\n\n" + "\n".join(lines) + extra


def watch_enabled():
    return r("GET", "cow:watch24") == "1"


def watch_panel(extra=""):
    on = watch_enabled()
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
            free = g["slots"] if g.get("slots") is not None else "—"
            send(
                owner,
                "⏩ Новая игра в списке!\n\n"
                f"🗺 Карта: {g['scenario']}\n"
                f"🌐 Сервер: {g['server']}\n"
                f"👥 Свободных мест: {free}\n"
                f"🕒 Старт: {g.get('start') or '—'}\n"
                f"🆔 Game ID: {g['id']}\n\n"
                f"🔗 {BASE_URL}/{g['id']}",
            )
    else:
        lines = [f"• {g['id']} · {server_code(g['server'])} · {g['scenario']} · мест {g.get('slots', '—')}"
                 for g in games[:25]]
        send(owner, f"⏩ Новых игр в списке: {len(games)}\n\n" + "\n".join(lines))


def check_new_games(silent=False):
    """Compare the list with what was already seen. silent=True only remembers current games."""
    games = [g for g in fetch_games_live() if game_matches(g, WATCH_PATTERNS)]
    new = [g for g in games if r("SADD", "cow:seen_games", g["id"]) == 1]
    if not silent and new:
        owner = get_owner()
        if owner:
            notify_new_games(owner, new)
    return len(games)


def watch_loop():
    while True:
        try:
            if watch_enabled():
                last = float(r("GET", "cow:last_watch") or 0)
                if time.time() - last >= WATCH_INTERVAL:
                    r("SET", "cow:last_watch", str(time.time()))
                    check_new_games()
        except Exception:
            log.exception("watch_loop error")
        time.sleep(30)


def maps_text(nid, display):
    items = json.loads(r("HGET", "cow:cur", nid) or "[]")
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


def alliance_maps_text(aid, display):
    items = json.loads(r("HGET", "cow:cur", aid) or "[]")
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


def status_text():
    stats = json.loads(r("GET", "cow:stats") or "{}")
    nicks = hgetall("cow:nicks")
    allis = hgetall("cow:allis")
    last_ok = r("GET", "cow:last_ok")
    error = r("GET", "cow:last_error")
    text = (
        "ℹ️ Статус трекера\n\n"
        f"Отслеживаемых ников: {len(nicks)}, альянсов: {len(allis)}\n"
        f"Последняя успешная проверка: {ago(last_ok)}\n"
        f"Фильтр карт: {' | '.join(SCENARIO_FILTERS) if SCENARIO_FILTERS else 'все карты'}\n"
        f"Игр в списке сайта: {stats.get('total', '—')}, проверяется: {stats.get('listed', '—')}\n"
        f"Прочитано: {stats.get('read', '—')}, ошибок: {stats.get('errors', '—')}\n"
        f"Интервал проверки: {SCAN_INTERVAL // 60} мин\n"
        f"Уведомления о новых играх {WATCH_LABEL}: {'вкл' if watch_enabled() else 'выкл'}"
    )
    if SCAN_LOCK.locked():
        text += "\n⏳ Сейчас идёт проверка"
    if error and int(r("GET", "cow:fails") or 0) > 0:
        text += f"\n⚠️ Последняя ошибка: {error}"
    return text


def add_targets(chat_id, raw_text, kind):
    """kind: 'nick' or 'ally'"""
    is_ally = kind == "ally"
    hash_key = "cow:allis" if is_ally else "cow:nicks"
    make_id = alliance_id if is_ally else nick_id
    names = [" ".join(line.split()) for line in raw_text.splitlines()]
    names = [n for n in names if n][:20]
    r("DEL", "cow:pending")
    if not names:
        send(chat_id, "Пусто. Нажмите кнопку добавления и отправьте название ещё раз.", MENU)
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
    send(chat_id, "\n\n".join(parts), MENU)


def handle_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    text = (msg.get("text") or "").strip()
    if not text:
        return
    text = LEGACY_BUTTONS.get(text, text)

    owner = get_owner()
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if owner is None:
        if command == "/start":
            r("SET", "cow:owner", str(chat_id), "NX")
            owner = get_owner()
        else:
            send(chat_id, "Отправьте /start, чтобы начать.")
            return
    if str(owner) != str(chat_id):
        send(chat_id, "Это личный бот. Доступ закрыт.")
        return

    if command in ("/start", "/menu", "/help"):
        r("DEL", "cow:pending")
        send(chat_id,
             "⚔️ Call of War Tracker\n\n"
             "Я слежу за игроками (по нику) и за альянсами и присылаю уведомление, когда они появляются "
             "в новой карте. Кнопка «📊 Игры сейчас» показывает, сколько игр x4 и x24 в списке, а «🔔 Новые игры x24» "
             "включает уведомления о появлении новых игр.\n\n"
             "Пользуйтесь кнопками внизу. Чтобы добавить ник или альянс, нажмите нужную кнопку и отправьте "
             "название (несколько: каждое с новой строки). Альянс пишите так же, как в колонке Alliance на сайте.",
             MENU)
        return

    if text == BTN_ADD:
        r("SET", "cow:pending", "add", "EX", "900")
        send(chat_id, "Отправьте ник игрока одним сообщением (точно как в игре).\n"
                      "Несколько ников: каждый с новой строки.")
        return

    if text == BTN_ADD_ALLY:
        r("SET", "cow:pending", "add_ally", "EX", "900")
        send(chat_id, "Отправьте название альянса одним сообщением, точно как оно написано "
                      "в колонке Alliance на странице игры на kr-cowstats.com.\n"
                      "Несколько альянсов: каждый с новой строки.")
        return

    if text == BTN_DEL:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        if not nicks:
            send(chat_id, "Ников в списке нет.", MENU)
        else:
            send(chat_id, "Какой ник удалить?", target_buttons(nicks=nicks, prefix_nick="del", icon_nick="❌"))
        return

    if text == BTN_DEL_ALLY:
        r("DEL", "cow:pending")
        allis = hgetall("cow:allis")
        if not allis:
            send(chat_id, "Альянсов в списке нет.", MENU)
        else:
            send(chat_id, "Какой альянс удалить?", target_buttons(allis=allis, prefix_ally="dela", icon_ally="❌"))
        return

    if text == BTN_LIST:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        allis = hgetall("cow:allis")
        if not nicks and not allis:
            send(chat_id, "Список пуст. Добавьте ник или альянс кнопками внизу.", MENU)
        else:
            parts = []
            if nicks:
                parts.append("👤 Игроки:\n" + "\n".join(f"• {n}" for n in sorted(nicks.values(), key=str.casefold)))
            if allis:
                parts.append("🛡 Альянсы:\n" + "\n".join(f"• {n}" for n in sorted(allis.values(), key=str.casefold)))
            send(chat_id, "📋 Что отслеживается\n\n" + "\n\n".join(parts), MENU)
        return

    if text == BTN_MAPS:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        allis = hgetall("cow:allis")
        if not nicks and not allis:
            send(chat_id, "Список пуст. Добавьте ник или альянс кнопками внизу.", MENU)
        elif len(nicks) + len(allis) == 1:
            if nicks:
                nid, display = next(iter(nicks.items()))
                send(chat_id, maps_text(nid, display), MENU)
            else:
                aid, display = next(iter(allis.items()))
                send(chat_id, alliance_maps_text(aid, display), MENU)
        else:
            send(chat_id, "Чьи карты показать?", target_buttons(nicks=nicks, allis=allis))
        return

    if text == BTN_GAMES:
        r("DEL", "cow:pending")
        body_text, markup = games_now_text()
        send(chat_id, body_text, markup)
        return

    if text == BTN_WATCH:
        r("DEL", "cow:pending")
        body_text, markup = watch_panel()
        send(chat_id, body_text, markup)
        return

    if text == BTN_SCAN:
        r("DEL", "cow:pending")
        if SCAN_LOCK.locked():
            send(chat_id, "⏳ Проверка уже идёт, результаты придут уведомлениями.", MENU)
        else:
            FORCE_SCAN.set()
            send(chat_id, "🔄 Проверка запущена (2–3 минуты). Новые находки придут уведомлениями, "
                          "а список карт можно посмотреть кнопкой «🗺 Карты игрока».", MENU)
        return

    if text == BTN_STATUS:
        r("DEL", "cow:pending")
        send(chat_id, status_text(), MENU)
        return

    if command:
        send(chat_id, "Пользуйтесь кнопками внизу или отправьте /menu.", MENU)
        return

    pending = r("GET", "cow:pending")
    if pending == "add":
        add_targets(chat_id, text, "nick")
        return
    if pending == "add_ally":
        add_targets(chat_id, text, "ally")
        return

    send(chat_id, "Не понял. Чтобы добавить ник или альянс, нажмите кнопку внизу.", MENU)


def handle_callback(cb):
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    tg("answerCallbackQuery", callback_query_id=cb.get("id"))
    if chat_id is None or str(get_owner()) != str(chat_id):
        return
    kind, _, tid = (cb.get("data") or "").partition(":")
    message_id = message.get("message_id")

    if kind in ("del", "dela"):
        hash_key = "cow:allis" if kind == "dela" else "cow:nicks"
        display = hgetall(hash_key).get(tid)
        if display is None:
            text = "Уже удалено."
        else:
            r("HDEL", hash_key, tid)
            r("HDEL", "cow:cur", tid)
            r("DEL", f"cow:seen:{tid}")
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
            r("SET", "cow:watch24", "1")
            r("SET", "cow:last_watch", str(time.time()))
        elif tid == "off":
            r("SET", "cow:watch24", "0")
        text, markup = watch_panel(extra)
        tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup)
    elif kind == "g":
        send(chat_id, games_list_text("x4" if tid == "x4" else "watch"), MENU)
    elif kind in ("maps", "mapsa"):
        hash_key = "cow:allis" if kind == "mapsa" else "cow:nicks"
        display = hgetall(hash_key).get(tid)
        if display is None:
            send(chat_id, "Уже удалено.", MENU)
        elif kind == "mapsa":
            send(chat_id, alliance_maps_text(tid, display), MENU)
        else:
            send(chat_id, maps_text(tid, display), MENU)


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
