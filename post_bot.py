# -*- coding: utf-8 -*-
# Телеграм-бот цитат для GitHub Actions.
# Цикл: 12 проверок с шагом 5 минут (~1 час работы).
# План на сутки: в каждом часе 1-3 поста, пауза между постами >= 15 минут.
# Формат quotes.csv: текст;автор;image (все поля могут быть пустыми).
import os, csv, json, random, subprocess, time
from datetime import datetime, timezone
import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or ""
CHAT_ID = os.environ.get("CHAT_ID") or ""

QUOTES_FILE = "quotes.csv"
STATE_FILE = "state.json"
CHECK_INTERVAL = 300      # 5 минут между проверками
CHECKS_PER_RUN = 12       # проверок за один запуск
MIN_GAP = 15 * 60         # минимальная пауза между постами, сек
MAX_CAPTION = 1024
MAX_FAILS = 5             # подряд неудачных попыток, после чего цитата пропускается


def log(msg):
    print(msg, flush=True)


# ---------------- Telegram ----------------

def send_message(text):
    try:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % BOT_TOKEN,
            data={"chat_id": CHAT_ID, "text": text},
            timeout=30,
        )
        if not r.ok:
            log("Telegram sendMessage: HTTP %s %s" % (r.status_code, r.text[:200]))
        return r.ok
    except Exception as e:
        log("Telegram sendMessage: ошибка %s" % e)
        return False


def send_photo(src, caption=None):
    # src: путь к файлу в репозитории (images/...) или http(s) ссылка
    try:
        data = {"chat_id": CHAT_ID}
        if caption:
            data["caption"] = caption[:MAX_CAPTION]
        if src.startswith("http://") or src.startswith("https://"):
            data["photo"] = src
            r = requests.post(
                "https://api.telegram.org/bot%s/sendPhoto" % BOT_TOKEN,
                data=data, timeout=60,
            )
        elif os.path.exists(src):
            with open(src, "rb") as f:
                r = requests.post(
                    "https://api.telegram.org/bot%s/sendPhoto" % BOT_TOKEN,
                    data=data, files={"photo": f}, timeout=60,
                )
        else:
            log("Файл не найден в репозитории: %s" % src)
            return False
        if not r.ok:
            log("Telegram sendPhoto: HTTP %s %s" % (r.status_code, r.text[:200]))
        return r.ok
    except Exception as e:
        log("Telegram sendPhoto: ошибка %s" % e)
        return False


def build_caption(text, author):
    parts = []
    if text:
        parts.append(text)
    if author:
        parts.append("- " + author)
    return "\n\n".join(parts) if parts else ""


# ---------------- Цитаты ----------------

def load_quotes():
    quotes = []
    try:
        with open(QUOTES_FILE, encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f, delimiter=";"):
                if not row or not any((c or "").strip() for c in row):
                    continue
                row = (row + ["", "", ""])[:3]
                text = row[0].strip()
                author = row[1].strip()
                img = row[2].strip()
                if not text and not author and not img:
                    continue
                quotes.append((text, author, img))
    except FileNotFoundError:
        log("Файл %s не найден" % QUOTES_FILE)
    return quotes


# ---------------- План на сутки ----------------

def generate_plan():
    # Для каждого часа: 1-3 случайные минуты с паузой >= 15 минут
    plan = {}
    for h in range(24):
        for _ in range(300):
            n = random.randint(1, 3)
            mins = sorted(random.sample(range(0, 56), n))
            if all(b - a >= 15 for a, b in zip(mins, mins[1:])):
                plan[str(h)] = mins
                break
        else:
            plan[str(h)] = [0]
    return plan


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------------- Git ----------------

def git(*args):
    return subprocess.run(["git"] + list(args), capture_output=True, text=True)


def sync_pull():
    p = git("pull", "--rebase", "--autostash")
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if out:
        log(out.splitlines()[0])
    if p.returncode != 0:
        log("git pull: не удалось обновиться (продолжаем на локальной копии)")


def load_state():
    st = {}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        pass
    if not isinstance(st, dict):
        st = {}
    st.setdefault("idx", 0)
    st.setdefault("last_post", "")
    st.setdefault("day", "")
    st.setdefault("plan", {})
    st.setdefault("done", {})
    st.setdefault("fails", 0)
    return st


def commit_state(st):
    # Пишет state.json и коммитит только если состояние реально изменилось
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    git("add", STATE_FILE)
    if git("diff", "--cached", "--quiet").returncode == 0:
        log("Состояние без изменений - коммит не нужен")
        return
    sync_pull()
    git("add", STATE_FILE)
    if git("diff", "--cached", "--quiet").returncode == 0:
        log("После pull состояние совпало - коммит не нужен")
        return
    git("commit", "-m", "update state")
    p = git("push")
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if p.returncode != 0:
        log("git push: ошибка - %s" % ((out.splitlines() or ["?"])[0]))
    else:
        log(out.splitlines()[-1] if out else "push ok")


# ---------------- Одна проверка ----------------

def check_once(st):
    now = datetime.now(timezone.utc)
    log("--- проверка, время %s UTC ---" % now.strftime("%H:%M:%S"))
    log("Секреты: BOT_TOKEN %s, CHAT_ID %s" % (
        "есть" if BOT_TOKEN else "НЕТ", "есть" if CHAT_ID else "НЕТ"))
    if not BOT_TOKEN or not CHAT_ID:
        log("Нет BOT_TOKEN или CHAT_ID - проверьте секреты")
        return

    quotes = load_quotes()
    if not quotes:
        log("Список цитат пуст - загрузите quotes.csv")
        return

    day = now.strftime("%Y-%m-%d")
    if st.get("day") != day:
        st["day"] = day
        st["plan"] = generate_plan()
        st["done"] = {}
        st["fails"] = 0
        log("Новый день: построен план на сутки")

    hour = str(now.hour)
    done_h = st["done"].get(hour, [])
    pend = [m for m in st["plan"].get(hour, []) if m not in done_h]

    if not pend:
        nxt_plan = st["plan"].get(str((now.hour + 1) % 24), [])
        log("Час отработан: %d пост(ов). Минуты следующего часа: %s" % (
            len(st["plan"].get(hour, [])), nxt_plan))
        return

    nxt = min(pend)
    if now.minute < nxt:
        return  # до запланированной минуты ещё не дошли - ждём

    # пауза >= 15 минут с последнего поста
    last = parse_ts(st.get("last_post"))
    if last is not None:
        gap = (now - last).total_seconds()
        if gap < MIN_GAP:
            log("Пауза: прошлый пост менее 15 минут назад, ждём %d-й минуты" % nxt)
            return

    if st["idx"] >= len(quotes):
        log("Все цитаты из списка отправлены - добавьте новые в quotes.csv")
        return

    text, author, img = quotes[st["idx"]]
    caption = build_caption(text, author)

    sent = False
    if img:
        sent = send_photo(img, caption if caption else None)
        if not sent and caption:
            log("Фото не отправилось - пробуем отправить текстом")
    if not sent and caption:
        sent = send_message(caption)

    if sent:
        st["idx"] = st["idx"] + 1
        st["fails"] = 0
        st["done"].setdefault(hour, []).append(nxt)
        st["last_post"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        log("Отправлено: %s" % (caption.splitlines()[0] if caption else "(только фото)"))
    else:
        st["fails"] = st.get("fails", 0) + 1
        st["done"].setdefault(hour, []).append(nxt)
        if st["fails"] >= MAX_FAILS:
            log("5 неудач подряд - пропускаем эту цитату")
            st["idx"] = st["idx"] + 1
            st["fails"] = 0


def main():
    for i in range(1, CHECKS_PER_RUN + 1):
        st = load_state()
        old = json.loads(json.dumps(st))  # снимок состояния на входе
        try:
            check_once(st)
        except Exception as e:
            log("ошибка итерации, продолжаем цикл: %s" % e)
        commit_state(st)
        if i < CHECKS_PER_RUN:
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
