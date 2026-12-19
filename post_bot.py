# -*- coding: utf-8 -*-
"""Публикует следующую цитату из quotes.csv в Telegram-канал.
Запускается по расписанию GitHub Actions — один пост за один запуск.
Порядок цитат перемешивается раз в сутки (по Москве), состояние — в state.json.
"""
import csv
import json
import os
import random
import sys
from datetime import datetime, timezone, timedelta
from urllib import request, parse

TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL_ID"]

MSK = timezone(timedelta(hours=3))
STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"


def load_quotes():
    with open(QUOTES_FILE, encoding="utf-8") as f:
        rows = [r for r in csv.reader(f) if r and r[0].strip()]
    return [(r[0].strip(), (r[1].strip() if len(r) > 1 else ""),
             (r[2].strip() if len(r) > 2 else "")) for r in rows]


def load_state(n):
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                s = json.load(f)
            if s.get("day") == datetime.now(MSK).strftime("%Y-%m-%d") and s.get("order") and len(s["order"]) == n and s.get("pos", 0) < n:
                return s
        except Exception:
            pass
    order = list(range(n))
    random.shuffle(order)
    return {"day": datetime.now(MSK).strftime("%Y-%m-%d"), "order": order, "pos": 0}


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)


def tg(method, **params):
    data = parse.urlencode(params).encode()
    req = request.Request(
        "https://api.telegram.org/bot%s/%s" % (TOKEN, method), data=data)
    with request.urlopen(req, timeout=30) as r:
        body = json.loads(r.read().decode())
    if not body.get("ok"):
        raise RuntimeError("Telegram API error: %s" % body)
    return body["result"]


def main():
    quotes = load_quotes()
    if not quotes:
        print("quotes.csv пуст — постить нечего")
        return
    state = load_state(len(quotes))
    text, author, image = quotes[state["order"][state["pos"]]]
    caption = text if not author else "%s

— %s" % (text, author)
    if image:
        tg("sendPhoto", chat_id=CHANNEL, photo=image, caption=caption)
    else:
        tg("sendMessage", chat_id=CHANNEL, text=caption)
    state["pos"] += 1
    if state["pos"] >= len(quotes):
        # база пройдена целиком — завтра начнётся новый перемешанный круг
        state["pos"] = 0
        state["day"] = ""
    save_state(state)
    print("Опубликован пост №%d из %d" % (state["pos"], len(quotes)))


if __name__ == "__main__":
    main()
