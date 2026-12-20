# -*- coding: utf-8 -*-
"""Постинг цитат в Telegram-канал из quotes.csv.

Формат строки CSV (разделитель ";"):
  Текст;Автор;images/foto.jpg  -> фото + подпись "Текст

  — Автор"
  Текст;Автор;                 -> текст + подпись "— Автор" (в одном сообщении)
  Текст;;                      -> просто текст
  ;;images/foto2.jpeg          -> только фото без подписи
Путь к фото: либо http(s)-ссылка, либо файл в репозитории
(берётся с raw.githubusercontent.com ветки main).
Состояние: state.json (idx — сколько цитат уже отправлено).
"""
import csv
import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

MSK = timezone(timedelta(hours=3))
CSV_PATH = "quotes.csv"
STATE_PATH = "state.json"
TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT = os.environ.get("CHANNEL_ID", "")
API = f"https://api.telegram.org/bot{TOKEN}"
CHECKS = 4
INTERVAL = 300  # 5 минут между проверками


def log(*args):
    print(*args, flush=True)


def now_msk():
    return datetime.now(MSK)


# ---------------- state ----------------
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    if not isinstance(s, dict):
        s = {}
    s.setdefault("idx", 0)
    if not isinstance(s.get("idx"), int) or s["idx"] < 0:
        s["idx"] = 0
    # старые версии писали sent числом или меткой времени — приводим к списку
    if not isinstance(s.get("sent"), list):
        s["sent"] = []
    s.setdefault("plan", [])
    return s


def make_plan():
    """1-3 случайные минуты часа с паузой не меньше 15 минут между постами."""
    count = random.randint(1, 3)
    candidates = list(range(2, 59))
    random.shuffle(candidates)
    plan = []
    for m in candidates:
        if all(abs(m - p) >= 15 for p in plan):
            plan.append(m)
            if len(plan) == count:
                break
    if not plan:
        plan = [random.randint(2, 58)]
    return sorted(plan)


def load_quotes():
    rows = []
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f, delimiter=";"):
            if not row or not any(x.strip() for x in row):
                continue
            while len(row) < 3:
                row.append("")
            rows.append([c.strip() for c in row[:3]])
    return rows


def img_url(path):
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://"):
        return path
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        return None
    return f"https://raw.githubusercontent.com/{repo}/main/{path.lstrip('/')}"


def build_caption(text, author):
    text = (text or "").strip()
    author = (author or "").strip()
    if text and author:
        return f"{text}\n\n— {author}"
    if text:
        return text
    if author:
        return f"— {author}"
    return ""


def send(row):
    text, author, img = row
    caption = build_caption(text, author)
    url = img_url(img)
    try:
        if url:
            data = {"chat_id": CHAT, "photo": url}
            if caption:
                data["caption"] = caption
            r = requests.post(f"{API}/sendPhoto", data=data, timeout=30)
        else:
            r = requests.post(f"{API}/sendMessage",
                              data={"chat_id": CHAT, "text": caption}, timeout=30)
        ok = r.json().get("ok", False)
        if not ok:
            log("Telegram ответил ошибкой:", r.text[:300])
        return ok
    except Exception as e:
        log("Ошибка отправки:", repr(e))
        return False


# ---------------- git ----------------
def run_git(cmd):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(cmd, timeout=120, env=env,
                          capture_output=True, text=True)


def save_state_and_commit(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    pull = run_git(["git", "pull", "--rebase", "--autostash", "origin", "main"])
    if pull.returncode != 0:
        log("git pull не прошёл (продолжаю):", (pull.stderr or "")[-200:])
    run_git(["git", "add", STATE_PATH])
    commit = run_git(["git", "-c", "user.name=quote-bot",
                      "-c", "user.email=actions@users.noreply.github.com",
                      "commit", "-m", "chore: state update [skip ci]"])
    if commit.returncode != 0:
        log("Состояние сохранено, коммитить нечего (без изменений).")
        return
    push = run_git(["git", "push", "origin", "HEAD:main"])
    if push.returncode == 0:
        log("Состояние сохранено и запушено.")
    else:
        log("git push ошибка:", (push.stderr or "")[-300:])


# ---------------- main ----------------
def main():
    log("Секреты: BOT_TOKEN", "есть" if TOKEN else "НЕТ" + ",",
        "CHANNEL_ID", "есть" if CHAT else "НЕТ")
    if not TOKEN or not CHAT:
        log("Нет секретов — выходим.")
        return
    quotes = load_quotes()
    log(f"Загружено цитат: {len(quotes)}")
    if not quotes:
        log("quotes.csv пуст — нечего постить.")
        return
    state = load_state()
    if state["idx"] >= len(quotes):
        log(f"Все {len(quotes)} цитат уже отправлены (idx={state['idx']}) — постов не будет.")

    for i in range(1, CHECKS + 1):
        now = now_msk()
        log(f"--- проверка {i}/{CHECKS}, время {now:%H:%M:%S} МСК ---")
        h = now.hour
        if state.get("hour") != h:
            state["hour"] = h
            state["plan"] = make_plan()
            state["sent"] = []
            log(f"Новый час: план минут {state['plan']}")
        due = [m for m in state.get("plan", [])
               if m <= now.minute and m not in state["sent"]]
        for m in due:
            if state["idx"] >= len(quotes):
                break
            row = quotes[state["idx"]]
            has_img = bool(img_url(row[2]))
            log(f"Пост по плану ({m:02d} мин): строка {state['idx'] + 1}, "
                f"фото: {'да' if has_img else 'нет'}")
            if send(row):
                state["idx"] += 1
                state["sent"].append(m)
                log(f"Отправлено: строка {state['idx']}")
            else:
                log("Не удалось отправить — попробует следующий прогон.")
                break
        save_state_and_commit(state)
        if i < CHECKS:
            log("Пауза 5 минут.")
            time.sleep(INTERVAL)
    log("Прогон завершён штатно.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("Непредвиденная ошибка (прогон завершён без падения):", repr(e))
