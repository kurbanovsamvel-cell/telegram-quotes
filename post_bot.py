# -*- coding: utf-8 -*-
# Post bot: цитаты в Telegram-канал по расписанию.
# Расписание генерируется на каждый час: 3 поста в случайные минуты.
# Поддерживает quotes.csv с двумя столбцами: текст ; ссылка_на_картинку
# Если в строке есть ссылка на изображение - пост уходит как фото с подписью,
# иначе как обычный текстовый пост.

import os, json, csv, time, random, subprocess
from datetime import datetime, timezone, timedelta

import requests

MSK = timezone(timedelta(hours=3))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"
MIN_PAUSE = 15 * 60  # минимальная пауза между постами, сек


def plan_hour():
    """Случайное число постов в час (1-3) и случайные минуты с паузой >= 15 мин."""
    n = random.choice([1, 2, 3])
    mins = [random.randint(0, 40)]
    while len(mins) < n:
        nxt = mins[-1] + random.randint(15, 25)
        if nxt > 55:
            break
        mins.append(nxt)
    return sorted(mins)


def load_quotes():
    rows = []
    with open(QUOTES_FILE, encoding="utf-8-sig") as f:
        for row in csv.reader(f, delimiter=";"):
            row = [c.strip() for c in row]
            if not row or not row[0]:
                continue
            text = row[0]
            author = row[1] if len(row) > 1 and row[1] else ""
            image = row[2] if len(row) > 2 and row[2] else ""
            rows.append((text, author, image))
    return rows


def load_state():
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def send(text, author, image):
    full = f"{text}\n\n— {author}" if author else text
    api = f"https://api.telegram.org/bot{BOT_TOKEN}/"
    if image:
        if image.startswith("http"):
            r = requests.post(api + "sendPhoto", data={
                "chat_id": CHANNEL_ID,
                "photo": image,
                "caption": full[:1024],
            }, timeout=30)
        else:
            with open(image, "rb") as fh:
                r = requests.post(api + "sendPhoto", data={
                    "chat_id": CHANNEL_ID,
                    "caption": full[:1024],
                }, files={"photo": fh}, timeout=60)
    else:
        r = requests.post(api + "sendMessage", data={
            "chat_id": CHANNEL_ID,
            "text": full,
        }, timeout=30)
    if r.status_code != 200 or not r.json().get("ok"):
        raise RuntimeError(f"Telegram: {r.status_code} {r.text[:200]}")


def commit_state():
    for attempt in range(3):
        subprocess.run(["git", "add", STATE_FILE], check=True)
        r = subprocess.run(["git", "commit", "-m", "update state"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return  # нечего коммитить — состояние не менялось
        p = subprocess.run(["git", "pull", "--rebase"], capture_output=True, text=True)
        p2 = subprocess.run(["git", "push"], capture_output=True, text=True)
        if p2.returncode == 0:
            return
        print("push не прошёл, повторяю...")
        time.sleep(2)
    print("Не удалось запушить состояние — пост уже отправлен, состояние потеряется")


def main():
    quotes = load_quotes()
    if not quotes:
        print("quotes.csv пуст")
        return

    now = datetime.now(MSK)
    today = now.strftime("%Y-%m-%d")
    st = load_state()

    # новый день (или старый формат состояния) — планируем случайное число
    # постов в час и случайные минуты этого часа
    if st.get("day") != today or st.get("sched_ver") != 2 or not (1 <= len(st.get("sched", [])) <= 3):
        st["day"] = today
        st["sched_ver"] = 2
        st["sched"] = plan_hour()
        st["done"] = 0
    st["len"] = len(quotes)

    idx = st.get("idx", 0)
    if idx >= len(quotes):
        idx = 0

    sched = st["sched"]
    done = st.get("done", 0)
    minute = now.hour * 60 + now.minute

    if done >= len(sched):
        print(f"Час отработан: {done} пост(ов). Минуты следующего часа: {sched}")
        save_state(st)
        commit_state()
        return

    target = sched[done]  # минута в пределах часа
    target_abs = now.hour * 60 + target

    if minute < target_abs:
        print(f"Ещё рано: пост в {target:02d}-й минуте часа (сейчас {now.strftime('%H:%M')})")
        save_state(st)
        commit_state()
        return

    last = st.get("last_sent", 0)
    if last and time.time() - last < MIN_PAUSE:
        print(f"Пауза: прошлый пост менее 15 минут назад, ждём {target:02d}-й минуты")
        save_state(st)
        commit_state()
        return

    text, author, image = quotes[idx]
    try:
        send(text, author, image)
    except Exception as e:
        print(f"Ошибка отправки: {e} — повтор на следующей проверке")
        return

    print(f"Отправлено ({done + 1}/{len(sched)} за этот час): "
          f"{text[:60]}{'…' if len(text) > 60 else ''}")
    st["idx"] = (idx + 1) % len(quotes)
    st["done"] = done + 1
    st["last_sent"] = round(time.time(), 3)
    st["last_min"] = target
    save_state(st)
    commit_state()


if __name__ == "__main__":
    main()

