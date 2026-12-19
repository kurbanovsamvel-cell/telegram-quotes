# -*- coding: utf-8 -*-
# Post bot: цитаты в Telegram-канал по расписанию.
# Расписание генерируется на каждый час: 3 поста в случайные минуты.
# Поддерживает quotes.csv с двумя столбцами: текст ; ссылка_на_картинку
# Если в строке есть ссылка на изображение - пост уходит как фото с подписью,
# иначе как обычный текстовый пост.

import json
import os
import random
import sys
import time
import urllib.parse
from datetime import datetime, timezone, timedelta

import requests

MSK = timezone(timedelta(hours=3))
TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL = os.environ.get("CHANNEL_ID", "")
API = "https://api.telegram.org/bot{}/{}".format(TOKEN, "{}")
MIN_PAUSE = 15 * 60  # минимальная пауза между постами, сек
POSTS_PER_HOUR = 3

STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"


def load_quotes():
    rows = []
    with open(QUOTES_FILE, "r", encoding="utf-8") as f:
        raw = [ln.rstrip("\n").rstrip("\r") for ln in f if ln.strip()]
    # пропускаем строку заголовка, если она есть
    if raw and (";" in raw[0] or "," in raw[0]):
        head = raw[0].lower()
        if "текст" in head or "text" in head or "quote" in head:
            raw = raw[1:]
    for ln in raw:
        # разделитель: точка с запятой; если её нет - запятая
        if ";" in ln:
            parts = ln.split(";", 1)
        else:
            parts = ln.split(",", 1)
        text = parts[0].strip()
        url = parts[1].strip() if len(parts) > 1 else ""
        if text:
            rows.append((text, url))
    return rows


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"idx": 0, "day": "", "sched": [], "len": 0,
            "done": 0, "last_sent": 0, "last_min": -1}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def git_commit():
    os.system("git add state.json")
    os.system('git -c user.name="quotes-bot" '
              '-c user.email="quotes-bot@users.noreply.github.com" '
              'commit -m "update state" -q')
    os.system("git push -q")


def gen_schedule(now):
    """3 случайные различные минуты в текущем часе."""
    return sorted(random.sample(range(60), POSTS_PER_HOUR))


def send_message(text, image_url):
    """Отправка: с фото (если есть ссылка) или текстом."""
    if image_url:
        r = requests.post(API.format("sendPhoto"), data={
            "chat_id": CHANNEL,
            "photo": image_url,
            "caption": text,
        }, timeout=30)
    else:
        r = requests.post(API.format("sendMessage"), data={
            "chat_id": CHANNEL,
            "text": text,
        }, timeout=30)
    ok = r.status_code == 200
    if not ok:
        print("Telegram error {}: {}".format(r.status_code, r.text[:200]))
    return ok


def main():
    quotes = load_quotes()
    n = len(quotes)
    now = datetime.now(MSK)
    today = now.strftime("%Y-%m-%d")

    st = load_state()

    # новый день или список изменился по длине -> сброс расписания дня
    if st.get("day") != today or st.get("len") != n or not st.get("sched"):
        st["day"] = today
        st["len"] = n
        st["sched"] = gen_schedule(now)
        st["done"] = 0
        # idx не сбрасываем - продолжаем идти по списку
        if st.get("idx", 0) >= n:
            st["idx"] = 0
        save_state(st)
        git_commit()
        print("Новый день (или новый список): расписание", st["sched"])

    sched = st.get("sched", [])
    minute = now.hour * 60 + now.minute

    # какие слоты наступили (с учётом опозданий cron)
    due = [m for m in sched if now.minute >= m]
    if not due:
        nxt = min(m for m in sched if m > now.minute)
        print("Ещё рано: пост в {:02d}:{:02d}".format(now.hour, nxt))
        return

    slot = due[0]
    # страховка: не чаще, чем раз в MIN_PAUSE
    last = st.get("last_sent", 0)
    if last and now.timestamp() - last < MIN_PAUSE:
        print("Пауза после прошлого поста: пропускаю слот {}".format(slot))
        return

    idx = st.get("idx", 0) % n
    text, image_url = quotes[idx]
    # подпись к фото ограничена 1024 символами
    caption = text if len(text) <= 1024 else text[:1021] + "..."

    ok = send_message(caption, image_url)
    if ok:
        st["idx"] = (idx + 1) % n
        st["last_sent"] = int(now.timestamp())
        st["last_min"] = slot
        st["done"] = st.get("done", 0) + 1
        save_state(st)
        git_commit()
        kind = "с фото" if image_url else ""
        print("Отправлено{}: {}".format(" (фото)" if image_url else "",
                                        text[:60]))
    else:
        print("Не удалось отправить - повтор на следующей проверке")


if __name__ == "__main__":
    main()
