# -*- coding: utf-8 -*-
"""Публикация цитат в Telegram-канал по расписанию.
3 поста в час в случайные минуты, порядок строго по quotes.csv,
пауза между постами не меньше 15 минут. Состояние — в state.json.
"""
import csv
import json
import os
import random
import subprocess
from datetime import datetime
from itertools import combinations
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Moscow")
SLOTS = list(range(0, 60, 5))   # проверки каждые 5 минут
MIN_GAP = 15                     # минимальная фактическая пауза, минут
SCHED_GAP = 20                   # пауза в расписании (запас под дрейф cron)

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]


def load_quotes():
    with open("quotes.csv", encoding="utf-8") as f:
        rows = [r for r in csv.reader(f) if r and r[0].strip()]
    return [(r[0].strip(), r[1].strip() if len(r) > 1 else "",
             r[2].strip() if len(r) > 2 else "") for r in rows]


def wrap_gap(a, b):
    """Пауза в минутах от момента a до b (b может быть в следующем часе)."""
    g = (b - a) % 60
    return 60 if g == 0 else g


def make_sched(prev_last):
    """Три случайные минуты на час с паузами >= SCHED_GAP, включая стык с прошлым часом."""
    pool = list(SLOTS)
    if prev_last is not None:
        pool = [s for s in pool if wrap_gap(prev_last, s) >= SCHED_GAP]
    valid = [(a, b, c) for a, b, c in combinations(pool, 3)
             if b - a >= SCHED_GAP and c - b >= SCHED_GAP]
    if not valid:
        valid = [(0, 20, 40)]
    return list(random.choice(valid))


def send(text, author, link):
    full = "«%s»\n— %s" % (text, author) if author else text
    if link:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendPhoto" % BOT_TOKEN,
            data={"chat_id": CHANNEL_ID, "photo": link, "caption": full},
            timeout=30)
    else:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % BOT_TOKEN,
            data={"chat_id": CHANNEL_ID, "text": full},
            timeout=30)
    r.raise_for_status()


def commit_state():
    subprocess.run(["git", "config", "user.name", "quotes-bot"], check=False)
    subprocess.run(["git", "config", "user.email",
                    "quotes-bot@users.noreply.github.com"], check=False)
    subprocess.run(["git", "add", "state.json"], check=True)
    subprocess.run(["git", "commit", "-m", "update state"], check=False)
    subprocess.run(["git", "push"], check=False)


def main():
    quotes = load_quotes()
    now = datetime.now(TZ)
    day, hour, minute = now.strftime("%Y-%m-%d"), now.hour, now.minute

    st = {}
    if os.path.exists("state.json"):
        with open("state.json", encoding="utf-8") as f:
            st = json.load(f)

    # база изменилась — подстраиваем индекс
    if st.get("len") != len(quotes):
        st["idx"] = st.get("idx", 0) % len(quotes)
        st["len"] = len(quotes)

    sched = st.get("sched") or []
    done = st.get("done", 0)

    # новый час: если прошлый отработан полностью — новое расписание
    if st.get("day") != day or st.get("hour") != hour:
        if done >= len(sched):
            prev_last = sched[-1] if sched else None
            sched = make_sched(prev_last)
            done = 0
            st["day"], st["hour"] = day, hour
        # если не отработан — дотаскиваем оставшиеся посты из прошлого часа
        st["sched"], st["done"] = sched, done

    last = st.get("last_sent")  # epoch-время последнего поста (UTC)
    ok_time = done < len(sched) and minute >= sched[done]
    ok_gap = last is None or (now.timestamp() - last) >= MIN_GAP * 60

    if ok_time and ok_gap:
        text, author, link = quotes[st["idx"] % len(quotes)]
        send(text, author, link)
        st["idx"] = (st["idx"] + 1) % len(quotes)
        st["done"] = done + 1
        st["last_sent"] = now.timestamp()
        print("Отправлено: %s" % text[:50])
    elif done < len(sched) and not ok_gap:
        print("Пауза после прошлого поста ещё не прошла (минимум %d минут)" % MIN_GAP)
    elif done < len(sched):
        print("Ещё рано: пост в %02d:%02d" % (hour, sched[done]))
    else:
        print("Час отработан")

    st["sched"], st["done"] = sched, done
    st["last_min"] = sched[-1] if sched else None
    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    commit_state()


if __name__ == "__main__":
    main()
