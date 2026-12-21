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

# Regex для поиска телефона: +7/8/7 и 10 цифр, с разделителями или без
PHONE_RE = re.compile(
    r"(?:\+7|8|7)[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{2}[\s\-\(\)]*\d{2}"
)

session = requests.Session()
session.headers["User-Agent"] = "SpbVacancyAgent/1.0"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return {"seen": [], "seen_phones": []}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("seen"), list):
        raise RuntimeError("Некорректный формат data/seen.json")
    data.setdefault("seen_phones", [])
    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(STATE_PATH)


def get_wall_posts(domain, token):
    response = session.post(
        VK_API,
        data={"domain": domain, "count": 20, "v": VK_VERSION, "access_token": token},
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        error = payload["error"]
        raise RuntimeError(f"VK {domain}: ошибка {error.get('error_code')}: {error.get('error_msg')}")
    return payload.get("response", {}).get("items", [])


def clean_text(text):
    text = re.sub(r"(?:https?://|vk\.ru/)\S+", "", text)
    text = re.sub(r"\[([^|\]]+)\|([^\]]+)\]", r"\2", text)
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

                created = datetime.fromtimestamp(int(item.get("date", 0)), tz=MOSCOW)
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
    resp = session.post(
        MAX_API,
        headers={
            "Authorization": token,
            "Content-Type": "application/json",
        },
        json={"chat_id": chat_id, "text": text},
        timeout=30,
    )
    if resp.status_code == 429:
        print("WARN: MAX rate limit, ждём 2 сек", file=sys.stderr)
        time.sleep(2)
        return send_to_max(token, chat_id, text)

    resp.raise_for_status()
    data = resp.json()
    if data.get("success") is False:
        raise RuntimeError(f"MAX error: {data.get('code')} — {data.get('message')}")
    return True


def main():
    vk_token = required_env("VK_READ_TOKEN")
    max_token = required_env("MAX_BOT_TOKEN")
    chat_id = required_env("MAX_CHAT_ID")

    state = load_state()
    known_keys = set(state["seen"])
    known_phones = set(state.get("seen_phones", []))

    posts, errors = collect_posts(vk_token, known_keys, known_phones)

    if not posts:
        print("Новых вакансий с телефоном нет.")
        if errors:
            print(f"Ошибок источников: {len(errors)}")
        return

    print(f"Найдено вакансий с телефоном: {len(posts)}")

    sent = 0
    sent_keys = []
    sent_phones = []

    for post in posts:
        text = f"{post['text']}\n\nИсточник: {post['url']}"
        if len(text) > 4000:
            text = text[:3999] + "…"

        try:
            send_to_max(max_token, chat_id, text)
            sent += 1
            sent_keys.append(post["key"])
            sent_phones.append(post["phone"])
            print(f"Отправлено: {post['key']} (тел. {post['phone']})")
            time.sleep(0.6)
        except Exception as exc:
            print(f"WARN: не удалось отправить {post['key']}: {exc}", file=sys.stderr)

    state["seen"] = (state["seen"] + sent_keys)[-5000:]
    state["seen_phones"] = (state.get("seen_phones", []) + sent_phones)[-5000:]
    save_state(state)

    print(f"Итого отправлено: {sent} из {len(posts)}")


if __name__ == "__main__":
    main()
