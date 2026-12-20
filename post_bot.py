# -*- coding: utf-8 -*-
"""
Telegram-бот цитат для канала (GitHub Actions).
Живёт по московскому времени (UTC+3). Один прогон = 4 проверки с шагом 5 минут.
Всегда завершается с кодом 0 — сбой одной проверки не рвёт цепочку самозапуска.
"""
import os
import sys
import json
import time
import random
import subprocess
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "state.json"
QUOTES_FILE = BASE / "quotes.csv"

MOSCOW = timezone(timedelta(hours=3))
MIN_PAUSE = 15 * 60          # минимальная пауза между постами, сек
CHECKS_PER_RUN = 4           # проверок за один прогон
CHECK_INTERVAL = 5 * 60      # шаг между проверками, сек


def now_msk():
    return datetime.now(MOSCOW)


def parse_ts(raw):
    """Разбирает метку времени из state.json. Старые записи (UTC, без смещения
    или с Z/00:00) пересчитываются в московское время."""
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:            # старый формат без смещения = UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MOSCOW)


def fmt_ts(dt):
    return dt.isoformat(timespec="seconds")


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("idx", 0)
    st.setdefault("plan_hour", -1)
    st.setdefault("plan_minutes", [])
    st.setdefault("sent", 0)
    st["last_post"] = parse_ts(st.get("last_post"))
    return st


def save_state(st):
    out = dict(st)
    if out.get("last_post"):
        out["last_post"] = fmt_ts(out["last_post"])
    else:
        out.pop("last_post", None)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)


def new_plan():
    """1-3 минуты в часе, между любыми двумя >= 15 минут."""
    k = random.randint(1, 3)
    minutes = []
    first_max = 59 - (k - 1) * MIN_PAUSE // 60
    m = random.randint(1, max(first_max, 1))
    minutes.append(m)
    for _ in range(k - 1):
        lo = minutes[-1] + MIN_PAUSE // 60
        if lo > 59:
            break
        minutes.append(random.randint(lo, 59))
    return sorted(minutes)


def load_quotes():
    try:
        lines = [l.strip() for l in QUOTES_FILE.read_text(encoding="utf-8").splitlines()]
    except Exception:
        return []
    lines = [l for l in lines if l.strip()]
    if lines and lines[0].lower().startswith("text"):
        lines = lines[1:]           # заголовок
    return lines


def parse_line(line):
    """Форматы строк quotes.csv:
       текст;;автор            -> текст с подписью автора
       текст;;images/file.jpg  -> фото с подписью
       ;;images/file.jpg       -> «немое» фото без подписи
       текст                    -> просто текст
    """
    parts = line.split(";;")
    if len(parts) >= 2:
        text = parts[0].strip()
        tail = parts[1].strip()
        if tail.lower().startswith("images/"):
            return ("photo", text, tail)
        return ("text_author", text, tail)
    return ("text", line.strip(), None)


def tg_send(method, token, **kwargs):
    files = kwargs.pop("files", None)
    r = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        data=kwargs, files=files, timeout=30,
    )
    try:
        data = r.json()
    except Exception:
        data = {}
    if not (r.ok and data.get("ok")):
        raise RuntimeError(f"{method}: HTTP {r.status_code}, {str(data)[:200]}")
    return data


def send_post(token, chat, item, text, image):
    if item == "photo":
        caption = text if text else None
        if caption and len(caption) > 1024:
            caption = caption[:1021] + "…"
        with open(BASE / image, "rb") as fh:
            kwargs = {"chat_id": chat, "files": {"photo": fh}}
            if caption:
                kwargs["caption"] = caption
            tg_send("sendPhoto", token, **kwargs)
    else:
        if item == "text_author" and text:
            text = f"{text}\n\n— {image}"
        if len(text) > 4096:
            text = text[:4093] + "…"
        tg_send("sendMessage", token, chat_id=chat, text=text)


def git_pull_push():
    """Подтягивает свежие правки и пушит state.json, если он изменился."""
    try:
        subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main"],
                       capture_output=True, timeout=120)
    except Exception:
        pass
    changed = subprocess.run(["git", "status", "--porcelain", "state.json"],
                             capture_output=True, text=True).stdout.strip()
    if not changed:
        return False
    try:
        subprocess.run(["git", "add", "state.json"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Update state.json"],
                       check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", "main"],
                       check=True, capture_output=True, timeout=120)
        return True
    except Exception:
        traceback.print_exc()
        return False


def check(idx):
    now = now_msk()
    print(f"--- проверка {idx + 1}/{CHECKS_PER_RUN}, время {now:%H:%M:%S} МСК ---")

    # свежее состояние с GitHub
    try:
        subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main"],
                       capture_output=True, timeout=120)
    except Exception:
        pass

    st = load_state()

    token = os.environ.get("BOT_TOKEN", "")
    chat = os.environ.get("CHANNEL_ID", "") or os.environ.get("CHAT_ID", "")
    print(f"Секреты: BOT_TOKEN {'есть' if token else 'НЕТ'}, "
          f"CHANNEL_ID {'есть' if chat else 'НЕТ'}")

    # смена часа -> новый план
    if st["plan_hour"] != now.hour:
        print(f"Час отработан: {st['sent']} пост(ов)")
        st["plan_hour"] = now.hour
        st["plan_minutes"] = new_plan()
        st["sent"] = 0
        print(f"Новый час: план минут {st['plan_minutes']}")
        if save_and_push(st):
            print("Состояние сохранено и запушено")

    if not token or not chat:
        print("Нет секретов — проверка прервана (не ошибка)")
        return CHECK_INTERVAL

    quotes = load_quotes()
    plan = st["plan_minutes"]
    sent = st["sent"]
    last = st["last_post"]
    cur_min = now.minute
    due = sum(1 for m in plan if m <= cur_min)
    to_send = max(0, due - sent)

    if to_send == 0:
        upcoming = [m for m in plan if m > cur_min]
        if upcoming and idx + 1 < CHECKS_PER_RUN:
            nxt = upcoming[0]
            print(f"Пауза: ждём {nxt}-й минуты")
        return CHECK_INTERVAL

    for m in plan[sent:due]:
        now = now_msk()
        if last and (now - last).total_seconds() < MIN_PAUSE:
            print(f"Пауза ≥15 минут не прошла — пост на {m}-й минуте отложен")
            break
        if st["plan_hour"] != now.hour:
            break                      # час кончился, недобранное уйдёт в новый час
        if not quotes:
            print("quotes.csv пуст — постить нечего")
            break
        item, text, extra = parse_line(quotes[st["idx"] % len(quotes)])
        try:
            send_post(token, chat, item, text, extra)
        except Exception as e:
            print(f"ОШИБКА отправки: {e} — попробуем на следующей проверке")
            break
        print(f"Отправлено: {text or '(фото без подписи)'}")
        st["idx"] += 1
        st["sent"] += 1
        st["last_post"] = now_msk()
        last = st["last_post"]
        if save_and_push(st):
            print("Состояние сохранено и запушено")

    return CHECK_INTERVAL


def save_and_push(st):
    save_state(st)
    return git_pull_push()


def main():
    for i in range(CHECKS_PER_RUN):
        wait = check(i)
        if i + 1 < CHECKS_PER_RUN:
            time.sleep(wait)
    print("Прогон завершён штатно")
    return 0


if __name__ == "__main__":
    sys.exit(main())
