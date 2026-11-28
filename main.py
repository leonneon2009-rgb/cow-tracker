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
MAX_GAMES_PER_SCAN = 150
HEADERS = {"User-Agent": "CallOfWarTracker/2.0 (personal tracking bot)"}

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


def parse_games_list(html: str):
    """Return game records from links such as /10978252 (list or table layout)."""
    soup = BeautifulSoup(html, "html.parser")
    games = {}
    for a in soup.find_all("a", href=True):
        m = re.search(r"/(\d{8})/?$", a["href"].strip())
        if not m:
            continue
        gid = m.group(1)
        box = a.find_parent(["li", "tr"])
        text = box.get_text(" ", strip=True) if box else ""
        server = re.search(r"server:\s*(\S+)", text)
        scen = re.search(r"Scenario:\s*(.+?)\.\s*Start Date", text)
        games[gid] = {
            "id": gid,
            "server": server.group(1) if server else "Unknown",
            "scenario": scen.group(1) if scen else "Unknown scenario",
        }
    return list(games.values())


def parse_game_players(html: str):
    """
    Read the map's participant table by column names, not fixed column positions.
    The site currently labels the relevant columns PlayerID, Name and Nation Name.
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

            players.append({
                "nickname": nickname,
                "nickname_key": normalize_nickname(nickname),
                "nation": nation
            })

        return players

    # Empty/missing table is not treated as a successful empty result:
    # this avoids silently missing players if the website changes its HTML.
    raise ValueError("Не найдена таблица участников с колонками PlayerID и Name.")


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
BTN_LIST = "📋 Мои ники"
BTN_MAPS = "🗺 Карты игрока"
BTN_SCAN = "🔄 Проверить сейчас"
BTN_STATUS = "ℹ️ Статус"

MENU = {
    "keyboard": [
        [{"text": BTN_ADD}, {"text": BTN_DEL}],
        [{"text": BTN_LIST}, {"text": BTN_MAPS}],
        [{"text": BTN_SCAN}, {"text": BTN_STATUS}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def nick_buttons(prefix, icon, nicks):
    rows = []
    for nid, display in sorted(nicks.items(), key=lambda kv: kv[1].casefold()):
        rows.append([{"text": f"{icon} {display}"[:60], "callback_data": f"{prefix}:{nid}"}])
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


def _scan():
    nicks = hgetall("cow:nicks")
    if not nicks:
        return
    wanted = {normalize_nickname(display): nid for nid, display in nicks.items()}

    try:
        games = parse_games_list(fetch_html(GAMES_URL))[:MAX_GAMES_PER_SCAN]
        if not games:
            raise RuntimeError("На странице Games List не найдено игр (возможно, сменилась разметка).")
    except Exception as exc:
        register_failure(str(exc))
        return

    found = {nid: {} for nid in nicks}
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
        if index < len(games) - 1:
            time.sleep(REQUEST_DELAY_SECONDS)

    if read == 0:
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

    r("SET", "cow:fails", "0")
    r("SET", "cow:last_ok", str(time.time()))
    r("SET", "cow:stats", json.dumps({"listed": len(games), "read": read, "errors": len(failed)}))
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


def status_text():
    stats = json.loads(r("GET", "cow:stats") or "{}")
    nicks = hgetall("cow:nicks")
    last_ok = r("GET", "cow:last_ok")
    error = r("GET", "cow:last_error")
    text = (
        "ℹ️ Статус трекера\n\n"
        f"Отслеживаемых ников: {len(nicks)}\n"
        f"Последняя успешная проверка: {ago(last_ok)}\n"
        f"Игр в списке сайта: {stats.get('listed', '—')}\n"
        f"Прочитано: {stats.get('read', '—')}, ошибок: {stats.get('errors', '—')}\n"
        f"Интервал проверки: {SCAN_INTERVAL // 60} мин"
    )
    if SCAN_LOCK.locked():
        text += "\n⏳ Сейчас идёт проверка"
    if error and int(r("GET", "cow:fails") or 0) > 0:
        text += f"\n⚠️ Последняя ошибка: {error}"
    return text


def add_nicks(chat_id, raw_text):
    names = [" ".join(line.split()) for line in raw_text.splitlines()]
    names = [n for n in names if n][:20]
    r("DEL", "cow:pending")
    if not names:
        send(chat_id, "Ник пустой. Нажмите «➕ Добавить ник» и отправьте ник ещё раз.", MENU)
        return
    added, existed, too_long = [], [], []
    for name in names:
        if len(name) > 60:
            too_long.append(name[:20] + "…")
            continue
        nid = nick_id(name)
        if r("HEXISTS", "cow:nicks", nid):
            existed.append(name)
        else:
            r("HSET", "cow:nicks", nid, name)
            added.append(name)
    parts = []
    if added:
        parts.append("✅ Добавлено: " + ", ".join(added) +
                     "\nПроверяю карты (около 2–3 минут). Если игрок сейчас в игре, пришлю уведомление.")
        FORCE_SCAN.set()
    if existed:
        parts.append("Уже отслеживается: " + ", ".join(existed))
    if too_long:
        parts.append("Слишком длинный ник (макс. 60 символов): " + ", ".join(too_long))
    send(chat_id, "\n\n".join(parts), MENU)


def handle_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    text = (msg.get("text") or "").strip()
    if not text:
        return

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
             "Я слежу за игроками по нику и присылаю уведомление, когда игрок появляется в новой карте.\n\n"
             "Пользуйтесь кнопками внизу. Чтобы добавить ник, нажмите «➕ Добавить ник» и отправьте ник "
             "(несколько ников: каждый с новой строки).",
             MENU)
        return

    if text == BTN_ADD:
        r("SET", "cow:pending", "add", "EX", "900")
        send(chat_id, "Отправьте ник игрока одним сообщением (точно как в игре).\n"
                      "Несколько ников: каждый с новой строки.")
        return

    if text == BTN_DEL:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        if not nicks:
            send(chat_id, "Список пуст. Добавьте ник кнопкой «➕ Добавить ник».", MENU)
        else:
            send(chat_id, "Какой ник удалить?", nick_buttons("del", "❌", nicks))
        return

    if text == BTN_LIST:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        if not nicks:
            send(chat_id, "Список пуст. Добавьте ник кнопкой «➕ Добавить ник».", MENU)
        else:
            names = sorted(nicks.values(), key=str.casefold)
            send(chat_id, "📋 Отслеживаемые ники:\n\n" + "\n".join(f"• {n}" for n in names), MENU)
        return

    if text == BTN_MAPS:
        r("DEL", "cow:pending")
        nicks = hgetall("cow:nicks")
        if not nicks:
            send(chat_id, "Список пуст. Добавьте ник кнопкой «➕ Добавить ник».", MENU)
        elif len(nicks) == 1:
            nid, display = next(iter(nicks.items()))
            send(chat_id, maps_text(nid, display), MENU)
        else:
            send(chat_id, "Чьи карты показать?", nick_buttons("maps", "🗺", nicks))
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

    if r("GET", "cow:pending") == "add":
        add_nicks(chat_id, text)
        return

    send(chat_id, "Не понял. Чтобы добавить ник, нажмите «➕ Добавить ник».", MENU)


def handle_callback(cb):
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    tg("answerCallbackQuery", callback_query_id=cb.get("id"))
    if chat_id is None or str(get_owner()) != str(chat_id):
        return
    kind, _, nid = (cb.get("data") or "").partition(":")
    nicks = hgetall("cow:nicks")
    display = nicks.get(nid)

    if kind == "del":
        if display is None:
            text = "Этот ник уже удалён."
        else:
            r("HDEL", "cow:nicks", nid)
            r("HDEL", "cow:cur", nid)
            r("DEL", f"cow:seen:{nid}")
            text = f"🗑 Удалён: {display}"
        tg("editMessageText", chat_id=chat_id, message_id=message.get("message_id"), text=text)
    elif kind == "maps":
        if display is None:
            send(chat_id, "Этот ник уже удалён.", MENU)
        else:
            send(chat_id, maps_text(nid, display), MENU)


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
    if PUBLIC_URL:
        threading.Thread(target=setup_webhook, daemon=True).start()
    else:
        threading.Thread(target=poll_loop, daemon=True).start()
    log.info("Call of War Tracker started on port %s", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
