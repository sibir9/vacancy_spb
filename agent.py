import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VK_API = "https://api.vk.com/method/wall.get"
VK_VERSION = "5.199"
MAX_API = "https://platform-api2.max.ru/messages"

MOSCOW = ZoneInfo("Europe/Moscow")
STATE_PATH = Path("data/seen.json")

SOURCES = [
    "spbrabota",
    "spb_rabotay",
    "public44490261",
    "jobfeedspb",
    "jobforstudent",
    "vakansii_podrabotka",
    "spb.rabota",
    "rabota4you",
    "work_in_piter",
    "ijobspb",
    "rabota_bez_opyta_spb",
    "vakansiic",
    "spbworknews.vacancy",
    "sankt_peterburg_rabota_vakansii",
]

MAX_AGE_HOURS = 48
MAX_QUEUE = 500

# Слоты публикации: часы, в которые отправляется одна вакансия.
SLOTS = (7, 9, 11, 13, 15, 17, 18, 19, 20, 21)
SLOT_WINDOW_MINUTES = 15

PHONE_RE = re.compile(
    r"(?:\+7|8|7)[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{2}[\s\-\(\)]*\d{2}"
)

STOP_WORDS = [
    "сво",
    "спецоперация",
    "контракт",
    "мтс",
    "билайн",
    "самокат",
    "курьер",
    "тбанк",
]

session = requests.Session()
session.headers["User-Agent"] = "SpbVacancyAgent/5.0"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return {"seen": [], "seen_phones": [], "queue": [], "last_slot": None}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("seen"), list):
        raise RuntimeError("Некорректный формат data/seen.json")
    data.setdefault("seen_phones", [])
    data.setdefault("queue", [])
    data.setdefault("last_slot", None)
    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(STATE_PATH)


def get_wall_posts(domain, token):
    response = session.post(
        VK_API,
        data={
            "domain": domain,
            "count": 20,
            "v": VK_VERSION,
            "access_token": token,
        },
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        error = payload["error"]
        raise RuntimeError(
            f"VK {domain}: ошибка {error.get('error_code')}: "
            f"{error.get('error_msg')}"
        )
    return payload.get("response", {}).get("items", [])


def clean_text(text):
    text = re.sub(r"(?:https?://|vk\.ru/)\S+", "", text)
    text = re.sub(r"\[([^|\]]+)\|([^\]]+)\]", r"\2", text)
    text = re.sub(r"#\w+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_phone(text):
    m = PHONE_RE.search(text)
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(0))
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = digits[1:]
    if len(digits) == 10:
        return digits
    return None


def has_stop_word(text):
    lowered = text.lower()
    for word in STOP_WORDS:
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
            return True
    return False


def format_paragraphs(text):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    if len(sentences) <= 2:
        return text
    paragraphs = []
    for i in range(0, len(sentences), 2):
        paragraphs.append(" ".join(sentences[i:i + 2]))
    return "\n\n".join(paragraphs)


def slot_key(dt):
    return f"{dt:%Y-%m-%d}_{dt.hour:02d}:00"


def current_slot(now):
    """Возвращает datetime слота, если now внутри окна ±15 минут от него, иначе None."""
    for hour in SLOTS:
        slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot <= now <= slot + timedelta(minutes=SLOT_WINDOW_MINUTES):
            return slot
    return None


def collect_posts(token, known_keys, known_phones):
    cutoff = datetime.now(MOSCOW) - timedelta(hours=MAX_AGE_HOURS)
    collected = []
    errors = []

    for domain in SOURCES:
        try:
            items = get_wall_posts(domain, token)
            for item in items:
                post_id = int(item.get("id", 0))
                owner_id = int(item.get("owner_id", 0))
                key = f"{owner_id}_{post_id}"
                if not post_id or key in known_keys:
                    continue

                created = datetime.fromtimestamp(
                    int(item.get("date", 0)),
                    tz=MOSCOW,
                )
                if created < cutoff:
                    continue

                text = clean_text(item.get("text", ""))
                if len(text) < 50:
                    continue

                phone = extract_phone(text)
                if not phone:
                    continue

                if phone in known_phones:
                    continue

                if has_stop_word(text):
                    continue

                collected.append({
                    "key": key,
                    "source": domain,
                    "created": created,
                    "text": text,
                    "url": f"https://vk.com/wall{owner_id}_{post_id}",
                    "phone": phone,
                })
            time.sleep(0.35)
        except Exception as exc:
            errors.append(f"{domain}: {exc}")
            print(f"WARN: {domain}: {exc}", file=sys.stderr)

    collected.sort(key=lambda post: post["created"], reverse=True)
    return collected, errors


def send_to_max(token, chat_id, text):
    url = f"{MAX_API}?chat_id={chat_id}"
    resp = session.post(
        url,
        headers={
            "Authorization": token,
            "Content-Type": "application/json",
        },
        json={"text": text},
        timeout=30,
    )
    if resp.status_code == 429:
        print("WARN: MAX rate limit, ждём 2 сек", file=sys.stderr)
        time.sleep(2)
        return send_to_max(token, chat_id, text)

    if resp.status_code >= 400:
        print(
            f"[MAX] status={resp.status_code}, body={resp.text[:500]}",
            file=sys.stderr,
        )
    resp.raise_for_status()
    data = resp.json()
    if data.get("success") is False:
        raise RuntimeError(
            f"MAX error: {data.get('code')} — {data.get('message')}"
        )
    return True


def main():
    vk_token = required_env("VK_READ_TOKEN")
    max_token = required_env("MAX_BOT_TOKEN")
    chat_id = required_env("MAX_CHAT_ID")

    now = datetime.now(MOSCOW)
    slot = current_slot(now)
    if not slot:
        print(f"Не слот публикации ({now:%H:%M}). Выходим.")
        return

    state = load_state()
    if state.get("last_slot") == slot_key(slot):
        print(f"Слот {slot_key(slot)} уже отработан. Выходим.")
        return

    known_keys = set(state["seen"])
    known_phones = set(state.get("seen_phones", []))
    queue = state.get("queue", [])

    existing_queue_keys = {item.get("key") for item in queue}

    posts, errors = collect_posts(vk_token, known_keys, known_phones)
    if posts:
        print(f"Новых вакансий найдено: {len(posts)}")
        added = 0
        for post in posts:
            if post["key"] in existing_queue_keys:
                continue
            queue.append({
                "key": post["key"],
                "text": post["text"],
                "url": post["url"],
                "phone": post["phone"],
            })
            existing_queue_keys.add(post["key"])
            added += 1
        queue = queue[-MAX_QUEUE:]
        print(f"Добавлено в очередь: {added}")
    else:
        print("Новых вакансий нет.")
        if errors:
            print(f"Ошибок источников: {len(errors)}")

    if not queue:
        print("Очередь пуста, отправлять нечего.")
        state["queue"] = []
        state["last_slot"] = slot_key(slot)
        save_state(state)
        return

    item = queue.pop(0)
    text = format_paragraphs(item["text"])
    if len(text) > 4000:
        text = text[:3999] + "…"

    try:
        send_to_max(max_token, chat_id, text)
        print(f"Отправлено: {item['key']} (тел. {item['phone']})")
        state["seen"] = (state["seen"] + [item["key"]])[-5000:]
        state["seen_phones"] = (
            state.get("seen_phones", []) + [item["phone"]]
        )[-5000:]
    except Exception as exc:
        print(
            f"WARN: не удалось отправить {item['key']}: {exc}",
            file=sys.stderr,
        )
        queue.insert(0, item)

    state["queue"] = queue
    state["last_slot"] = slot_key(slot)
    save_state(state)

    print(f"В очереди осталось: {len(queue)}")


if __name__ == "__main__":
    main()
