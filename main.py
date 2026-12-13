"""
Мониторинг новых объявлений на re.kufar.by через curl_cffi (имитация
TLS/HTTP2-отпечатка настоящего браузера) и уведомления в Telegram.

Для каждого нового объявления бот открывает его страницу и присылает в
Telegram фотографии (альбомом), заголовок, ссылку и описание.

Проверка запускается автоматически, по внутреннему расписанию (фоновый
поток). Интервал хранится в файле и переживает перезапуск контейнера.
Всё управление - командами Telegram-бота:
    /status    - текущий интервал и результат последней проверки
    /interval  - показать/сменить периодичность (в секундах)
    /check     - запустить проверку немедленно
    /help      - список команд

Внешнего HTTP-эндпоинта для cron больше нет - расписание полностью
внутри контейнера. Остался только GET /health для docker/мониторинга,
чтобы можно было проверить, что процесс жив.

Требуемые библиотеки:
    pip install curl_cffi==0.16.3 beautifulsoup4 pyTelegramBotAPI flask waitress
"""

import html as html_lib
import json
import os
import re
import time
import logging
import threading
from datetime import datetime
from urllib.parse import urljoin

from flask import Flask, jsonify
from curl_cffi import requests as cffi_requests
from curl_cffi.requests.exceptions import RequestException
from bs4 import BeautifulSoup
import telebot
from telebot.types import InputMediaPhoto

# ---------------------- НАСТРОЙКИ ----------------------

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")          # получить у @BotFather
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")      # свой chat_id (узнать у @userinfobot)

if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    raise RuntimeError(
        "Не заданы переменные окружения TELEGRAM_TOKEN и/или TELEGRAM_CHAT_ID. "
        "Передай их при запуске контейнера, например через docker run -e "
        "или через .env файл с docker-compose."
    )

# Только этот chat_id может управлять ботом командами. Кто угодно другой,
# кто напишет боту, получит отказ - иначе посторонний человек смог бы
# менять интервал или дёргать проверки.
ALLOWED_CHAT_ID = str(TELEGRAM_CHAT_ID)

TARGET_URL = "https://re.kufar.by/l/grodno/snyat/kvartiru/1k?cur=USD&prc=r%3A0%2C200"

SEEN_IDS_FILE = os.environ.get("SEEN_IDS_FILE", "seen_ads.json")
STATE_FILE = os.environ.get("STATE_FILE", "monitor_state.json")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", 8080))

DEFAULT_INTERVAL_SECONDS = int(os.environ.get("CHECK_INTERVAL_SECONDS", 5 * 60))
# Защита от того, чтобы через /interval случайно/специально не поставили
# слишком частый опрос и не словили бан на сайте.
MIN_INTERVAL_SECONDS = int(os.environ.get("MIN_INTERVAL_SECONDS", 60))

IMPERSONATE_PROFILES = os.environ.get(
    "IMPERSONATE_PROFILES",
    "chrome124,chrome120,chrome110,safari17_0,edge101",
).split(",")

# Сколько фото отправлять максимум (Telegram разрешает до 10 в одном альбоме).
MAX_PHOTOS = max(1, min(int(os.environ.get("MAX_PHOTOS", 10)), 10))
# Пауза между открытиями страниц объявлений, чтобы не словить бан.
AD_FETCH_DELAY_SECONDS = float(os.environ.get("AD_FETCH_DELAY_SECONDS", 5))

# Лимиты Telegram
CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096

# Куда складывать HTML страницы, которую не удалось разобрать (для отладки).
DEBUG_HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(
    os.environ.get("STATE_FILE", "monitor_state.json"))), "last_failed_ad.html")

HEADERS = {
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

DISABLE_SSL_VERIFY = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("kufar_monitor")

bot = telebot.TeleBot(TELEGRAM_TOKEN)
app = Flask(__name__)

# ---------------------- ОБЩЕЕ СОСТОЯНИЕ ----------------------

state_lock = threading.Lock()
check_lock = threading.Lock()          # чтобы две проверки не бежали параллельно
interval_changed_event = threading.Event()

current_interval_seconds = DEFAULT_INTERVAL_SECONDS
last_check_info = {"time": None, "status": "никогда не запускалась", "message": "", "new_ads": 0, "total_ads": 0}


def load_state():
    global current_interval_seconds
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            current_interval_seconds = int(data.get("interval_seconds", DEFAULT_INTERVAL_SECONDS))
        except (json.JSONDecodeError, ValueError, TypeError):
            log.warning("Не удалось прочитать %s, использую интервал по умолчанию.", STATE_FILE)


def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"interval_seconds": current_interval_seconds}, f, ensure_ascii=False, indent=2)


def format_interval(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч ({seconds} сек)"
    if seconds % 60 == 0:
        return f"{seconds // 60} мин ({seconds} сек)"
    return f"{seconds} сек"


def set_interval(seconds: int):
    global current_interval_seconds
    with state_lock:
        current_interval_seconds = seconds
        save_state()
    interval_changed_event.set()  # прерываем текущее ожидание в scheduler_loop


def get_interval() -> int:
    with state_lock:
        return current_interval_seconds


def record_check_result(result: dict):
    with state_lock:
        last_check_info["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        last_check_info["status"] = result.get("status")
        last_check_info["message"] = result.get("message", "")
        last_check_info["new_ads"] = result.get("new_ads", 0)
        last_check_info["total_ads"] = result.get("total_ads_on_page", 0)


def get_last_check_info() -> dict:
    with state_lock:
        return dict(last_check_info)


# ---------------------- ПОИСК ОБЪЯВЛЕНИЙ ----------------------

def load_seen_ids():
    if os.path.exists(SEEN_IDS_FILE):
        with open(SEEN_IDS_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen_ids(ids):
    with open(SEEN_IDS_FILE, "w", encoding="utf-8") as f:
        json.dump(list(ids), f, ensure_ascii=False, indent=2)


def strategy_next_data(soup):
    """Пытаемся вытащить объявления из <script id="__NEXT_DATA__">,
    если сайт сделан на Next.js и рендерит данные на сервере."""
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return None

    try:
        data = json.loads(tag.string)
    except json.JSONDecodeError:
        return None

    found = []

    def walk(node):
        if isinstance(node, dict):
            for key in ("ads", "items", "listings", "adverts"):
                if key in node and isinstance(node[key], list):
                    found.append(node[key])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    if not found:
        return None

    best = max(found, key=len)
    ad_urls = []
    for item in best:
        if isinstance(item, dict):
            ad_id = item.get("ad_id") or item.get("id")
            link = item.get("ad_link") or item.get("url")
            if link:
                ad_urls.append(link)
            elif ad_id:
                ad_urls.append(f"https://www.kufar.by/item/{ad_id}")
    return ad_urls or None


def strategy_raw_links(soup):
    """Запасной вариант: ищем ссылки на объявления прямо в HTML."""
    links = soup.select("a[href*='/vi/']")
    ad_urls = []
    for link in links:
        href = link.get("href")
        if not href:
            continue
        if href.startswith("/"):
            href = "https://re.kufar.by" + href
        if href not in ad_urls:
            ad_urls.append(href)
    return ad_urls or None


class RateLimitError(RuntimeError):
    """Сайт ответил HTTP 429 (слишком много запросов)."""

    def __init__(self, retry_after=None):
        super().__init__("HTTP 429 (слишком частые запросы)")
        self.retry_after = retry_after


def fetch_page(url=TARGET_URL):
    """Пробует запросить страницу под разными профилями браузера,
    пока не получит HTTP 200. Возвращает (html_text, profile_used)
    либо кидает исключение, если все профили провалились."""
    last_error = None

    for profile in IMPERSONATE_PROFILES:
        profile = profile.strip()
        try:
            resp = cffi_requests.get(
                url,
                headers=HEADERS,
                impersonate=profile,
                timeout=20,
                verify=not DISABLE_SSL_VERIFY,
            )
        except RequestException as e:
            log.warning("Профиль %s: ошибка запроса (%s), пробую следующий.", profile, e)
            last_error = e
            continue

        if resp.status_code == 200:
            log.info("Профиль %s сработал (HTTP 200).", profile)
            return resp.text, profile

        if resp.status_code == 429:
            # Смена профиля тут не поможет - только добавит запросов.
            retry_after = resp.headers.get("Retry-After")
            raise RateLimitError(int(retry_after) if retry_after and retry_after.isdigit() else None)

        log.warning(
            "Профиль %s: сайт ответил HTTP %d, пробую следующий профиль.",
            profile, resp.status_code,
        )
        last_error = RuntimeError(f"HTTP {resp.status_code} с профилем {profile}")

    raise last_error or RuntimeError("Не удалось получить страницу ни одним из профилей")


def fetch_current_ads():
    html_text, profile = fetch_page()
    soup = BeautifulSoup(html_text, "html.parser")

    ads = strategy_next_data(soup)
    if ads:
        log.info(
            "Данные получены через __NEXT_DATA__ (%d объявлений, профиль %s).",
            len(ads), profile,
        )
        return ads

    ads = strategy_raw_links(soup)
    if ads:
        log.info(
            "Данные получены через прямые ссылки в HTML (%d объявлений, профиль %s).",
            len(ads), profile,
        )
        return ads

    return None


# ---------------------- РАЗБОР СТРАНИЦЫ ОБЪЯВЛЕНИЯ ----------------------

def _clean_text(text) -> str:
    """Убирает HTML-теги/сущности и лишние пустые строки."""
    if not text:
        return ""
    text = html_lib.unescape(str(text))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _normalize_image_url(item):
    """Приводит элемент списка картинок (строка или dict) к полному URL."""
    yams = False
    if isinstance(item, dict):
        yams = bool(item.get("yams_storage"))
        item = item.get("url") or item.get("src") or item.get("path")
    if not item or not isinstance(item, str):
        return None
    item = item.strip()
    if item.startswith("//"):
        return "https:" + item
    if item.startswith("http"):
        return item
    # Относительный путь - это лишь предположение о формате ссылки Куфара.
    # Если на странице есть og:image, ссылки строятся по его образцу (см.
    # _images_from_og_template), а этот вариант остаётся запасным.
    if yams:
        return "https://yams.kufar.by/api/v1/kufar-ads/images/" + item.lstrip("/") + "?rule=gallery"
    return "https://rms.kufar.by/v1/gallery/" + item.lstrip("/")


_EXT_RE = re.compile(r"\.[a-z0-9]{3,4}$", re.I)


def _item_key_variants(item) -> dict:
    """Разные «ключи» картинки (путь, id, имя файла, с расширением и без),
    по которым её можно найти внутри готовой ссылки."""
    out = {}
    values = {}
    if isinstance(item, dict):
        for field in ("path", "id", "url", "src"):
            if isinstance(item.get(field), str) and item[field]:
                values[field] = item[field]
    elif isinstance(item, str) and item:
        values["str"] = item
    for field, v in values.items():
        base = v.rsplit("/", 1)[-1]
        out[field] = v
        out[field + ":noext"] = _EXT_RE.sub("", v)
        out[field + ":base"] = base
        out[field + ":basenoext"] = _EXT_RE.sub("", base)
    return {k: v for k, v in out.items() if len(v) >= 5}


_PREFERRED_IMAGE_GROUPS = ("gallery", "listings", "thumbnails")


def _gather_image_refs(node):
    """Из произвольной вложенной структуры собирает «ссылки» на фото:
    строки-пути/URL и словари с path/url/src."""
    refs = []
    if isinstance(node, str):
        if len(node) >= 5 and not node.endswith("/") and ("/" in node or "." in node):
            refs.append(node)
    elif isinstance(node, dict):
        if any(k in node for k in ("path", "url", "src")):
            refs.append(node)
        else:
            for v in node.values():
                refs.extend(_gather_image_refs(v))
    elif isinstance(node, list):
        for v in node:
            refs.extend(_gather_image_refs(v))
    return refs


def _extract_ad_images(images_node, og_image):
    """ad["images"] может быть списком или словарём вида
    {gallery: [...], listings: [...], thumbnails: [...]}. Берём самую крупную
    группу, где что-то нашлось, и приводим к полным URL."""
    if isinstance(images_node, dict):
        groups = [images_node[k] for k in _PREFERRED_IMAGE_GROUPS if k in images_node]
        groups += [v for k, v in images_node.items() if k not in _PREFERRED_IMAGE_GROUPS]
    else:
        groups = [images_node]

    refs = []
    for g in groups:
        refs = _gather_image_refs(g)
        if refs:
            break
    if not refs:
        return []

    templated = _images_from_og_template(refs, og_image)
    if templated:
        return templated
    return [u for u in (_normalize_image_url(r) for r in refs) if u]


def _images_from_og_template(raw_items, og_image):
    """og:image - гарантированно рабочая ссылка на одно из фото. Находим в
    ней ключ картинки (путь/id/имя файла) и по тому же шаблону строим
    ссылки на остальные фото объявления. Возвращает список URL или None."""
    if not og_image or not raw_items:
        return None
    variants = [_item_key_variants(it) for it in raw_items]
    kinds = []
    for v in variants:
        for k in v:
            if k not in kinds:
                kinds.append(k)
    for kind in kinds:
        for v in variants:
            val = v.get(kind)
            if val and val in og_image:
                template = og_image.replace(val, "\0", 1)
                urls = [template.replace("\0", w[kind]) for w in variants if kind in w]
                return urls or None
    return None


def _find_ad_in_next_data(data):
    """В __NEXT_DATA__ ищем самый «полный» словарь с subject/body/images -
    это и есть само объявление."""
    best = None
    best_score = None

    def walk(node):
        nonlocal best, best_score
        if isinstance(node, dict):
            if "subject" in node and ("body" in node or "images" in node):
                score = ("body" in node, len(node))
                if best_score is None or score > best_score:
                    best, best_score = node, score
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return best


def _iter_json_ld(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            data = json.loads(tag.string)
        except json.JSONDecodeError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))


def _meta(soup, *names):
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return tag["content"]
    return None


def parse_ad(html_text: str) -> dict:
    """Достаёт со страницы объявления заголовок, описание и фото.
    Источники по очереди: __NEXT_DATA__ -> JSON-LD -> og:/meta-теги ->
    (для фото) прямые ссылки на rms.kufar.by."""
    soup = BeautifulSoup(html_text, "html.parser")
    title, description, images = "", "", []
    images_debug = None
    og_image = _normalize_image_url(_meta(soup, "og:image", "twitter:image"))

    # 1) __NEXT_DATA__
    tag = soup.find("script", id="__NEXT_DATA__")
    if tag and tag.string:
        try:
            ad = _find_ad_in_next_data(json.loads(tag.string))
        except json.JSONDecodeError:
            ad = None
        if ad:
            title = _clean_text(ad.get("subject"))
            description = _clean_text(ad.get("body") or ad.get("body_short"))
            images_node = ad.get("images")
            images_debug = images_node
            images = _extract_ad_images(images_node, og_image)

    # 2) JSON-LD
    if not (title and description and images):
        for node in _iter_json_ld(soup):
            if not title and node.get("name"):
                title = _clean_text(node.get("name"))
            if not description and node.get("description"):
                description = _clean_text(node.get("description"))
            if not images and node.get("image"):
                raw = node["image"]
                for item in (raw if isinstance(raw, list) else [raw]):
                    u = _normalize_image_url(item)
                    if u:
                        images.append(u)

    # 3) og:/meta
    if not title:
        title = _clean_text(_meta(soup, "og:title", "twitter:title")
                            or (soup.title.string if soup.title else ""))
    if not description:
        description = _clean_text(_meta(soup, "og:description", "description", "twitter:description"))
    if not images:
        for t in soup.find_all("meta", attrs={"property": "og:image"}):
            u = _normalize_image_url(t.get("content"))
            if u:
                images.append(u)
    # og:image всегда идёт первым, если его нет в списке
    if og_image and og_image not in images:
        images.insert(0, og_image)

    # 4) последний шанс для фото - любые прямые ссылки на картинки Куфара
    if not images:
        found = re.findall(r"https://[a-z0-9.\-]*kufar\.by/[^\"'\s\\<>]+", html_text, flags=re.I)
        images = [u for u in found if re.search(r"gallery|adim|/images/|rule=", u)]

    # убираем дубликаты, сохраняя порядок
    seen_urls, unique = set(), []
    for u in images:
        if u not in seen_urls:
            seen_urls.add(u)
            unique.append(u)

    return {"title": title, "description": description,
            "images": unique[:MAX_PHOTOS], "og_image": og_image,
            "images_debug": images_debug}


# ---------------------- ОТПРАВКА В TELEGRAM ----------------------

def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _split_text(text: str, limit: int = MESSAGE_LIMIT):
    """Режет длинный текст на части по границам абзацев/строк/слов."""
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def _download_image(url: str):
    """Скачиваем картинку сами (если Telegram не смог забрать её по ссылке)."""
    try:
        resp = cffi_requests.get(
            url,
            headers={"Referer": "https://re.kufar.by/"},
            impersonate=IMPERSONATE_PROFILES[0].strip(),
            timeout=20,
        )
        if resp.status_code == 200 and resp.content:
            return resp.content
        log.warning("Картинка %s: HTTP %d", url, resp.status_code)
    except Exception as e:
        log.warning("Не удалось скачать картинку %s: %s", url, e)
    return None


def _send_photo_batch(photos, caption: str):
    """photos - список URL или байтов. Подпись ставится на первое фото."""
    if len(photos) == 1:
        bot.send_photo(TELEGRAM_CHAT_ID, photos[0], caption=caption)
    else:
        media = [
            InputMediaPhoto(p, caption=caption if i == 0 else None)
            for i, p in enumerate(photos)
        ]
        bot.send_media_group(TELEGRAM_CHAT_ID, media)


def send_photos(urls, caption: str) -> bool:
    """Сначала пробуем отдать Telegram ссылки; если не вышло - скачиваем
    сами и отправляем файлами. True, если фото ушли."""
    try:
        _send_photo_batch(urls, caption)
        return True
    except Exception as e:
        log.warning("Telegram не принял фото по ссылкам (%s), скачиваю сам.", e)

    files = [d for d in (_download_image(u) for u in urls) if d]
    if not files:
        return False
    try:
        _send_photo_batch(files, caption)
        return True
    except Exception as e:
        log.error("Не удалось отправить фото файлами: %s", e)
        return False


deferred_count = {}   # url -> сколько раз отправку отложили из-за HTTP 429


def send_ad(url: str) -> bool:
    """Открывает страницу объявления и шлёт в Telegram: фото (альбом) с
    заголовком и ссылкой в подписи, затем описание. Если страницу разобрать
    не получилось - шлёт хотя бы ссылку. True, если что-то ушло в Telegram."""
    ad = None
    rate_limited = False
    page_url = urljoin("https://re.kufar.by", url)
    for attempt in range(1, 4):
        wait = 3 * attempt
        try:
            html_text, _ = fetch_page(page_url)
            ad = parse_ad(html_text)
            if ad["title"] or ad["description"] or ad["images"]:
                break
            log.warning("Объявление %s: страница открылась, но данные не найдены "
                        "(попытка %d). HTML сохранён в %s.", url, attempt, DEBUG_HTML_FILE)
            try:
                with open(DEBUG_HTML_FILE, "w", encoding="utf-8") as f:
                    f.write(html_text)
            except OSError:
                pass
        except RateLimitError as e:
            rate_limited = True
            wait = min(max(e.retry_after or 0, 20 * attempt), 120)
            log.warning("Объявление %s: сайт просит притормозить (HTTP 429, попытка %d), "
                        "жду %d сек.", url, attempt, wait)
        except Exception as e:
            log.warning("Объявление %s: не удалось открыть страницу (попытка %d): %s",
                        url, attempt, e)
        if attempt < 3:
            time.sleep(wait)

    has_data = bool(ad and (ad["title"] or ad["description"] or ad["images"]))
    if not has_data and rate_limited and deferred_count.get(url, 0) < 3:
        # Не шлём голую ссылку - объявление останется «невиденным», и бот
        # повторит попытку со всеми фото при следующей проверке.
        deferred_count[url] = deferred_count.get(url, 0) + 1
        log.warning("Объявление %s отложено до следующей проверки (%d/3).", url, deferred_count[url])
        return False
    deferred_count.pop(url, None)

    if ad and len(ad["images"]) < 2:
        try:
            dbg = json.dumps(ad.get("images_debug"), ensure_ascii=False)[:1500]
        except (TypeError, ValueError):
            dbg = repr(ad.get("images_debug"))[:1500]
        log.warning("Объявление %s: найдено фото: %d. Содержимое поля images со страницы: %s",
                    url, len(ad["images"]), dbg)

    try:
        if not ad or not (ad["title"] or ad["description"] or ad["images"]):
            bot.send_message(TELEGRAM_CHAT_ID, f"Новое объявление:\n{url}")
            return True

        head = f"{ad['title'] or 'Новое объявление'}\n{url}"
        caption = _truncate(head, CAPTION_LIMIT)

        photos_sent = bool(ad["images"]) and send_photos(ad["images"], caption)
        if not photos_sent and ad.get("og_image") and ad["images"] != [ad["og_image"]]:
            log.warning("Фото из списка не ушли, пробую только og:image: %s", ad["og_image"])
            photos_sent = send_photos([ad["og_image"]], caption)
        if not photos_sent:
            log.warning("Фото объявления %s отправить не удалось. Ссылки: %s", url, ad["images"])
            bot.send_message(TELEGRAM_CHAT_ID, _truncate(head, MESSAGE_LIMIT))

        if ad["description"]:
            for chunk in _split_text(ad["description"]):
                bot.send_message(TELEGRAM_CHAT_ID, chunk)
        return True
    except Exception as e:
        log.error("Не удалось отправить объявление %s в Telegram: %s", url, e)
        return False


def check_once() -> dict:
    """Одна проверка. Возвращает dict с результатом - используется и
    HTTP-эндпоинтом, и командой /check, и фоновым расписанием."""
    if not check_lock.acquire(blocking=False):
        result = {"status": "skipped", "message": "Проверка уже выполняется, пропускаю"}
        return result

    try:
        seen = load_seen_ids()

        try:
            current_ads = fetch_current_ads()
        except Exception as e:
            log.error("Ошибка при запросе страницы: %s", e)
            result = {"status": "error", "message": str(e)}
            record_check_result(result)
            return result

        if current_ads is None:
            msg = (
                "Не удалось найти объявления ни одним из способов. Похоже, сайт "
                "рендерит список через JS уже в браузере, либо антибот распознал "
                "запрос по другим признакам, чем TLS-отпечаток."
            )
            log.warning(msg)
            result = {"status": "no_data", "message": msg}
            record_check_result(result)
            return result

        new_ads = [url for url in current_ads if url not in seen]

        failed = []
        if new_ads:
            log.info("Найдено новых объявлений: %d", len(new_ads))
            for i, url in enumerate(new_ads):
                if i:
                    time.sleep(AD_FETCH_DELAY_SECONDS)
                if not send_ad(url):
                    failed.append(url)

        # Недоставленные объявления не помечаем как «виденные» -
        # бот попробует отправить их снова при следующей проверке.
        save_seen_ids(seen.union(u for u in current_ads if u not in failed))

        result = {
            "status": "ok",
            "total_ads_on_page": len(current_ads),
            "new_ads": len(new_ads),
        }
        record_check_result(result)
        return result
    finally:
        check_lock.release()


# ---------------------- ФОНОВОЕ РАСПИСАНИЕ ----------------------

def scheduler_loop():
    log.info("Фоновое расписание запущено, интервал: %s", format_interval(get_interval()))
    while True:
        check_once()
        wait_seconds = get_interval()
        interrupted = interval_changed_event.wait(timeout=wait_seconds)
        interval_changed_event.clear()
        if interrupted:
            log.info("Интервал изменён, применяю новое значение: %s", format_interval(get_interval()))


# ---------------------- TELEGRAM-КОМАНДЫ ----------------------

def _authorized(message) -> bool:
    return str(message.chat.id) == ALLOWED_CHAT_ID


HELP_TEXT = (
    "/status - текущий интервал и результат последней проверки\n"
    "/interval - показать периодичность\n"
    "/interval <секунды> - сменить периодичность (минимум "
    f"{MIN_INTERVAL_SECONDS} сек)\n"
    "/check - запустить проверку немедленно\n"
    "/help - это сообщение"
)


@bot.message_handler(commands=["help"])
def cmd_help(message):
    if not _authorized(message):
        return
    bot.reply_to(message, HELP_TEXT)


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not _authorized(message):
        return
    info = get_last_check_info()
    text = (
        f"Интервал проверки: {format_interval(get_interval())}\n"
        f"Последняя проверка: {info['time'] or 'ещё не запускалась'}\n"
        f"Статус: {info['status']}\n"
    )
    if info["status"] == "ok":
        text += f"Объявлений на странице: {info['total_ads']}, новых: {info['new_ads']}"
    elif info["message"]:
        text += f"Подробности: {info['message']}"
    bot.reply_to(message, text)


@bot.message_handler(commands=["interval"])
def cmd_interval(message):
    if not _authorized(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(
            message,
            f"Текущий интервал: {format_interval(get_interval())}\n"
            f"Чтобы изменить: /interval <секунды>, минимум {MIN_INTERVAL_SECONDS}.",
        )
        return

    raw = parts[1].strip()
    try:
        seconds = int(raw)
    except ValueError:
        bot.reply_to(message, "Нужно целое число секунд, например: /interval 300")
        return

    if seconds < MIN_INTERVAL_SECONDS:
        bot.reply_to(
            message,
            f"Слишком часто - минимум {MIN_INTERVAL_SECONDS} сек, чтобы не словить "
            f"бан от сайта. Указано: {seconds}.",
        )
        return

    set_interval(seconds)
    bot.reply_to(message, f"Готово. Новый интервал: {format_interval(seconds)}.")


@bot.message_handler(commands=["check"])
def cmd_check(message):
    if not _authorized(message):
        return
    bot.reply_to(message, "Запускаю проверку...")
    result = check_once()
    if result["status"] == "ok":
        text = f"Готово. Объявлений на странице: {result['total_ads_on_page']}, новых: {result['new_ads']}."
    elif result["status"] == "skipped":
        text = "Проверка уже выполняется прямо сейчас, подожди её результата."
    else:
        text = f"Проверка завершилась с проблемой ({result['status']}): {result.get('message', '')}"
    bot.reply_to(message, text)


def bot_polling_loop():
    log.info("Telegram-бот запущен, слушаю команды (long polling).")
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30)
        except Exception as e:
            log.error("Ошибка long polling, перезапускаю через 5 секунд: %s", e)
            time.sleep(5)


# ---------------------- HTTP /health (для докера/мониторинга) ----------------------

@app.route("/health", methods=["GET"])
def health_endpoint():
    return jsonify({"status": "alive"}), 200


if __name__ == "__main__":
    load_state()

    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=bot_polling_loop, daemon=True).start()

    log.info(
        "HTTP-сервер запущен на %s:%d (только /health для мониторинга).",
        HOST, PORT,
    )
    try:
        from waitress import serve
        serve(app, host=HOST, port=PORT)
    except ImportError:
        log.warning("waitress не установлен - использую встроенный dev-сервер Flask.")
        app.run(host=HOST, port=PORT)