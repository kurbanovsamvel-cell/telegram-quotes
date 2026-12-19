#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Telegram quotes bot (GitHub Actions).
Одна проверка за запуск: шёлл вызывает скрипт каждые 5 минут в течение часа.
Секреты: BOT_TOKEN (или TELEGRAM_TOKEN) и CHANNEL_ID (или CHAT_ID как запасной вариант).
"""
import os, sys, json, csv, random, subprocess
from datetime import datetime, timedelta, timezone
import requests

REPO = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(REPO, "state.json")
QUOTES = os.path.join(REPO, "quotes.csv")
MIN_GAP = 15 * 60  # минимальная пауза между постами, секунд


def log(*a):
    print(*a, flush=True)


def get_token():
    return (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or "").strip()


def get_chat():
    return (os.environ.get("CHANNEL_ID") or os.environ.get("CHAT_ID") or "").strip()


def git(*args):
    return subprocess.run(["git"] + list(args), cwd=REPO,
                          capture_output=True, text=True, check=False)


def sync():
    r = git("pull", "--rebase", "--autostash", "origin", "main")
    out = (r.stdout or "") + (r.stderr or "")
    for line in out.strip().splitlines():
        if line.strip():
            log(line.strip())


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError
        return st
    except Exception:
        return {}


def plan_minutes(n):
    """n случайных минут часа с паузой не меньше 15 минут между ними."""
    for _ in range(200):
        mins = sorted(random.sample(range(0, 60), n))
        ok = all((mins[i + 1] - mins[i]) * 60 >= MIN_GAP for i in range(len(mins) - 1))
        if ok:
            return mins
    return [0]  # почти недостижимо при n<=3


def plan_day(st, day):
    """План на сутки: {час: [минуты]}. 1-3 поста в час, межчасовая пауза >= 15 мин."""
    if day in st.get("plan", {}):
        return
    for _ in range(300):
        plan = {}
        prev_last = -100  # минута последнего поста предыдущего часа
        for h in range(24):
            n = random.choice([1, 2, 3])
            for _ in range(200):
                mins = sorted(random.sample(range(0, 60), n))
                ok = all((mins[i + 1] - mins[i]) * 60 >= MIN_GAP for i in range(len(mins) - 1))
                # первый пост часа не ближе 15 минут к последнему посту прошлого часа
                if ok and (mins[0] + 60 - prev_last) * 60 < MIN_GAP:
                    ok = False
                if ok:
                    break
            else:
                mins = [max(0, prev_last + 15)] if prev_last + 15 < 60 else [45]
            plan[str(h)] = mins
            prev_last = mins[-1]
        st.setdefault("plan", {})[day] = plan
        # чистим вчерашний план
        yest = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        st["plan"].pop(yest, None)
        return


def read_quotes():
    rows = []
    try:
        with open(QUOTES, encoding="utf-8-sig") as f:
            for row in csv.reader(f, delimiter=";"):
                if not row or not any(c.strip() for c in row):
                    continue
                text = (row[0] if len(row) > 0 else "").strip()
                author = (row[1] if len(row) > 1 else "").strip()
                image = (row[2] if len(row) > 2 else "").strip()
                if not text and not author and not image:
                    continue
                if text and author:
                    text = text + "\n\n— " + author
                rows.append((text, image))
    except FileNotFoundError:
        log("quotes.csv не найден")
    return rows


def send_post(token, chat, text, image):
    if image:
        url = None
        if image.startswith(("http://", "https://")):
            url = image
        else:
            local = os.path.join(REPO, image)
            if os.path.isfile(local):
                with open(local, "rb") as fh:
                    r = requests.post(
                        "https://api.telegram.org/bot%s/sendPhoto" % token,
                        data={"chat_id": chat, "caption": text or ""},
                        files={"photo": fh}, timeout=30)
                return r.ok
            else:
                log("Файл не найден в репозитории: %s" % image)
                return False
        r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % token,
                          data={"chat_id": chat, "caption": text or "", "photo": url},
                          timeout=30)
        return r.ok
    r = requests.post("https://api.telegram.org/bot%s/sendMessage" % token,
                      data={"chat_id": chat, "text": text}, timeout=30)
    return r.ok


def state_json(st):
    return json.dumps(st, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def save_state(st):
    old = None
    try:
        with open(STATE, encoding="utf-8") as f:
            old = f.read()
    except Exception:
        pass
    new = state_json(st)
    if old == new:
        return False  # нечего коммитить
    with open(STATE, "w", encoding="utf-8") as f:
        f.write(new)
    return True


def main():
    token, chat = get_token(), get_chat()
    log("Секреты: BOT_TOKEN %s, CHANNEL_ID %s" %
        ("есть" if token else "НЕТ", "есть" if chat else "НЕТ"))
    if not token or not chat:
        log("Нет BOT_TOKEN или CHANNEL_ID — проверьте секреты")
        return

    sync()
    st = load_state()
    now = datetime.now(timezone.utc)
    day, hour, minute = now.strftime("%Y-%m-%d"), now.hour, now.minute
    plan_day(st, day)
    st.setdefault("sent", {}).setdefault(day, {})
    done = st["sent"][day].setdefault(str(hour), [])
    mins = st["plan"][day].get(str(hour), [])

    quotes = read_quotes()
    if not quotes:
        log("Список цитат пуст")
        return

    for m in mins:
        if m in done:
            continue
        if minute < m:
            log("Ещё рано: пост в %d-й минуте" % m)
            break
        # время поста пришло (или уже прошло — догоняем)
        last = st.get("last_sent")
        if last:
            try:
                dt = datetime.fromisoformat(last)
                if (now - dt).total_seconds() < MIN_GAP:
                    log("Пауза: прошлый пост менее 15 минут назад, ждём %d-й минуты" % m)
                    break
            except Exception:
                pass
        idx = int(st.get("idx", 0)) % len(quotes)
        text, image = quotes[idx]
        log("Отправлено: %s" % (text.replace(chr(10), " ")[:80] if text else "(фото без подписи)"))
        ok = send_post(token, chat, text, image)
        if not ok:
            log("Не удалось отправить пост — продолжаем цикл")
            break
        st["idx"] = idx + 1 if idx + 1 < len(quotes) else 0
        st["last_sent"] = now.isoformat()
        done.append(m)
        if save_state(st):
            sync()
            git("add", "state.json")
            git("commit", "-m", "update state")
            git("push", "origin", "main")
        else:
            log("Everything up-to-date")
        break


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("ошибка итерации, продолжаем цикл:", e)
