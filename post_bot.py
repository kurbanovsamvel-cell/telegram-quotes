# -*- coding: utf-8 -*-
# Post bot: цитаты в Telegram-канал по расписанию.
# Расписание генерируется на каждый час: 3 поста в случайные минуты.
# Поддерживает quotes.csv с двумя столбцами: текст ; ссылка_на_картинку
# Если в строке есть ссылка на изображение - пост уходит как фото с подписью,
# иначе как обычный текстовый пост.

# -*- coding: utf-8 -*-
"""
Постинг цитат в Telegram-канал из GitHub Actions.

quotes.csv:  текст;автор;путь_или_ссылка_к_фото
             (все столбцы, кроме первого, могут быть пустыми)

state.json:  idx      - какая строка списка следующая
             day      - текущий день (UTC), для суточного плана
             plan     - {час: [минуты]} - случайный план 1-3 поста в час
             done     - список уже отправленных "час:минута" за сегодня
             last_post- время последнего поста (epoch, сек)

Важно: state.json коммитится ТОЛЬКО когда он реально изменился.
Проверки без новых постов не создают коммитов.
"""
import json
import os
import random
import subprocess
import sys
import time

import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")

QUOTES_FILE = "quotes.csv"
STATE_FILE = "state.json"

CHECKS = 12          # проверок за цикл
CHECK_EVERY = 300    # 5 минут между проверками
MIN_GAP = 15         # минимальная пауза между постами, минут
BRANCH = "main"


def log(msg):
    print(msg, flush=True)


# ------------------------- quotes.csv -------------------------

def load_quotes():
    rows = []
    try:
        with open(QUOTES_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(";")
                text = parts[0].strip() if len(parts) > 0 else ""
                author = parts[1].strip() if len(parts) > 1 else ""
                img = parts[2].strip() if len(parts) > 2 else ""
                if not text and not img:
                    continue  # полностью пустая строка
                rows.append((text, author, img))
    except FileNotFoundError:
        log(f"Нет файла {QUOTES_FILE}")
    return rows


# ------------------------- state.json -------------------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "idx" in data:
            data.setdefault("plan", {})
            data.setdefault("done", [])
            data.setdefault("last_post", 0)
            return data
    except Exception:
        pass
    return None


def save_state_file(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def state_signature(state):
    return json.dumps(state, sort_keys=True, ensure_ascii=False)


# ------------------------- план часа -------------------------

def plan_hour(count):
    """Случайные минуты часа: пауза между постами >= MIN_GAP.
    Если пост один - в первой половине часа."""
    while True:
        mins = sorted(random.sample(range(60), count))
        gaps_ok = all(b - a >= MIN_GAP for a, b in zip(mins, mins[1:]))
        first_ok = count != 1 or mins[0] <= 29
        if gaps_ok and first_ok:
            return mins


def daily_plan():
    return {str(h): plan_hour(random.randint(1, 3)) for h in range(24)}


# ------------------------- git -------------------------

def git_pull():
    r = subprocess.run(
        ["git", "pull", "--rebase", "--autostash"],
        capture_output=True, text=True,
    )
    out = (r.stdout + r.stderr).strip()
    for line in out.splitlines():
        if line.strip():
            log(line)


def git_commit_push(message):
    subprocess.run(["git", "add", STATE_FILE], capture_output=True, text=True)
    if subprocess.run(
        ["git", "diff", "--cached", "--quiet"], capture_output=True
    ).returncode == 0:
        return  # нечего коммитить
    r = subprocess.run(
        ["git", "commit", "-m", message], capture_output=True, text=True
    )
    for line in ((r.stdout or "") + (r.stderr or "")).splitlines():
        if line.strip():
            log(line)
    r = subprocess.run(
        ["git", "push", "origin", BRANCH], capture_output=True, text=True
    )
    for line in ((r.stdout or "") + (r.stderr or "")).splitlines():
        if line.strip():
            log(line)


# ------------------------- Telegram -------------------------

def tg(method, data=None, files=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        return requests.post(url, data=data or {}, files=files, timeout=120)
    except Exception as e:
        log(f"Ошибка сети: {e}")
        return None


def send_post(text, author, img):
    caption = ""
    if text and author:
        caption = f"{text}\n\n— {author}"
    elif author:
        caption = f"— {author}"
    else:
        caption = text

    if img:
        if img.startswith("http"):
            data = {"chat_id": CHAT_ID}
            if caption:
                data["caption"] = caption
            r = tg("sendPhoto", data=data)
        else:
            if not os.path.exists(img):
                log(f"Файл не найден в репозитории: {img}")
                return False
            data = {"chat_id": CHAT_ID}
            if caption:
                data["caption"] = caption
            with open(img, "rb") as fh:
                r = tg("sendPhoto", data=data, files={"photo": fh})
    else:
        r = tg("sendMessage", data={"chat_id": CHAT_ID, "text": caption})

    if r is not None and r.ok:
        try:
            if r.json().get("ok"):
                return True
        except Exception:
            return False
    body = r.text[:200] if r is not None else ""
    log(f"Ошибка Telegram: {body}")
    return False


# ------------------------- основной цикл -------------------------

def main():
    if not BOT_TOKEN or not CHAT_ID:
        log("Нет BOT_TOKEN или CHAT_ID — проверьте секреты")
        sys.exit(1)

    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")

    state = load_state()
    if state is None:
        state = {"idx": 0, "day": day, "plan": {}, "done": [], "last_post": 0}

    if state.get("day") != day or not state.get("plan"):
        state["day"] = day
        state["plan"] = daily_plan()
        state["done"] = []
        save_state_file(state)
        log(f"Новый день {day}: план на сутки готов")
        git_commit_push("update state")

    pushed = state_signature(state)  # что уже лежит на GitHub

    quotes = load_quotes()
    log(f"Загружено цитат: {len(quotes)}, следующая строка: {state['idx']}")

    cur_hour = None
    sent_this_hour = 0

    for i in range(1, CHECKS + 1):
        now = datetime.now(timezone.utc)
        log(f"--- проверка {i}/{CHECKS}, время {now:%H:%M:%S} UTC ---")

        git_pull()

        remote = load_state()
        if remote is not None:
            state = remote
            pushed = state_signature(state)  # свежее состояние уже на диске

        quotes = load_quotes()

        today = now.strftime("%Y-%m-%d")
        if state.get("day") != today:
            state["day"] = today
            state["plan"] = daily_plan()
            state["done"] = []
            log(f"Новый день {today}: план на сутки готов")

        hour = now.hour
        if str(hour) not in state["plan"]:
            state["plan"][str(hour)] = plan_hour(random.randint(1, 3))

        if cur_hour is None:
            cur_hour = hour
            log(f"Новый час: план минут {state['plan'][str(hour)]}")
        elif hour != cur_hour:
            log(
                f"Час отработан: {sent_this_hour} пост(ов). "
                f"Минуты следующего часа: {state['plan'][str(hour)]}"
            )
            cur_hour = hour
            sent_this_hour = 0

        cur = hour * 60 + now.minute
        planned = state["plan"].get(str(hour), [])
        due = [
            m for m in planned
            if hour * 60 + m <= cur and f"{hour}:{m}" not in state["done"]
        ]

        if not due:
            upcoming = [m for m in planned if hour * 60 + m > cur]
            if upcoming:
                log(f"Ещё рано: пост в {upcoming[0]}-й минуте часа (сейчас {now:%H:%M})")
        else:
            m = due[0]
            if time.time() - state.get("last_post", 0) < MIN_GAP * 60:
                log(f"Пауза: прошлый пост менее {MIN_GAP} минут назад, ждём {m}-й минуты")
            elif not quotes:
                log(f"{QUOTES_FILE} пуст — нечего постить")
            else:
                text, author, img = quotes[state["idx"] % len(quotes)]
                if send_post(text, author, img):
                    state["idx"] = (state["idx"] + 1) % len(quotes)
                    state["done"].append(f"{hour}:{m}")
                    state["last_post"] = int(time.time())
                    sent_this_hour += 1
                    log(f"Отправлено: {text or img}")
                else:
                    log("Пост не ушёл, повторю на следующей проверке")

        # --- ключевой момент: коммитим только реальные изменения ---
        sig = state_signature(state)
        if sig != pushed:
            save_state_file(state)
            git_commit_push("update state")
            pushed = state_signature(state)
        # иначе: состояние не трогаем и не коммитим вовсе

        if i < CHECKS:
            time.sleep(CHECK_EVERY)

    log("Цикл завершён")


if __name__ == "__main__":
    main()
