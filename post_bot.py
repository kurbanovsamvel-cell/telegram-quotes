# -*- coding: utf-8 -*-
"""Постинг цитат в Telegram-канал по случайному расписанию. Время — московское (UTC+3)."""
import json
import os
import random
import subprocess
from datetime import datetime, timedelta, timezone

import requests

# Москва: постоянный UTC+3, без перевода часов — фиксированный сдвиг надёжнее зоны из базы
MSK = timezone(timedelta(hours=3), name="MSK")

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or "").strip()
CHANNEL_ID = (os.environ.get("CHANNEL_ID") or os.environ.get("CHAT_ID") or "").strip()

STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"
PAUSE_MIN = 15  # минимальная пауза между постами, минут


def msk_now():
    return datetime.now(MSK)


def log(msg):
    print(msg, flush=True)


def run_git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def git_sync():
    """Подтянуть свежие правки из репозитория (свои локальные спрятать и вернуть)."""
    run_git("pull", "--rebase", "--autostash")


# ---------------- состояние ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError
    except Exception:
        st = {}
    st.setdefault("idx", 0)
    st.setdefault("plan_hour", -1)
    st.setdefault("plan_minutes", [])
    st.setdefault("sent", 0)
    lp = st.get("last_post")
    if lp:
        try:
            dt = datetime.fromisoformat(lp)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)  # старые записи были в UTC
            st["_last_post_dt"] = dt.astimezone(MSK)
        except Exception:
            st["_last_post_dt"] = None
    else:
        st["_last_post_dt"] = None
    return st


def state_to_json(state):
    out = {
        "idx": state["idx"],
        "plan_hour": state["plan_hour"],
        "plan_minutes": state["plan_minutes"],
        "sent": state["sent"],
        "last_post": state.get("last_post"),
    }
    return json.dumps(out, ensure_ascii=False, indent=2) + "\n"


def save_state_if_changed(state):
    raw_new = state_to_json(state)
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw_old = f.read()
    except FileNotFoundError:
        raw_old = None
    if raw_new == raw_old:
        return  # менять нечего — без коммита
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(raw_new)
    run_git("add", STATE_FILE)
    run_git("commit", "-m", "update state")
    run_git("pull", "--rebase", "--autostash")
    push = run_git("push")
    if push.returncode != 0:
        log("Не удалось запушить состояние: " + (push.stderr or "").strip()[:200])
    else:
        log("Состояние сохранено и запушено")


# ---------------- план часа ----------------

def build_hour_plan(last_abs_minute, hour):
    """Случайный план минут на час (1-3 поста) с паузой >= 15 мин от последнего поста.

    last_abs_minute — абсолютная минута суток предыдущего поста (0..1439) или None.
    """
    k = random.randint(1, 3)
    chosen = []
    last = last_abs_minute
    for _ in range(k):
        valid = [m for m in range(60)
                 if last is None or (hour * 60 + m) - last >= PAUSE_MIN]
        if not valid:
            break
        m = random.choice(valid)
        chosen.append(m)
        last = hour * 60 + m
    if not chosen:  # теоретически недостижимо, но подстрахуемся
        chosen = [59]
    return sorted(chosen)


# ---------------- цитаты ----------------

def parse_quotes():
    quotes = []
    try:
        with open(QUOTES_FILE, encoding="utf-8") as f:
            for raw in f:
                line = raw.rstrip("\n").rstrip("\r")
                if not line.strip():
                    continue
                parts = line.split(";")
                text = parts[0].strip() if len(parts) > 0 else ""
                author = parts[1].strip() if len(parts) > 1 else ""
                image = parts[2].strip() if len(parts) > 2 else ""
                if not text and not image:
                    continue
                quotes.append({"text": text, "author": author, "image": image})
    except FileNotFoundError:
        log("Файл quotes.csv не найден")
    return quotes


def build_caption(q):
    if q["text"] and q["author"]:
        return q["text"] + "\n\n— " + q["author"]
    if q["author"]:
        return "— " + q["author"]
    return q["text"]


# ---------------- отправка ----------------

def tg_url(method):
    return "https://api.telegram.org/bot{}/{}".format(BOT_TOKEN, method)


def send_message(caption):
    r = requests.post(tg_url("sendMessage"),
                      json={"chat_id": CHANNEL_ID, "text": caption[:4096]},
                      timeout=30)
    r.raise_for_status()


def send_photo(caption, image):
    if image.startswith("http://") or image.startswith("https://"):
        data = {"chat_id": CHANNEL_ID}
        if caption:
            data["caption"] = caption[:1024]
        r = requests.post(tg_url("sendPhoto"), data=data, timeout=60)
        r.raise_for_status()
    else:
        if not os.path.exists(image):
            raise FileNotFoundError("Файл не найден в репозитории: " + image)
        data = {"chat_id": CHANNEL_ID}
        if caption:
            data["caption"] = caption[:1024]
        with open(image, "rb") as fh:
            r = requests.post(tg_url("sendPhoto"), data=data,
                              files={"photo": fh}, timeout=120)
            r.raise_for_status()


# ---------------- основной цикл ----------------

def main():
    log("Секреты: BOT_TOKEN {}, CHANNEL_ID {}".format(
        "есть" if BOT_TOKEN else "НЕТ", "есть" if CHANNEL_ID else "НЕТ"))
    if not BOT_TOKEN or not CHANNEL_ID:
        log("Нет BOT_TOKEN или CHANNEL_ID — проверьте секреты")
        return

    git_sync()
    now = msk_now()
    log("Время (МСК): " + now.strftime("%H:%M:%S"))
    state = load_state()
    quotes = parse_quotes()
    if not quotes:
        log("Список цитат пуст")
        return

    hour = now.hour
    if state["plan_hour"] != hour:
        if state["plan_hour"] != -1:
            log("Час отработан: {} пост(ов)".format(state["sent"]))
        prev_abs = None
        if state["_last_post_dt"] is not None:
            lp = state["_last_post_dt"].astimezone(MSK)
            if lp.date() == now.date():
                prev_abs = lp.hour * 60 + lp.minute
        plan = build_hour_plan(prev_abs, hour)
        state["plan_hour"] = hour
        state["plan_minutes"] = plan
        state["sent"] = 0
        log("Новый час: план минут {}".format(plan))

    plan = state["plan_minutes"]
    sent = state["sent"]
    if sent >= len(plan):
        log("Все посты этого часа отправлены")
        save_state_if_changed(state)
        return

    next_m = plan[sent]
    if next_m > now.minute:
        log("Пауза: ждём {}-й минуты".format(next_m))
        save_state_if_changed(state)
        return

    # пора постить; проверим паузу от прошлого поста
    if state["_last_post_dt"] is not None:
        delta = (now - state["_last_post_dt"]).total_seconds() / 60.0
        if delta < PAUSE_MIN:
            log("Пауза: прошлый пост {:.0f} мин назад, ждём {}-й минуты".format(delta, next_m))
            save_state_if_changed(state)
            return

    q = quotes[state["idx"] % len(quotes)]
    caption = build_caption(q)
    label = caption.strip() if caption.strip() else "(фото без подписи)"
    try:
        if q["image"]:
            send_photo(caption, q["image"])
        else:
            send_message(caption)
        log("Отправлено: " + label)
        state["idx"] = (state["idx"] + 1) % len(quotes)
        state["sent"] = sent + 1
        state["last_post"] = now.isoformat(timespec="seconds")
    except FileNotFoundError as e:
        log(str(e) + " — пост пропущен, счётчик сдвинут")
        state["idx"] = (state["idx"] + 1) % len(quotes)
        state["sent"] = sent + 1
        state["last_post"] = now.isoformat(timespec="seconds")

    save_state_if_changed(state)


if __name__ == "__main__":
    main()
