import csv, json, os, random
import requests
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL_ID"]
MSK = timezone(timedelta(hours=3))

def send(photo, text):
    if photo:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
            data={"chat_id": CHANNEL, "caption": text[:1024]},
            timeout=30,
        )
    else:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={"chat_id": CHANNEL, "text": text[:4096]},
            timeout=30,
        )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")

def main():
    now = datetime.now(MSK)
    day = now.strftime("%Y-%m-%d")
    hour = now.hour
    slot = now.minute // 5

    with open("quotes.csv", encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if r and r[0].strip()]
    if rows and rows[0][0].strip().lower() in ("цитата", "quote"):
        rows = rows[1:]
    if not rows:
        print("База пустая — нечего публиковать")
        return

    state = {"date": day, "order": None, "pos": 0, "hours": {}}
    if os.path.exists("state.json"):
        try:
            with open("state.json", encoding="utf-8") as f:
                saved = json.load(f)
            if saved.get("date") == day:
                state = saved
        except Exception:
            pass

    # Новый день или сменилась длина базы — перемешиваем заново
    if (state.get("order") is None
            or not isinstance(state.get("order"), list)
            or len(state["order"]) != len(rows)):
        order = list(range(len(rows)))
        random.shuffle(order)
        state["order"] = order
        state["pos"] = 0
        state["hours"] = {}

    # Для каждого часа случайно выбираем 7 слотов из 12 (проверки раз в 5 минут)
    if str(hour) not in state["hours"]:
        state["hours"][str(hour)] = random.sample(range(12), 7)

    slots = state["hours"][str(hour)]
    if slot in slots:
        idx = state["pos"] % len(rows)
        q = rows[state["order"][idx]]
        text = f"«{q[0].strip()}»"
        if len(q) > 1 and q[1].strip():
            text += f"\n\n— {q[1].strip()}"
        photo = q[2].strip() if len(q) > 2 and q[2].strip() else None
        send(photo, text)
        state["pos"] += 1
        slots.remove(slot)
        print("Опубликовано:", text[:60].replace("\n", " "))

    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)

if __name__ == "__main__":
    main()
