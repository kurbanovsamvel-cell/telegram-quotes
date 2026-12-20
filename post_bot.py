# === post_bot.py — публикация цитат в Telegram-канал (московское время) ===
# Формат quotes.csv: Текст;Автор;путь_к_медиа
#   Текст;Автор;             -> текст + подпись "— Автор"
#   Текст;Автор;images/f.jpg -> фото/видео/gif + текст и автор в подписи
#   Текст;;                  -> просто текст
#   ;;images/foto2.jpeg      -> только медиа без подписи
# Медиа: .jpg/.jpeg/.png/.webp (фото), .gif (анимация),
#        .mp4/.mov/.m4v/.mkv/.webm/.avi/.3gp (видео)
# Локальный путь images/... автоматически превращается в raw-ссылку GitHub.

import json
import os
import random
import re
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

MSK = timezone(timedelta(hours=3))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
STATE_FILE = "state.json"
QUOTES_FILE = "quotes.csv"
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
MEDIA_DIR = "images"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}"

CHECKS = 12           # проверок за прогон (12 x 5 мин = 1 час)
CHECK_INTERVAL = 300  # 5 минут между проверками
MIN_GAP = 15          # минимальная пауза между постами, минут
MIN_POST_INTERVAL = 12  # защита от дублей: не чаще, чем раз в 12 минут
REQUEST_TIMEOUT = 30
GIT_TIMEOUT = 120
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".3gp")
CAPTION_LIMIT = 1000

CTA_PROBABILITY = 0.25  # шанс появления призыва в посте (0.0 — выключен)
CTA_TEXT = "📌 Подписывайся на канал: https://t.me/psy_support_office"
TG_LINK_RE = re.compile(r"(?:https?://)?t\.me/", re.IGNORECASE)


def log(msg):
    print(msg, flush=True)


def now_msk():
    return datetime.now(MSK)


def _to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_minutes(v):
    if not isinstance(v, list):
        return []
    out = []
    for m in v:
        mi = _to_int(m, -1)
        if 0 <= mi < 60:
            out.append(mi)
    return sorted(set(out))


def load_state():
    """Читает state.json и чинит любое битое содержимое — никогда не падает."""
    state = {"idx": 0, "plan_hour": None, "plan_minutes": [],
             "sent": 0, "last_post": None}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("state.json не словарь")
        state["idx"] = max(0, _to_int(raw.get("idx")))
        if isinstance(raw.get("plan_hour"), int) and 0 <= raw["plan_hour"] < 24:
            state["plan_hour"] = raw["plan_hour"]
        state["plan_minutes"] = _to_minutes(raw.get("plan_minutes"))
        state["sent"] = max(0, _to_int(raw.get("sent")))
        lp = raw.get("last_post")
        if lp:
            try:
                dt = datetime.fromisoformat(lp)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                state["last_post"] = dt.astimezone(MSK)
            except Exception:
                state["last_post"] = None
    except FileNotFoundError:
        log("state.json не найден — начинаю с нуля")
    except Exception as e:
        log(f"Не удалось прочитать state.json ({e}) — начинаю с нуля")
    return state


def git(cmd):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git"] + cmd, timeout=GIT_TIMEOUT,
                          capture_output=True, text=True, env=env)


def sync_state():
    try:
        r = git(["pull", "--rebase", "--autostash", "origin", BRANCH])
        if r.returncode == 0:
            return load_state()
        log(f"git pull не удался (код {r.returncode}) — работаю с локальным состоянием")
    except Exception as e:
        log(f"git pull не удался ({e}) — работаю с локальным состоянием")
    return load_state()


def commit_and_push():
    try:
        r = git(["add", STATE_FILE])
        if r.returncode != 0:
            log(f"git add не удался: {r.stderr.strip()}")
            return False
        r = git(["commit", "-m", "update state"])
        if r.returncode != 0 and "nothing to commit" not in (r.stdout + r.stderr):
            log(f"git commit не удался: {(r.stdout + r.stderr).strip()}")
            return False
        r = git(["push", "origin", BRANCH])
        if r.returncode != 0:
            log(f"git push не удался: {r.stderr.strip()}")
            return False
        return True
    except Exception as e:
        log(f"git ошибка: {e}")
        return False


def save_state(state):
    payload = {
        "idx": state["idx"],
        "plan_hour": state["plan_hour"],
        "plan_minutes": state["plan_minutes"],
        "sent": state["sent"],
        "last_post": state["last_post"].isoformat() if state["last_post"] else None,
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"Не удалось записать state.json: {e}")
        return
    if commit_and_push():
        log("Состояние сохранено и запушено")
    else:
        log("Состояние сохранено локально, но не запушено")


def new_plan():
    """1-3 минуты внутри часа с паузой не меньше MIN_GAP."""
    want = random.randint(1, 3)
    picked = []
    for m in random.sample(range(60), 60):
        if all(abs(m - p) >= MIN_GAP for p in picked):
            picked.append(m)
            if len(picked) == want:
                break
    return sorted(picked)


def read_quotes():
    try:
        with open(QUOTES_FILE, encoding="utf-8") as f:
            return [line.rstrip("\n").strip() for line in f if line.strip()]
    except FileNotFoundError:
        log("quotes.csv не найден!")
        return []


def media_kind(path):
    p = path.lower()
    if p.endswith(PHOTO_EXT):
        return "photo"
    if p.endswith(".gif"):
        return "animation"
    if p.endswith(VIDEO_EXT):
        return "video"
    return None


def resolve_media(path):
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if path.lower().startswith(MEDIA_DIR + "/"):
        from urllib.parse import quote
        return f"{RAW_BASE}/{quote(path)}"
    return path


def tg_post(method, payload):
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code == 200 and r.json().get("ok"):
            return True
        log(f"Telegram вернул ошибку: HTTP {r.status_code}, {r.text[:200]}")
        return False
    except Exception as e:
        log(f"Сетевая ошибка при отправке: {e}")
        return False


def caption_for(text, author):
    parts = []
    if text:
        parts.append(text)
    if author:
        parts.append(f"— {author}")
    cap = "\n".join(parts)
    if (CTA_PROBABILITY > 0 and CTA_TEXT
            and not TG_LINK_RE.search(cap)
            and random.random() < CTA_PROBABILITY):
        cap = f"{cap}\n\n{CTA_TEXT}" if cap else CTA_TEXT
    if len(cap) > CAPTION_LIMIT:
        cap = cap[:CAPTION_LIMIT - 1] + "…"
    return cap


def send_line(line, line_no):
    """Возвращает (успех, была_ли_подпись)."""
    parts = [p.strip() for p in line.split(";")]
    text = parts[0] if len(parts) > 0 else ""
    author = parts[1] if len(parts) > 1 else ""
    media = parts[2] if len(parts) > 2 and parts[2] else ""
    kind = media_kind(media)
    url = resolve_media(media) if media else None
    cap = caption_for(text, author)
    log(f"Строка {line_no}: текст={'да' if text else 'нет'}, "
        f"автор={'да' if author else 'нет'}, "
        f"медиа={media if media else 'нет'} ({kind if kind else '-'})")
    if kind and url:
        method = {"photo": "sendPhoto", "animation": "sendAnimation",
                  "video": "sendVideo"}[kind]
        payload = {"chat_id": CHANNEL_ID, kind: url}
        if cap:
            payload["caption"] = cap
        return tg_post(method, payload), bool(cap)
    return tg_post("sendMessage", {"chat_id": CHANNEL_ID, "text": cap or text}), bool(cap)


def state_str(state):
    if state["last_post"]:
        return (f"idx={state['idx']}, план={state['plan_minutes']}, "
                f"отправлено={state['sent']}, "
                f"последний пост={state['last_post']:%d.%m %H:%M}")
    return (f"idx={state['idx']}, план={state['plan_minutes']}, "
            f"отправлено={state['sent']}, последний пост=нет")


def run():
    if BOT_TOKEN and CHANNEL_ID:
        log("Секреты: BOT_TOKEN есть, CHANNEL_ID есть")
    else:
        log("ВНИМАНИЕ: секреты не заданы, посты не будут отправляться")

    state = load_state()
    quotes = read_quotes()
    log(f"Состояние на старте: {state_str(state)}")
    log(f"Цитат в списке: {len(quotes)}")
    if not quotes:
        log("Нет цитат — прогон завершается")
        run_idle_checks()
        return

    for check in range(1, CHECKS + 1):
        try:
            now = now_msk()
            log(f"--- проверка {check}/{CHECKS}, время {now:%H:%M:%S} МСК ---")

            if state["plan_hour"] != now.hour:
                log(f"Час отработан: {state['sent']} пост(ов)")
                state["plan_hour"] = now.hour
                state["plan_minutes"] = new_plan()
                state["sent"] = 0
                log(f"Новый час: план минут {state['plan_minutes']}")
                save_state(state)

            state = sync_state()
            log(f"После синка: {state_str(state)}")
            plan = sorted(state["plan_minutes"])
            sent = state["sent"]
            while sent < len(plan) and now.minute >= plan[sent]:
                if state["idx"] >= len(quotes):
                    log("Список кончился — начинаем с первой строки")
                    state["idx"] = 0
                if state["last_post"]:
                    gap_min = (now - state["last_post"]).total_seconds() / 60
                    if gap_min < MIN_POST_INTERVAL:
                        log(f"Предыдущий пост был {gap_min:.0f} мин назад "
                            f"(< {MIN_POST_INTERVAL}) — защита от дублей, пропускаю")
                        sent += 1
                        break
                line = quotes[state["idx"]]
                ok, _ = send_line(line, state["idx"] + 1)
                if ok:
                    state["idx"] += 1
                    state["sent"] += 1
                    state["last_post"] = now
                    sent += 1
                    log(f"Отправлено: строка {state['idx']}")
                    save_state(state)
                else:
                    log("Не удалось отправить — попробую на следующей проверке")
                    break
            log(f"Проверка завершена: отправлено по плану {sent}/{len(plan) if plan else 0}")
        except Exception as e:
            log(f"Ошибка на проверке {check}: {e}")
            traceback.print_exc()
            log("Продолжаю работу (пауза всё равно будет выдержана)")

        if check < CHECKS:
            log("Пауза: ждём 5 минут")
            time.sleep(CHECK_INTERVAL)

    log("Прогон завершён штатно")


def run_idle_checks():
    """Нет цитат: держим паузы, чтобы прогон жил отведённое время и не зацикливался."""
    for check in range(1, CHECKS + 1):
        log(f"--- холостая проверка {check}/{CHECKS} ---")
        if check < CHECKS:
            time.sleep(CHECK_INTERVAL)
    log("Прогон завершён штатно (без цитат)")


if __name__ == "__main__":
    try:
        run()
    except Exception:
        traceback.print_exc()
        log("Аварийный fallback: выдерживаю паузы, чтобы не зациклиться")
        try:
            run_idle_checks()
        except Exception:
            traceback.print_exc()
        sys.exit(0)
