# -*- coding: utf-8 -*-
"""
Animation Rigs Bot — собирает персонажные риги для Maya и Blender,
адаптирует описание на русский через Gemini и публикует в Telegram-канал.

Запускается по расписанию в GitHub Actions. Ничего не скачивает и не
перезаливает: у большинства ригов лицензия запрещает раздачу файлов,
поэтому в посте всегда ссылка на страницу автора.

Переменные окружения:
  BOT_TOKEN       — токен бота от @BotFather
  CHANNEL_ID      — @имя_канала или числовой id
  GEMINI_API_KEY  — бесплатный ключ с aistudio.google.com/apikey (необязательно)
  CATCH_UP        — 1: пометить всё найденное как виденное, ничего не постить
"""

import os
import re
import sys
import json
import time
import html
import base64
import hashlib
import datetime as dt
from urllib.parse import urljoin

import requests
import yaml

import config
import airtable_source

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "posted.json")
SEED_FILE = os.path.join(HERE, "seed_rigs.yml")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
TG_API = "https://api.telegram.org/bot{token}/{method}"

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHANNEL_ID = os.environ.get("CHANNEL_ID", "").strip()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()


def log(msg):
    print("[{}] {}".format(dt.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- состояние

def load_state():
    if not os.path.exists(STATE_FILE):
        return {"posted": [], "sources": [], "counter": 0, "image_hashes": []}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("posted", [])
        data.setdefault("sources", [])
        data.setdefault("counter", 0)
        data.setdefault("image_hashes", [])
        data.setdefault("blenderkit_index", 0)
        data.setdefault("blendswap_page", 0)
        data.setdefault("no_image", {})
        return data
    except Exception as e:
        log("posted.json не читается ({}), начинаю с чистого списка".format(e))
        return {"posted": [], "sources": [], "counter": 0, "image_hashes": []}


def save_state(state):
    state["posted"] = state["posted"][-2000:]
    state["sources"] = state["sources"][-5:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    push_state()


def push_state():
    """Сразу коммитим память в репозиторий.

    Запуск живёт почти час, и если ждать конца задания, то при отмене или
    сбое бот забудет, что уже публиковал, и погонит дубли по второму кругу.
    """
    if os.environ.get("GIT_AUTOSAVE", "").lower() not in ("1", "true", "yes"):
        return
    import subprocess

    cmds = [
        ["git", "add", "posted.json"],
        ["git", "diff", "--staged", "--quiet"],
    ]
    try:
        subprocess.run(cmds[0], cwd=HERE, check=False, capture_output=True)
        changed = subprocess.run(cmds[1], cwd=HERE, capture_output=True).returncode != 0
        if not changed:
            return
        subprocess.run(["git", "commit", "-m", "update posted rigs"],
                       cwd=HERE, check=False, capture_output=True)
        subprocess.run(["git", "pull", "--rebase", "--autostash"],
                       cwd=HERE, check=False, capture_output=True)
        r = subprocess.run(["git", "push"], cwd=HERE, capture_output=True)
        if r.returncode != 0:
            log("  ! память не запушилась: {}".format(
                r.stderr.decode('utf-8', 'replace')[:150]))
    except Exception as e:
        log("  ! память не сохранилась в репозиторий: {}".format(e))


def rig_id(url):
    key = (url or "").split("?")[0].rstrip("/").lower()
    return hashlib.sha1(key.encode("utf-8", "ignore")).hexdigest()[:16]


# ---------------------------------------------------------------- утилиты

def strip_html(text):
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style|nav|footer).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


_DEADLINE = [None]
# с какой страницы архива Highend3d заходить в этот раз
_archive_page = [1]
# с какой записи архива Animation Buffet начинать в этот раз
_buffet_index = [1]
# с какой записи архива Airtable начинать в этот раз
_airtable_index = [0]
# окно библиотеки Blendkit
_blenderkit_index = [0]
# страница списка BlendSwap
_blendswap_page = [1]
# ручная перепубликация: не ждать паузу и не выбирать по дорожкам
_redo = [False]
# ручной запуск «опубликовать сейчас»: не ждать паузу и не смотреть на ночь
_force = [False]


def start_clock():
    _DEADLINE[0] = time.time() + config.COLLECT_BUDGET_SEC


def reset_clock(seconds):
    """Новый лимит времени — например, отдельный на этап публикации.

    Бюджет сбора и бюджет публикации нельзя мешать: если публикация
    работает по остаткам от сбора, один тормозящий сайт съедает время,
    и потом ни у одного рига «не находится картинка», хотя дело
    вовсе не в картинках. На этом канал уже простаивал часами.
    """
    _DEADLINE[0] = time.time() + seconds


def out_of_time():
    """Пора закругляться со сбором и публиковать то, что уже есть."""
    return _DEADLINE[0] is not None and time.time() > _DEADLINE[0]


def get(url, tries=None, timeout=None, **kw):
    """Страница по адресу. Временные отказы не считаются приговором.

    Сайты вроде animationbuffet отвечают 429 («слишком часто»), а
    Airtable иногда просто не успевает отдать страницу. Раньше первый
    же такой ответ означал «источника нет», и бот оставался без
    кандидатов. Теперь на временный отказ он делает ещё пару попыток
    с паузой.
    """
    tries = int(tries or getattr(config, "HTTP_TRIES", 3))
    timeout = timeout or config.HTTP_TIMEOUT
    last = ""
    for attempt in range(1, tries + 1):
        if out_of_time():
            return None
        try:
            r = requests.get(url, headers={"User-Agent": UA},
                             timeout=timeout, **kw)
            if r.status_code == 200:
                return r.text
            last = "HTTP {}".format(r.status_code)
            # 429 — попросили подождать; 5xx — у сайта заминка
            if r.status_code != 429 and r.status_code < 500:
                break
        except Exception as e:
            last = str(e)[:90]
        if attempt < tries and not out_of_time():
            time.sleep(min(3 * attempt, 8))
    log("  ! {} -> {}".format(url[:70], last))
    return None


def meta(page, prop):
    for pattern in (
        r'<meta[^>]+(?:property|name)=["\']{}["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{}["\']',
    ):
        m = re.search(pattern.format(re.escape(prop)), page, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def smart_trim(text, max_sentences, hard_limit):
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out = ""
    for i, s in enumerate(parts):
        if i >= max_sentences:
            break
        cand = (out + " " + s).strip()
        if len(cand) > hard_limit:
            break
        out = cand
    if not out:
        cut = text[:hard_limit]
        pos = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        out = cut[:pos + 1] if pos > 60 else cut.rsplit(" ", 1)[0]
    return out.strip()


# ---------------------------------------------------------------- источники

def load_seed():
    try:
        with open(SEED_FILE, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        log("seed_rigs.yml не читается: {}".format(e))
        return []
    out = []
    for it in data.get("rigs") or []:
        if not it.get("url") or not it.get("name"):
            continue
        out.append({
            "url": it["url"],
            "name": it["name"],
            "author": it.get("author", ""),
            "software": it.get("software", ""),
            "free": bool(it.get("free", True)),
            "price": str(it.get("price", "") or ""),
            "license": it.get("license", ""),
            "size_mb": it.get("size_mb"),
            "thumb": it.get("thumb", ""),
            "rating": it.get("rating", ""),
            "description": it.get("ru") or it.get("description", ""),
            "ready": bool(it.get("ru")),   # текст уже по-русски, ИИ не нужен
            "tags": it.get("tags", ""),
            "source": "curated",
        })
    return out


BS = "https://studio.blender.org"


def fetch_blender_studio(limit):
    index = get(BS + "/characters/")
    if not index:
        return []
    paths, seen = [], set()
    for p in re.findall(r'href="(/characters/[a-z0-9\-]+/v\d+/?)"', index):
        if p not in seen:
            seen.add(p)
            paths.append(p)

    out = []
    for path in paths[:limit * 2]:
        if out_of_time():
            log("  ! бюджет времени исчерпан, беру что успел")
            break
        url = BS + path
        page = get(url)
        if not page:
            continue
        text = strip_html(page)
        size = None
        m = re.search(r"([\d.,]+)\s*(MB|GB)\b", text, re.I)
        if m:
            v = float(m.group(1).replace(",", ""))
            size = v * 1024 if m.group(2).upper() == "GB" else v
        out.append({
            "url": url,
            "name": meta(page, "og:title") or path.strip("/").split("/")[1].title(),
            "author": "Blender Studio",
            "software": "Blender",
            "free": True,
            "price": "",
            "license": "CC-BY 4.0",
            "size_mb": size,
            "thumb": meta(page, "og:image"),
            "rating": "",
            "description": meta(page, "og:description") or text[:1500],
            "ready": False,
            "tags": "#blender #free",
            "source": "blender-studio",
        })
        if len(out) >= limit:
            break
        time.sleep(0.4)
    return out


# ---------------------------------------------------------------------------
# Blendkit (бывший BlenderKit) — самая большая библиотека ассетов для
# Blender с открытым API. Ключ не нужен.
#
# Почему это главный источник Blender-ригов: у каждой записи есть честный
# признак rig=true, выставленный самим автором при загрузке, и отдельный
# флаг бесплатности. То есть не надо угадывать по названию, риг это или
# просто модель — база отвечает прямо. Риггованных персонажей 2165, из них
# 405 бесплатных.
#
# Ответ содержит сразу всё для поста: название, описание, автора, лицензию,
# теги и превью в нескольких размерах — ходить на страницу не нужно.
# ---------------------------------------------------------------------------

BK_API = "https://www.blenderkit.com/api/v1/search/"
BK_PAGE = "https://www.blenderkit.com/asset-gallery-detail/{}/"

# Мусорные теги: по ним видно, что это не персонаж, даже если база
# положила запись в раздел персонажей.
BK_SKIP_TAGS = ("weapon", "gun", "rifle", "pistol", "sword", "car",
                "vehicle", "truck", "building", "furniture", "chair")


def fetch_blenderkit(limit, start_index=0, free_only=False):
    """Окно риггованных персонажей из Blendkit, свежие сначала."""
    query = "asset_type:model+rig:true+category_subtree:character+order:-created"
    if free_only:
        query = query.replace("+order:", "+is_free:true+order:")

    per = max(1, min(int(limit), 40))
    page = start_index // per + 1
    try:
        r = requests.get(BK_API, params={"query": query, "page_size": per,
                                         "page": page},
                         headers={"User-Agent": UA},
                         timeout=max(config.HTTP_TIMEOUT, 25))
        if not r.ok:
            log("  ! blendkit: HTTP {}".format(r.status_code))
            return []
        results = (r.json() or {}).get("results") or []
    except Exception as e:
        log("  ! blendkit: {}".format(str(e)[:120]))
        return []

    out = []
    for a in results:
        name = (a.get("displayName") or a.get("name") or "").strip()
        base = a.get("assetBaseId") or ""
        if not name or not base:
            continue

        tags = [str(t).lower() for t in (a.get("tags") or [])]
        if any(t in BK_SKIP_TAGS for t in tags):
            continue

        free = bool(a.get("isFree"))
        desc = (a.get("description") or "").strip()
        if not desc:
            # Описания может не быть — тогда собираем его из того, что
            # база знает точно: это лучше, чем пустой пост.
            desc = "{} — риггованный персонаж для Blender.".format(name)
        if tags:
            desc += "\nTags: " + ", ".join(tags[:8])

        thumb = (a.get("thumbnailMiddleUrlNonsquared")
                 or a.get("thumbnailMiddleUrl")
                 or a.get("thumbnailLargeUrl") or "")

        author = ((a.get("author") or {}).get("fullName") or "").strip()

        lic = {"cc_zero": "CC0", "royalty_free": "Royalty Free",
               "cc_by": "CC-BY"}.get(a.get("license") or "", "")

        out.append({
            "url": BK_PAGE.format(base),
            "name": name,
            "author": author,
            "software": "Blender",
            "free": free,
            "price": "",
            "license": lic,
            "size_mb": None,
            "thumb": thumb,
            "rating": "",
            "description": desc[:1500],
            "ready": False,
            "tags": "#blender " + ("#free" if free else "#paid"),
            "source": "blendkit",
            "fresh": False,
        })
    return out


# ---------------------------------------------------------------------------
# BlendSwap — 3000 бесплатных риггованных .blend под лицензиями Creative
# Commons. Тег «rigged» там ставят сами авторы и ставят небрежно (попадаются
# записи с описанием «un-rigged»), поэтому бот дополнительно проверяет
# название и описание обычной проверкой на риг — той же, что для новостей.
# ---------------------------------------------------------------------------

BSW = "https://blendswap.com"
_BSW_CARD = re.compile(
    r'href="/blend/(\d+)"[\s\S]{0,400}?<img\s+alt="([^"]{1,120})"'
    r'[\s\S]{0,300}?src="(/blend_previews/[^"]+)"')


# BlendSwap стоит за Cloudflare и на голый User-Agent отвечает 403.
# Помогают обычные заголовки браузера: сайту важно, чтобы запрос выглядел
# как переход человека, а не как обращение скрипта.
BSW_HEADERS = {
    "User-Agent": UA,
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Upgrade-Insecure-Requests": "1",
    "Referer": BSW + "/",
}


def bsw_get(url):
    if out_of_time():
        return None
    try:
        r = requests.get(url, headers=BSW_HEADERS,
                         timeout=max(config.HTTP_TIMEOUT, 20))
        if r.status_code != 200:
            log("  ! blendswap -> HTTP {}".format(r.status_code))
            return None
        return r.text
    except Exception as e:
        log("  ! blendswap: {}".format(str(e)[:100]))
        return None


def fetch_blendswap(limit, start_page=1):
    """Риггованные персонажи с BlendSwap: страница списка + детали."""
    listing = bsw_get("{}/3d/rigged?sort=newest&page={}".format(BSW, start_page))
    if not listing:
        return []

    cards = _BSW_CARD.findall(listing)
    if not cards:
        log("  ! blendswap: разметка списка изменилась")
        return []

    out = []
    for blend_id, title, preview in cards:
        if len(out) >= limit or out_of_time():
            break
        title = html.unescape(title).strip()
        url = "{}/blend/{}".format(BSW, blend_id)

        page = bsw_get(url)
        if not page:
            continue
        text = strip_html(page)

        desc = ""
        m = re.search(r"Description\s+(.{20,1200}?)\s+Comments", text)
        if m:
            desc = m.group(1).strip()
        if not desc:
            desc = text[:600]

        # Тег «rigged» на сайте ненадёжен: проверяем сами.
        if not looks_like_rig(title + " " + desc):
            continue

        lic = ""
        m = re.search(r"\bCC[-\s]?(BY[-\s]?(?:SA|NC|ND)?|0|Zero)\b", page, re.I)
        if m:
            lic = "CC-" + m.group(1).upper().replace(" ", "-")

        author = ""
        m = re.search(r'href="/profile/\d+"[^>]*>([^<]{2,40})</a>', page)
        if m:
            author = html.unescape(m.group(1)).strip()

        out.append({
            "url": url,
            "name": title,
            "author": author,
            "software": "Blender",
            "free": True,                 # на BlendSwap всё бесплатно
            "price": "",
            "license": lic,
            "size_mb": None,
            "thumb": BSW + preview,
            "rating": "",
            "description": desc[:1500],
            "ready": False,
            "tags": "#blender #free",
            "source": "blendswap",
            "fresh": False,
        })
        time.sleep(0.3)
    return out


HE = "https://www.highend3d.com"


def fetch_highend3d(limit, pages, paid, sort="newest", tag=None, start_page=1):
    base = (HE + "/character-rigs/c/marketplace") if paid \
        else (HE + "/maya/character-rigs/c/downloads")
    links, seen = [], set()
    for page_no in range(start_page, start_page + pages):
        listing = get("{}?page={}&sort={}".format(base, page_no, sort))
        if not listing:
            break
        # Ссылки на сайте бывают и абсолютными, и относительными —
        # ловим оба вида, иначе можно молча собрать пустой список.
        for href in re.findall(r'href="([^"#?]+)"', listing):
            path = href
            if path.startswith("http"):
                m = re.match(r"https?://[^/]*highend3d\.com(/.*)", path)
                if not m:
                    continue
                path = m.group(1)
            elif not path.startswith("/"):
                continue
            if "/character-rigs/" not in path:
                continue
            if "/downloads/" not in path and "/marketplace" not in path:
                continue
            # сами страницы-листинги нам не нужны, только карточки ригов
            if path.rstrip("/").endswith(("/c", "/downloads", "/marketplace")):
                continue
            url = HE + path
            if url not in seen and url != base:
                seen.add(url)
                links.append(url)
        time.sleep(0.5)

    log("    highend3d: собрано ссылок {}".format(len(links)))

    # не перебираем всю страницу подряд: берём с запасом и останавливаемся
    out = []
    for url in links[:limit * 3]:
        if out_of_time():
            log("  ! бюджет времени исчерпан, беру что успел")
            break
        page = get(url)
        if not page:
            continue
        text = strip_html(page)
        name = re.sub(r"\s*(for Maya|\|.*)$", "", meta(page, "og:title") or "").strip()
        if not name:
            continue

        price = ""
        pm = re.search(r"\$\s?([\d,]+(?:\.\d{2})?)", text)
        if pm:
            price = "$" + pm.group(1)

        rating = ""
        dm = re.search(r"([\d,]{3,})\s+downloads?", text, re.I)
        if dm:
            rating = dm.group(1) + " скачиваний"
        sm = re.search(r"([0-5](?:\.\d)?)\s*(?:stars|/\s*5)", text, re.I)
        if sm:
            rating = (rating + " · " if rating else "") + sm.group(1) + "★"

        lic = ""
        lm = re.search(r"License\s*:?\s*([A-Za-z0-9 \-\.]{2,40})", text)
        if lm:
            lic = lm.group(1).strip()

        out.append({
            "url": url,
            "name": name,
            "author": "",
            "software": "Maya",
            "free": not paid and not price,
            "price": price,
            "license": lic,
            "size_mb": None,
            "thumb": meta(page, "og:image"),
            "rating": rating,
            "description": meta(page, "og:description") or text[:1500],
            "ready": False,
            "tags": "#maya " + ("#paid" if paid else "#free"),
            "source": tag or ("highend3d-paid" if paid else "highend3d-free"),
            "fresh": sort == "newest",
        })
        if len(out) >= limit:
            break
        time.sleep(0.4)
    return out


def _any_word(words, text):
    """Совпадение по границам слова: 'rig' не должен ловиться в 'right'."""
    pattern = r"(?<![\w-])(?:" + "|".join(words) + r")(?![\w-])"
    return re.search(pattern, text, re.I | re.U) is not None


def looks_like_rig(text):
    """Пускаем только то, что похоже на выложенный риг персонажа.

    Мало найти слово 'rig' — нужно ещё, чтобы речь шла о персонаже
    или о готовом ассете. Иначе в канал лезут статьи про профессию.
    """
    low = (text or "").lower()
    if any(sw in low for sw in config.RIG_STOPWORDS):
        return False
    if not _any_word(config.RIG_WORDS, low):
        return False
    return (_any_word(config.SUBJECT_WORDS, low)
            or _any_word(config.RELEASE_WORDS, low))


def fetch_news_feeds():
    """Новинки со всего интернета — через ленты профильных изданий.

    У самих сайтов с ригами ни API, ни RSS нет, зато издания пишут
    про каждый заметный релиз в тот же день.
    """
    import feedparser

    now = dt.datetime.now(dt.timezone.utc)
    max_age = config.NEWS_MAX_AGE_DAYS * 86400
    out = []

    for name, url in config.NEWS_FEEDS:
        raw = get(url)
        if not raw:
            continue
        try:
            feed = feedparser.parse(raw)
        except Exception as e:
            log("  ! лента {} не разобралась: {}".format(name, e))
            continue

        taken = 0
        for e in (feed.entries or [])[:config.NEWS_LIMIT]:
            title = strip_html(e.get("title", ""))
            summary = strip_html(e.get("summary", "") or e.get("description", ""))
            link = e.get("link") or ""
            if not title or not link:
                continue
            if not looks_like_rig(title + " " + summary):
                continue

            ts = None
            for field in ("published_parsed", "updated_parsed"):
                tm = e.get(field)
                if tm:
                    try:
                        ts = dt.datetime(*tm[:6], tzinfo=dt.timezone.utc)
                    except Exception:
                        pass
                    break
            if ts and (now - ts).total_seconds() > max_age:
                continue

            thumb = ""
            for key in ("media_content", "media_thumbnail"):
                for m in e.get(key, []) or []:
                    if m.get("url"):
                        thumb = m["url"]
                        break
                if thumb:
                    break
            if not thumb:
                body = summary + "".join(
                    c.get("value", "") for c in e.get("content", []) or [])
                m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', body)
                if m:
                    thumb = m.group(1)

            out.append({
                "url": link,
                "name": title,
                "author": "",
                "software": "",
                "free": None,          # по ленте не понять — скажем честно
                "price": "",
                "license": "",
                "size_mb": None,
                "thumb": thumb,
                "rating": "",
                "description": summary[:1500],
                "ready": False,
                "tags": "#новинка",
                "source": "news:" + name,
                "fresh": True,
            })
            taken += 1
        log("  {}: {} подходящих".format(name, taken))
    return out


ANIMA = "https://anima.to"


def fetch_anima_to(limit, pages, known):
    """anima.to — агрегатор ригов от самых разных авторов.

    Файлы у себя не хранит, только карточки со ссылками наружу,
    зато собирает и Maya, и Blender от десятков разных студий и
    одиночек. Лучший источник разнообразия из всех найденных.
    """
    links, seen = [], set()
    for page_no in range(1, pages + 1):
        url = "{}/rigs/?sort=recent&page={}".format(ANIMA, page_no)
        listing = get(url)
        if not listing:
            break
        for href in re.findall(r'href="(/rigs/\d+)"', listing):
            full = ANIMA + href
            if full not in seen:
                seen.add(full)
                links.append(full)
        time.sleep(0.4)

    if not links:
        log("  ! anima.to не отдал ни одной карточки")
        return []

    out = []
    for url in links:
        if url in known:
            continue
        if out_of_time():
            log("  ! бюджет времени исчерпан, беру что успел")
            break
        page = get(url)
        if not page:
            continue
        text = strip_html(page)
        name = re.sub(r"\s*\|.*$", "", meta(page, "og:title") or "").strip()
        if not name:
            continue

        low = text.lower()
        soft = []
        if "maya" in low:
            soft.append("Maya")
        if "blender" in low:
            soft.append("Blender")
        if "unreal" in low:
            soft.append("Unreal")

        price = ""
        pm = re.search(r"\$\s?([\d,]+(?:\.\d{2})?)", text)
        if pm:
            price = "$" + pm.group(1)
        free = ("free" in low or "бесплатн" in low) and not price

        tags = "#" + " #".join(s.lower() for s in soft) if soft else "#rig"
        tags += " #free" if free else " #paid"

        out.append({
            "url": url,
            "name": name,
            "author": "",
            "software": ", ".join(soft),
            "free": True if free else (False if price else None),
            "price": price,
            "license": "",
            "size_mb": None,
            "thumb": meta(page, "og:image"),
            "rating": "",
            "description": meta(page, "og:description") or text[:1200],
            "ready": False,
            "tags": tags,
            "source": "anima.to",
            "fresh": True,
        })
        if len(out) >= limit:
            break
        time.sleep(0.4)
    return out


def _softwares(text):
    low = (text or "").lower()
    out = []
    for name, key in (("Maya", "maya"), ("Blender", "blender"),
                      ("3ds Max", "3ds max"), ("Unreal", "unreal"),
                      ("Cinema 4D", "cinema 4d")):
        if key in low:
            out.append(name)
    return ", ".join(out)


def fetch_woo_store(label, base, limit, pages=2, category=None):
    """Магазин на WooCommerce — берём товары через открытый Store API.

    Он отдаёт название, ссылку, цену и картинку одним запросом,
    так что ни разбора HTML, ни похода на каждую страницу не нужно.
    """
    out = []
    for page in range(1, pages + 1):
        if out_of_time():
            break
        url = "{}/wp-json/wc/store/v1/products?per_page=100&page={}".format(
            base.rstrip("/"), page)
        if category:
            url += "&category=" + str(category)
        try:
            r = requests.get(url, headers={"User-Agent": UA},
                             timeout=config.HTTP_TIMEOUT)
            if not r.ok:
                log("  ! {}: HTTP {}".format(label, r.status_code))
                break
            items = r.json()
        except Exception as e:
            log("  ! {}: {}".format(label, str(e)[:100]))
            break
        if not items:
            break

        for it in items:
            name = strip_html(it.get("name") or "")
            link = it.get("permalink") or ""
            if not name or not link:
                continue
            desc = strip_html(it.get("short_description")
                              or it.get("description") or "")
            prices = it.get("prices") or {}
            raw = str(prices.get("price") or "")
            minor = int(prices.get("currency_minor_unit") or 2)
            symbol = prices.get("currency_prefix") or prices.get("currency_symbol") or "$"
            free = raw in ("", "0", "0" * len(raw))
            price = ""
            if not free and raw.isdigit():
                price = "{}{:.2f}".format(symbol, int(raw) / (10 ** minor))

            images = it.get("images") or []
            thumb = (images[0].get("src") if images else "") or ""
            soft = _softwares(name + " " + desc) or "Maya"

            out.append({
                "url": link,
                "name": name,
                "author": label.split("·")[0].strip(),
                "software": soft,
                "free": free,
                "price": price,
                "license": "",
                "size_mb": None,
                "thumb": thumb,
                "rating": "",
                "description": desc[:1500],
                "ready": False,
                "tags": ("#maya" if "Maya" in soft else "#rig")
                        + (" #free" if free else " #paid"),
                "source": label,
                "fresh": page == 1,
            })
            if len(out) >= limit:
                return out
        time.sleep(0.3)
    return out


BUFFET = "https://animationbuffet.blogspot.com"


def fetch_animation_buffet(limit, start_index=1):
    """Animation Buffet — каталог Maya-ригов, который ведут с 2008 года.

    Отдаёт JSON-ленту Blogger: 660 записей, в заголовке каждой прямо
    написано, бесплатный риг или платный.
    """
    url = ("{}/feeds/posts/default?alt=json&max-results=50&start-index={}"
           .format(BUFFET, start_index))
    try:
        r = requests.get(url, headers={"User-Agent": UA},
                         timeout=config.HTTP_TIMEOUT)
        if not r.ok:
            log("  ! animation-buffet: HTTP {}".format(r.status_code))
            return []
        feed = r.json().get("feed", {})
    except Exception as e:
        log("  ! animation-buffet: {}".format(str(e)[:100]))
        return []

    out = []
    for entry in feed.get("entry", []) or []:
        title = strip_html((entry.get("title") or {}).get("$t", ""))
        if not title or "review" in title.lower():
            continue          # это повтор-обзор того же рига
        link = ""
        for l in entry.get("link", []) or []:
            if l.get("rel") == "alternate":
                link = l.get("href", "")
                break
        if not link:
            continue

        raw = (entry.get("content") or {}).get("$t", "")
        desc = strip_html(raw)
        low = title.lower()
        free = "(free" in low or "free " in low
        paid = "(paid" in low
        soft = _softwares(title + " " + desc[:400]) or "Maya"

        thumb = ((entry.get("media$thumbnail") or {}).get("url") or "")
        if thumb:
            thumb = re.sub(r"/s\d+(-c)?/", "/s1600/", thumb)
        if not thumb:
            m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw)
            if m:
                thumb = m.group(1)

        name = re.sub(r"\s*\((free|paid)[^)]*\)\s*", " ", title, flags=re.I)
        name = re.sub(r"\s*-\s*(free|paid)\s+maya.*$", "", name, flags=re.I).strip()

        out.append({
            "url": link,
            "name": name or title,
            "author": "",
            "software": soft,
            "free": True if free else (False if paid else None),
            "price": "",
            "license": "",
            "size_mb": None,
            "thumb": thumb,
            "rating": "",
            "description": desc[:1500],
            "ready": False,
            "tags": "#maya " + ("#free" if free else "#paid" if paid else "#rig"),
            "source": "animation-buffet",
            "fresh": start_index <= 50,
        })
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Что уже лежит в канале.
#
# Память бота (posted.json) знает только про свои публикации и только по
# адресу страницы. Но один и тот же риг приходит из разных источников под
# разными адресами — из Airtable по ссылке на Gumroad, из Animation Buffet
# по ссылке на блог, — и для памяти это два разных рига. Поэтому сверяемся
# не с памятью, а с самим каналом: у публичного канала есть веб-версия
# t.me/s/<имя>, где видно каждое название и каждую ссылку.
# ---------------------------------------------------------------------------

# нормализованные названия и адреса всего, что уже вышло в канале
_channel = {"names": set(), "links": set()}
# разобранные на слова названия из канала — считаются один раз
_channel_words = {}


def channel_username():
    """Публичное имя канала. Для числового id веб-версии нет."""
    cid = (CHANNEL_ID or "").strip()
    if cid.startswith("@"):
        return cid[1:]
    m = re.match(r"https?://t\.me/([A-Za-z0-9_]+)", cid)
    if m:
        return m.group(1)
    return "" if cid.lstrip("-").isdigit() else cid


def norm_name(text):
    """«Spider-Gwen: Blender» и «spider gwen» — одно и то же название."""
    text = (text or "").lower()
    text = re.sub(r"\((free|paid)[^)]*\)", " ", text)
    text = re.sub(r"[-–—:|]\s*(maya|blender|free|paid|rig)\b", " ", text)
    text = re.sub(r"\b(rig|rigs|maya|blender|free|paid)\b", " ", text)
    text = re.sub(r"[^a-z0-9а-яё]+", " ", text)
    return " ".join(text.split())


# Слова, по которым названия НЕ различаются. Сюда входят инициалы и
# префиксы авторов («jd Juice Box» у одного каталога и «Juice box» у
# другого — это один и тот же риг), номера версий и общие слова.
_NOISE_WORDS = {
    "the", "and", "for", "with", "from", "new", "updated", "update",
    "version", "ver", "final", "model", "models", "character", "char",
    "characters", "asset", "pack", "download", "full", "cartoon",
    "персонаж", "модель", "версия", "новый",
}


def _is_noise(word):
    """Слово, из-за которого два названия не стоит считать разными."""
    if word in _NOISE_WORDS:
        return True
    # Номер ВЕРСИИ не различает риги: «Rain v2» — тот же Rain.
    if re.fullmatch(r"v\d+(?:[._]\d+)*|\d+[._]\d+(?:[._]\d+)*", word):
        return True
    # А голый номер различает: «Rig Set 14» и «Rig Set 1» — разные
    # наборы. Съесть у них номер — значит навсегда закрыть дорогу всей
    # серии после первого выпуска, поэтому цифры значимы независимо
    # от длины и проверку на короткое слово проходят мимо.
    if word.isdigit():
        return False
    return len(word) <= 2       # инициалы автора, hd, 3d


# Номер версии: «v2», «2.0», «1.5.3». Вырезается ДО общей чистки, иначе
# точка превратится в пробел и «2.0» распадётся на две значимые цифры.
_VERSION = re.compile(
    r"(?<![\w])v?\d+(?:[.,_]\d+)+(?![\w])|(?<![\w])v\d+(?![\w])", re.I)


def name_words(text):
    """Значимые слова названия — по ним сравниваем риги между собой."""
    text = _VERSION.sub(" ", text or "")
    return {w for w in norm_name(text).split() if not _is_noise(w)}


def same_rig(a, b):
    """Одно и то же ли это название, записанное по-разному.

    Каталоги подписывают один и тот же риг по-своему: «jd Juice Box» у
    одного и «Juice box» у другого. Точное сравнение такие пары
    пропускает, поэтому сравниваем наборы значимых слов.

    Вхождение одного набора в другой тоже считается совпадением, но
    только если меньший набор — не одно слово. Иначе «Rain and Snow»
    склеился бы с «Rain»: это разные риги, и потерять второй хуже, чем
    один раз пропустить повтор.
    """
    wa, wb = name_words(a), name_words(b)
    if not wa or not wb:
        return False
    if wa == wb:
        return True
    if wa < wb:
        return len(wa) >= 2
    if wb < wa:
        return len(wb) >= 2
    return False


def norm_link(url):
    """Адрес без схемы, www, хвостового слэша и параметров."""
    url = (url or "").strip().lower()
    url = re.sub(r"^https?://", "", url)
    url = re.sub(r"^www\.", "", url)
    url = url.split("?")[0].split("#")[0]
    return url.rstrip("/")


def _parse_channel_page(page):
    """Названия, ссылки и номера постов с одной страницы веб-версии."""
    names, links, ids = [], [], []
    for m in re.finditer(r'data-post="[A-Za-z0-9_]+/(\d+)"', page):
        ids.append(int(m.group(1)))
    for chunk in page.split('data-post="')[1:]:
        m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>([\s\S]*?)</div>',
                      chunk)
        if not m:
            continue
        inner = m.group(1)
        title = re.search(r"<b>([^<]*)</b>", inner)
        if title:
            names.append(html.unescape(title.group(1)))
        for href in re.findall(r'href="(https?://[^"]+)"', inner):
            if "t.me/" in href:
                continue
            links.append(html.unescape(href))
            break
    return names, links, ids


def load_channel(state):
    """Собрать всё, что уже вышло в канале, и запомнить в posted.json.

    Первый раз проходим по всей истории, дальше смотрим только свежую
    страницу — новые посты всегда в конце.
    """
    user = channel_username()
    if not user:
        log("  канал задан числовым id — сверку с историей пропускаю")
        return

    _channel["names"] = set(state.get("channel_names") or [])
    _channel["links"] = set(state.get("channel_links") or [])
    first_time = not (_channel["names"] or _channel["links"])
    pages = int(getattr(config, "CHANNEL_SCAN_PAGES", 40)) if first_time else 1

    url = "https://t.me/s/{}".format(user)
    before = None
    added = 0
    for _ in range(pages):
        page = get(url + ("?before={}".format(before) if before else ""))
        if not page:
            break
        names, links, ids = _parse_channel_page(page)
        if not ids:
            break
        for n in names:
            key = norm_name(n)
            if key and key not in _channel["names"]:
                _channel["names"].add(key)
                added += 1
        for l in links:
            key = norm_link(l)
            if key:
                _channel["links"].add(key)
        if not first_time:
            break
        before = min(ids)
        if before <= 1:
            break

    state["channel_names"] = sorted(_channel["names"])
    state["channel_links"] = sorted(_channel["links"])
    log("  в канале уже {} названий и {} ссылок{}".format(
        len(_channel["names"]), len(_channel["links"]),
        " (+{} новых)".format(added) if added else ""))


def already_in_channel(rig):
    """True — такой риг в канале уже был.

    Проверка идёт по трём признакам, потому что одного мало: один и тот
    же риг лежит в разных каталогах под разными адресами и подписан
    по-разному. Ссылка и точное название ловят очевидные повторы,
    сравнение по словам — те, что раньше проскакивали.
    """
    if norm_link(rig.get("url")) in _channel["links"]:
        return True

    name = rig.get("name") or ""
    key = norm_name(name)
    if key and key in _channel["names"]:
        return True

    words = name_words(name)
    if not words:
        return False
    for known in _channel["names"]:
        kw = _channel_words.get(known)
        if kw is None:
            kw = name_words(known)
            _channel_words[known] = kw
        if kw and (words == kw
                   or (words < kw and len(words) >= 2)
                   or (kw < words and len(kw) >= 2)):
            return True
    return False


def collect():
    start_clock()
    rigs = []

    for r in load_seed():
        r["fresh"] = False
        rigs.append(r)
    log("  курируемый список: {}".format(len(rigs)))

    # Airtable — главный источник: 1350 курируемых ригов, 1232 под Maya.
    air = getattr(config, "AIRTABLE", {}) or {}
    if air.get("enabled"):
        # При перепубликации нужен конкретный риг, а он может лежать в
        # любом месте базы — поэтому берём её целиком, а не окно архива.
        wide = _redo[0]
        got = airtable_source.fetch(
            air, get, log, UA, config.HTTP_TIMEOUT,
            20000 if wide else int(air.get("limit", 24)),
            start_index=0 if wide else _airtable_index[0],
            fresh_days=int(air.get("fresh_days", 45)))
        log("  airtable (с записи {}): {}".format(_airtable_index[0], len(got)))
        rigs += got

    rigs += fetch_news_feeds()

    if config.BLENDER_STUDIO.get("enabled"):
        got = fetch_blender_studio(config.BLENDER_STUDIO.get("limit", 6))
        for r in got:
            r["fresh"] = False
        log("  blender-studio: {}".format(len(got)))
        rigs += got

    # --- Blender: главные поставщики ригов под него ---
    bk = getattr(config, "BLENDERKIT", {}) or {}
    if bk.get("enabled"):
        got = fetch_blenderkit(int(bk.get("limit", 12)),
                               start_index=_blenderkit_index[0],
                               free_only=bool(bk.get("free_only")))
        log("  blendkit (с записи {}): {}".format(_blenderkit_index[0], len(got)))
        rigs += got

    bsw = getattr(config, "BLENDSWAP", {}) or {}
    if bsw.get("enabled"):
        got = fetch_blendswap(int(bsw.get("limit", 6)),
                              start_page=_blendswap_page[0])
        log("  blendswap (стр. {}): {}".format(_blendswap_page[0], len(got)))
        rigs += got

    if config.HIGHEND3D_FREE.get("enabled"):
        c = config.HIGHEND3D_FREE
        got = fetch_highend3d(c.get("limit", 8), c.get("pages", 2), paid=False,
                              sort=c.get("sort", "newest"))
        log("  highend3d-free: {}".format(len(got)))
        rigs += got

    if getattr(config, "HIGHEND3D_POPULAR", {}).get("enabled"):
        c = config.HIGHEND3D_POPULAR
        # Архив глубокий: 456 бесплатных Maya-ригов на 19 страницах.
        # Каждый запуск заходит с новой страницы, поэтому за сутки
        # бот обходит всю библиотеку, а не топчется на первой странице.
        start = _archive_page[0]
        got = fetch_highend3d(c.get("limit", 8), c.get("pages", 2), paid=False,
                              sort=c.get("sort", "downloads"),
                              tag="highend3d-popular", start_page=start)
        log("  highend3d-popular (стр. {}+): {}".format(start, len(got)))
        rigs += got

    # --- магазины на WooCommerce: отдают всё готовым JSON ---
    for block in getattr(config, "WOO_STORES", []) or []:
        if not block.get("enabled", True):
            continue
        got = fetch_woo_store(block["name"], block["url"],
                              int(block.get("limit", 12)),
                              pages=int(block.get("pages", 2)),
                              category=block.get("category"))
        log("  {}: {}".format(block["name"], len(got)))
        rigs += got

    buffet = getattr(config, "ANIMATION_BUFFET", {})
    if buffet.get("enabled"):
        # шагаем по архиву: каждый запуск смотрит новый кусок из 660 записей
        start = _buffet_index[0]
        got = fetch_animation_buffet(int(buffet.get("limit", 12)), start)
        log("  animation-buffet (с записи {}): {}".format(start, len(got)))
        rigs += got

    if getattr(config, "ANIMA_TO", {}).get("enabled"):
        c = config.ANIMA_TO
        got = fetch_anima_to(c.get("limit", 8), c.get("pages", 2), known=set())
        log("  anima.to: {}".format(len(got)))
        rigs += got

    if config.HIGHEND3D_PAID.get("enabled"):
        c = config.HIGHEND3D_PAID
        got = fetch_highend3d(c.get("limit", 4), c.get("pages", 1), paid=True,
                              sort=c.get("sort", "newest"))
        log("  highend3d-paid: {}".format(len(got)))
        rigs += got

    # Первая прополка — по адресу: один и тот же URL из двух источников.
    unique, seen = [], set()
    for r in rigs:
        rid = rig_id(r["url"])
        if rid in seen:
            continue
        seen.add(rid)
        r["id"] = rid
        unique.append(r)

    # Вторая — по названию. Каталоги держат один и тот же риг под разными
    # адресами, и без этой прополки обе копии доживают до публикации:
    # сверка с каналом идёт при наборе пула, а внутри пула они друг о
    # друге не знают.
    out, taken = [], []
    for r in unique:
        words = name_words(r.get("name"))
        twin = None
        if words:
            for kept, kw in taken:
                if words == kw or (words < kw and len(words) >= 2) \
                        or (kw < words and len(kw) >= 2):
                    twin = kept
                    break
        if twin is not None:
            log("    ↺ «{}» — это «{}» из {}, беру один".format(
                (r.get("name") or "")[:32], (twin.get("name") or "")[:32],
                twin.get("source")))
            continue
        if words:
            taken.append((r, words))
        out.append(r)
    return out


# ---------------------------------------------------------------- Gemini

GEMINI_URL = ("https://generativelanguage.googleapis.com/{ver}/models/"
              "{model}:generateContent")
_MODELS = []

PROMPT = """Ты редактор русскоязычного телеграм-канала о персонажных ригах \
для Maya и Blender. Читают аниматоры.

Напиши текст поста про этот риг.

Требования:
- {n} предложения максимум, не длиннее {lim} символов;
- скажи, что это за персонаж и чем риг полезен аниматору: лицевые контролы, \
IK/FK, пикер, слои анимации, требования к версии софта — но ТОЛЬКО то, что \
есть в данных ниже;
- НИЧЕГО НЕ ВЫДУМЫВАЙ. Пиши только то, что есть в данных;
- НИКОГДА не сообщай об отсутствии информации. Запрещены любые фразы вроде \
«других данных нет», «подробности не указаны», «в открытом доступе \
информации нет», «возможности рига не описаны». Читателю не нужен отчёт \
о том, чего мы не знаем;
- если про возможности рига в данных ничего нет, напиши одну короткую фразу \
о том, кто этот персонаж, и на этом закончи. А если и этого не известно — \
верни пустой ответ, вообще без текста. Пустой пост лучше пустой фразы;
- не пиши цену, лицензию и название софта — они уже есть в посте отдельной \
строкой;
- термины как принято в индустрии: риг, пикер, IK/FK, блендшейпы, скиннинг;
- нейтральный тон, без рекламы и восклицательных знаков, без обращений \
к читателю;
- в ответе только текст поста, без заголовка, разметки и хэштегов.

Данные о риге:
{facts}"""


# Фразы-пустышки об отсутствии информации. Их выдаёт и ИИ, и сайты-источники:
# «Другой технической информации о возможностях в открытом доступе нет.»
# В посте они бесполезны — лучше просто название рига.
_ABSENCE = re.compile(
    r"(нет|отсутств\w*|не\s+(указан\w*|приводит\w*|сообщ\w*|уточня\w*|"
    r"раскрыва\w*|публику\w*|предоставл\w*|описан\w*|найден\w*|"
    r"содержит\w*|даёт\w*|дает\w*)|неизвестн\w*|недоступн\w*)", re.I)

_INFO_WORD = re.compile(
    r"(информац\w*|данн\w*|сведен\w*|подробност\w*|детал\w*|описан\w*|"
    r"характеристик\w*|спецификац\w*|документац\w*|требован\w*|"
    r"возможност\w*|особенност\w*)", re.I)


# Фразы-тавтологии: «для персонажа X доступен новый риг». В канале о ригах
# это не информация, а строчка ради строчки — читателю хватает названия.
_EMPTY_LINE = re.compile(
    r"^(для\s+(персонажа|героя)\s+)?[^.]{0,45}?"
    r"(доступен|доступна|создан|создана|выпущен|выпущена|представлен|"
    r"представлена|появился|появилась|вышел|вышла)\s+"
    r"(новый|новая|бесплатный|бесплатная)?\s*(риг|модель)\s*[.!]?$", re.I)


def drop_no_info(text):
    """Выбросить предложения, которые сообщают, что информации нет.

    Отсекается только связка «слово про информацию + слово про её
    отсутствие» в одном предложении, поэтому нормальные фразы вроде
    «в комплект входит пикер» остаются нетронутыми.
    """
    text = (text or "").strip()
    if not text:
        return ""
    keep = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        clean = sentence.strip()
        if not clean:
            continue
        if _INFO_WORD.search(clean) and _ABSENCE.search(clean):
            continue
        if _EMPTY_LINE.match(clean):
            continue
        keep.append(clean)
    out = " ".join(keep).strip()
    # если после чистки осталась только оборванная связка — считаем пустым
    if len(out) < 25:
        return ""
    return out


def _safe(msg):
    text = str(msg)
    if GEMINI_KEY:
        text = text.replace(GEMINI_KEY, "***")
    return re.sub(r"key=[^&\s]+", "key=***", text)


def available_models():
    if _MODELS:
        return _MODELS
    for ver in ("v1beta", "v1"):
        try:
            r = requests.get(
                "https://generativelanguage.googleapis.com/{}/models".format(ver),
                params={"key": GEMINI_KEY, "pageSize": 200}, timeout=40)
            if not r.ok:
                log("  ! список моделей ({}): {}".format(ver, r.status_code))
                continue
            names = [(ver, m["name"].split("/")[-1])
                     for m in r.json().get("models", [])
                     if "generateContent" in (m.get("supportedGenerationMethods") or [])]
            if names:
                log("  доступно моделей: {} ({})".format(
                    len(names), ", ".join(n for _, n in names[:5])))
                _MODELS.extend(names)
                return _MODELS
        except Exception as e:
            log("  ! список моделей ({}): {}".format(ver, _safe(e)[:120]))
    return []


def model_queue():
    found = available_models()
    if not found:
        return [("v1beta", config.GEMINI_MODEL)] + \
               [("v1beta", m) for m in config.GEMINI_FALLBACK_MODELS]
    bad = ("tts", "image", "embedding", "live", "audio", "native", "vision",
           "thinking", "learnlm", "aqa")
    usable = [(v, n) for v, n in found if not any(b in n for b in bad)] or found

    def rank(item):
        _, name = item
        prefs = [config.GEMINI_MODEL] + list(config.GEMINI_FALLBACK_MODELS)
        alias = 1 if ("latest" in name or name.endswith("-preview")) else 0
        if name in prefs:
            return (0, alias, prefs.index(name))
        if "flash-lite" in name:
            return (1, alias, len(name))
        if "flash" in name:
            return (2, alias, len(name))
        if "gemma" in name:
            return (3, alias, len(name))
        if "pro" in name:
            return (4, alias, len(name))
        return (5, alias, len(name))

    return sorted(usable, key=rank)[:6]


# ---------------------------------------------------------------------------
# Проверка картинки глазами ИИ.
#
# Отличить рендер персонажа от фотографии живого человека по URL и размеру
# невозможно: на страницах авторов лежат селфи, фото со студий и с
# конференций, и по всем формальным признакам они выглядят как нормальные
# картинки. Поэтому последнее слово за моделью: она смотрит на само
# изображение и говорит, персонаж это или нет. Не прошло — картинка не идёт
# в канал, даже если больше взять неоткуда.
# ---------------------------------------------------------------------------

VISION_PROMPT = (
    "You screen images for a channel about 3D character rigs for Maya and "
    "Blender. Look at the image and answer with ONE word.\n"
    "Answer RIG if it shows a 3D character, creature or humanoid model: a "
    "render, a turntable, a rig sheet with controls, or a Maya/Blender "
    "viewport with such a model in it.\n"
    "Answer NO for anything else, in particular: photographs of real people, "
    "selfies, portraits, office or event photos, screenshots of websites or "
    "user interfaces without a 3D character, logos, banners, cover art, "
    "text-only images, charts, and photos of physical objects or costumes.\n"
    "If you are unsure, answer NO.\n"
    "The rig is called: {name}"
)

# вердикты по хэшу картинки, чтобы не спрашивать про одно и то же дважды
_VERDICTS = {}
# сколько проверок ИИ уже сделано за этот запуск
_CHECKS = [0]


def vision_models():
    """Модели, которые умеют смотреть картинки. Gemma не умеет."""
    found = available_models()
    names = [(v, n) for v, n in found if n.startswith("gemini")
             and not any(b in n for b in ("tts", "embedding", "live", "audio"))]
    if not names:
        return [("v1beta", config.GEMINI_MODEL)]

    def rank(item):
        _, name = item
        if "flash-lite" in name:
            return (0, len(name))
        if "flash" in name:
            return (1, len(name))
        if "pro" in name:
            return (2, len(name))
        return (3, len(name))

    return sorted(names, key=rank)[:3]


def _mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF":
        return "image/webp"
    return "image/jpeg"


def looks_like_rig_image(data, name, digest=""):
    """True — на картинке персонаж. False — нет. None — спросить не вышло."""
    if not GEMINI_KEY:
        return None
    if digest and digest in _VERDICTS:
        return _VERDICTS[digest]
    limit = int(getattr(config, "IMAGE_AI_CHECKS", 12))
    if _CHECKS[0] >= limit:
        return None
    if len(data) > 4_000_000:
        return None

    _CHECKS[0] += 1
    body = {
        "contents": [{"parts": [
            {"text": VISION_PROMPT.format(name=name or "unknown")},
            {"inline_data": {"mime_type": _mime(data),
                             "data": base64.b64encode(data).decode("ascii")}},
        ]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 8},
    }

    for ver, model in vision_models():
        try:
            r = requests.post(GEMINI_URL.format(ver=ver, model=model),
                              params={"key": GEMINI_KEY}, json=body, timeout=60)
        except Exception as e:
            log("    ! проверка картинки ({}): {}".format(model, _safe(e)[:80]))
            continue
        if not r.ok:
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            answer = "".join(p.get("text", "") for p in parts).strip().upper()
        except Exception:
            continue
        if not answer:
            continue
        verdict = answer.startswith("RIG")
        if digest:
            _VERDICTS[digest] = verdict
        return verdict
    return None


def ai_describe(rig):
    """Текст поста от ИИ. None — если ИИ недоступен."""
    if not GEMINI_KEY:
        return None
    facts = {k: v for k, v in (
        ("название", rig["name"]),
        ("автор", rig["author"]),
        ("софт", rig["software"]),
        ("бесплатный", rig["free"]),
        ("лицензия", rig["license"]),
        ("отзывы", rig["rating"]),
        ("описание с сайта", (rig["description"] or "")[:4000]),
    ) if v not in (None, "", [])}

    body = {
        "contents": [{"parts": [{"text": PROMPT.format(
            n=config.SUMMARY_SENTENCES, lim=config.SUMMARY_MAX_CHARS,
            facts=json.dumps(facts, ensure_ascii=False, indent=1))}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 700},
    }

    for ver, model in model_queue():
        r = None
        for pause in (6, 18):
            try:
                r = requests.post(GEMINI_URL.format(ver=ver, model=model),
                                  params={"key": GEMINI_KEY}, json=body, timeout=90)
            except Exception as e:
                log("  ! Gemini {}: {}".format(model, _safe(e)[:120]))
                r = None
                break
            if r.status_code not in (429, 500, 502, 503):
                break
            log("  ! {} перегружена ({}), жду {} c".format(model, r.status_code, pause))
            time.sleep(pause)

        if r is None:
            continue
        if r.status_code in (400, 403, 404):
            log("  ! модель {} недоступна ({}), беру следующую".format(
                model, r.status_code))
            continue
        if not r.ok:
            log("  ! {} ответила {}, беру следующую".format(model, r.status_code))
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = re.sub(r"\s+", " ", "".join(p.get("text", "") for p in parts))
            text = text.strip().strip('"')
        except Exception as e:
            log("  ! не разобрал ответ {}: {}".format(model, e))
            continue
        if len(text) < 40:
            continue
        text = smart_trim(text, config.SUMMARY_SENTENCES + 1,
                          config.SUMMARY_MAX_CHARS)
        text = drop_no_info(text)
        if not text:
            log("  ИИ нечего сказать по делу — пост выйдет без описания")
            return ""
        log("  текст написан ИИ ({}, {} симв.)".format(model, len(text)))
        return text
    return None


# ---------------------------------------------------------------- пост

def build_caption(rig, body):
    lines = ["<b>{}</b>".format(html.escape(rig["name"]))]
    if body:
        lines += ["", html.escape(body)]
    lines.append("")

    meta_parts = []
    if rig["software"]:
        meta_parts.append("🧩 {}".format(html.escape(rig["software"])))
    if rig["author"]:
        meta_parts.append("👤 {}".format(html.escape(rig["author"])))
    if rig["free"] is None:
        meta_parts.append("🔎 Условия — на странице автора")
    elif rig["free"]:
        meta_parts.append("💚 Бесплатно")
    else:
        # Конкретную сумму не пишем: цены на страницах гуляют (скидки,
        # бандлы, региональные), и бот дважды промахнулся. Только факт.
        meta_parts.append("💰 Платный")
    if rig["rating"]:
        meta_parts.append("⭐ {}".format(html.escape(rig["rating"])))
    if rig["license"]:
        meta_parts.append("📄 {}".format(html.escape(rig["license"])))
    if rig["size_mb"]:
        meta_parts.append("💾 {:.1f} МБ".format(float(rig["size_mb"])))
    lines += meta_parts

    label = "Купить" if rig["free"] is False else "Открыть"
    if rig["free"] is True:
        label = "Скачать"
    lines += ["", '🔗 <a href="{}">{} у автора</a>'.format(
        html.escape(rig["url"], quote=True), label)]

    seen, tags = set(), []
    for t in (rig["tags"] + " " + config.EXTRA_HASHTAGS).split():
        if t.lower() not in seen:
            seen.add(t.lower())
            tags.append(t)
    if tags:
        lines += ["", " ".join(tags)]
    return "\n".join(lines)


def tg(method, data=None, files=None):
    r = requests.post(TG_API.format(token=BOT_TOKEN, method=method),
                      data=data, files=files, timeout=60)
    try:
        payload = r.json()
    except Exception:
        raise RuntimeError("Telegram вернул не-JSON: {}".format(r.text[:200]))
    if not payload.get("ok"):
        raise RuntimeError("Telegram: {}".format(payload.get("description")))
    return payload["result"]


class NoImage(Exception):
    """Картинки для рига не нашлось — публиковать такой пост не будем."""


# мусорные картинки, которые часто лежат на страницах
_JUNK_IMG = re.compile(
    r"(logo|icon|favicon|avatar|sprite|banner|placeholder|blank|spacer|"
    r"pixel|button|badge|arrow|star|rating|social|facebook|twitter|"
    r"youtube|patreon|paypal|cart|search|"
    # оформление сайта, а не персонаж: шапки, обложки, заглушки
    r"header|footer|masthead|hero-|cover-|-cover|default|profile|"
    r"watermark|share-image|og-image|og_image|"
    # фотографии людей со страниц «о себе», блогов и мероприятий
    r"about-?us|about-?me|our-?team|team-?photo|staff|headshot|selfie|"
    r"portrait-of|photo-of-me|conference|meetup|event-)", re.I)

_IMG_EXT = re.compile(r"\.(jpe?g|png|webp)(\?|$)", re.I)


def _image_size(data):
    """Размеры картинки без сторонних библиотек. (0,0) — если не понял."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return w, h
        if data[:2] == b"\xff\xd8":  # JPEG
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(data[i + 5:i + 7], "big")
                    w = int.from_bytes(data[i + 7:i + 9], "big")
                    return w, h
                seg = int.from_bytes(data[i + 2:i + 4], "big")
                if seg <= 0:
                    break
                i += 2 + seg
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return 512, 512  # размеры webp не парсим, считаем годным
    except Exception:
        pass
    return 0, 0


def download_image(url, min_side=None):
    """Скачать и проверить картинку. None — если не годится."""
    if not url or not url.startswith("http"):
        return None
    min_side = min_side or getattr(config, "MIN_IMAGE_SIDE", 300)
    try:
        r = requests.get(url, headers={"User-Agent": UA},
                         timeout=config.HTTP_TIMEOUT)
        r.raise_for_status()
        data = r.content
    except Exception:
        return None

    if len(data) < 8000 or len(data) > 9_000_000:
        return None
    if not (data[:2] == b"\xff\xd8" or data[:8] == b"\x89PNG\r\n\x1a\n"
            or data[:4] == b"RIFF"):
        return None

    w, h = _image_size(data)
    if w and h and (w < min_side or h < min_side):
        return None

    name = os.path.basename(url.split("?")[0]) or "preview.jpg"
    if "." not in name:
        name += ".jpg"
    return (name, data)


def _name_words(name):
    """Значимые слова из названия рига — по ним узнаём «свою» картинку."""
    words = re.findall(r"[a-z0-9]{3,}", (name or "").lower())
    skip = {"rig", "rigs", "maya", "blender", "the", "and", "for", "free",
            "paid", "character", "pro", "new", "vol", "part"}
    return [w for w in words if w not in skip]


def images_from_page(url, name=""):
    """Все кандидаты в картинки со страницы рига, лучшие — первыми."""
    page = get(url)
    if not page:
        return []

    out, seen = [], set()
    words = _name_words(name)

    def mine(candidate):
        """В адресе есть имя персонажа — картинка точно про этот риг."""
        low = candidate.lower()
        return any(w in low for w in words)

    def add(candidate):
        if not candidate:
            return
        candidate = html.unescape(candidate.strip())
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        elif candidate.startswith("/"):
            m = re.match(r"(https?://[^/]+)", url)
            if not m:
                return
            candidate = m.group(1) + candidate
        if not candidate.startswith("http"):
            return
        if candidate in seen:
            return
        # Отсев по названию файла применяем только к чужим картинкам.
        # Иначе теряется главное: на lookrig.com превью персонажа лежат
        # как brooke_banner_art.png, и слово "banner" выбрасывало из
        # выдачи ровно те четыре картинки, ради которых мы пришли,
        # оставляя одни фотографии авторов.
        if not mine(candidate) and _JUNK_IMG.search(candidate):
            return
        seen.add(candidate)
        out.append(candidate)

    add(meta(page, "og:image"))
    add(meta(page, "twitter:image"))
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', page, re.I):
        src = m.group(1)
        if _IMG_EXT.search(src):
            add(src)

    # Картинка, в адресе которой встречается имя персонажа, почти наверняка
    # относится к этому ригу, а не к оформлению сайта. Такие — вперёд.
    if words:
        out.sort(key=lambda c: 0 if mine(c) else 1)
    return out[:12]


DDG = "https://duckduckgo.com"


def search_image(query):
    """Поиск картинки в интернете. Без ключей, через DuckDuckGo."""
    try:
        r = requests.post(DDG + "/", data={"q": query},
                          headers={"User-Agent": UA},
                          timeout=config.HTTP_TIMEOUT)
        m = re.search(r"vqd=[\"']?([\d-]+)[\"']?", r.text)
        if not m:
            log("    поиск картинки: не получил токен")
            return []
        vqd = m.group(1)
        r = requests.get(
            DDG + "/i.js",
            params={"l": "us-en", "o": "json", "q": query, "vqd": vqd,
                    "f": ",,,", "p": "1"},
            headers={"User-Agent": UA, "Referer": DDG + "/"},
            timeout=config.HTTP_TIMEOUT)
        if not r.ok:
            return []
        data = r.json()
    except Exception as e:
        log("    поиск картинки не удался: {}".format(str(e)[:100]))
        return []

    out = []
    for item in (data.get("results") or [])[:15]:
        src = item.get("image") or ""
        if src and not _JUNK_IMG.search(src):
            out.append(src)
    return out


def _img_hash(data):
    return hashlib.sha1(data).hexdigest()[:16]


def _short(url):
    """Короткая запись адреса для лога: хост и последний кусок пути."""
    try:
        parts = url.split("?")[0].split("/")
        return parts[2] + "/…/" + (parts[-1] or parts[-2])[:40]
    except Exception:
        return url[:60]


def find_image(rig, used_hashes=()):
    """Картинка персонажа для поста. Обязательная и обязательно своя.

    Проверка на повтор здесь не украшение, а суть: у сайтов есть общие
    шапки и обложки, и без неё два разных персонажа выходят в канал с
    одной и той же картинкой. Любая картинка, которая уже была в канале,
    считается чужой и отбрасывается — берём следующего кандидата.
    """
    tried = 0

    def take(got, where):
        """Принять кандидата, если такой картинки в канале ещё не было."""
        if not got:
            return None
        name, data = got
        digest = _img_hash(data)
        if digest in used_hashes:
            log("    ↺ эта картинка уже была в канале — беру другую")
            return None

        # Последнее слово за ИИ: он смотрит на саму картинку и решает,
        # персонаж на ней или живой человек с чужой фотографии.
        verdict = looks_like_rig_image(data, rig.get("name", ""), digest)
        if verdict is False:
            log("    ✖ на картинке не персонаж — беру другую")
            return None
        if verdict is None:
            log("    ? проверить картинку не вышло, беру как есть")

        rig["_img_hash"] = digest
        log("    картинка {}: {}".format(where, _short(rig.get("_img_src", ""))))
        return got

    # 1. превью, которое уже нашлось при сборе
    if rig.get("thumb"):
        rig["_img_src"] = rig["thumb"]
        got = take(download_image(rig.get("thumb")), "из превью источника")
        if got:
            return got

    # 2. любые подходящие картинки со страницы рига — там, куда ведёт ссылка
    for src in images_from_page(rig["url"], rig.get("name", "")):
        if out_of_time():
            break
        tried += 1
        rig["_img_src"] = src
        got = take(download_image(src), "со страницы рига")
        if got:
            return got
        if tried > 10:
            break

    # 3. поиск в интернете по имени персонажа
    if getattr(config, "IMAGE_WEB_SEARCH", True):
        soft = (rig.get("software") or "").split(",")[0].strip()
        query = " ".join(x for x in [rig.get("name"), soft, "character rig"] if x)
        for src in search_image(query)[:10]:
            if out_of_time():
                break
            rig["_img_src"] = src
            got = take(download_image(src), "найдена поиском")
            if got:
                return got

    return None


# ---------------------------------------------------------------------------
# Проверка цены по самой странице рига.
#
# Источники (особенно чужие базы вроде Airtable) нередко врут про цену:
# риг когда-то был бесплатным, или у автора есть бесплатная урезанная
# версия, а в базе стоит FREE. Поэтому перед публикацией бот сам открывает
# страницу и смотрит, что там на самом деле: цену в разметке магазина,
# суммы в тексте, кнопки «купить». Если понять не удаётся — честно пишет
# «условия на странице автора», а не гадает.
# ---------------------------------------------------------------------------

# прямые ссылки на файлы и файлообменники — это всегда бесплатная раздача
_FILE_HOSTS = ("drive.google.com", "docs.google.com", "dropbox.com",
               "mega.nz", "mediafire.com", "box.com", "wetransfer.com",
               "github.com", "gitlab.com", "1drv.ms", "onedrive.live.com")
_FILE_EXT = re.compile(r"\.(zip|rar|7z|ma|mb|blend|fbx|tar\.gz)(\?|$)", re.I)

# структурированная цена: Gumroad/OpenGraph и JSON-LD магазинов
_META_PRICE = (
    re.compile(r'<meta[^>]+property=["\'](?:product|og):price:amount["\'][^>]+'
               r'content=["\']([\d.,]+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([\d.,]+)["\'][^>]+'
               r'property=["\'](?:product|og):price:amount["\']', re.I),
)
_META_CURRENCY = re.compile(
    r'property=["\'](?:product|og):price:currency["\'][^>]+content=["\']([A-Z]{3})["\']'
    r'|content=["\']([A-Z]{3})["\'][^>]+property=["\'](?:product|og):price:currency["\']',
    re.I)
_JSONLD_PRICE = re.compile(r'"(?:price|lowPrice)"\s*:\s*"?(\d+(?:[.,]\d+)?)"?')
_JSONLD_CURRENCY = re.compile(r'"priceCurrency"\s*:\s*"([A-Z]{3})"')

# сигналы в обычном тексте страницы
_MONEY = re.compile(
    r"(?<![\w.])(?:\$|€|£|US\$|USD\s?|EUR\s?)\s?(\d{1,5}(?:[.,]\d{1,2})?)"
    r"(?:\s?(?:USD|EUR|GBP))?", re.I)
_FREE_STRONG = re.compile(
    r"\bfree\s+(?:download|rig|character\s+rig|to\s+(?:download|use))\b"
    r"|\bdownload\s+(?:it\s+)?for\s+free\b|100\s?%\s?free"
    r"|\$\s?0\s?\+|\bname\s+a\s+fair\s+price\b|\bpay\s+what\s+you\s+want\b"
    r"|\bбесплатн"
    # ценник-ярлык «FREE» заглавными рядом с кнопкой скачивания
    r"|(?<![A-Za-z])FREE(?![A-Za-z])", re.I)
# Сумма рядом с такими словами — не цена рига, а подписка на сайт,
# членство, тариф, курс. Такие суммы не считаем.
_NOT_RIG_PRICE = re.compile(
    r"/\s?(?:mo|month|yr|year)\b|\bper\s+(?:month|year)\b|\bmonthly\b|\byearly\b"
    r"|\bsubscri|\bmembership\b|\bplan\b|\btier\b|\bpatreon\b"
    r"|\bcourse\b|\bmentorship\b|\bdonat|\btip\b|\bcoffee\b|\bshipping\b",
    re.I)
_PAID_STRONG = re.compile(
    r"\badd\s+to\s+cart\b|\bbuy\s+now\b|\bpurchase\b|\bcheckout\b|\bkaufen\b",
    re.I)
_PAID_HOSTS = ("store.steampowered.com", "unrealengine.com/marketplace",
               "fab.com")

_CUR = {"USD": "$", "EUR": "€", "GBP": "£"}


def _fmt_price(amount, cur):
    try:
        val = float(str(amount).replace(",", "."))
    except ValueError:
        return ""
    txt = ("{:.0f}" if val == int(val) else "{:.2f}").format(val)
    sym = _CUR.get((cur or "USD").upper(), "")
    return (sym + txt) if sym else "{} {}".format(txt, cur)


PRICE_PROMPT = (
    "Ниже выдержки со страницы, где раздают или продают риг персонажа для "
    "Maya/Blender. Ответь ОДНИМ словом: FREE — если сам риг можно скачать "
    "бесплатно (в том числе pay-what-you-want от $0); PAID — если за риг "
    "надо платить; UNKNOWN — если по тексту не понять.\n"
    "Важно: цены подписок, тарифов, членства, курсов и менторства самого "
    "сайта — это НЕ цена рига, их не учитывай.\n\n{text}"
)


def _ask_price_ai(text):
    if not GEMINI_KEY or not text:
        return None
    body = {"contents": [{"parts": [{"text": PRICE_PROMPT.format(text=text[:3500])}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 5}}
    for ver, model in model_queue()[:3]:
        try:
            r = requests.post(GEMINI_URL.format(ver=ver, model=model),
                              params={"key": GEMINI_KEY}, json=body, timeout=40)
            if not r.ok:
                continue
            ans = "".join(p.get("text", "") for p in
                          r.json()["candidates"][0]["content"]["parts"]).upper()
        except Exception:
            continue
        if "FREE" in ans:
            return True
        if "PAID" in ans:
            return False
        if "UNKNOWN" in ans:
            return None
    return None


# Источники, которые сообщают цену честным полем в своём API, а не
# намёками в тексте. Их слову верим и страницу не перепроверяем: скрести
# JS-страницу и получить «непонятно» — значит потерять точный ответ.
TRUSTED_PRICE = ("blendkit", "blender-studio", "blendswap", "curated",
                 "animprops", "getrigs")


def check_price(rig):
    """Уточнить free/price по странице рига. Меняет rig на месте."""
    url = rig.get("url") or ""
    low = url.lower()
    before = rig.get("free")

    if rig.get("source") in TRUSTED_PRICE and before is not None:
        return

    def settle(free, price="", how=""):
        if free != before or (price and price != rig.get("price")):
            log("  цена по странице: {} ({})".format(
                "бесплатно" if free else ("платный " + price if free is False
                                          else "непонятно"), how))
        rig["free"] = free
        if free is False and price:
            rig["price"] = price
        if free is not False:
            rig["price"] = ""
        tags = [t for t in (rig.get("tags") or "").split()
                if t.lower() not in ("#free", "#paid")]
        if free is True:
            tags.append("#free")
        elif free is False:
            tags.append("#paid")
        rig["tags"] = " ".join(tags)

    if any(h in low for h in _FILE_HOSTS) or _FILE_EXT.search(low):
        return settle(True, how="прямая ссылка на файл")
    if any(h in low for h in _PAID_HOSTS):
        return settle(False, rig.get("price") or "", how="магазин")

    page = None
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20,
                         allow_redirects=True)
        if r.ok:
            page = r.text
            if any(h in r.url.lower() for h in _PAID_HOSTS):
                return settle(False, rig.get("price") or "", how="магазин")
    except Exception as e:
        log("  ! страница рига не открылась: {}".format(str(e)[:80]))
    if not page:
        # Проверить не вышло. Своим источникам верим, чужим базам — нет.
        if rig.get("source") in ("airtable", "buffet", "animation-buffet"):
            return settle(None, how="страница недоступна")
        return

    # 1. цена в разметке магазина — самый надёжный признак
    amount = None
    for rx in _META_PRICE:
        m = rx.search(page)
        if m:
            amount = m.group(1)
            break
    cur = ""
    m = _META_CURRENCY.search(page)
    if m:
        cur = m.group(1) or m.group(2) or ""
    if amount is None:
        vals = []
        for f in _JSONLD_PRICE.findall(page):
            try:
                vals.append(float(f.replace(",", ".")))
            except ValueError:
                pass
        if vals:
            amount = str(min(vals))
            m = _JSONLD_CURRENCY.search(page)
            cur = m.group(1) if m else cur
    if amount is not None:
        try:
            val = float(str(amount).replace(",", "."))
        except ValueError:
            val = None
        if val is not None:
            if val <= 0:
                return settle(True, how="в разметке цена 0")
            return settle(False, _fmt_price(val, cur), how="цена в разметке")

    # 2. текст страницы
    text = strip_html(page)
    money = []
    for m in _MONEY.finditer(text):
        if float(m.group(1).replace(",", ".")) <= 0:
            continue
        around = text[max(0, m.start() - 60):m.end() + 60]
        if _NOT_RIG_PRICE.search(around):
            continue            # подписка на сайт, а не цена рига
        money.append(m)
    free_hit = _FREE_STRONG.search(text)
    paid_hit = _PAID_STRONG.search(text)

    if money and not free_hit:
        return settle(False, money[0].group(0).strip(), how="сумма в тексте")
    if free_hit and not money and not paid_hit:
        return settle(True, how="в тексте: {}".format(free_hit.group(0)))

    # 3. противоречивые или пустые сигналы — спрашиваем модель.
    # Даём ей не начало страницы (там обычно шапка и меню), а куски вокруг
    # названия рига и вокруг всех упоминаний денег и «free».
    windows, seen = [], set()
    name = (rig.get("name") or "").strip()
    spots = [m.start() for m in _MONEY.finditer(text)]
    spots += [m.start() for m in _FREE_STRONG.finditer(text)]
    spots += [m.start() for m in _PAID_STRONG.finditer(text)]
    if name:
        spots += [m.start() for m in re.finditer(re.escape(name[:40]), text, re.I)]
    for pos in sorted(spots)[:12]:
        key = pos // 300
        if key in seen:
            continue
        seen.add(key)
        windows.append(text[max(0, pos - 250):pos + 250])
    excerpt = "\n...\n".join(windows) if windows else text[:3500]
    verdict = _ask_price_ai(excerpt)
    if verdict is True:
        return settle(True, how="по мнению ИИ")
    if verdict is False:
        return settle(False, "", how="по мнению ИИ")
    settle(None, how="не удалось определить")


def publish(rig, used_hashes=()):
    check_price(rig)
    if rig.get("ready"):
        body = rig["description"]
    else:
        body = ai_describe(rig)
        # "" — ИИ ответил, но говорить нечего; None — ИИ вообще не сработал
        if body is None:
            body = smart_trim(rig["description"], config.SUMMARY_SENTENCES,
                              config.SUMMARY_MAX_CHARS)
            if body:
                log("  ИИ не сработал — беру описание с сайта как есть")
    body = drop_no_info(body)

    # Картинка обязательна, и обязательно новая: пост без изображения
    # персонажа не публикуем, повтор чужой картинки — тоже.
    photo = find_image(rig, used_hashes)
    if not photo:
        raise NoImage(rig["name"])

    caption = build_caption(rig, body)
    if len(caption) > 1024:
        caption = caption[:1020].rsplit("\n", 1)[0]

    tg("sendPhoto", data={"chat_id": CHANNEL_ID, "caption": caption,
                          "parse_mode": "HTML"}, files={"photo": photo})
    return "с картинкой"


# ---------------------------------------------------------------- главное

def is_maya(rig):
    text = " ".join([
        rig.get("software") or "", rig.get("name") or "",
        (rig.get("description") or "")[:300],
    ]).lower()
    return "maya" in text


def is_blender(rig):
    text = " ".join([
        rig.get("software") or "", rig.get("name") or "",
        (rig.get("description") or "")[:300],
    ]).lower()
    return "blender" in text and "maya" not in text


def pick(pool, recent_sources, want_archive, want_maya=True):
    """Следующий риг — по трём предпочтениям сразу.

    Порядок важности: софт (Maya чаще, чем Blender), затем дорожка
    (новинка или архив), затем источник, который давно не мелькал.
    Ни одно из предпочтений не жёсткое: если подходящего нет,
    берём лучшее из того, что есть, а не встаём колом.
    """
    if not pool:
        return None
    if _redo[0]:
        return pool[0]

    def score(item):
        idx, rig = item
        soft_ok = is_maya(rig) if want_maya else is_blender(rig)
        lane_ok = bool(rig.get("fresh")) != want_archive
        fresh_source = rig.get("source") not in recent_sources
        # меньше — лучше
        return (0 if soft_ok else 1,
                0 if lane_ok else 1,
                0 if fresh_source else 1,
                idx)

    return min(enumerate(pool), key=score)[1]


def main():
    if not BOT_TOKEN or not CHANNEL_ID:
        log("ОШИБКА: не заданы BOT_TOKEN и/или CHANNEL_ID")
        sys.exit(1)

    me = tg("getMe")
    log("Бот @{} на связи".format(me.get("username")))
    if not GEMINI_KEY:
        log("GEMINI_API_KEY не задан — тексты пойдут как есть с сайтов")

    state = load_state()
    known = set(state["posted"])
    log("В памяти {} опубликованных ригов".format(len(known)))

    advance_windows(state)

    if os.environ.get("FORCE", "").lower() in ("1", "true", "yes"):
        _force[0] = True
        log("Ручной запуск: публикую сейчас, паузу и ночь не смотрю.")

    # Ручная перепубликация: имена ригов через запятую в REDO.
    # Нужна, когда пост вышел с негодной картинкой и его надо переделать.
    redo = [w.strip().lower() for w in os.environ.get("REDO", "").split(",")
            if w.strip()]
    if redo:
        _redo[0] = True
        log("REDO: ищу по всей базе — {}".format(", ".join(redo)))

    log("Смотрю, что уже вышло в канале...")
    load_channel(state)

    log("Собираю риги...")
    rigs = collect()
    # сбор закончен — у публикации свой запас времени, чужой она не наследует
    reset_clock(int(getattr(config, "PUBLISH_BUDGET_SEC", 200)))
    if redo:
        picked = [r for r in rigs
                  if any(w in (r.get("name") or "").lower() for w in redo)]
        if not picked:
            log("REDO: ни один риг не подошёл под {}".format(", ".join(redo)))
            return
        for r in picked:
            while r["id"] in state["posted"]:
                state["posted"].remove(r["id"])
        log("REDO: переопубликую {}".format(
            ", ".join(r["name"] for r in picked)))
        posted = publish_loop(state, picked)
        save_state(state)
        log("Готово. Переопубликовано: {}".format(posted))
        return

    fresh = [r for r in rigs if r["id"] not in known]

    # Главная проверка на повтор — по самому каналу, а не по памяти бота:
    # один и тот же риг приходит из разных источников под разными
    # адресами, и по id памяти они выглядят как два разных рига.
    before = len(fresh)
    fresh = [r for r in fresh if not already_in_channel(r)]
    if before != len(fresh):
        log("Уже были в канале, пропускаю: {}".format(before - len(fresh)))

    if config.REQUIRE_DESCRIPTION:
        fresh = [r for r in fresh if (r["description"] or "").strip()]
    log("Найдено: {}, из них новых: {}".format(len(rigs), len(fresh)))

    if not fresh:
        # Окно архива целиком уже опубликовано — не сдаёмся, а едем
        # дальше по базе, пока не найдём неопубликованные риги.
        log("В этом окне всё уже было — двигаю архив дальше.")
        fresh = refill_pool(state)
        if not fresh:
            log("Новых ригов нет. Готово.")
            return

    if os.environ.get("CATCH_UP", "").lower() in ("1", "true", "yes"):
        for r in fresh:
            state["posted"].append(r["id"])
        save_state(state)
        log("Режим догона: {} помечено виденными, ничего не опубликовано.".format(
            len(fresh)))
        return

    posted = publish_loop(state, fresh)
    log("Готово. Опубликовано за этот запуск: {}".format(posted))


def publish_one(state, pool):
    """Опубликовать один риг из пула. True — получилось."""
    if not pool:
        return False
    every = getattr(config, "ARCHIVE_EVERY", 2)
    counter = int(state.get("counter", 0))
    want_archive = bool(every) and (counter % every == every - 1)

    # Maya чаще Blender: из каждых MAYA_SHARE постов один отдаём Blender.
    share = max(1, getattr(config, "MAYA_SHARE", 4))
    want_maya = (counter % share) != (share - 1)

    # Если у рига не находится картинка, он не публикуется — берём
    # следующего кандидата, а не оставляем канал без поста.
    for _ in range(getattr(config, "IMAGE_RETRY_CANDIDATES", 5)):
        rig = pick(pool, state["sources"], want_archive, want_maya)
        if rig is None:
            return False
        pool.remove(rig)
        try:
            return _do_publish(state, rig, counter)
        except NoImage as e:
            # Картинка не нашлась. Раньше риг тут же записывался в
            # опубликованные и терялся навсегда — а причина чаще всего
            # временная: сайт ответил 429, Airtable отвалился по
            # таймауту, поиск картинок не отозвался. За один такой день
            # канал молчал, а десяток ригов сгорел впустую.
            #
            # Теперь промах только засчитывается. Риг выбывает лишь
            # после NO_IMAGE_STRIKES неудач в разных запусках — значит,
            # картинки у него действительно нет.
            strikes = state.setdefault("no_image", {})
            n = int(strikes.get(rig["id"], 0)) + 1
            strikes[rig["id"]] = n
            limit = int(getattr(config, "NO_IMAGE_STRIKES", 3))
            if n >= limit:
                log("  ⤼ «{}»: картинки нет {} раз подряд — больше не "
                    "предлагаю".format(str(e)[:40], n))
                state["posted"].append(rig["id"])
                strikes.pop(rig["id"], None)
            else:
                log("  ⤼ «{}»: картинка не нашлась ({}/{}), вернусь к нему "
                    "позже".format(str(e)[:40], n, limit))
            save_state(state)
            if out_of_time():
                return False
    return False


def _do_publish(state, rig, counter):
    try:
        used = set(state.get("image_hashes") or ())
        how = publish(rig, used)
        log("  ✔ опубликовано {} [{}]: {}".format(
            how, "новинка" if rig.get("fresh") else "архив", rig["name"][:55]))
        state["counter"] = counter + 1
        state["posted"].append(rig["id"])
        state["sources"].append(rig["source"])
        # сразу заносим риг в список «уже в канале»: веб-версия обновится
        # не мгновенно, а следующий запуск может начаться раньше
        key = norm_name(rig.get("name"))
        if key:
            _channel["names"].add(key)
            state["channel_names"] = sorted(_channel["names"])
        link = norm_link(rig.get("url"))
        if link:
            _channel["links"].add(link)
            state["channel_links"] = sorted(_channel["links"])

        # запоминаем картинку, чтобы она больше никогда не повторилась
        digest = rig.get("_img_hash")
        if digest:
            hashes = state.setdefault("image_hashes", [])
            hashes.append(digest)
            del hashes[:-500]
        save_state(state)
        return True
    except NoImage:
        raise           # обрабатывается выше: берём следующего кандидата
    except Exception as e:
        log("  ✖ не опубликовал «{}»: {}".format(rig["name"][:40], e))
        state["posted"].append(rig["id"])
        save_state(state)
        return False


def local_now():
    """Текущее время в часовом поясе канала."""
    off = float(getattr(config, "UTC_OFFSET_HOURS", 5))
    return dt.datetime.utcfromtimestamp(time.time() + off * 3600)


def quiet_now():
    """Ночь: постов не будет, чтобы не будить подписчиков."""
    start, end = getattr(config, "ACTIVE_HOURS", (8, 23))
    hour = local_now().hour
    return not (start <= hour < end)


def advance_windows(state):
    """Сдвинуть окна архивов на следующий кусок.

    Вызывать ОБЯЗАТЕЛЬНО перед каждым сбором, а не один раз за запуск.
    Иначе повторный сбор внутри длинного запуска приносит те же самые
    записи, они все уже опубликованы, пул выходит пустым — и канал
    молчит до конца запуска, хотя в базе лежат ещё сотни ригов.
    """
    depth = int(getattr(config, "ARCHIVE_MAX_PAGE", 19))
    step = int(config.HIGHEND3D_POPULAR.get("pages", 2))
    _archive_page[0] = (int(state.get("archive_page", 0)) % max(1, depth)) + 1
    state["archive_page"] = int(state.get("archive_page", 0)) + step

    total = int(getattr(config, "BUFFET_TOTAL", 660))
    _buffet_index[0] = (int(state.get("buffet_index", 0)) % max(1, total)) + 1
    state["buffet_index"] = int(state.get("buffet_index", 0)) + 50

    air = getattr(config, "AIRTABLE", {}) or {}
    air_step = int(air.get("limit", 24))
    _airtable_index[0] = int(state.get("airtable_index", 0))
    state["airtable_index"] = _airtable_index[0] + air_step

    # Blendkit: 2165 риггованных персонажей, окно едет по библиотеке.
    bk = getattr(config, "BLENDERKIT", {}) or {}
    bk_step = int(bk.get("limit", 12))
    bk_total = int(bk.get("total", 2100))
    _blenderkit_index[0] = int(state.get("blenderkit_index", 0)) % max(1, bk_total)
    state["blenderkit_index"] = int(state.get("blenderkit_index", 0)) + bk_step

    # BlendSwap: 3000 записей по 24 на страницу — это 125 страниц.
    bsw = getattr(config, "BLENDSWAP", {}) or {}
    bsw_depth = int(bsw.get("max_page", 40))
    _blendswap_page[0] = (int(state.get("blendswap_page", 0)) % max(1, bsw_depth)) + 1
    state["blendswap_page"] = int(state.get("blendswap_page", 0)) + 1


def refill_pool(state, tries=None):
    """Набрать пул свежих ригов, двигая окна архивов, пока не наберётся.

    Если очередное окно целиком состоит из уже опубликованного, ждать
    два часа до следующей попытки бессмысленно — просто едем дальше по
    архиву. В базе Airtable больше тысячи ригов, свободные найдутся.
    """
    tries = tries or int(getattr(config, "REFILL_TRIES", 10))
    for attempt in range(1, tries + 1):
        advance_windows(state)
        load_channel(state)
        known = set(state["posted"])
        pool = [r for r in collect() if r["id"] not in known]
        pool = [r for r in pool if not already_in_channel(r)]
        if config.REQUIRE_DESCRIPTION:
            pool = [r for r in pool if (r["description"] or "").strip()]
        save_state(state)
        if pool:
            if attempt > 1:
                log("  пул набрался с {}-й попытки".format(attempt))
            return pool
        log("  окно целиком уже опубликовано, двигаю архив дальше "
            "({}/{})".format(attempt, tries))
    return []


def publish_loop(state, pool):
    """Публикуем с шагом POST_EVERY_MINUTES, пока не выйдет LOOP_MINUTES.

    Шаг держим сами: на расписание GitHub полагаться нельзя, оно
    пропускает короткие интервалы. Отсчёт идёт от времени последнего
    поста и хранится в posted.json, поэтому ритм не сбивается на
    границе запусков и восстанавливается после пропусков.
    """
    step = getattr(config, "POST_EVERY_MINUTES", 20) * 60
    window = getattr(config, "LOOP_MINUTES", 0) * 60
    limit = config.MAX_POSTS_PER_RUN
    if getattr(config, "LOOP_MINUTES", 0) > 0:
        limit = int(getattr(config, "MAX_POSTS_PER_LOOP", 6))
    started = time.time()
    posted = 0
    idle = 0          # сколько кругов подряд не удалось ничего опубликовать
    last = float(state.get("last_post_ts", 0) or 0)

    # Короткий режим (LOOP_MINUTES = 0) — основной и единственный
    # рабочий: опубликовать что положено и сразу выйти. Запуск живёт
    # минуты, а не часы. Длинный режим ниже оставлен только для ручных
    # опытов и в бою не включается: именно за долгие спящие запуски
    # GitHub навсегда отключил репозиторий бота вакансий.
    if _redo[0]:
        limit = max(limit, len(pool))

    if window <= 0:
        if not (_redo[0] or _force[0]) and quiet_now():
            log("{}:{:02d} по местному — ночь, постов не будет."
                .format(local_now().hour, local_now().minute))
            return 0
        gap = getattr(config, "MIN_GAP_MINUTES", 15) * 60
        since = time.time() - last
        if last and not (_redo[0] or _force[0]) and since < gap:
            log("С прошлого поста прошло {} мин из {} — рано, выхожу."
                .format(int(since // 60), int(gap // 60)))
            return 0
        # Догон пропущенных слотов.
        #
        # GitHub заводит задание когда придётся — от часа до восьми, —
        # поэтому ровного шага в два часа одним расписанием не выдержать.
        # Вместо того чтобы держать запуск живым полдня (именно за это
        # GitHub отключил репозиторий бота вакансий), считаем, сколько
        # двухчасовых слотов прошло с прошлого поста, и выпускаем столько
        # же постов подряд с короткой паузой. Суточный объём держится,
        # а запуск укладывается в четверть часа.
        if last and not (_redo[0] or _force[0]):
            due = max(1, int(since // step))
            if due < limit:
                limit = due
            log("С прошлого поста {} мин — слотов к выпуску: {}"
                .format(int(since // 60), limit))
        gap_sec = int(getattr(config, "POST_GAP_SECONDS", 240))
        for n in range(limit):
            if not pool:
                break
            if n:
                log("  пауза {} с до следующего поста".format(gap_sec))
                time.sleep(gap_sec)
                reset_clock(int(getattr(config, "PUBLISH_BUDGET_SEC", 240)))
            if not publish_one(state, pool):
                break
            posted += 1
            state["last_post_ts"] = time.time()
            save_state(state)
        return posted

    # Длинный режим (LOOP_MINUTES > 0): шаг держим внутри одного запуска.
    #
    # Так сделано потому, что на расписание GitHub полагаться нельзя: он
    # запускает задание когда придётся, от часа до десяти часов. Пока
    # задание живёт, паузу между постами отсчитывает сам бот обычным
    # sleep — а это ровно два часа, без сюрпризов.
    while True:
        if time.time() - started > window:
            log("Окно запуска кончилось, дальше — в следующем.")
            break

        # Ночь: не спим до утра одним куском, а ждём короткими шагами,
        # чтобы не проспать конец окна и вовремя отдать очередь.
        if quiet_now():
            log("{:02d}:{:02d} по местному — ночь, жду утра."
                .format(local_now().hour, local_now().minute))
            time.sleep(30)
            continue

        wait = step - (time.time() - last)
        if wait > 0:
            if (time.time() - started) + wait > window:
                log("Окно запуска кончается, следующий пост — в новом запуске "
                    "(через {} мин {} с).".format(int(wait) // 60, int(wait) % 60))
                break
            # Спим ТОЛЬКО короткими кусками. Длинный sleep нельзя:
            # из него процесс не выходит по сигналу отмены, и снятый
            # запуск живёт ещё десятки минут, держа очередь. На этом
            # канал один раз уже простоял полдня.
            if int(wait) % 300 < 30:
                log("Следующий пост через {} мин {} с".format(
                    int(wait) // 60, int(wait) % 60))
            time.sleep(min(wait, 30))
            continue

        if not pool:
            log("Пул пуст, добираю источники...")
            pool = refill_pool(state)
            reset_clock(int(getattr(config, "PUBLISH_BUDGET_SEC", 240)))
            log("  добавилось: {}".format(len(pool)))

        reset_clock(int(getattr(config, "PUBLISH_BUDGET_SEC", 240)))
        if pool and publish_one(state, pool):
            posted += 1
            idle = 0
            last = time.time()
            state["last_post_ts"] = last
            save_state(state)
        else:
            # Публиковать нечего. Пару раз пробуем ещё, но если и дальше
            # пусто — выходим и отдаём очередь следующему отрезку.
            # Держать раннер 5.5 часа впустую нельзя: он блокирует всю
            # цепочку, и канал молчит, хотя формально задание «работает».
            idle += 1
            limit_idle = int(getattr(config, "IDLE_ROUNDS_BEFORE_EXIT", 3))
            if idle >= limit_idle:
                log("{} круга подряд без публикации — выхожу, пусть "
                    "следующий отрезок начнёт с чистого листа."
                    .format(idle))
                break
            log("Нечего публиковать, пробую ещё ({}/{}).".format(
                idle, limit_idle))
            last = time.time() - step + 120

        if posted >= limit:
            log("Достигнут потолок постов за запуск ({}).".format(limit))
            break
        if time.time() - started > window:
            break

    return posted


if __name__ == "__main__":
    main()
