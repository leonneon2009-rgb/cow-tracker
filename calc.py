"""
Battle calculator for Call of War.

* simulate()        - round-by-round battle model (Monte Carlo + typical case)
* extract_side()    - reads army screenshots with the Gemini API and returns JSON
* normalize_side()  - validates what was read
* parse_options()   - reads options such as "x4 родина d+10" typed by the user

The model follows the publicly described combat mechanics (damage is dealt simultaneously every
round, army damage depends on health as 0.8 * HP% + 20%, damage is spread over the enemy units
by the number of units, random factor 80-120%). It is an estimate, not the game's own code.
"""
import base64
import json
import random
import re
import statistics
import time

import requests

TARGET_CLASSES = ("unarmored", "light_armor", "heavy_armor", "airplane", "ship", "submarine")
VEC_CLASSES = TARGET_CLASSES + ("buildings", "morale")
CLASS_RU = {
    "unarmored": "неброн. (пехота, орудия)",
    "light_armor": "лёгкая броня",
    "heavy_armor": "тяжёлая броня",
    "airplane": "авиация",
    "ship": "корабли",
    "submarine": "подлодки",
}
MAX_ROUNDS = 300


class CalcError(Exception):
    """Problem that can be explained to the user in plain words."""


class GeminiError(CalcError):
    """The Gemini service itself failed (key, model, limits, network), not the screenshots."""


# ---------------------------------------------------------------- helpers

def _num(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d+(?:\.\d+)?", str(value).strip().replace(",", ".").replace("%", ""))
    return float(m.group(0)) if m else None


def eff(fraction: float) -> float:
    """Damage efficiency of a unit with the given share of its hit points."""
    return 0.2 + 0.8 * min(max(fraction, 0.0), 1.0)


def fmt(x, digits=1) -> str:
    return f"{x:.{digits}f}".replace(".", ",")


def fmt_min(x: float) -> str:
    """Minutes without useless zeros: 7.5 -> '7,5', 1.25 -> '1,25', 30 -> '30'."""
    return f"{x:.2f}".rstrip("0").rstrip(".").replace(".", ",")


# ---------------------------------------------------------------- options typed by the user

def parse_options(text: str) -> dict:
    """
    x4 / x24 / x1           game speed (strike every 30 min / speed)
    родина (home)           defender is in its home province: +15% strength, -15% incoming damage
    родина_а (home_a)       the same for the attacker
    a+10 / a-20             extra strength change of the attacker, percent (а = a)
    d+10 / d-20             extra strength change of the defender, percent (д = d)
    ap15 / dp15             extra damage protection of the attacker / defender, percent (ап / дп)
    Bonuses that are already visible in the screenshots (Combat influences) are already inside the numbers.
    """
    t = (text or "").lower()
    opts = {"speed": None, "a_str": 0.0, "d_str": 0.0, "a_prot": 0.0, "d_prot": 0.0}
    m = re.search(r"(?<![\w])[xх]\s*(\d{1,3})(?![\w])", t)
    if m:
        opts["speed"] = int(m.group(1))
    if re.search(r"родина_а|родина-а|home_a", t):
        opts["a_str"] += 15
        opts["a_prot"] += 15
        t = re.sub(r"родина_а|родина-а|home_a", " ", t)
    if re.search(r"родина|home", t):
        opts["d_str"] += 15
        opts["d_prot"] += 15
    for key, pattern in (
        ("a_prot", r"(?<!\w)(?:ap|ап)\s*(\d+)"),
        ("d_prot", r"(?<!\w)(?:dp|дп)\s*(\d+)"),
    ):
        for m in re.finditer(pattern, t):
            opts[key] += float(m.group(1))
    for key, pattern in (
        ("a_str", r"(?<!\w)[aа]\s*([+-]\d+)"),
        ("d_str", r"(?<!\w)[dд]\s*([+-]\d+)"),
    ):
        for m in re.finditer(pattern, t):
            opts[key] += float(m.group(1))
    return opts


# ---------------------------------------------------------------- reading screenshots (Gemini)

GEMINI_PROMPT = """You are reading screenshots from the strategy game Call of War (interface may be Russian or English).
The screenshots show ONE army. Extract the data and answer with a single JSON object only.

Rules:
- Read only what is visible. NEVER guess or invent numbers: use null when a value is not visible.
- Decimal commas become dots (52,4 -> 52.4).
- "units": one entry per unit type in the army:
    name, level (the level badge; "Level 1" -> 1), count (number on the unit card),
    class: one of unarmored, light_armor, heavy_armor, airplane, ship, submarine.
      Use the class icon on the unit card (soldier icon = unarmored, and that includes infantry, artillery and anti-tank guns;
      armored car / light tank icon = light_armor; tank icon = heavy_armor; plane = airplane; ship = ship; submarine = submarine).
      If no icon is visible, infer it from the unit name.
    hp and hp_max: from the UNITS table of the Army Details window ("74.5 / 92.0" -> hp 74.5, hp_max 92.0) for that unit type,
    strength: the Strength column of that row.
- "attack" and "defense": the "Damage against type" table of Army Details, keys: unarmored, light_armor, heavy_armor, airplane,
  ship, submarine, buildings, morale (Unarmored, Light Armor, Heavy Armor, Airplane, Ship, Submarine, Buildings, Province morale).
- "army_hp" and "army_hp_max": the total HP shown on the main army panel (e.g. 176 / 176), if visible.
- "modifiers": percentages from COMBAT INFLUENCES if visible: army_health, terrain_strength, homeland_strength,
  homeland_protection, fortification (null if not visible).
- "name": army name, "nation": country name.
- "doctrine": judge by unit models and the banner behind the unit cards: Axis (German units, iron cross), Allies,
  Comintern (Soviet), Pan-Asian (Japanese rising-sun style). Use null if unsure.
- "notes": short remark if something important was unreadable.

JSON schema:
{"name": str|null, "nation": str|null, "doctrine": str|null,
 "units": [{"name": str, "level": int|null, "count": int, "class": str|null, "hp": number|null, "hp_max": number|null, "strength": number|null}],
 "army_hp": number|null, "army_hp_max": number|null,
 "attack": {"unarmored": number|null, "light_armor": number|null, "heavy_armor": number|null, "airplane": number|null, "ship": number|null, "submarine": number|null, "buildings": number|null, "morale": number|null},
 "defense": {same keys as attack},
 "modifiers": {"army_health": number|null, "terrain_strength": number|null, "homeland_strength": number|null, "homeland_protection": number|null, "fortification": number|null},
 "notes": str|null}
"""


RETRY_PAUSES = (4, 10)          # seconds before the 2nd and 3rd attempt when Gemini is overloaded
RETRY_STATUSES = (500, 502, 503, 504)


def _parse_gemini_answer(resp) -> dict:
    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        data = json.loads(text)
        if isinstance(data, list):
            data = data[0]
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except Exception:
        raise GeminiError("Не удалось разобрать ответ Gemini. Пришлите скриншоты ещё раз "
                          "(лучше как файлы, без сжатия).")


def clean_model_name(raw: str) -> str:
    """'  "models/gemini-x"  ' -> 'gemini-x'. Raises GeminiError if what is left is not a model name."""
    name = str(raw or "").strip().strip("\"'`").strip()
    if name.lower().startswith("models/"):
        name = name[len("models/"):]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise GeminiError(f"Название модели выглядит неверно: «{str(raw)[:60]}». Нужно писать только само название, "
                          "например gemini-3.8-flash: без пробелов, кавычек и слова models/. "
                          "Проверьте GEMINI_MODEL (и GEMINI_FALLBACK_MODELS) в Render → Environment.")
    return name


def _error_for(status, message) -> GeminiError:
    message = str(message)[:300]
    if status in RETRY_STATUSES:
        return GeminiError(f"Сервис Gemini сейчас перегружен или недоступен (ошибка {status}). Это обычно временно: "
                           "подождите минуту и нажмите «✅ Готово» ещё раз.")
    if status == 429:
        return GeminiError("Лимит бесплатного Gemini на сейчас исчерпан. Попробуйте через несколько минут.")
    hint = ""
    if status in (400, 403, 404) and "model" in message.lower():
        hint = ("\nЕсли ошибка про модель, проверьте GEMINI_MODEL в Render → Environment: только название, например "
                "gemini-3.8-flash, без пробелов, кавычек и «models/» (подсказка о подходящей модели может быть "
                "в тексте ошибки выше).")
    return GeminiError(f"Gemini вернул ошибку {status}: {message}{hint}")


def extract_side(images, api_key: str, model: str, fallbacks=()) -> dict:
    """
    images: list of (bytes, mime_type). Returns the JSON object read by Gemini.
    Temporary overload (5xx) is retried; if a model keeps failing, the next one from `fallbacks` is tried.
    """
    if not api_key:
        raise GeminiError("Не задан GEMINI_API_KEY в настройках Render.")
    parts = [{"text": GEMINI_PROMPT}]
    for data, mime in images:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}})
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    primary = clean_model_name(model)
    names = [primary]
    for m in fallbacks:
        try:
            cleaned = clean_model_name(m)
        except GeminiError:
            continue                          # ignore a broken fallback name
        if cleaned not in names:
            names.append(cleaned)
    last_error = None
    for name in names:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent"
        # with spare models the first ones get only 2 attempts, the last model gets all of them
        attempts = len(RETRY_PAUSES) + 1 if name == names[-1] else 2
        for attempt in range(attempts):
            if attempt:
                time.sleep(RETRY_PAUSES[attempt - 1])
            try:
                resp = requests.post(url, headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                                     json=body, timeout=90)
            except Exception as exc:
                last_error = GeminiError(f"Не удалось связаться с Gemini: {str(exc)[:120]}")
                continue
            if resp.status_code == 200:
                return _parse_gemini_answer(resp)
            try:
                message = resp.json()["error"]["message"]
            except Exception:
                message = resp.text
            last_error = _error_for(resp.status_code, message)
            if resp.status_code in (400, 403, 404):
                last_error = GeminiError(f"{last_error} (модель: {name})")
            if resp.status_code in RETRY_STATUSES:
                continue                      # overloaded: wait and try the same model again
            if resp.status_code in (404, 429):
                break                         # this model is unavailable or out of quota: try the next one
            raise last_error                  # wrong key / bad request: retrying will not help
    raise last_error


# ---------------------------------------------------------------- validation

def normalize_side(raw: dict) -> dict:
    """Clean the data read from screenshots. Raises CalcError listing what is missing."""
    missing, notes = [], []
    if raw.get("notes"):
        notes.append(str(raw["notes"])[:150])
    groups = []
    for u in raw.get("units") or []:
        n = _num(u.get("count"))
        if not n or n <= 0:
            continue
        cls = str(u.get("class") or "").strip().lower()
        if cls not in TARGET_CLASSES:
            missing.append(f"класс юнита «{u.get('name', '?')}»")
            continue
        groups.append({
            "name": str(u.get("name") or "?")[:30],
            "level": int(_num(u.get("level")) or 1),
            "cls": cls,
            "n": int(n),
            "hp": _num(u.get("hp")),
            "hp_max": _num(u.get("hp_max")),
            "strength": _num(u.get("strength")),
        })
    if not groups:
        missing.append("состав армии (тип юнитов и количество)")
    if groups and any(g["hp"] is None or g["hp_max"] is None for g in groups):
        total, total_max = _num(raw.get("army_hp")), _num(raw.get("army_hp_max"))
        if total is not None and total_max is not None:
            count = sum(g["n"] for g in groups)
            for g in groups:
                if g["hp"] is None or g["hp_max"] is None:
                    g["hp"], g["hp_max"] = total * g["n"] / count, total_max * g["n"] / count
            notes.append("HP по типам юнитов не видно, распределил поровну по числу юнитов")
        else:
            missing.append("HP юнитов (таблица Units в окне Army Details)")
    for g in groups:
        if g["hp"] is not None and g["hp_max"] is not None and g["hp_max"] > 0:
            g["hp"] = min(g["hp"], g["hp_max"])
    vec = {}
    for kind in ("attack", "defense"):
        src = raw.get(kind) or {}
        vec[kind] = {c: _num(src.get(c)) for c in VEC_CLASSES}
    if not any(v is not None for v in vec["attack"].values()):
        missing.append("таблица «Damage against type» (Attack / Defense) в окне Army Details")
    if missing:
        raise CalcError(", ".join(missing))
    return {
        "name": str(raw.get("name") or "")[:40],
        "nation": str(raw.get("nation") or "")[:30],
        "doctrine": raw.get("doctrine"),
        "groups": groups,
        "vec": vec,
        "modifiers": raw.get("modifiers") or {},
        "notes": notes,
        "str_pct": 0.0,
        "prot_pct": 0.0,
    }


def check_matchup(att: dict, dfn: dict) -> None:
    problems = []
    for cls in {g["cls"] for g in dfn["groups"]}:
        if att["vec"]["attack"].get(cls) is None:
            problems.append(f"у нападающего нет значения «Attack против {CLASS_RU[cls]}»")
    for cls in {g["cls"] for g in att["groups"]}:
        if dfn["vec"]["defense"].get(cls) is None:
            problems.append(f"у защитника нет значения «Defense против {CLASS_RU[cls]}»")
    if problems:
        raise CalcError("; ".join(problems))


# ---------------------------------------------------------------- simulation

class _State:
    def __init__(self, side: dict, kind: str):
        self.groups = []
        for g in side["groups"]:
            unit_max = g["hp_max"] / g["n"]
            self.groups.append({"n": g["n"], "alive": g["n"], "u": g["hp"] / g["n"], "umax": unit_max, "cls": g["cls"]})
        strengths = [g.get("strength") for g in side["groups"]]
        if all(s for s in strengths):
            self.w = [s / max(eff(gr["u"] / gr["umax"]), 0.2) for s, gr in zip(strengths, self.groups)]
        else:
            self.w = [float(g["n"]) for g in side["groups"]]
        self.vec = side["vec"][kind]
        self.mult = 1 + side.get("str_pct", 0.0) / 100
        self.prot = min(side.get("prot_pct", 0.0), 95.0) / 100
        self.f0 = self.factor() or 1.0

    def factor(self) -> float:
        total = sum(self.w)
        acc = 0.0
        for w, g in zip(self.w, self.groups):
            if g["alive"] > 0:
                acc += w * (g["alive"] / g["n"]) * eff(g["u"] / g["umax"])
        return acc / total if total else 0.0

    def alive(self) -> int:
        return sum(g["alive"] for g in self.groups)

    def hp(self) -> float:
        return sum(g["alive"] * g["u"] for g in self.groups)

    def hp_max(self) -> float:
        return sum(g["n"] * g["umax"] for g in self.groups)

    def output(self, rng, rnd: bool) -> dict:
        scale = self.factor() / self.f0 * self.mult
        out = {}
        for cls in TARGET_CLASSES:
            value = self.vec.get(cls)
            if value is None:
                continue
            out[cls] = value * scale * (rng.uniform(0.8, 1.2) if rnd else 1.0)
        return out

    def receive(self, out: dict, prot: float) -> None:
        n_total = self.alive()
        if n_total <= 0:
            return
        for g in self.groups:
            if g["alive"] <= 0:
                continue
            per_unit = out.get(g["cls"], 0.0) / n_total * (1 - prot)
            g["u"] -= per_unit
            if g["u"] <= 1e-9:
                g["u"], g["alive"] = 0.0, 0


def _battle(att: dict, dfn: dict, rng, rnd: bool) -> dict:
    a, d = _State(att, "attack"), _State(dfn, "defense")
    rounds = 0
    while rounds < MAX_ROUNDS and a.alive() and d.alive():
        rounds += 1
        out_a, out_d = a.output(rng, rnd), d.output(rng, rnd)     # both sides strike at the same time
        d.receive(out_a, d.prot)
        a.receive(out_d, a.prot)
    if a.alive() and not d.alive():
        winner = "attacker"
    elif d.alive() and not a.alive():
        winner = "defender"
    elif not a.alive() and not d.alive():
        winner = "draw"
    else:
        winner = "stalemate"
    return {
        "winner": winner, "rounds": rounds,
        "a_hp": a.hp(), "a_alive": a.alive(), "a_max": a.hp_max(),
        "d_hp": d.hp(), "d_alive": d.alive(), "d_max": d.hp_max(),
    }


def _pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p))]


def simulate(att: dict, dfn: dict, runs: int = 2000, seed=None) -> dict:
    check_matchup(att, dfn)
    typical = _battle(att, dfn, random.Random(0), rnd=False)
    rng = random.Random(seed)
    results = [_battle(att, dfn, rng, rnd=True) for _ in range(runs)]
    count = {k: sum(1 for r in results if r["winner"] == k) for k in ("attacker", "defender", "draw", "stalemate")}
    best = max(("attacker", "defender"), key=lambda k: count[k])
    summary = {"typical": typical, "chances": {k: v / runs for k, v in count.items()}, "likely_winner": best}
    won = [r for r in results if r["winner"] == best]
    if won:
        key_hp, key_alive = ("a_hp", "a_alive") if best == "attacker" else ("d_hp", "d_alive")
        summary["winner_hp"] = (statistics.median(r[key_hp] for r in won), _pct([r[key_hp] for r in won], 0.1),
                                _pct([r[key_hp] for r in won], 0.9))
        summary["winner_alive"] = statistics.median(r[key_alive] for r in won)
        summary["rounds"] = (statistics.median(r["rounds"] for r in won), _pct([r["rounds"] for r in won], 0.1),
                             _pct([r["rounds"] for r in won], 0.9))
        summary["winner_hp_max"] = won[0]["a_max" if best == "attacker" else "d_max"]
        summary["winner_units"] = sum(g["n"] for g in (att if best == "attacker" else dfn)["groups"])
    return summary


# ---------------------------------------------------------------- text for Telegram

def describe_side(side: dict) -> str:
    units = ", ".join(f"{g['name']} L{g['level']} ×{g['n']}" for g in side["groups"])
    hp = sum(g["hp"] for g in side["groups"])
    mx = sum(g["hp_max"] for g in side["groups"])
    head = " ".join(x for x in (side.get("nation") or side.get("name") or "?",) if x)
    doctrine = f", доктрина: {side['doctrine']}" if side.get("doctrine") else ""
    return f"{head}: {units} (HP {fmt(hp)}/{fmt(mx)}{doctrine})"


def apply_options(att: dict, dfn: dict, opts: dict) -> None:
    att["str_pct"], att["prot_pct"] = opts.get("a_str", 0.0), opts.get("a_prot", 0.0)
    dfn["str_pct"], dfn["prot_pct"] = opts.get("d_str", 0.0), opts.get("d_prot", 0.0)


def format_result(att: dict, dfn: dict, res: dict, speed: int) -> str:
    interval = 30.0 / speed
    best = res["likely_winner"]
    ch = res["chances"]
    names = {"attacker": "нападающий", "defender": "защищающийся"}
    lines = ["⚔️ Расчёт боя", "",
             "🔴 Нападает: " + describe_side(att),
             "🔵 Защита: " + describe_side(dfn), ""]
    if ch["attacker"] == ch["defender"] == 0:
        lines.append("Бой не закончился: ни один стек не может уничтожить другой (слишком малый урон).")
        return "\n".join(lines)
    side = att if best == "attacker" else dfn
    title = side.get("nation") or side.get("name") or names[best]
    lines.append(f"🏆 Победит: {names[best]} ({title}), шанс {fmt(ch[best] * 100, 0)}%")
    if ch["draw"] > 0.005:
        lines.append(f"   ничья (оба уничтожены): {fmt(ch['draw'] * 100, 0)}%")
    other = "defender" if best == "attacker" else "attacker"
    if ch[other] > 0.005:
        lines.append(f"   шанс противника: {fmt(ch[other] * 100, 0)}%")
    if "winner_hp" in res:
        med, lo, hi = res["winner_hp"]
        mx = res["winner_hp_max"]
        lines.append(f"❤️ HP победителя: ≈{fmt(med, 0)} из {fmt(mx, 0)} ({fmt(med / mx * 100, 0)}%), "
                     f"диапазон {fmt(lo, 0)}–{fmt(hi, 0)}")
        lines.append(f"🪖 Юнитов останется: ≈{fmt(res['winner_alive'], 0)} из {res['winner_units']}")
        rmed, rlo, rhi = res["rounds"]
        gap = max(rmed - 1, 0) * interval
        spread = f" (чаще {int(rlo)}–{int(rhi)})" if rlo != rhi else ""
        lines.append(f"🔢 Ударов: {int(rmed)}{spread}; при x{speed} удар раз в {fmt_min(interval)} мин, "
                     f"от первого до последнего удара ≈{fmt_min(gap)} мин")
    notes = (att.get("notes") or []) + (dfn.get("notes") or [])
    for n in notes[:3]:
        lines.append("ℹ️ " + n)
    mods = []
    for label, side_ in (("нападающий", att), ("защитник", dfn)):
        if side_.get("str_pct") or side_.get("prot_pct"):
            mods.append(f"{label}: сила {side_['str_pct']:+.0f}%, защита от урона {side_['prot_pct']:.0f}%")
    if mods:
        lines.append("⚙️ Доп. условия: " + "; ".join(mods))
    lines.append("")
    lines.append("Это оценка по среднему: в игре урон случайный (80–120%). Бонусы, видимые на скриншотах, "
                 "уже учтены в цифрах.")
    return "\n".join(lines)
