import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

VK_API = "https://api.vk.com/method/wall.get"
VK_VERSION = "5.199"
MAX_API = "https://platform-api2.max.ru/messages"
MAX_UPLOADS = "https://platform-api2.max.ru/uploads"

MOSCOW = ZoneInfo("Europe/Moscow")
STATE_PATH = Path("data/seen.json")

SOURCES = [
    "spbrabota", "spb_rabotay", "public44490261", "jobfeedspb", "jobforstudent",
    "vakansii_podrabotka", "spb.rabota", "rabota4you", "work_in_piter",
    "ijobspb", "rabota_bez_opyta_spb", "vakansiic", "spbworknews.vacancy",
    "sankt_peterburg_rabota_vakansii",
]

MAX_AGE_HOURS = 48
MAX_QUEUE_AGE_HOURS = 48
MAX_QUEUE = 500
HISTORY_COUNT = 20

# Картинка генерируется не к каждому посту, а раз в N отправленных
IMAGE_EVERY_N = 3

SLOTS = (
    (8, 0), (9, 0), (10, 0), (10, 24),(11, 0), (12, 0), (13, 0), (14, 0), (15, 0),
    (16, 0), (17, 0), (18, 0), (19, 0), (20, 0), (21, 0),
)
SLOT_WINDOW_MINUTES = 15

PHONE_RE = re.compile(
    r"(?:\+7|8|7)[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{2}[\s\-\(\)]*\d{2}"
)

STOP_WORDS = [
    "сво", "спецоперация", "контракт", "мтс", "билайн", "Ozon", "самокат",
    "курьер", "пвз", "озон", "ozon", "wb", "wildberries", "водитель/курьер",
    "курьеры", "тбанк",
]

PLACEHOLDER_MARKERS = (
    "<текст", "<следующий", "текст вакансии после обработки",
    "следующий абзац с информацией",
)

session = requests.Session()
session.headers["User-Agent"] = "SpbVacancyAgent/15.0"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


# ---------- MCP (Vibe) ----------

def _parse_mcp_response(resp):
    text = resp.text
    if text.lstrip().startswith("{"):
        return resp.json()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    return json.loads(payload)
                except json.JSONDecodeError:
                    continue
    raise RuntimeError(f"Не удалось распарсить MCP-ответ: {text[:500]}")


def mcp_post(url, token, payload, timeout=60):
    resp = session.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json=payload,
        timeout=timeout,
    )
    resp.raise_for_status()
    return _parse_mcp_response(resp)


def mcp_call(url, token, tool_name, arguments, timeout=120):
    data = mcp_post(url, token, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }, timeout=timeout)
    if "error" in data:
        raise RuntimeError(f"MCP error ({tool_name}): {data['error']}")
    return data.get("result", {})


def mcp_text(result):
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list) and content:
            return content[0].get("text", "")
        if "structuredContent" in result:
            return json.dumps(result["structuredContent"], ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


# ---------- Состояние ----------

def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return {"seen": [], "seen_phones": [], "queue": [], "last_slot": None, "sent_count": 0}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("seen"), list):
        raise RuntimeError("Некорректный формат data/seen.json")
    data.setdefault("seen_phones", [])
    data.setdefault("queue", [])
    data.setdefault("last_slot", None)
    data.setdefault("sent_count", 0)
    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    temp_path.replace(STATE_PATH)


# ---------- VK ----------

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
    text = re.sub(r"#\w+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_phone(text):
    m = PHONE_RE.search(text)
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(0))
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def has_stop_word(text):
    lowered = text.lower()
    for word in STOP_WORDS:
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered):
            return True
    return False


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
                if not phone or phone in known_phones or has_stop_word(text):
                    continue
                collected.append({
                    "key": key, "source": domain, "created": created, "text": text,
                    "url": f"https://vk.com/wall{owner_id}_{post_id}", "phone": phone,
                })
            time.sleep(0.35)
        except Exception as exc:
            errors.append(f"{domain}: {exc}")
            print(f"WARN: {domain}: {exc}", file=sys.stderr)
    collected.sort(key=lambda post: post["created"], reverse=True)
    return collected, errors


# ---------- Время ----------

def slot_key(dt):
    return f"{dt:%Y-%m-%d}_{dt.hour:02d}:{dt.minute:02d}"


def current_slot(now):
    for hour, minute in SLOTS:
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot <= now <= slot + timedelta(minutes=SLOT_WINDOW_MINUTES):
            return slot
    return None


def queue_item_age(item):
    created_str = item.get("created")
    if not created_str:
        return None
    try:
        created = datetime.fromisoformat(created_str)
        if created.tzinfo is None:
            created = created.replace(tzinfo=MOSCOW)
        return datetime.now(MOSCOW) - created
    except Exception:
        return None


# ---------- Vibe ----------

def vibe_rewrite_vacancy(vibe_url, vibe_token, model, text, max_tokens=512):
    prompt = (
        "Ты — редактор вакансий. Ниже текст объявления о работе.\n"
        "ЗАДАЧА: переписать текст, оставив ТОЛЬКО ту информацию, которая буквально есть в исходнике.\n"
        "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО придумывать, додумывать или подставлять что-либо от себя: "
        "адреса, зарплаты, требования, графики, телефоны, названия компаний. "
        "Если какого-то пункта нет в исходном тексте — НЕ включай его в ответ вообще.\n"
        "Оставь только то, что реально есть:\n- должность;\n- обязанности (если есть);\n"
        "- зарплата (если есть);\n- условия и требования (если есть);\n- адрес (если есть);\n"
        "- график (если есть);\n- телефон для связи (если есть, скопируй его цифрами из исходника).\n"
        "Убери лишнее: ссылки, призывы подписаться, «скажите работодателю, что нашли здесь», "
        "«ещё больше вакансий там-то», эмодзи, хештеги, рекламные вставки, повторы.\n"
        "Разбей текст на абзацы по смыслу.\n"
        "2) Придумай короткий промпт на английском для фотореалистичной иллюстрации к этой вакансии. "
        "На картинке должен быть человек той профессии, о которой вакансия. "
        "Стиль: photorealistic, natural lighting, professional look, high detail. "
        "Обязательно добавь: 'No text, no letters, no numbers, no logos, no watermarks, no signs.'\n"
        "ВАЖНО: в полях rewritten_text и image_prompt должны быть РЕАЛЬНЫЕ значения, а не заглушки.\n"
        "Верни строго JSON без markdown: "
        '{"rewritten_text": "текст вакансии", "image_prompt": "prompt для картинки"}'
    )
    print(f"[DEBUG] длина текста для LLM: {len(text)}", file=sys.stderr)
    args = {
        "type": "text", "model": model,
        "prompt": prompt + "\n\nТекст вакансии:\n" + text,
        "max_tokens": max_tokens, "idempotency_key": str(uuid.uuid4()),
    }
    est = mcp_call(vibe_url, vibe_token, "estimate_generation", {
        "type": "text", "model": model, "prompt": args["prompt"],
    }, timeout=60)
    print(f"[VIBE estimate] {mcp_text(est)[:300]}")
    gen = mcp_call(vibe_url, vibe_token, "generate_content", args, timeout=120)
    gen_text = mcp_text(gen)
    print(f"[VIBE generate] {gen_text[:300]}")
    raw = gen_text
    try:
        data = json.loads(gen_text)
        for key in ("text", "content", "result", "output"):
            if isinstance(data.get(key), str):
                raw = data[key]
                break
        if isinstance(data.get("data"), dict):
            for key in ("text", "content", "result", "output"):
                if isinstance(data["data"].get(key), str):
                    raw = data["data"][key]
                    break
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", raw, flags=re.S)
    if not m:
        raise RuntimeError("LLM не вернула JSON: " + raw[:500])
    parsed = json.loads(m.group(0))
    return parsed.get("rewritten_text", "").strip(), parsed.get("image_prompt", "").strip()


def vibe_generate_image(vibe_url, vibe_token, model, prompt, params=None, poll_timeout=300):
    args = {
        "type": "image", "model": model, "prompt": prompt,
        "idempotency_key": str(uuid.uuid4()),
    }
    if params:
        args["params"] = params
    est = mcp_call(vibe_url, vibe_token, "estimate_generation", {
        "type": "image", "model": model, "prompt": prompt, "params": params or {},
    }, timeout=60)
    print(f"[VIBE estimate image] {mcp_text(est)[:300]}")
    for attempt in range(2):
        try:
            gen = mcp_call(vibe_url, vibe_token, "generate_content", args, timeout=90)
            break
        except requests.exceptions.ReadTimeout:
            print(f"[VIBE generate image] timeout, попытка {attempt + 1}/2")
            if attempt == 1:
                raise
            time.sleep(10)
    gen_text = mcp_text(gen)
    print(f"[VIBE generate image] {gen_text[:300]}")
    gen_id = None
    m = re.search(r'"generation_id"\s*:\s*(\d+)', gen_text)
    if m:
        gen_id = int(m.group(1))
    if not gen_id:
        m = re.search(r'"id"\s*:\s*(\d+)', gen_text)
        if m:
            gen_id = int(m.group(1))
    if not gen_id:
        raise RuntimeError(f"Не удалось найти generation_id: {gen_text[:500]}")
    deadline = time.time() + poll_timeout
    while time.time() < deadline:
        try:
            status = mcp_call(vibe_url, vibe_token, "get_generation_status", {"id": gen_id}, timeout=90)
        except requests.exceptions.ReadTimeout:
            print(f"[VIBE status {gen_id}] timeout, повтор через 12 сек")
            time.sleep(12)
            continue
        except Exception as exc:
            print(f"[VIBE status {gen_id}] ошибка: {exc}", file=sys.stderr)
            time.sleep(12)
            continue
        status_text = mcp_text(status)
        print(f"[VIBE status {gen_id}] {status_text[:300]}")
        if '"status"' in status_text and '"processing"' not in status_text and '"queued"' not in status_text:
            m_url = re.search(r'"display_url"\s*:\s*"([^"]+)"', status_text)
            if not m_url:
                raise RuntimeError("Нет display_url: " + status_text[:500])
            return m_url.group(1)
        time.sleep(12)
    raise RuntimeError(f"Генерация {gen_id} не завершилась за {poll_timeout} сек")


# ---------- MAX ----------

def get_recent_channel_phones(max_token, chat_id, count=HISTORY_COUNT):
    url = f"{MAX_API}?chat_id={chat_id}&count={count}"
    try:
        resp = session.get(url, headers={"Authorization": max_token}, timeout=30)
    except Exception as exc:
        print(f"WARN: не удалось получить историю канала ({exc})", file=sys.stderr)
        return set()

    if resp.status_code != 200:
        print(f"WARN: история канала вернула {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
        return set()

    data = resp.json()
    messages = data.get("messages", [])
    phones = set()
    for msg in messages:
        text = ""
        body = msg.get("body") or {}
        if isinstance(body, dict):
            text = body.get("text") or ""
        if not text:
            text = msg.get("text") or ""
        phone = extract_phone(text)
        if phone:
            phones.add(phone)
    print(f"[MAX history] постов: {len(messages)}, уникальных телефонов: {len(phones)}")
    return phones


def upload_image_to_max(token, image_url):
    img_resp = session.get(image_url, timeout=60)
    img_resp.raise_for_status()
    img_bytes = img_resp.content
    print(f"[MAX upload] скачано {len(img_bytes)} байт")

    headers = {"Authorization": token}
    up_resp = session.post(f"{MAX_UPLOADS}?type=image", headers=headers, timeout=30)
    up_resp.raise_for_status()
    up_data = up_resp.json()
    upload_url = up_data.get("url")
    if not upload_url:
        raise RuntimeError(f"MAX upload: нет url в ответе: {up_data}")

    files = {"data": ("image.png", img_bytes, "image/png")}
    load_resp = session.post(upload_url, files=files, timeout=120)
    load_resp.raise_for_status()
    load_data = load_resp.json()

    token_value = load_data.get("token")
    if not token_value:
        for key in ("photos", "image", "data"):
            nested = load_data.get(key)
            if isinstance(nested, dict):
                for v in nested.values():
                    if isinstance(v, dict) and v.get("token"):
                        token_value = v["token"]
                        break
            if token_value:
                break
    if not token_value:
        raise RuntimeError(f"MAX upload: нет token в ответе: {load_data}")

    print(f"[MAX upload] получен token: {token_value[:20]}...")
    return token_value


def send_to_max(token, chat_id, text, image_token=None):
    url = f"{MAX_API}?chat_id={chat_id}"
    headers = {"Authorization": token, "Content-Type": "application/json"}

    body = {"text": text}
    if image_token:
        body["attachments"] = [
            {"type": "image", "payload": {"token": image_token}}
        ]

    resp = session.post(url, headers=headers, json=body, timeout=30)

    if resp.status_code == 400 and "attachment.not.ready" in resp.text:
        print("WARN: attachment.not.ready, ждём 5 сек и повторяем", file=sys.stderr)
        time.sleep(5)
        resp = session.post(url, headers=headers, json=body, timeout=30)

    if resp.status_code >= 400 and image_token:
        print(f"WARN: MAX не принял вложение ({resp.status_code}), отправляем только текст", file=sys.stderr)
        body.pop("attachments", None)
        resp = session.post(url, headers=headers, json=body, timeout=30)

    if resp.status_code == 429:
        print("WARN: MAX rate limit, ждём 2 сек", file=sys.stderr)
        time.sleep(2)
        return send_to_max(token, chat_id, text, image_token=image_token)

    if resp.status_code >= 400:
        print(f"[MAX] status={resp.status_code}, body={resp.text[:500]}", file=sys.stderr)
    resp.raise_for_status()
    data = resp.json()
    if data.get("success") is False:
        raise RuntimeError(f"MAX error: {data.get('code')} — {data.get('message')}")
    return True


# ---------- Основной цикл ----------

def has_placeholder(text):
    lowered = text.lower()
    for marker in PLACEHOLDER_MARKERS:
        if marker in lowered:
            return True
    return "<" in text and ">" in text


def process_queue(queue, vibe_url, vibe_token, text_model, image_model, max_token, chat_id, sent_count):
    processed = 0
    while queue:
        item = queue.pop(0)
        processed += 1
        print(f"Проверяем вакансию {item['key']} (осталось в очереди: {len(queue)})")

        age = queue_item_age(item)
        if age is None:
            print("WARN: нет created у вакансии в очереди (старый формат), пропускаем", file=sys.stderr)
            continue
        if age > timedelta(hours=MAX_QUEUE_AGE_HOURS):
            print(f"WARN: вакансия старше {MAX_QUEUE_AGE_HOURS} ч ({age}), пропускаем", file=sys.stderr)
            continue

        phone = item["phone"]

        channel_phones = get_recent_channel_phones(max_token, chat_id, count=HISTORY_COUNT)
        if phone in channel_phones:
            print(f"WARN: телефон {phone} уже есть в последних {HISTORY_COUNT} постах канала, пропускаем", file=sys.stderr)
            continue

        try:
            rewritten, image_prompt = vibe_rewrite_vacancy(
                vibe_url, vibe_token, text_model, item["text"]
            )
            print(f"[LLM] рерайт готов ({len(rewritten)} символов)")
            print(f"[LLM] image_prompt: {image_prompt[:200]}")
        except Exception as exc:
            print(f"WARN: LLM не сработала ({exc}), пропускаем", file=sys.stderr)
            continue

        rewritten = rewritten.strip()
        if len(rewritten) < 50:
            print(f"WARN: рерайт слишком короткий ({len(rewritten)}), пропускаем", file=sys.stderr)
            continue
        if has_placeholder(rewritten):
            print("WARN: рерайт содержит плейсхолдеры, пропускаем", file=sys.stderr)
            continue

        if phone not in re.sub(r"\D", "", rewritten):
            print(f"WARN: телефон {phone} не найден, добавляем", file=sys.stderr)
            rewritten = rewritten.rstrip() + f"\n\nТелефон: +7{phone}"

        text = rewritten.strip()
        if len(text) > 4000:
            text = text[:3999] + "…"

        # Картинка — раз в IMAGE_EVERY_N отправленных постов
        image_token = None
        need_image = (sent_count + 1) % IMAGE_EVERY_N == 0
        if need_image and image_prompt:
            try:
                image_url = vibe_generate_image(
                    vibe_url, vibe_token, image_model, image_prompt,
                    params={"aspect_ratio": "16:9"},
                )
                print(f"[IMAGE] {image_url}")
                image_token = upload_image_to_max(max_token, image_url)
            except Exception as exc:
                print(f"WARN: картинка не загружена ({exc}), отправляем без неё", file=sys.stderr)
        elif not need_image:
            print(f"[IMAGE] пропущено (картинка раз в {IMAGE_EVERY_N} постов)")

        try:
            send_to_max(max_token, chat_id, text, image_token=image_token)
            print(f"Отправлено: {item['key']} (тел. {item['phone']})")
            return processed, item, queue
        except Exception as exc:
            print(f"WARN: не удалось отправить {item['key']}: {exc}", file=sys.stderr)
            queue.insert(0, item)
            return processed, None, queue

    return processed, None, queue


def purge_old_queue(queue):
    kept = []
    removed = 0
    now = datetime.now(MOSCOW)
    for item in queue:
        created_str = item.get("created")
        if not created_str:
            removed += 1
            continue
        try:
            created = datetime.fromisoformat(created_str)
            if created.tzinfo is None:
                created = created.replace(tzinfo=MOSCOW)
            if now - created > timedelta(hours=MAX_QUEUE_AGE_HOURS):
                removed += 1
                continue
        except Exception:
            removed += 1
            continue
        kept.append(item)
    if removed:
        print(f"[purge] удалено устаревших вакансий из очереди: {removed}")
    return kept


def main():
    vk_token = required_env("VK_READ_TOKEN")
    max_token = required_env("MAX_BOT_TOKEN")
    chat_id = required_env("MAX_CHAT_ID")
    vibe_url = required_env("SPA_BASE_URL")
    vibe_token = required_env("SPA_ACCESS_TOKEN")
    text_model = os.environ.get("VIBE_TEXT_MODEL", "39e/aliceai-llm").strip()
    image_model = os.environ.get("VIBE_IMAGE_MODEL", "gpt-image-2.5-flare").strip()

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
    sent_count = int(state.get("sent_count", 0))

    queue = purge_old_queue(queue)

    existing_queue_keys = {item.get("key") for item in queue}

    posts, errors = collect_posts(vk_token, known_keys, known_phones)
    if posts:
        print(f"Новых вакансий найдено: {len(posts)}")
        added = 0
        for post in posts:
            if post["key"] in existing_queue_keys:
                continue
            queue.append({
                "key": post["key"], "text": post["text"],
                "url": post["url"], "phone": post["phone"],
                "created": post["created"].isoformat(),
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

    processed, sent_item, queue = process_queue(
        queue, vibe_url, vibe_token, text_model, image_model, max_token, chat_id, sent_count,
    )

    if sent_item:
        state["seen"] = (state["seen"] + [sent_item["key"]])[-5000:]
        state["seen_phones"] = (state.get("seen_phones", []) + [sent_item["phone"]])[-5000:]
        sent_count += 1
        print(f"[IMAGE] sent_count теперь: {sent_count} (следующая картинка при {(sent_count // IMAGE_EVERY_N + 1) * IMAGE_EVERY_N})")
    else:
        print("Не удалось отправить ни одну вакансию из очереди.")

    state["queue"] = queue
    state["last_slot"] = slot_key(slot)
    state["sent_count"] = sent_count
    save_state(state)
    print(f"Просмотрено вакансий: {processed}, в очереди осталось: {len(queue)}")


if __name__ == "__main__":
    main()
