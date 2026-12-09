"""Мониторинг появления билетов.

Для widget.btickets.ru смотрит официальный JSON события и сравнивает
свободные места. В Telegram уходит только появление билетов: стало больше
свободных мест или освободились новые места. Пропажа билетов пишется в журнал.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
LOG_PATH = ROOT / "changes.log"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BTICKETS_RE = re.compile(r"widget\.btickets\.ru/event/(\d+)", re.IGNORECASE)
PRICE_RE = re.compile(
    r"(?:\bот\s+)?\d[\d\s]{0,8}\s?(?:₽|руб\.?|р\.)",
    re.IGNORECASE,
)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"[ \t]+")
PLACEHOLDER_HOSTS = {"example.com", "www.example.com"}
AVAILABLE_MARKERS = ["купить билет", "купить", "выбрать место", "выбрать места", "в корзину", "билеты от"]
SOLD_OUT_MARKERS = ["распродано", "билетов нет", "нет билетов", "нет в наличии", "sold out", "скоро в продаже"]


class TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self.SKIP:
            self._skip += 1
        elif tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "section", "article"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section", "article"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data.strip():
            self.parts.append(data)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    tmp.replace(path)


def log_line(message: str) -> None:
    line = f"{now_str()} | {message}"
    print(line, flush=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def money(value) -> str:
    if value is None or value == "":
        return ""
    number = float(value)
    if number.is_integer():
        number = int(number)
    return f"{number} ₽"


def format_when(raw: str | None) -> str:
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            continue
    return raw


def fetch_bytes(url: str, accept: str, timeout: int = 25) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def btickets_event_id(url: str) -> str | None:
    match = BTICKETS_RE.search(url)
    return match.group(1) if match else None


def empty_snapshot(status: str) -> dict:
    return {
        "status": status,
        "free": 0,
        "places": [],
        "title": "",
        "when": "",
        "place": "",
    }


def summarize_btickets(payload: dict) -> dict:
    if not isinstance(payload, dict) or payload.get("error") or not payload.get("event"):
        return empty_snapshot("missing")
    event = payload.get("event") or {}
    show = event.get("show") or {}
    location = event.get("location") or {}
    schema = payload.get("schema") or {}
    sector_names = {}
    for sector in schema.get("sectors") or []:
        if isinstance(sector, dict):
            sector_names[sector.get("id")] = sector.get("title") or "Сектор"

    places = []
    for seat in schema.get("seats") or []:
        if not isinstance(seat, dict) or seat.get("booked") not in (0, False, "0"):
            continue
        sector = sector_names.get(seat.get("sector"), "Сектор")
        row = seat.get("row") or "?"
        number = seat.get("seat") or "?"
        price = money(seat.get("price"))
        text = f"{sector}, ряд {row}, место {number}"
        if price:
            text += f" — {price}"
        places.append({"key": f"seat:{seat.get('id')}", "text": text})

    for index, item in enumerate(schema.get("admission_tickets") or []):
        if not isinstance(item, dict):
            continue
        count = item.get("count_free_tickets") or item.get("count") or item.get("free") or item.get("quantity") or 0
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            continue
        title = item.get("title") or item.get("name") or "Входной билет"
        price = money(item.get("price"))
        text = f"{title}: {count}"
        if price:
            text += f" — {price}"
        places.append({"key": f"admission:{item.get('id', index)}", "text": text})

    free_raw = schema.get("count_tickets_free")
    try:
        free = int(free_raw) if free_raw is not None else len(places)
    except (TypeError, ValueError):
        free = len(places)
    if free < len(places):
        free = len(places)
    if free > len(places) > 0:
        places.append({"key": "extra", "text": f"ещё {free - len(places)} билетов без мест на схеме"})
    elif free > 0 and not places:
        places.append({"key": "count-only", "text": f"свободных билетов: {free}"})

    return {
        "status": "available" if free > 0 else "sold_out",
        "free": free,
        "places": places,
        "title": str(show.get("name") or show.get("title") or ""),
        "when": format_when(event.get("start_date")),
        "place": str(location.get("name") or location.get("title") or ""),
    }


def load_btickets(event_id: str) -> dict:
    url = f"https://btickets.ru/api/widget/event/{event_id}"
    try:
        raw = fetch_bytes(url, "application/json")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return empty_snapshot("missing")
        raise
    return summarize_btickets(json.loads(raw.decode("utf-8", errors="replace")))


def html_to_text(html: str) -> str:
    parser = TextExtractor()
    try:
        parser.feed(html)
        parser.close()
        raw = "".join(parser.parts)
    except Exception:
        raw = TAG_RE.sub(" ", html)
    lines = []
    for line in raw.splitlines():
        clean = SPACE_RE.sub(" ", line).strip()
        if clean:
            lines.append(clean)
    deduped: list[str] = []
    for line in lines:
        if not deduped or deduped[-1] != line:
            deduped.append(line)
    return "\n".join(deduped)


def load_html_page(url: str) -> dict:
    raw = fetch_bytes(url, "text/html,application/xhtml+xml")
    text = html_to_text(raw.decode("utf-8", errors="replace"))
    low = text.lower()
    places = []
    for line in text.splitlines():
        has_price = PRICE_RE.search(line) is not None
        has_buy = any(marker in line.lower() for marker in AVAILABLE_MARKERS if len(marker) >= 4)
        if has_price or (has_buy and len(line) >= 12):
            places.append({"key": line[:220], "text": line[:220]})
            if len(places) >= 30:
                break
    sold = any(marker in low for marker in SOLD_OUT_MARKERS)
    available = bool(places) or any(marker in low for marker in AVAILABLE_MARKERS)
    if available and (places or not sold):
        status = "available"
    elif sold:
        status = "sold_out"
        places = []
    else:
        status = "unknown"
        places = []
    return {
        "status": status,
        "free": len(places) if status == "available" else 0,
        "places": places if status == "available" else [],
        "title": "",
        "when": "",
        "place": "",
    }


def observe(site: dict) -> dict:
    url = site["url"]
    event_id = btickets_event_id(url)
    snapshot = load_btickets(event_id) if event_id else load_html_page(url)
    title = snapshot["title"]
    when = snapshot["when"]
    if title and when:
        name = f"{title}, {when}"
    elif title:
        name = title
    else:
        name = site.get("name") or url
    snapshot["name"] = name
    snapshot["url"] = url
    snapshot["checked_at"] = now_str()
    return snapshot


def appearance_text(previous: dict | None, current: dict) -> str | None:
    if previous is None or current.get("status") != "available":
        return None
    previous_keys = {item.get("key") for item in previous.get("places") or []}
    new_places = [item for item in current.get("places") or [] if item.get("key") not in previous_keys]
    previous_free = int(previous.get("free") or 0)
    current_free = int(current.get("free") or 0)
    if current_free <= previous_free and not new_places:
        return None
    shown = new_places or current.get("places") or []
    lines = [f"свободно было {previous_free}, стало {current_free}"]
    lines.extend(f"• {item['text']}" for item in shown[:12])
    if len(shown) > 12:
        lines.append(f"• и ещё {len(shown) - 12}")
    return "\n".join(lines)


def describe(snapshot: dict) -> str:
    name = snapshot["name"]
    place = snapshot.get("place") or ""
    if place and place not in name:
        return f"{name}, {place}"
    return name


def send_telegram(token: str, chat_id: str, text: str) -> None:
    if not token or not chat_id:
        log_line("Telegram не настроен: событие записано только в changes.log")
        return
    payload = json.dumps(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": False}
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError(f"Telegram вернул ошибку: {body}")


def validate_config(config: dict) -> list[dict]:
    usable = []
    for site in config.get("sites") or []:
        url = str(site.get("url") or "").strip()
        host = urllib.parse.urlparse(url).hostname or ""
        if url.startswith("http") and host not in PLACEHOLDER_HOSTS:
            usable.append({**site, "url": url})
    return usable


def status_line(snapshot: dict) -> str:
    if snapshot["status"] == "missing":
        return "событие не найдено"
    if snapshot["status"] == "unknown":
        return "наличие не разобрано"
    if snapshot["free"]:
        details = "; ".join(item["text"] for item in snapshot["places"][:4])
        return f"свободно {snapshot['free']}" + (f" | {details}" if details else "")
    return "свободно 0"


def run_once(config: dict, state: dict, sites: list[dict]) -> dict:
    telegram = config.get("telegram") or {}
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or str(telegram.get("bot_token") or "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or str(telegram.get("chat_id") or "")
    token = token.strip()
    chat_id = chat_id.strip()
    stored = state.setdefault("sites", {})
    for index, site in enumerate(sites):
        if index:
            time.sleep(0.25)
        url = site["url"]
        fallback = site.get("name") or url
        try:
            current = observe(site)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            log_line(f"ошибка | {fallback} | {exc}")
            continue
        previous = stored.get(url)
        reason = appearance_text(previous, current)
        label = describe(current)
        if reason:
            message = f"Появились билеты: {label}\n{url}\n{reason}"
            log_line(f"ПОЯВИЛИСЬ | {label} | {reason.replace(chr(10), ' / ')}")
            try:
                send_telegram(token, chat_id, message)
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
                log_line(f"Telegram не отправился | {label} | {exc}")
        else:
            if previous and int(previous.get("free") or 0) > int(current.get("free") or 0):
                log_line(
                    f"меньше билетов | {label} | было {previous.get('free')} стало {current.get('free')}"
                )
            elif previous and previous.get("status") == "missing" and current["status"] != "missing":
                log_line(f"событие открылось | {label} | {status_line(current)}")
            else:
                log_line(f"проверка | {label} | {status_line(current)}")
        stored[url] = {
            "name": current["name"],
            "url": url,
            "status": current["status"],
            "free": current["free"],
            "places": current["places"],
            "title": current["title"],
            "when": current["when"],
            "place": current["place"],
            "checked_at": current["checked_at"],
        }
    state["updated_at"] = now_str()
    save_json(STATE_PATH, state)
    return state


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    config = load_json(CONFIG_PATH, {})
    sites = validate_config(config)
    if not sites:
        print(
            "В config.json нет рабочих адресов.\n"
            "Добавьте страницы в ticket-monitor/config.json и укажите Telegram.",
            file=sys.stderr,
        )
        return 1
    interval = max(int(config.get("interval_minutes") or 5), 1)
    state = load_json(STATE_PATH, {"sites": {}})
    once = "--once" in sys.argv
    log_line(f"старт | каждые {interval} мин | страниц: {len(sites)}")
    if not state.get("sites"):
        log_line("первый проход запоминает текущие места и не присылает уже лежащие билеты")
    while True:
        started = time.monotonic()
        try:
            state = run_once(config, state, sites)
        except Exception:
            log_line("сбой цикла | " + traceback.format_exc().replace("\n", " | "))
        if once:
            return 0
        time.sleep(max(1.0, interval * 60 - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
