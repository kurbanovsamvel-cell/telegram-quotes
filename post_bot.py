#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Telegram-бот цитат: 1-3 поста в час со случайными минутами, пауза >=15 мин.
CSV: текст;автор;путь_к_фото (любой столбец может быть пустым).
Состояние хранится в state.json, коммитится только при реальных изменениях.
Перед коммитом подтягивает свежие правки с GitHub (pull --rebase --autostash).
"""

import os
import csv
import json
import random
import subprocess
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = "main"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/"

TOKEN = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or ""
CHAT_ID = os.environ.get("CHAT_ID") or ""
API = f"https://api.telegram.org/bot{TOKEN}"

CHECKS = 12          # проверок за цикл
STEP_MIN = 5         # шаг между проверками, мин
GAP_MIN = 15         # минимальная пауза между постами

STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"


def log(*args):
    print(*args, flush=True)


def load_quotes():
    rows = []
    with open(QUOTES_FILE, newline="", encoding="utf-8-sig") as f:
        for r in csv.reader(f, delimiter=";"):
            if not r or not any(x.strip() for x in r):
                continue
            r = (r + ["", "", ""])[:3]
            text, author, image = (x.strip() for x in r)
            rows.append((text, author, image))
    return rows


def plan_hour():
    """1-3 поста в час со случайными минутами, пауза между ними >= GAP_MIN."""
    n = random.choices([1, 2, 3], weights=[0.45, 0.35, 0.20])[0]
    if n == 1:
        return [random.randint(2, 29)]
    for _ in range(200):
        mins = sorted(random.sample(range(0, 60), n))
        if all(b - a >= GAP_MIN for a, b in zip(mins, mins[1:])):
            return mins
    return [0, 25, 55][:n]


def load_state():
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def commit_state(state):
    """Коммитит state.json, только если содержимое реально изменилось."""
    old = None
    try:
        old = load_state()
    except Exception:
        pass
    if old == state:
        log("state без изменений, коммит не нужен")
        return

    save_state(state)
    pull = git("pull", "--rebase", "--autostash", "origin", BRANCH)
    if pull.returncode == 0 and pull.stdout.strip():
        log(pull.stdout.strip().splitlines()[-1])
    elif pull.returncode != 0:
        log("git pull:", (pull.stderr or pull.stdout).strip().splitlines()[-1] if (pull.stderr or pull.stdout).strip() else "нет вывода")

    git("add", STATE_FILE)
    c = git("commit", "-m", "update state")
    if c.returncode != 0:
        log("commit:", (c.stderr or c.stdout).strip())
        return
    p = git("push", "origin", BRANCH)
    if p.returncode == 0:
        log("[update state] отправлен в", REPO)
    else:
        log("push:", (p.stderr or p.stdout).strip().splitlines()[-1])


def tg(method, **params):
    r = requests.post(f"{API}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        log("Telegram:", data.get("description", r.status_code))
    return data.get("ok", False)


def send_post(quote):
    text, author, image = quote
    caption = ""
    if text and author:
        caption = f"{text}\n\n— {author}"
    elif text:
        caption = text
    elif author:
        caption = f"— {author}"

    if not image:
        return tg("sendMessage", chat_id=CHAT_ID, text=caption)

    if image.startswith("http://") or image.startswith("https://"):
        url = image
    else:
        url = RAW_BASE + urllib.parse.quote(image)
    return tg("sendPhoto", chat_id=CHAT_ID, photo=url, caption=caption or None)


def main():
    if not TOKEN or not CHAT_ID:
        log("Нет BOT_TOKEN или CHAT_ID — проверьте секреты")
        return

    quotes = load_quotes()
    if not quotes:
        log("quotes.csv пуст")
        return

    state = load_state()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = now.strftime("%Y-%m-%d")

    # новый день — новый случайный план
    if state.get("day") != today:
        state["day"] = today
        state["plan"] = {str(h): plan_hour() for h in range(24)}
        state["sent"] = []
        log(f"Новый день {today}: план построен")

    state.setdefault("sent", [])
    h = str(now.hour)

    # догон пропущенных минут этого часа (плюс посты прошлых часов уже ушли)
    minutes = [m for m in state["plan"].get(h, [])
               if now >= now.replace(minute=m, second=0, microsecond=0)
               and m not in state["sent"]]

    if not minutes:
        log(f"Час отработан: {len(state['sent'])} пост(ов). Минуты следующего часа: {state['plan'].get(str((now.hour + 1) % 24))}")
        return

    for m in sorted(minutes):
        last = state.get("last_post")
        if last:
            delta = (now - datetime.fromisoformat(last)).total_seconds() / 60
            if delta < GAP_MIN:
                log(f"Пауза: прошлый пост менее {GAP_MIN} минут назад, ждём {m}-й минуты")
                continue

        if state["idx"] >= len(quotes):
            state["idx"] = 0  # список кончился — начинаем заново

        quote = quotes[state["idx"]]
        if send_post(quote):
            log("Отправлено:", quote[0][:60] or "(только фото)")
            state["idx"] += 1
            state["sent"].append(m)
            state["last_post"] = now.isoformat()
        else:
            log("Не удалось отправить — попробуем на следующей проверке")

    commit_state(state)


if __name__ == "__main__":
    for i in range(1, CHECKS + 1):
        now = datetime.now(timezone.utc).strftime("%H:%M:%S")
        log(f"--- проверка {i}/{CHECKS}, время {now} UTC ---")
        try:
            main()
        except Exception as e:
            log("ошибка итерации, продолжаем цикл:", e)
        if i < CHECKS:
            import time
            time.sleep(STEP_MIN * 60)
