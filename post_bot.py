# -*- coding: utf-8 -*-
"""
Постинг цитат в Telegram-канал по расписанию.
При каждом запуске отправляет следующую запись из quotes.csv.
Позиция хранится в offset.txt — посты идут по порядку без повторов.
"""

import csv
import os
import requests

TOKEN = os.environ.get("BOT_TOKEN", "СЮДА_ВСТАВЬТЕ_ТОКЕН")  # токен от @BotFather
CHANNEL = os.environ.get("CHANNEL_ID", "@kabinet_podderzhki")  # username канала через @ (или числовой chat_id)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QUOTES_FILE = os.path.join(BASE_DIR, "quotes.csv")
OFFSET_FILE = os.path.join(BASE_DIR, "offset.txt")
API = f"https://api.telegram.org/bot{TOKEN}"


def read_quotes():
    quotes = []
    with open(QUOTES_FILE, encoding="utf-8") as f:
        for row in csv.reader(f):
            if not row or not any(cell.strip() for cell in row):
                continue
            text = row[0].strip() if len(row) > 0 else ""
            author = row[1].strip() if len(row) > 1 else ""
            image = row[2].strip() if len(row) > 2 else ""
            if text:
                quotes.append({"text": text, "author": author, "image": image})
    return quotes


def read_offset(count):
    try:
        with open(OFFSET_FILE) as f:
            offset = int(f.read().strip())
    except (FileNotFoundError, ValueError):
        offset = 0
    return offset % count if count else 0


def save_offset(offset):
    with open(OFFSET_FILE, "w") as f:
        f.write(str(offset + 1))


def post(quote):
    caption_parts = [quote["text"]]
    if quote["author"]:
        caption_parts.append(f"— {quote['author']}")
    caption = "\n\n".join(caption_parts)

    if quote["image"]:
        method, payload_key, payload_value = "sendPhoto", "photo", quote["image"]
    else:
        method, payload_key, payload_value = "sendMessage", "text", caption
        caption = None

    resp = requests.post(
        f"{API}/{method}",
        data={"chat_id": CHANNEL, payload_key: payload_value,
              "caption": caption, "parse_mode": "HTML", "disable_notification": False},
        timeout=30,
    )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data


def main():
    quotes = read_quotes()
    if not quotes:
        raise SystemExit("quotes.csv пуст — добавьте цитаты")
    offset = read_offset(len(quotes))
    result = post(quotes[offset])
    save_offset(offset)
    print(f"Опубликовано: {quotes[offset]['text'][:50]}... (сообщение {result['result']['message_id']})")


if __name__ == "__main__":
    main()
