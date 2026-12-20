#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Публикация цитат в Telegram-канал по расписанию (московское время)."""

import json
import os
import random
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

MSK = timezone(timedelta(hours=3))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")

CHECKS = 4
CHECK_INTERVAL = 300
MIN_GAP = 15
REQUEST_TIMEOUT = 30
GIT_TIMEOUT = 120


def log(msg):
    print(msg, flush=True)


def now_msk():
    return datetime.now(MSK)


def load_state():
    state = {"idx": 0, "plan_hour": None, "plan_minutes": [], "sent": 0, "last_post": None}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        state["idx"] = int(raw.get("idx", 0))
        state["plan_hour"] = raw.get("plan_hour")
        pm = raw.get("plan_minutes", [])
        state["plan_minutes"] = [int(m) for m in pm if isinstance(m, int)]
        state["sent"] = int(raw.get("sent", 0))
        lp = raw.get("last_post")
        if lp:
            try:
                dt = datetime.fromisoformat(lp)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                state["last_post"] = dt.astimezone(MSK)
            except Exception:
                state["last_post"] = None
    except FileNotFoundError:
        log("state.json не найден — начинаю с нуля")
    except Exception as e:
        log(f"Не удалось прочитать state.json ({e}) — начинаю с нуля")
    return state


def git(cmd):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git"] + cmd, timeout=GIT_TIMEOUT,
                          capture_output=True, text=True, env=env)


def sync_state():
    try:
        r = git(["pull", "--rebase", "--autostash", "origin", BRANCH])
        if r.returncode == 0:
            return load_state()
        log(f"git pull не удался (код {r.returncode}) — работаю с локальным состоянием")
    except Exception as e:
        log(f"git pull не удался ({e}) — работаю с локальным состоянием")
    return load_state()


def commit_and_push():
    try:
        r = git(["add", STATE_FILE])
        if r.returncode != 0:
            log(f"git add не удался: {r.stderr.strip()}")
            return False
        r = git(["commit", "-m", "update state"])
        if r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr):
            log(f"git commit не удался: {(r.stdout + r.stderr).strip()}")
            return False
        r = git(["push", "origin", BRANCH])
        if r.returncode != 0:
            log(f"git push не удался: {r.stderr.strip()}")
            return False
        return True
    except Exception as e:
        log(f"git ошибка: {e}")
        return False


def save_state(state):
    payload = {
        "idx": state["idx"],
        "plan_hour": state["plan_hour"],
        "plan_minutes": state["plan_minutes"],
        "sent": state["sent"],
        "last_post": state["last_post"].isoformat() if state["last_post"] else None,
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"Не удалось записать state.json: {e}")
        return
    if commit_and_push():
        log("Состояние сохранено и запушено")
    else:
        log("Состояние сохранено локально, но не запушено")


def new_plan():
    want = random.randint(1, 3)
    picked = []
    for m in random.sample(range(60), 60):
        if all(abs(m - p) >= MIN_GAP for p in picked):
            picked.append(m)
            if len(picked) == want:
                break
    return sorted(picked)


def read_quotes():
    try:
        with open(QUOTES_FILE, encoding="utf-8") as f:
            return [line.rstrip("\n").strip() for line in f if line.strip()]
    except FileNotFoundError:
        log("quotes.csv не найден!")
        return []


def tg_post(method, payload):
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code == 200 and r.json().get("ok"):
            return True
        log(f"Telegram вернул ошибку: HTTP {r.status_code}, {r.text[:200]}")
        return False
    except Exception as e:
        log(f"Сетевая ошибка при отправке: {e}")
        return False


def send_quote(line):
    parts = [p.strip() for p in line.split("|")]
    text = parts[0] if parts else ""
    photo = parts[1] if len(parts) > 1 and parts[1] else ""
    if photo:
        payload = {"chat_id": CHANNEL_ID, "photo": photo}
        if text:
            payload["caption"] = text
        return tg_post("sendPhoto", payload)
    return tg_post("sendMessage", {"chat_id": CHANNEL_ID, "text": text})


def run():
    if BOT_TOKEN and CHANNEL_ID:
        log("Секреты: BOT_TOKEN есть, CHANNEL_ID есть")
    else:
        log("ВНИМАНИЕ: секреты не заданы, посты не будут отправляться")
    state = load_state()
    posts_this_run = 0
    quotes = read_quotes()

    for check in range(1, CHECKS + 1):
        now = now_msk()
        log(f"--- проверка {check}/{CHECKS}, время {now:%H:%M:%S} МСК ---")

        if state["plan_hour"] != now.hour:
            log(f"Час отработан: {state['sent']} пост(ов)")
            state["plan_hour"] = now.hour
            state["plan_minutes"] = new_plan()
            state["sent"] = 0
            log(f"Новый час: план минут {state['plan_minutes']}")
            save_state(state)

        state = sync_state()

        plan = sorted(state["plan_minutes"])
        sent = state["sent"]
        while sent < len(plan) and now.minute >= plan[sent]:
            if not quotes:
                log("Нет цитат для отправки")
                break
            if state["idx"] >= len(quotes):
                log("Список кончился — начинаем с первой строки")
                state["idx"] = 0
            line = quotes[state["idx"]]
            if send_quote(line):
                state["idx"] += 1
                state["sent"] += 1
                state["last_post"] = now
                sent += 1
                posts_this_run += 1
                log(f"Отправлено: {line[:60]}{'…' if len(line) > 60 else ''}")
                save_state(state)
            else:
                log("Не удалось отправить — попробую на следующей проверке")
                break

        if sent >= len(plan) and plan:
            log(f"Час отработан: {posts_this_run} пост(ов) за прогон")
            posts_this_run = 0

        if check < CHECKS:
            log(f"Пауза: ждём {CHECK_INTERVAL // 60} минут")
            time.sleep(CHECK_INTERVAL)

    log("Прогон завершён штатно")
    sys.exit(0)


if __name__ == "__main__":
    try:
        run()
    except Exception:
        traceback.print_exc()
        log("Прогон завершён с ошибкой (см. выше), эстафету возьмёт следующий прогон")
        sys.exit(0)
