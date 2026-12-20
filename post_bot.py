# -*- coding: utf-8 -*-
"""Постинг цитат и медиа (фото/видео/GIF) в Telegram-канал по расписанию.

Строка CSV: Текст;Автор;путь_к_медиа
  - Текст;Автор;            -> текст + подпись "— Автор"
  - Текст;Автор;images/x.jpg -> фото/видео + подпись
  - Текст;;                  -> просто текст
  - ;;images/x.mp4           -> только медиа, без подписи
"""
import json, os, random, subprocess, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

MSK = timezone(timedelta(hours=3))
TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT = os.environ.get("CHANNEL_ID", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
ANIM_EXT = (".gif",)
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".3gp")

def log(msg):
    print(msg, flush=True)

def msk_now():
    return datetime.now(MSK)

def git(args):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(["git"] + args, capture_output=True, text=True, timeout=120, env=env)
    except subprocess.TimeoutExpired:
        log("  git: таймаут команды " + " ".join(args))
        return None

def tg_call(method, payload, timeout=30):
    url = "https://api.telegram.org/bot{}/{}".format(TOKEN, method)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def tg_send(method, payload):
    """Отправка с двумя попытками и таймаутом."""
    last = ""
    for attempt in (1, 2):
        try:
            r = tg_call(method, payload)
            if r.get("ok"):
                return True
            last = "Telegram ответил ok=false: " + json.dumps(r.get("description", ""), ensure_ascii=False)
        except Exception as e:
            last = repr(e)
        log("  ошибка отправки (попытка {}): {}".format(attempt, last))
        if attempt == 1:
            time.sleep(5)
    log("  НЕ ОТПРАВЛЕНО: " + last)
    return False

def media_url(path):
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return "https://raw.githubusercontent.com/{}/{}/{}".format(REPO, BRANCH, path)

def caption_of(text, author):
    cap = ""
    if text:
        cap = text
    if author:
        cap = (cap + "\n— " + author).strip() if cap else "— " + author
    return cap.strip()

def send_row(text, author, media):
    cap = caption_of(text, author)
    if cap and len(cap) > 1000:
        cap = cap[:997] + "..."
    if not media:
        if not cap:
            log("  строка пуста, пропускаю")
            return True
        return tg_send("sendMessage", {"chat_id": CHAT, "text": cap})
    url = media_url(media)
    low = media.lower()
    if low.endswith(IMAGE_EXT):
        payload = {"chat_id": CHAT, "photo": url}
        if cap: payload["caption"] = cap
        return tg_send("sendPhoto", payload)
    if low.endswith(ANIM_EXT):
        payload = {"chat_id": CHAT, "animation": url}
        if cap: payload["caption"] = cap
        return tg_send("sendAnimation", payload)
    if low.endswith(VIDEO_EXT):
        payload = {"chat_id": CHAT, "video": url, "supports_streaming": True}
        if cap: payload["caption"] = cap
        return tg_send("sendVideo", payload)
    log("  неизвестный формат файла {}, отправлю как фото".format(media))
    payload = {"chat_id": CHAT, "photo": url}
    if cap: payload["caption"] = cap
    return tg_send("sendPhoto", payload)

def read_rows():
    rows = []
    try:
        with open("quotes.csv", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                p = line.split(";")
                text = p[0].strip() if len(p) > 0 else ""
                author = p[1].strip() if len(p) > 1 else ""
                media = p[2].strip() if len(p) > 2 else ""
                rows.append((text, author, media))
    except FileNotFoundError:
        log("ФАЙЛ quotes.csv НЕ НАЙДЕН — проверка без постинга")
    return rows

def load_state():
    try:
        with open("state.json", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"idx": 0, "sent": 0, "plan": [], "plan_hour": -1}

def save_state(st):
    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    git(["add", "state.json"])
    git(["commit", "-m", "state update"])
    r = git(["push", "origin", "HEAD:main"])
    ok = r is not None and r.returncode == 0
    log("Состояние сохранено и запушено" + ("" if ok else " (push не удался, повторим в следующей проверке)"))

def make_plan():
    n = random.randint(1, 3)
    mins = []
    tries = 0
    while len(mins) < n and tries < 200:
        tries += 1
        m = random.randint(0, 59)
        if all(abs(m - x) >= 15 for x in mins):
            mins.append(m)
    return sorted(mins)

def main():
    if not TOKEN or not CHAT:
        log("ОШИБКА: секреты BOT_TOKEN/CHANNEL_ID не заданы")
        return
    for check in range(1, 5):
        now = msk_now()
        log("--- проверка {}/4, время {} МСК ---".format(check, now.strftime("%H:%M:%S")))
        log("Секреты: BOT_TOKEN есть, CHANNEL_ID есть")
        try:
            st = load_state()
        except Exception as e:
            log("не смог прочитать state.json: " + repr(e))
            st = {"idx": 0, "sent": 0, "plan": [], "plan_hour": -1}

        if st.get("plan_hour") != now.hour or not st.get("plan"):
            st["plan"] = make_plan()
            st["plan_hour"] = now.hour
            st["sent"] = 0
            log("Новый час: план минут {}".format(st["plan"]))
        else:
            log("План часа {}: {}".format(st["plan_hour"], st["plan"]))

        rows = read_rows()
        if rows:
            while st.get("sent", 0) < len(st["plan"]):
                m = st["plan"][st["sent"]]
                if now.minute < m:
                    log("Пауза: ждём {}-й минуты".format(m))
                    break
                idx = st.get("idx", 0) % len(rows)
                text, author, media = rows[idx]
                kind = "текст" if not media else ("фото: " + media if media.lower().endswith(IMAGE_EXT + ANIM_EXT) else "видео: " + media)
                log("Пост по плану ({} мин): строка {}, {}".format(m, idx + 1, kind))
                if send_row(text, author, media):
                    st["idx"] = st.get("idx", 0) + 1
                    st["sent"] = st.get("sent", 0) + 1
                    log("Отправлено: строка {}".format(idx + 1))
                    save_state(st)
                else:
                    log("  не удалось отправить — подожду следующей проверки")
                    break
        else:
            log("Пауза: ждём конца проверки")

        if check < 4:
            time.sleep(300)
    log("Прогон завершён штатно")

try:
    main()
except Exception as e:
    log("НЕШТАТНАЯ СИТУАЦИЯ (прогон продолжит цепочку): " + repr(e))
