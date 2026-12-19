import csv
import json
import os
import random
import re
from datetime import datetime, timedelta, timezone

import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]

STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"
MSK = timezone(timedelta(hours=3))

GRID = list(range(0, 60, 5))          # 5-минутная сетка проверок
POSTS_PER_HOUR = 3
MIN_GAP = 15                          # минимум минут между постами


def load_quotes():
    with open(QUOTES_FILE, encoding="utf-8") as f:
        rows = list(csv.reader(f))
    quotes = []
    for row in rows:
        if not row or not (row[0] or "").strip():
            continue
        text = row[0].strip()
        author = row[1].strip() if len(row) > 1 and row[1].strip() else ""
        image = row[2].strip() if len(row) > 2 and row[2].strip() else ""
        full = f"“{text}”\n\n— {author}" if author else f"“{text}”"
        quotes.append({"text": full, "image": image})
    return quotes


def load_state(n_quotes):
    now = datetime.now(MSK)
    default = {"idx": 0, "day": now.strftime("%Y-%m-%d"), "sched": []}
    if not os.path.exists(STATE_FILE):
        return default
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        return default
    # новый день или изменилась длина базы -> новый день, новый порядок
    if st.get("day") != now.strftime("%Y-%m-%d") or st.get("len") != n_quotes:
        st["day"] = now.strftime("%Y-%m-%d")
        st["sched"] = []
        st["len"] = n_quotes
    return st


def make_schedule():
    """Случайное расписание на текущий час: POSTS_PER_HOUR слотов на 5-минутной
    сетке с паузой не меньше MIN_GAP минут."""
    slots = []
    i = random.randint(0, 2)          # первый пост: :00, :05 или :10
    slots.append(i)
    for _ in range(POSTS_PER_HOUR - 1):
        nxt = i + MIN_GAP // 5
        if nxt > 11:                  # 11 * 5 = :55, дальше слотов нет
            break
        slots.append(nxt)
        i = nxt
    return [GRID[i] for i in slots]


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def send_post(quote):
    if quote["image"]:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
        payload = {"chat_id": CHANNEL_ID, "caption": quote["text"], "photo": quote["image"]}
    else:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        payload = {"chat_id": CHANNEL_ID, "text": quote["text"]}
    r = requests.post(url, json=payload, timeout=30)
    r.raise_for_status()


def git_commit():
    os.system("git config user.name \"quotes-bot\"")
    os.system("git config user.email \"quotes-bot@users.noreply.github.com\"")
    os.system(f"git add {STATE_FILE}")
    os.system(f'git commit -m "update state" || true')
    os.system("git push")


def main():
    quotes = load_quotes()
    if not quotes:
        print("quotes.csv пуст — нечего публиковать")
        return
    st = load_state(len(quotes))
    now = datetime.now(MSK)

    if not st.get("sched"):
        st["sched"] = make_schedule()
        st["len"] = len(quotes)
        save_state(st)
        git_commit()

    minute = now.minute
    sched = st["sched"]

    if minute not in sched:
        nxt = min([m for m in sched if m > minute], default=None)
        when = f"{now.hour}:{nxt:02d}" if nxt is not None else "следующем часе"
        print(f"Ещё рано: пост в {when}")
        return

    quote = quotes[st["idx"] % len(quotes)]
    send_post(quote)
    print(f"Опубликован пост #{st['idx'] % len(quotes)}")

    st["idx"] = (st["idx"] + 1) % len(quotes)
    st["sched"] = [m for m in sched if m > minute]   # этот слот отработал
    save_state(st)
    git_commit()


if __name__ == "__main__":
    main()
