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
            if not any(row):
                continue
            text = row[0] if len(row) > 0 else ""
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
        if image.lower().startswith("http"):
            payload = {"chat_id": CHANNEL_ID, "photo": image}
        else:
            if not os.path.exists(image):
                raise RuntimeError(f"Файл не найден в репозитории: {image}")
            with open(image, "rb") as fh:
                payload = {"chat_id": CHANNEL_ID}
                files = {"photo": fh}
                r = requests.post(api + "sendPhoto", data=payload, files=files, timeout=120)
                if r.status_code != 200 or not r.json().get("ok"):
                    raise RuntimeError(f"Telegram: {r.status_code} {r.text[:200]}")
                return
        if full:
            payload["caption"] = full[:1024]
        r = requests.post(api + "sendPhoto", data=payload, timeout=60)
    else:
        if not full:
            raise RuntimeError("Пустая строка: нет ни текста, ни картинки")
        r = requests.post(api + "sendMessage", data={
            "chat_id": CHANNEL_ID,
            "text": full,
        }, timeout=30)
    if r.status_code != 200 or not r.json().get("ok"):
        raise RuntimeError(f"Telegram: {r.status_code} {r.text[:200]}")


def commit_state():
    # автосташ: прячем несохранённые правки, обновляемся, возвращаем их
    subprocess.run(["git", "pull", "--rebase", "--autostash"], check=False)
    subprocess.run(["git", "add", STATE_FILE], check=True)
    subprocess.run(["git", "commit", "-m", "update state"], check=False)
    subprocess.run(["git", "push"], check=False)


def main():
    quotes = load_quotes()
    if not quotes:
        print("quotes.csv пуст")
        return

    now = datetime.now(MSK)
    today = now.strftime("%Y-%m-%d")
    st = load_state()

    if st.get("day") != today or not isinstance(st.get("sched"), list):
        st["day"] = today
        st["sched"] = []
        st["done"] = 0
    st["len"] = len(quotes)

    if not st["sched"]:
        # новый час: случайное число постов 1-3 и случайные минуты с паузой >= 15 мин
        count = random.randint(1, 3)
        if count == 1:
            mins = [random.randint(0, 25)]
        elif count == 2:
            a = random.randint(0, 30)
            b = random.randint(a + 15, 45)
            mins = [a, b]
        else:
            a = random.randint(0, 15)
            b = random.randint(a + 15, 40)
            c = random.randint(b + 15, 55)
            mins = [a, b, c]
        st["sched"] = sorted(mins)
        st["done"] = 0
        print(f"Новый час: план минут {st['sched']} ({count} пост(ов))")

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

    target = sched[done]
    target_abs = now.hour * 60 + target

    if minute < target_abs:
        print(f"Ещё рано: пост в {target:02d}-й минуте часа (сейчас {now.strftime('%H:%M')})")
        save_state(st)
        commit_state()
        return

    last = st.get("last_sent", 0)
    if last and time.time() - last < MIN_PAUSE:
        # пропускаем эту минуту, следующая проверка возьмёт следующую запланированную
        print(f"Пауза: прошлый пост менее 15 минут назад, ждём {target:02d}-й минуты")
        st["done"] = done + 1
        save_state(st)
        commit_state()
        return

    text, author, image = quotes[idx]
    try:
        send(text, author, image)
    except Exception as e:
        print(f"Ошибка отправки: {e} — повтор на следующей проверке")
        save_state(st)
        commit_state()
        return

    print(f"Отправлено: {text[:60] if text else '(только фото)'}{'…' if len(text) > 60 else ''}")
    st["idx"] = (idx + 1) % len(quotes)
    st["done"] = done + 1
    st["last_sent"] = round(time.time(), 3)
    st["last_min"] = target
    save_state(st)
    commit_state()


if __name__ == "__main__":
    main()
