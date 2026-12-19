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


def load_quotes():
    rows = []
    with open(QUOTES_FILE, encoding="utf-8-sig") as f:
        for row in csv.reader(f, delimiter=";"):
            row = [c.strip() for c in row]
            if not row:
                continue
            text = row[0] if len(row) > 0 else ""
            author = row[1] if len(row) > 1 and row[1] else ""
            image = row[2] if len(row) > 2 and row[2] else ""
            if not text and not image:
                continue  # полностью пустая строка
            rows.append((text, author, image))
    return rows


def load_state():
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def plan_hour():
    # случайное число постов 1-3 и случайные минуты с паузой >= 15 минут
    n = random.choices([1, 2, 3], weights=[4, 4, 2])[0]
    pool = [m for m in range(0, 60, 5)]
    if n == 1:
        pool = [m for m in pool if m <= 30]
    random.shuffle(pool)
    minutes = []
    for m in pool:
        if all(abs(m - x) >= 15 for x in minutes):
            minutes.append(m)
            if len(minutes) == n:
                break
    return sorted(minutes)


def send(text, author, image):
    api = f"https://api.telegram.org/bot{BOT_TOKEN}/"
    parts = []
    if text:
        parts.append(text)
    if author:
        parts.append(f"— {author}")
    full = "\n\n".join(p for p in parts if p)

    if image:
        data = {"chat_id": CHANNEL_ID}
        if full:
            data["caption"] = full[:1024]
        if image.startswith("http"):
            data["photo"] = image
            r = requests.post(api + "sendPhoto", data=data, timeout=60)
        else:
            try:
                fh = open(image, "rb")
            except FileNotFoundError:
                raise RuntimeError(f"Файл не найден в репозитории: {image}")
            with fh:
                files = {"photo": fh}
                r = requests.post(api + "sendPhoto", data=data, files=files, timeout=60)
    else:
        r = requests.post(api + "sendMessage", data={
            "chat_id": CHANNEL_ID,
            "text": full,
        }, timeout=30)

    if r.status_code != 200 or not r.json().get("ok"):
        raise RuntimeError(f"Telegram: {r.status_code} {r.text[:200]}")


def commit_state():
    for attempt in range(3):
        subprocess.run(["git", "pull", "--rebase"], check=False)
        subprocess.run(["git", "add", STATE_FILE], check=True)
        r = subprocess.run(["git", "commit", "-m", "update state"], check=False)
        if r.returncode != 0:
            return  # нечего коммитить
        p = subprocess.run(["git", "push"], check=False)
        if p.returncode == 0:
            return
        time.sleep(5)
    print("Не удалось запушить состояние после 3 попыток — продолжим в следующей проверке")


def main():
    quotes = load_quotes()
    if not quotes:
        print("quotes.csv пуст")
        return

    now = datetime.now(MSK)
    st = load_state()
    hour_key = now.strftime("%Y-%m-%d %H")

    if st.get("hour") != hour_key or not st.get("sched"):
        st["hour"] = hour_key
        st["sched"] = plan_hour()
        st["done"] = 0
        print(f"Новый час: план минут {st['sched']}")
    st["len"] = len(quotes)

    idx = st.get("idx", 0)
    if idx >= len(quotes):
        idx = 0

    sched = st["sched"]
    done = st.get("done", 0)
    minute = now.hour * 60 + now.minute

    if done >= len(sched):
        print(f"Час отработан: {done} пост(ов)")
        save_state(st)
        commit_state()
        return

    target = sched[done]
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

    desc = text or "(фото без подписи)"
    print(f"Отправлено: {desc[:60]}{'…' if len(desc) > 60 else ''}")
    st["idx"] = (idx + 1) % len(quotes)
    st["done"] = done + 1
    st["last_sent"] = round(time.time(), 3)
    st["last_min"] = target
    save_state(st)
    commit_state()


if __name__ == "__main__":
    main()
