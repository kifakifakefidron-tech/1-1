"""Веб-сервер: страница поиска, личный кабинет, админка + API.
Запуск: uvicorn app.server:app --port 8090"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.background import BackgroundTasks
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import (accounts, agent, autolearn, callcheck, bankrates, brain, buyers, catalog_cache, clients, dashboard, config, db, districtmap, geo, geocode, hooks, ingest, learning, mailer, notices, parser,
               dup_learning, dupreview, listing_video, market, notify, p0fix, payments, phonegroups, picks, planner, region, reqexport, search, settings, stats, tg, wappi, widgets, worklog)
from .branding import partner_text
from .rules import TYPE_LABELS

WEB = Path(__file__).resolve().parent.parent / "web"
log = logging.getLogger("server")
COOKIE = "strely_access"   # промокод для коллег (временно, потом уберём)
SESSION = "s"              # вход в личный кабинет


# ─── доступ ────────────────────────────────────────────────────────────────
def _sign(value: str) -> str:
    return hmac.new(config.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()[:32]


def has_code(request: Request) -> bool:
    """Старый вход по промокоду (ACCESS_CODE) — для теста коллегами."""
    if not config.ACCESS_CODE:
        return False
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _sign(config.ACCESS_CODE))


def current_user(request: Request):
    return accounts.user_by_session(db.get(), request.cookies.get(SESSION))


def has_access(request: Request, user=None) -> bool:
    """Видны ли телефоны агентов: подписка/пробный период/админ — или промокод."""
    user = user if user is not None else current_user(request)
    if user is not None:
        return accounts.has_access(user)
    if not config.ACCESS_CODE and not config.TELEGRAM_BOT_TOKEN and not mailer.available():
        return True  # кабинет не настроен (локальная разработка) — всё открыто
    return has_code(request)


def tg_alive() -> bool:
    """Вход через Telegram показываем, только если бот недавно достучался до Telegram."""
    if not config.TELEGRAM_BOT_TOKEN:
        return False
    return time.time() - float(db.get_state(db.get(), "tg_ok") or 0) < 600


def _err(text: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"detail": text}, status_code=status)


def _session_response(request: Request, payload: dict, token: str) -> JSONResponse:
    resp = JSONResponse(payload)
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(SESSION, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                    secure=secure)
    return resp


# Простой ограничитель частоты (на один IP) — для входа, промокодов, жалоб
_hits: dict[str, deque] = defaultdict(deque)


def _who(request: Request) -> str:
    """Кого считаем: вошедшего — по аккаунту (сессии). За Docker все посетители видны с одного внутреннего адреса,
    поэтому счёт по IP оставляем только для гостей и с мягкими лимитами — иначе один лимит на всех людей сразу."""
    tok = request.cookies.get(SESSION)
    if tok:
        return "s:" + hashlib.sha256(tok.encode()).hexdigest()[:16]
    return "ip:" + request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()


def _too_often(request: Request, key: str, limit: int, per_s: int, who: str | None = None) -> bool:
    now = time.time()
    if len(_hits) > 20000:   # память не растёт бесконечно: давно молчащих забываем (самый долгий лимит — сутки)
        for k in [k for k, q in list(_hits.items()) if not q or q[-1] < now - 86400]:
            _hits.pop(k, None)
    q = _hits[f"{key}:{who or _who(request)}"]
    while q and q[0] < now - per_s:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


_bot_name: str | None = None
_bot_tried = 0.0


def bot_username() -> str | None:
    """Ник бота. Спрашиваем у Telegram один раз (при неудаче — не чаще раза в 10 минут),
    чтобы недоступный Telegram не тормозил сайт."""
    global _bot_name, _bot_tried
    if config.TELEGRAM_BOT_USERNAME:
        return config.TELEGRAM_BOT_USERNAME
    if _bot_name is None and config.TELEGRAM_BOT_TOKEN and time.time() - _bot_tried > 600:
        _bot_tried = time.time()
        try:
            _bot_name = tg.call("getMe", timeout=5)["result"]["username"]
        except Exception:  # noqa: BLE001
            return None
    return _bot_name


MAX_BODY = 12_000_000   # самое большое — фото агента (до 3 МБ, в base64 ≈ 4 МБ) и контуры районов


async def _body(request: Request) -> dict:
    size = 0
    chunks = []
    async for chunk in request.stream():   # без Content-Length (chunked) тоже не больше MAX_BODY
        size += len(chunk)
        if size > MAX_BODY:
            return {}
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks) or b"null")
    except Exception:  # noqa: BLE001 — пустое или кривое тело
        return {}
    return data if isinstance(data, dict) else {}


def threaded(fn):
    """Обработчик выполняется в отдельном потоке: медленная операция с базой или почтой
    у одного посетителя не задерживает ответы всем остальным."""
    def guarded(request, body):
        try:
            return fn(request, body)
        finally:
            conn = getattr(db._local, "conn", None)
            if conn is not None and conn.in_transaction:
                try:
                    conn.rollback()   # недописанная запись (ошибка посередине) не должна держать базу
                except Exception:  # noqa: BLE001
                    pass

    async def endpoint(request: Request):
        t0 = time.perf_counter()
        if (_num(request.headers.get("content-length"), int) or 0) > MAX_BODY:   # огромный запрос — не читаем в память
            return _err("Слишком большой запрос.", 413)
        body = await _body(request) if request.method in ("POST", "PUT", "DELETE", "PATCH") else None
        resp = await run_in_threadpool(guarded, request, body)
        if request.method != "GET" and resp.status_code < 400 and request.url.path.startswith(("/api/agent", "/api/admin")):
            await run_in_threadpool(_bump_cache)
        resp.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - t0) * 1000:.0f}"
        return resp
    endpoint.__name__ = fn.__name__
    return endpoint


# ─── разбор параметров ─────────────────────────────────────────────────────
_num = search.num_param


def query_from(request: Request) -> search.Query:
    return search.query_from_params(request.query_params)


def _price_text(price, deal) -> str:
    if not price:
        return "цена не указана"
    if deal == "rent":
        return f"{price:,} ₽/мес".replace(",", " ")
    return f"{price / 1e6:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " млн ₽"


_STATS_TTL = 120
_stats_mem: dict = {"t": 0.0, "v": None, "revision": None}
_stats_lock = threading.Lock()


def _stats_revision(conn) -> tuple:
    return config.DB_PATH, db.get_state(conn, "cache_ver", "0")


def _stats_snapshot() -> dict:
    with _stats_lock:
        revision = _stats_revision(db.get())
        if (_stats_mem["v"] is not None and _stats_mem["revision"] == revision
                and time.monotonic() - _stats_mem["t"] < _STATS_TTL):
            return _stats_mem["v"]
        value = _stats()
        _stats_mem.update(revision=revision, t=time.monotonic(), v=value)
        return value


def _stats_fast() -> dict:
    """Цифры объявлений считаются в фоне, запросы и снятые объекты доступны сразу."""
    try:
        conn = db.get()
        revision = _stats_revision(conn)
        hit = _stats_mem.copy()
        matches = hit["v"] is not None and hit["revision"] == revision
        if not matches or time.monotonic() - hit["t"] >= _STATS_TTL:
            _in_bg("stats_fast", _stats_snapshot)
        return hit["v"] if matches else _hero_counts(conn, int(time.time()) - 86400)
    except sqlite3.Error:
        return {}


def _live() -> dict:
    """30.10 (Артём, варианты 2 + 3): живые цифры первого экрана — НАСТОЯЩИЕ (presence и visits_daily, как в админке).
    online — был сигнал за LIVE_S (30.10, Артём: «за час»; минимум 1 — тот, кто смотрит, уже на сайте); today — разных
    посетителей за сутки по Москве (вошедшие + гости); agents — аккаунтов на сервисе («агентов с нами»)."""
    conn = db.get()
    now = int(time.time())
    online = conn.execute("SELECT COUNT(DISTINCT COALESCE(user_id, key)) FROM presence WHERE ts >= ?",
                          (now - LIVE_S,)).fetchone()[0]
    day = time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600))
    today, guests = conn.execute("SELECT COUNT(*), COALESCE(SUM(user_id IS NULL), 0) FROM visits_daily WHERE day = ?",
                                 (day,)).fetchone()
    # 01.11 (Артём): «за неделю» — разные посетители за 7 дней по Москве (вошедший — по аккаунту; гость без согласия на
    # cookie меняет метку каждый день, поэтому в разные дни считается заново — это верхняя оценка)
    day7 = time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600 - 6 * 86400))
    week = conn.execute("""SELECT COUNT(DISTINCT CASE WHEN user_id IS NOT NULL THEN 'u' || user_id ELSE key END)
                           FROM visits_daily WHERE day >= ?""", (day7,)).fetchone()[0]
    agents = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    online = max(1, online)
    # 31.10 «пульс сайта»: разные посетители в каждые 5 минут последнего часа, старые → новые; последний — хотя бы смотрящий
    b0 = now // PULSE_STEP
    got = dict(conn.execute("SELECT bucket, COUNT(*) FROM live_buckets WHERE bucket > ? GROUP BY bucket", (b0 - PULSE_N,)).fetchall())
    pulse = [got.get(b, 0) for b in range(b0 - PULSE_N + 1, b0 + 1)]
    pulse[-1] = max(pulse[-1], 1)
    today = max(today, online)
    return {"online": online, "today": today, "week": max(week, today), "guests": guests, "agents": agents, "pulse": pulse}


PULSE_STEP, PULSE_N = 300, 12   # «пульс сайта»: 12 столбиков по 5 минут = последний час
LIVE_S = 3600   # «онлайн за час» на первом экране (админка «кто сейчас» — ONLINE_S, 2,5 мин)
_live_mem: dict = {"t": 0.0, "v": None}


def _live_fast() -> dict:
    if _live_mem["v"] is not None and time.time() - _live_mem["t"] > 30:
        _in_bg("live_fast", lambda: _live_mem.update(v=_live(), t=time.time()))
    elif _live_mem["v"] is None:
        try:
            _live_mem["v"], _live_mem["t"] = _live(), time.time()
        except Exception:  # noqa: BLE001 — база занята: блок придёт пустым, скрипт заполнит
            return {}
    return _live_mem["v"]


def api_live(request: Request, body: dict | None = None):
    return _cached(request, _live, ttl=30)


def _live_html(v: dict) -> str:
    """«Пульс сайта»: столбики высотой по числу посетителей за 5 минут (доля от самого высокого); тот же расчёт — app.js pulseHTML."""
    p = v.get("pulse") or []
    top = max(p or [1]) or 1
    return "".join(f'<i style="--h:{n / top:.2f};--i:{i}"></i>' for i, n in enumerate(p))


def _hero_ssr(request: Request, html_text: str) -> str:
    """18.10 (приёмка п. 3, 6): первый экран — с сервера. Цифры сразу в HTML (превью и поисковики видят «8 486», а не «—»);
    вошедшему или закрывшему приветствие (кука hh) блок не отправляем — раньше его прятал скрипт после загрузки и
    страница на телефоне «прыгала» (CLS 0,93)."""
    # 26.10 (Артём): первый экран с логотипом и числом объектов — ВСЕГДА (и вошедшим), без крестика; кука hh больше не действует
    s = _stats_fast()
    for k in ("sale_offers", "rent_offers", "new_offers_24h", "requests", "removed"):
        if k not in s:
            continue
        v = s[k]
        # 01.11: цифра бывает и ссылкой (<a class="hs-req" …>) — меняем только саму цифру, нули прячем вместе с подписью
        m = re.search(rf'<(div|a)([^>]*)><b data-k="{k}">—</b>', html_text)
        if not m:
            continue
        new = (f'<{m[1]}{m[2]}><b data-k="{k}" data-ssr="1">' + f"{v:,}".replace(",", " ") + "</b>" if v
               else f'<{m[1]}{m[2]} hidden><b data-k="{k}">0</b>')
        html_text = html_text[:m.start()] + new + html_text[m.end():]
    lv = _live_fast()   # 30.10: «онлайн сейчас» сразу в HTML — ряд цифр не прыгает
    if lv:
        fmt = lambda x: f"{x:,}".replace(",", " ")  # noqa: E731
        for k in ("online", "today", "week", "guests", "agents"):
            html_text = html_text.replace(f'data-l="{k}">—<', f'data-l="{k}">{fmt(lv[k])}<')
        html_text = html_text.replace('<span class="live-pulse" aria-hidden="true"></span>',
                                      f'<span class="live-pulse" aria-hidden="true">{_live_html(lv)}</span>', 1)
        html_text = html_text.replace('id="heroLive" aria-expanded="false" hidden>', 'id="heroLive" aria-expanded="false">', 1)
    return html_text


def _small_listing_photo(url: str) -> str:
    from . import thumbs

    preview = thumbs.url(url)
    if match := re.fullmatch(r"https://static\.tildacdn\.com/([^/]+)/([^/?#]+)", preview):
        return f"https://optim.tildacdn.com/{match[1]}/-/resize/480x/{match[2]}"
    return preview


def _initial_price(price, deal, uncertain) -> str:
    if uncertain:
        return "Цена уточняется"
    if price is None:
        return "Цена не указана"
    if deal != "rent" and price < 1_000_000:
        return f"{price:,} ₽".replace(",", " ")
    return _price_text(price, deal)


def _initial_listing(row, photos) -> tuple[str, str]:
    """Public fields already shown in the catalog, for the first paint of a deep link."""
    fields = ("id", "type", "deal", "source", "area", "land", "rooms", "room_kind", "floor", "floors",
              "street", "house", "complex", "district", "settlement", "price", "price_m2", "price_doubt",
              "first_seen", "last_seen", "catalog_migrated", "is_active")
    preview = {key: row[key] for key in fields}
    preview.update(title=parser.public_text(partner_text(row["title"])), photos=photos)
    links = ""
    cover = ""
    if photos:
        full = photos[0]
        mobile = _small_listing_photo(full)
        preview["thumbs"] = [mobile] if mobile != full else []
        if full.startswith(("/photos/", "https://")):
            if mobile == full:
                links = f'<link rel="preload" as="image" href="{html.escape(full, quote=True)}" fetchpriority="high">'
            else:
                links = (f'<link rel="preload" as="image" href="{html.escape(mobile, quote=True)}" media="(max-width: 640px)" fetchpriority="high">'
                         f'<link rel="preload" as="image" href="{html.escape(full, quote=True)}" media="(min-width: 641px)" fetchpriority="high">')
            full_url = html.escape(full, quote=True)
            mobile_url = html.escape(mobile, quote=True)
            title = html.escape(preview["title"])
            source = f'<source media="(max-width: 640px)" srcset="{mobile_url}">' if mobile != full else ""
            cover = (f'<div class="dv-hero"><div class="dv-gal-wrap"><div class="dv-gal one">'
                     f'<a href="{full_url}" aria-label="Открыть фото"><picture>{source}'
                     f'<img src="{full_url}" alt="{title}" fetchpriority="high" decoding="async">'
                     '</picture></a></div></div></div>')
    payload = html.escape(json.dumps(preview, ensure_ascii=False, separators=(",", ":")), quote=True)
    panel = _listing_preview_panel(preview, cover)
    return f'{links}<meta id="listingInitial" data-listing="{payload}">', panel


def _listing_preview_panel(listing, cover: str) -> str:
    esc = html.escape
    title = listing["title"]
    street = ", ".join(str(value) for value in (listing["street"], listing["house"]) if value)
    place = " · ".join(value for value in (listing["complex"], listing["district"], street) if value)
    price = _initial_price(listing["price"], listing["deal"], listing["price_doubt"])
    floor = listing["floor"]
    floors = listing["floors"]
    facts = (
        ("Комнаты", "Студия" if listing["rooms"] == 0 else listing["rooms"]),
        ("Площадь", f'{listing["area"]:g} м²'.replace(".", ",") if listing["area"] else None),
        ("Этаж", f"{floor}/{floors}" if floor and floors else floor),
    )
    tiles = "".join(f'<div class="dv-tile"><small>{label}</small><b>{esc(str(value))}</b></div>'
                    for label, value in facts if value is not None)
    address = f'<p class="dv-subt">{esc(place)}</p>' if place else ""
    return (f'{cover}<div class="dv dv3"><div class="dv-head">'
            f'<p class="dv-eyebrow" id="dTitle">{esc(title)}</p>'
            f'<div class="dv-price"><b class="dv-big sm">{esc(price)}</b></div>{address}</div>'
            f'<div class="dv-tiles">{tiles}</div>'
            '<p class="dv-vague" role="status">Загружаем детали объекта…</p></div>')


def _catalog_first_cards(items) -> str:
    """Give browsers real, linked cards while the full catalog script is loading."""
    esc = html.escape
    cards = []
    for index, item in enumerate(items[:4]):
        group = item.get("offer_group")
        offers = group["offers"] if group else ()
        preferred = next((offer for offer in offers if offer["site"]), None)
        preferred = preferred or next((offer for offer in offers if offer["matches"]), None)
        lid = preferred["id"] if preferred else item["id"]
        price = group["min_price"] if group else item["price"]
        price_doubt = item.get("price_doubt") and (not group or price is None)
        label = _initial_price(price, item["deal"], price_doubt)
        if group and group["price_range"] and price is not None:
            label = "от " + label
        photos = item.get("photos") or ()
        photo = _small_listing_photo(photos[0]) if photos else ""
        title = esc(item["title"])
        if photo.startswith(("/photos/", "https://")):
            loading = 'fetchpriority="high"' if index == 0 else 'loading="lazy"'
            image = (f'<div class="item-photo"><img class="loaded" src="{esc(photo, quote=True)}" '
                     f'alt="{title}" {loading} decoding="async"></div>')
        else:
            image = '<div class="item-photo none"><span>Фото у агента</span></div>'
        street = ", ".join(str(value) for value in (item.get("street"), item.get("house")) if value)
        address = " · ".join(value for value in (item.get("complex") or item.get("district"), street) if value)
        place = f'<div class="item-place">{esc(address)}</div>' if address else ""
        cards.append(f'<li class="item has-photo" data-ssr-card>{image}'
                     f'<div class="item-price"><div class="price">{esc(label)}</div></div>'
                     f'<div class="item-title">{title}</div>{place}'
                     f'<a class="pill item-open" href="/?open={int(lid)}">Открыть объект</a></li>')
    return "".join(cards)


def index(request: Request, body: dict | None = None):
    # no-cache: после обновления сайта браузер сразу берёт новую страницу (и новые ?v= у стилей/скриптов)
    headers = {"Cache-Control": "no-cache"}
    oid = _num(request.query_params.get("open"), int)
    ref = re.sub(r"[^\w-]", "", request.query_params.get("ref", ""))[:20]
    html_text = (WEB / "index.html").read_text(encoding="utf-8").replace("{{SITE_URL}}", config.SITE_URL)
    preload = ""
    if oid and 0 < oid <= 9_007_199_254_740_991:
        preload = f"/api/listings/{oid}"
    elif not request.url.query:
        initial = _initial_catalog(request)
        if initial is None:
            preload = f"/api/listings?{catalog_cache.FIRST_PAGE_QUERY}"
        else:
            payload = json.dumps(initial, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
            html_text = html_text.replace("<!--catalog-first-cards-->", _catalog_first_cards(initial["items"]), 1)
            html_text = html_text.replace("<!--catalog-initial-->",
                                          f'<script type="application/json" id="catalogInitial">{payload}</script>', 1)
            headers["Cache-Control"] = "private, no-cache"
    link = f'<link rel="preload" href="{html.escape(preload, quote=True)}" as="fetch" crossorigin>' if preload else ""
    html_text = html_text.replace("<!--preload-catalog-->", link, 1)
    if request.query_params.get("embed") != "1":
        html_text = _hero_ssr(request, html_text)
    if not oid:
        resp = Response(html_text, media_type="text/html; charset=utf-8", headers=headers)
        if ref and request.cookies.get("ck") == "all":   # «Приведи коллегу» — только с согласием на необязательные cookie
            resp.set_cookie("ref", ref, max_age=30 * 86400, httponly=True, samesite="lax")
        return resp
    # Ссылка на объект («Поделиться»): превью в WhatsApp/Telegram — название, цена, место, фото. Без телефонов.
    r = db.get().execute("SELECT * FROM listings WHERE id = ? AND hidden_reason IS NOT 'no_contact'", (oid,)).fetchone()
    if r is not None:
        place = " · ".join(x for x in (f"ЖК {r['complex']}" if r["complex"] else None, r["district"],
                                       f"ул. {r['street']}" if r["street"] else None) if x)
        listing_title = partner_text(r["title"])
        title = f"{listing_title} — {_price_text(r['price'], r['deal'])}"
        photos = json.loads(r["photos"] or "[]")
        if r["is_active"]:
            initial_meta, initial_panel = _initial_listing(r, photos)
            html_text = (html_text.replace("<!--listing-initial-->", initial_meta, 1)
                         .replace('id="detail" class="detail"', 'id="detail" class="detail" open data-detail-preview', 1)
                         .replace("<!--detail-initial-body-->", initial_panel, 1))
        # фото из чатов — чужие произведения: в превью ссылки только фото партнёра (фид СТРЕЛ), иначе значок 1+1
        img = photos[0] if photos and r["source"] == "feed" else "/static/og-image.jpg"   # 18.10: превью 1200×630, а не иконка
        if img.startswith("/"):
            img = config.SITE_URL + img
        esc = lambda v: html.escape(str(v), quote=True)  # noqa: E731
        url = f"{config.SITE_URL}/?open={oid}"
        desc = " ".join(parser.public_text(r["description"]).split())[:200] or place or "Объект на 1+1"
        meta = (f'<link rel="canonical" href="{esc(url)}"><meta name="robots" content="noindex, follow">'   # карточки — не в поиск
                f'<meta property="og:type" content="website">'
                f'<meta property="og:title" content="{esc(title)}">'
                f'<meta property="og:description" content="{esc(place or desc)}">'
                f'<meta property="og:image" content="{esc(img)}">'
                f'<meta property="og:url" content="{esc(url)}">'
                f'<meta property="og:site_name" content="1+1 · поиск объектов">')
        # Schema.org: предложение (цена, адрес) — для поиска Яндекса и Google; без телефонов
        ld = {"@context": "https://schema.org", "@type": "Offer", "name": listing_title, "url": url,
              "description": desc, "priceCurrency": "RUB", "image": img,
              "availability": "https://schema.org/InStock" if r["is_active"] else "https://schema.org/SoldOut",
              "itemOffered": {"@type": "Accommodation" if r["type"] in ("flat", "new", "room", "house") else "Place",
                              "name": listing_title,
                              **({"floorSize": {"@type": "QuantitativeValue", "value": r["area"], "unitCode": "MTK"}} if r["area"] else {}),
                              **({"numberOfRooms": r["rooms"]} if r["rooms"] is not None else {}),
                              "address": {"@type": "PostalAddress", "addressLocality": r["settlement"] or "Краснодар",
                                          "addressRegion": "Краснодарский край", "addressCountry": "RU",
                                          **({"streetAddress": r["street"]} if r["street"] else {})},
                              **({"geo": {"@type": "GeoCoordinates", "latitude": r["lat"], "longitude": r["lon"]}}
                                 if r["lat"] is not None else {})}}
        if r["price"] and not r["price_doubt"]:
            ld["price"] = r["price"]
        if r["source"] == "feed":   # разметка для поисковиков — только у объектов партнёра (у чатов карточки закрыты от индекса)
            meta += ('<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
                     + "</script>")
        html_text = re.sub(r"<!--og-->.*?<!--/og-->", lambda _m: meta, html_text, count=1, flags=re.S)
        html_text = html_text.replace("<title>Объекты из риелторских чатов Краснодара — 1+1</title>", f"<title>{esc(title)} · 1+1</title>", 1)
        html_text = re.sub(r'<meta name="description" content="[^"]*">',
                           lambda _m: f'<meta name="description" content="{esc(desc)}">', html_text, count=1)
    return Response(html_text, media_type="text/html; charset=utf-8", headers=headers)


def _prices_text(*, first_offer: bool = True) -> str:
    """«первая неделя — 49 ₽, дальше 99 ₽ за 7 дней или 399 ₽ за 30 дней» — для текстов на страницах."""
    plans = " или ".join(f"{p} ₽ за {d} дней" for d, p in sorted(config.SUB_PLANS))
    first = f"первая неделя — {config.SUB_FIRST[1]} ₽, дальше " if first_offer and config.SUB_FIRST else ""
    return f"{first}{plans}"


def _price_cards() -> str:
    """Шаги цены для страницы «Как это работает»: бесплатно → первая неделя → обычные тарифы."""
    cards = [("Сначала", f"{config.TRIAL_DAYS} дней", "бесплатно", "без карты, при первом входе", "free")]
    if config.SUB_FIRST:
        cards.append(("Потом", f"{config.SUB_FIRST[1]} ₽", f"за первые {config.SUB_FIRST[0]} дней", "один раз, чтобы попробовать", "first"))
    for d, pr in sorted(config.SUB_PLANS):
        cards.append(("Дальше" if len(cards) < 3 else "Или", f"{pr} ₽", f"за {d} дней", f"≈ {pr / d:.0f} ₽ в день".replace(".", ","), "plan"))
    return "".join(f'<li class="hw-price {k}"><small>{a}</small><b>{b}</b><span>{c}</span><em>{e}</em></li>' for a, b, c, e, k in cards)


def _pretty_phone(p: str) -> str:
    """+79384222830 → +7 938 422-28-30."""
    d = re.sub(r"\D", "", p or "")
    return f"+7 {d[1:4]} {d[4:7]}-{d[7:9]}-{d[9:11]}" if len(d) == 11 else (p or "")


def _page(name: str) -> Response:
    """Текстовая страница с подстановкой данных оператора и условий подписки."""
    from . import consent
    html = (WEB / name).read_text(encoding="utf-8")
    for key, val in {
        "OPERATOR_NAME": config.OPERATOR_NAME or "Администрация сервиса «1+1»", "OPERATOR_INN": config.OPERATOR_INN or "—",
        "OPERATOR_TEXT": config.OPERATOR_TEXT, "OPERATOR_TEXT_DAT": config.OPERATOR_TEXT_DAT,
        "CONTACT_EMAIL": config.CONTACT_EMAIL or "почту из раздела «Контакты»", "POLICY_DATE": config.POLICY_DATE,
        "SITE_URL": config.SITE_URL, "TRIAL_DAYS": config.TRIAL_DAYS, "SUB_PRICE": config.SUB_PRICE, "PRICES": _prices_text(),
        "SUB_DAYS": config.SUB_DAYS, "STALE_DAYS": config.STALE_DAYS, "ARCHIVE_DAYS": config.ARCHIVE_DAYS, "KEEP_DAYS": config.KEEP_DAYS,
        "PRICE_CARDS": _price_cards(), "REF_DAYS": config.REF_DAYS, "OWN_DAYS": config.OWN_LISTING_DAYS,
        "AGENT_BONUS_DAYS": consent.BONUS_DAYS,
        "SUPPORT_PHONE": _pretty_phone(config.SUPPORT_PHONE), "SUPPORT_TEL": config.SUPPORT_PHONE,
    }.items():
        html = html.replace("{{" + key + "}}", str(val))
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


def how_page(request: Request, body: dict | None = None):
    return _page("how.html")


def privacy_page(request: Request, body: dict | None = None):
    return _page("privacy.html")


def offer_page(request: Request, body: dict | None = None):
    return _page("offer.html")


def agent_num_page(request: Request, body: dict | None = None):
    return _page("agentnum.html")   # 19.10: «Ваш номер на 1+1» — подтвердить, дать согласие или убрать номер


def consent_publish_page(request: Request, body: dict | None = None):
    return _page("consent-publish.html")


def license_page(request: Request, body: dict | None = None):
    return _page("license.html")


def consent_page(request: Request, body: dict | None = None):
    return _page("consent.html")


def contacts_page(request: Request, body: dict | None = None):
    return _page("contacts.html")


def terms_page(request: Request, body: dict | None = None):
    return _page("terms.html")


def admin_page(request: Request, body: dict | None = None):
    return FileResponse(WEB / "admin.html", headers={"Cache-Control": "no-cache"})


def api_meta(request: Request, body: dict | None = None):
    user = current_user(request)
    conn = db.get()
    first_offer = payments.first_time(conn, user["id"] if user else None)
    learning.rules(conn)   # подтянуть районы, добавленные админом (раз в минуту)
    return JSONResponse({
        "title": config.SITE_TITLE, "support_phone": config.SUPPORT_PHONE, "support_pretty": _pretty_phone(config.SUPPORT_PHONE),
        "types": TYPE_LABELS,
        "districts": geo.all_district_names(),
        "access": has_access(request, user),
        "access_required": bool(config.ACCESS_CODE),
        "promo_login": bool(config.ACCESS_CODE),
        "tg_login": tg_alive(),
        "email_login": mailer.available(),
        "phone_login": callcheck.enabled(),   # 18.10: вход по номеру звонком (SMS.ru)
        "payments": payments.available(),
        "price": config.SUB_PRICE, "period_days": config.SUB_DAYS, "trial_days": config.TRIAL_DAYS,
        "prices": _prices_text(first_offer=first_offer), "price_first": config.SUB_FIRST[1] if first_offer else None,
        "bot": bot_username(),
        "me": accounts.me(db.get(), user),
    })


# Короткий кэш одинаковых запросов (поиск, фильтры, карта одинаковы для всех посетителей):
# при наплыве людей одни и те же популярные выдачи не считаются заново каждый раз
_cache: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_cache_bytes = 0
_cache_lock = threading.Lock()
_CACHE_BYTES = 24 * 1024 * 1024
_CACHE_ENTRIES = 256
CACHE_S = 15
_computing = tuple(threading.Lock() for _ in range(128))
_read_catalog = catalog_cache.read


def _cache_hit(key):
    with _cache_lock:
        hit = _cache.get(key)
        if hit:
            _cache.move_to_end(key)
        return hit


def _cache_put(key, body):
    if len(body) > _CACHE_BYTES:
        return
    global _cache_bytes
    with _cache_lock:
        old = _cache.pop(key, None)
        if old:
            _cache_bytes -= len(old[1])
        _cache[key] = time.monotonic(), body
        _cache_bytes += len(body)
        while len(_cache) > _CACHE_ENTRIES or _cache_bytes > _CACHE_BYTES:
            _, (_, removed) = _cache.popitem(last=False)
            _cache_bytes -= len(removed)
# 10.11 (Артём: «долго грузит при переходе по вкладкам»): ответ устарел — отдаём прежний СРАЗУ, а свежий считаем в фоне
# (раньше тот, кто первым приходил после устаревания, ждал расчёта: цифры первого экрана — до 4–5 с, а главная ждала их же).
# Старше STALE_X × ttl (и после правок админа/агентов — другой cache_ver) — считаем при человеке, как раньше.
STALE_X, STALE_MAX = 20, 1800
_bg = None
_refreshing: set = set()


def _in_bg(key: str, fn) -> None:
    """Выполнить fn в фоне один раз на ключ (пока считается — второй раз не ставим)."""
    global _bg
    with _cache_lock:
        if key in _refreshing or len(_refreshing) >= 8:
            return
        _refreshing.add(key)
        if _bg is None:
            from concurrent.futures import ThreadPoolExecutor
            _bg = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cache-bg")

    def run():
        try:
            fn()
        except Exception:  # noqa: BLE001 — база занята и т. п.: в следующий раз посчитаем при человеке
            log.debug("фоновый пересчёт %s не удался", key, exc_info=True)
        finally:
            with _cache_lock:
                _refreshing.discard(key)
    _bg.submit(run)


def _json_or_none(v: str | None) -> dict | None:
    """Отчёт из state: только словарь (старые отчёты бывали просто числом)."""
    try:
        d = json.loads(v or "null")
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _cached(request: Request, compute, ttl: int = CACHE_S) -> Response:
    # Версия меняется после правок админов и агентов, включая другие процессы сайта.
    key = f"{db.get_state(db.get(), 'cache_ver', '0')}:{request.url.path}?{request.url.query}"
    hit = _cache_hit(key)
    age = time.monotonic() - hit[0] if hit else float("inf")
    if age < ttl:
        return Response(hit[1], media_type="application/json")

    def fill():
        with _computing[hash(key) % len(_computing)]:
            current = _cache_hit(key)
            if current and time.monotonic() - current[0] < ttl:
                return current[1]
            body = json.dumps(compute(), ensure_ascii=False).encode()
            _cache_put(key, body)
            return body

    if age < min(ttl * STALE_X, STALE_MAX):
        _in_bg(key, fill)
        return Response(hit[1], media_type="application/json")
    return Response(fill(), media_type="application/json")

def _bump_cache() -> None:
    try:
        db.set_state(db.get(), "cache_ver", str(time.time()))
    except Exception:  # noqa: BLE001 — база занята: кэш и так обновится через CACHE_S
        pass


def _hidden_owner(user) -> int | None:
    if user and db.get().execute("SELECT 1 FROM hidden_listings WHERE user_id = ? LIMIT 1", (user["id"],)).fetchone():
        return user["id"]
    return None


def _hider(request: Request) -> int | None:
    """Кто смотрит, если он что-то скрыл для себя (тогда ответ свой, без общего кэша)."""
    return _hidden_owner(current_user(request)) if request.cookies.get(SESSION) else None


GUEST_PAGES = 5          # 18.10 (приёмка п. 8, решение Артёма А+Б): гость листает первые 5 страниц выдачи, дальше — вход
# и не чаще 300 запросов выдачи за 10 минут с адреса: у мобильных операторов один адрес на многих абонентов (общий NAT),
# поэтому лимит мягкий; главная защита — 5 страниц для гостя
GUEST_LIST_RATE = (300, 600)
USER_LIST_RATE = (600, 600)    # вошедшим — широкий предел: против скриптов под аккаунтом


def _ip_key(request: Request) -> str:
    """Гостя считаем по адресу (Caddy сам пишет настоящий адрес в X-Forwarded-For): иначе скрипт обходил бы лимит,
    подставляя каждый раз новую выдуманную куку сессии."""
    return "ip:" + request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()


def _loadtest(request: Request) -> bool:
    """Нагрузочный тест (scripts/loadtest.py) идёт с одного адреса — с ключом из .env (LOADTEST_KEY) лимиты частоты его не режут."""
    k = config.LOADTEST_KEY
    return bool(k) and hmac.compare_digest(request.headers.get("x-loadtest", ""), k)


def _is_guest(request: Request) -> bool:
    return not (request.cookies.get(SESSION) and current_user(request))


def _list_limited(request: Request, guest: bool) -> bool:
    lim = GUEST_LIST_RATE if guest else USER_LIST_RATE
    return not _loadtest(request) and _too_often(request, "list", *lim, who=_ip_key(request) if guest else None)


def _initial_catalog(request: Request) -> dict | None:
    data = catalog_cache.prepared_first_page(db.get())
    if data is None:
        return None
    user = current_user(request) if request.cookies.get(SESSION) else None
    if _hidden_owner(user) or _list_limited(request, user is None):
        return None
    return data


def api_listings(request: Request, body: dict | None = None):
    # В списке телефонов нет никогда — только в карточке, по одному объекту
    user = current_user(request) if request.cookies.get(SESSION) else None
    guest = user is None
    if _list_limited(request, guest):
        return _err("Слишком много запросов подряд. Подождите пару минут" + (" или войдите — 14 дней бесплатно." if guest else "."), 429)
    if guest and (_num(request.query_params.get("page"), int) or 1) > GUEST_PAGES:
        return JSONResponse({"items": [], "total": 0, "offer_total": 0,
                             "page": GUEST_PAGES + 1, "pages": GUEST_PAGES, "guest_limit": True})
    hider = _hidden_owner(user)
    if hider is None and request.url.query == catalog_cache.FIRST_PAGE_QUERY:
        data = catalog_cache.prepared_first_page(db.get())
        if data is not None:
            return JSONResponse(data)

    def compute():
        now = int(time.time())
        qr = query_from(request)
        qr.hide_user = hider
        res = search.search(db.get(), qr, now, False, group_offers=request.query_params.get("group_offers") == "1",
                            read=_read_catalog)
        hooks.annotate(db.get(), res["items"])   # «ниже рынка на N %»
        if qr.q and not res.pop("number_search", False):   # как поняли фразу из строки поиска — чипами над выдачей
            ph = search.parse_phrase(qr.q, qr.deal)
            res["understood"] = {"chips": ph["chips"], "text": ph["text"], "deal": ph["deal"]}
        res["now"] = now  # от этого момента страница считает «новые объекты»
        return res
    if request.query_params.get("since") or hider:
        return JSONResponse(compute())
    return _cached(request, compute)


def api_similar_listings(request: Request, body: dict | None = None):
    from . import similar

    guest = _is_guest(request)
    limit, seconds = GUEST_LIST_RATE if guest else USER_LIST_RATE
    if _too_often(request, "similar", limit, seconds, who=_ip_key(request) if guest else None):
        return _err("Слишком много запросов подряд. Попробуйте позже.", 429)
    lid = int(request.path_params["id"])
    hider = _hider(request)

    def compute():
        return {"items": similar.for_listing(db.get(), lid, hider)}

    if hider:
        return JSONResponse(compute())
    return _cached(request, compute, ttl=45)


def api_recent(request: Request, body: dict | None = None):
    """24.10d: «Недавно смотрели» — вкладка «Избранного» (раньше — блок кабинета). Те же поля, что у карточки ленты."""
    user, err = _need_user(request)
    if err:
        return err
    from . import listingstats
    return JSONResponse({"items": listingstats.recent(db.get(), user["id"], limit=40)})


def api_hidden(request: Request, body: dict | None = None):
    """Скрыть объект только для себя: POST /api/hidden {id, hide, reason}; GET — список скрытых (чтобы вернуть)."""
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "POST":
        lid = _num(body.get("id"), int) or 0
        if body.get("hide", True):
            if not conn.execute("SELECT 1 FROM listings WHERE id = ?", (lid,)).fetchone():
                return _err("не найдено", 404)
            reason = body.get("reason") if body.get("reason") in ("sold", "no_coop", "not_fit", "other") else "other"
            conn.execute("INSERT OR REPLACE INTO hidden_listings (user_id, listing_id, reason, ts) VALUES (?,?,?,?)",
                         (user["id"], lid, reason, int(time.time())))
        else:
            conn.execute("DELETE FROM hidden_listings WHERE user_id = ? AND listing_id = ?", (user["id"], lid))
        conn.commit()
        return JSONResponse({"ok": True})
    rows = conn.execute(f"""SELECT l.*, h.reason AS h_reason, h.ts AS h_ts, {search.VERIFIED} AS verified
                            FROM hidden_listings h JOIN listings l ON l.id = h.listing_id
                            WHERE h.user_id = ? AND l.hidden_reason IS NOT 'no_contact'
                            ORDER BY h.ts DESC LIMIT 500""", (user["id"],)).fetchall()
    return JSONResponse({"items": [{**search.row_to_item(r, False), "reason": r["h_reason"], "hidden_at": r["h_ts"]} for r in rows]})


_GONE = {
    "sold_text": ("Агент написал, что продано", "В последнем сообщении об этом объекте — «продана / снята с продажи»."),
    "deposit": ("Объект под задатком", "Агент написал «задаток / бронь». Если сделка сорвётся и объект пришлют снова — вернётся на сайт."),
    "chat": ("Объявление из чата, который мы не собираем", "Чат выключен или он не про Краснодар."),
    "foreign": ("Объект не в Краснодаре", "В тексте объявления — другой город или побережье (Адлер, Сочи, Москва, «вид на море»)."),
    "strely": ("Это копия объекта агентства", "Основная карточка — на сайте агентства."),
    "strely_photo": ("Это копия объекта агентства", "Пост агентства с фото: основная карточка — на сайте агентства."),
    "appletv_chat": ("Предложение перенесено в каталог", "Найдите актуальное объявление агентства через поиск."),
    "appletv_removed": ("Предложение снято", "Агентство больше не публикует это предложение."),
    "own_dup": ("Это повтор", "Этот объект уже есть в другой карточке."),
    "dup_text": ("Это повтор", "Тот же текст и номер с другой ценой — объект есть в другой карточке."),
    "dup_same": ("Это повтор", "Тот же объект уже есть в другой карточке — избранное и клиенты перенесены туда."),
    "admin": ("Скрыт администратором", ""), "phone": ("Скрыт администратором", ""),
    "rent_rule": ("Скрыт правилом аренды", ""),
}


def _gone_reason(row) -> dict:
    """Почему объект не на сайте: заголовок и пояснение для окна объекта."""
    reason = row["hidden_reason"] if "hidden_reason" in row.keys() else None
    if row["sold_at"] if "sold_at" in row.keys() else None:
        if not reason or reason == "sold_text":
            return {"kind": "sold", "title": "Агент отметил: продано", "text": ""}
    if reason in _GONE:
        t, x = _GONE[reason]
        return {"kind": reason, "title": t, "text": x}
    return {"kind": "stale", "title": "Объект снят с продажи",
            "text": f"Его не присылали в чаты {config.STALE_DAYS}+ дней. Скорее всего, продан."}


def _record_listing_phone(user_id: int | None, listing_id: int, viewed_at: int) -> None:
    accounts.record_phone_view(db.get(), user_id, listing_id, viewed_at)


def _record_listing_visit(listing_id: int, who: str | None, user_id: int | None, viewed_at: int) -> None:
    from . import listingstats

    conn = db.get()
    if who is not None:
        listingstats.record(conn, listing_id, who)
    if user_id is not None:
        listingstats.remember(conn, user_id, listing_id, viewed_at=viewed_at)


def api_listing(request: Request, body: dict | None = None):
    from . import applet, offers, properties
    conn = db.get()
    background = BackgroundTasks()
    lid = int(request.path_params["id"])
    user = current_user(request)
    access = has_access(request, user)
    row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    if not row:
        return _err("не найдено", 404)
    row = offers.merged_listing(conn, row)
    lid = row["id"]
    group = offers.for_listing(conn, row, read=_read_catalog) if row["is_active"] else None
    hidden = offers.hidden_ids(conn, user["id"] if user else None)
    reps = offers.representatives(group, hidden) if group else {}
    if lid in reps and reps[lid]["id"] != lid:
        lid = reps[lid]["id"]
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
        if row is None:
            return _err("не найдено", 404)
    retired = not row["is_active"] and row["hidden_reason"] in (applet.REPLACED, applet.REMOVED)
    d = search.listing_detail(conn, lid, access and not retired, bool(user and user["is_admin"]))
    if not d:
        return _err("не найдено", 404)
    if retired:
        d["phones_masked"] = []
        if row["hidden_reason"] == applet.REPLACED:
            d["description"] = ""
    optout = accounts.optout_set(conn)
    if "phones_masked" in d:
        d["phones_masked"] = [m for m, p in zip(d["phones_masked"], _raw_phones(conn, lid)) if p not in optout]
    phones = []
    if access and not retired:
        phones, why = accounts.open_phones(
            conn, user, lid, d.get("phones") or [], limited=d.get("source") != "feed",
            defer_view=lambda uid, listing_id, ts: background.add_task(_record_listing_phone, uid, listing_id, ts),
        )
        d["phones"] = phones or []
        d["phones_limit"] = why == "limit"
        if d.get("fragment"):
            d["fragment"] = parser.strip_phones(d["fragment"])
    d.update(listing_video.fields(row))
    if pid := properties.ids_for(conn, [lid]).get(lid):
        d["property_id"] = pid
    if not row["is_active"]:   # 24.10l: почему снят — честно (раньше любая причина выглядела как «продан»)
        d["gone"] = _gone_reason(row)
        mid = row["merged_into"] if "merged_into" in row.keys() else None
        if not mid and row["hidden_reason"] == "dup_text":   # склеили до 24.10l — основную карточку найдём и запомним
            from . import dupfix
            mid = dupfix.find_main(conn, row)
            if mid:
                try:
                    conn.execute("UPDATE listings SET merged_into = ? WHERE id = ?", (mid, lid))
                    conn.commit()
                except sqlite3.OperationalError:
                    conn.rollback()
        if mid:
            tgt = conn.execute("SELECT id FROM listings WHERE id = ? AND is_active = 1", (mid,)).fetchone()
            d["merged_into"] = tgt[0] if tgt else None
    # 19.10: просмотр карточки — в статистику агента (не роботы-превью и не сам агент со своим номером)
    if not _PREVIEW_BOT.search(request.headers.get("user-agent", "")):
        own_view = bool(user and conn.execute(
            f"SELECT 1 FROM agent_phones WHERE user_id = ? AND phone IN ({','.join('?' * len(json.loads(row['phones'] or '[]')) or '?')})",
            [user["id"], *(json.loads(row["phones"] or "[]") or [""])]).fetchone())
        background.add_task(_record_listing_visit, lid, None if own_view else _who(request),
                            user["id"] if user else None, int(time.time()))
    if access and phones:   # 19.10: выбор агента (согласие на /agent) — подтверждён ли номер, без имени, без кнопки MAX
        from . import consent
        pf = consent.prefs(conn)
        ver = {r[0] for r in conn.execute(f"SELECT phone FROM agent_phones WHERE phone IN ({','.join('?' * len(phones))})", phones)}
        d["phones_meta"] = {p: {"confirmed": p in ver or p in config.ALWAYS_VERIFIED or p in pf["published"],
                                "no_max": p in pf["no_max"]} for p in phones}
        if d.get("appletv") or offers.is_site(row):
            for phone, (name, whatsapp) in applet.contact_labels().items():
                if phone in d["phones_meta"] and (d.get("appletv") or phone == config.APPLET_ARTEM_PHONE):
                    d["phones_meta"][phone].update(name="" if phone in pf["no_name"] else name, whatsapp=whatsapp)
        if any(p in pf["no_name"] for p in phones):
            d["description"] = parser.mask_names(d.get("description") or "")
            if d.get("fragment"):
                d["fragment"] = parser.mask_names(d["fragment"])
    if access and phones:   # кто прислал объявление в чат, если это другой номер (не тот, что в тексте)
        roles = {} if phonegroups.primary_contact(phones) else json.loads(row["phone_roles"] or "{}")
        d["sender_phone"] = next((p for p, role in roles.items() if role == "sender" and p not in phones), None)
    # текст объявления старее цены (цена обновилась позже текста) — честно говорим об этом в карточке
    # акт 14.10, Б2: в тексте другая цена — плашка всегда (не только когда цена обновилась позже текста)
    if not retired and not d.get("appletv") and not row["price_fixed"]:
        from .p0fix import price_gap
        tp = price_gap(row["price"], row["description"], row["deal"])
        if tp:
            d["text_price"] = {"price": tp, "ts": row["description_ts"] or row["last_seen"]}
    d["can_edit"] = bool(user) and agent.can_edit(conn, user, row)[0]
    # 31.10: «к рынку» и «почему горячее» — по тем же 15+ похожим, что фильтр; если их меньше — строка «к рынку» по 3+ (ЖК) / 5+ (район)
    family = tuple(member["id"] for member in group) if group else lid
    archived = offers.archived_publications(conn, family) if row["is_active"] else {}
    first_seen, migrated, _ = offers.first_publication(group or (row,), archived)
    d.update(first_seen=first_seen, catalog_migrated=bool(migrated))
    if group:
        visible = [item for alias, item in reps.items() if alias == item["id"]]
        if len(visible) > 1:
            d["offer_group"] = offers.summary(visible)
    if group and row["source"] != "own":
        d["market"] = hooks.offer_market(conn, group, None if row["price_doubt"] else row["price"])
        mk = d["market"]
        diff = mk["diff"] if mk and mk["n"] >= hooks.HOT_MIN_N else None
    else:
        hot_mk = hooks.market_for(conn, d, hooks.HOT_MIN_N) if not row["price_doubt"] else None
        d["market"] = hot_mk or (hooks.market_for(conn, d) if not row["price_doubt"] else None)
        diff = row["market_diff"]
    d["hot"] = hooks.is_hot({**d, "price_doubt": row["price_doubt"], "market_diff_raw": diff,
                            "hot_enabled": row["hot_enabled"]})
    tools_access = bool(user and access)
    d["tools_access"] = tools_access
    d["note"] = hooks.get_note(conn, user["id"], lid) if tools_access else None
    d["status"] = hooks.get_status(conn, user["id"], lid) if tools_access else None
    d["plans"] = planner.for_listing(conn, user["id"], lid) if tools_access else []
    d["work"] = worklog.for_listing(conn, user["id"], lid) if tools_access else []
    d["pairs"] = clients.for_listing(conn, user["id"], lid) if tools_access else []
    d["work_ctx"] = worklog.context(conn, user["id"], lid) if tools_access else None
    # «Покупатели под объект» — только админу (решение Артёма 11.10)
    # акт 14.10, Б4: «покупатели из чатов» подходили ко всему (реклама, чужие продажи) — теперь ваши клиенты из CRM
    d["fit_clients"] = clients.fits_listing(conn, user["id"], lid) if tools_access else []
    d["favorite"] = bool(user and conn.execute(
        "SELECT 1 FROM favorites WHERE user_id = ? AND listing_id = ?", (user["id"], lid)).fetchone())
    if user and user["is_admin"]:   # 02.11: жалобы на объект — прямо в блоке «Админ» окна объекта
        d["complaints"] = complaints_list(conn, "c.listing_id = ?", (lid,), 20)
        if row["is_active"] and (merge := dupreview.latest_merge(conn, lid)):
            d["admin_last_merge"] = merge
    return JSONResponse(d, background=background)


def _raw_phones(conn, lid: int) -> list[str]:
    row = conn.execute("SELECT phones,phone_roles FROM listings WHERE id = ?", (lid,)).fetchone()
    return phonegroups.listing_phones(row) if row else []


def api_facets(request: Request, body: dict | None = None):
    hider = _hider(request)
    if hider:
        qr = query_from(request)
        qr.hide_user = hider
        return JSONResponse(search.facets(db.get(), qr, int(time.time()), read=_read_catalog))
    return _cached(request, lambda: search.facets(db.get(), query_from(request), int(time.time()), read=_read_catalog), ttl=60)


GUEST_MAP_POINTS = 300   # гостю — точные метки с ценой, только если в видимой области не больше стольких; иначе — кружки с числом
_map_full: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_MAP_CACHE_ENTRIES = 12


def _guest_map(request: Request) -> Response:
    """18.10 (приёмка п. 8, вариант А): гость не выкачивает все точки одним ответом. Без области или в большой области —
    только кружки «N объектов» по сетке; приблизил карту (≤ 300 объектов в видимой области) — метки с ценой в этой области."""
    if not _loadtest(request) and _too_often(request, "gmap", 300, 600, who=_ip_key(request)):
        return _err("Слишком много запросов подряд. Подождите пару минут или войдите — 14 дней бесплатно.", 429)
    qp = request.query_params
    conn = db.get()
    key = (db.get_state(conn, "cache_ver", "0"),
           tuple(sorted((k, v) for k, v in qp.multi_items() if k not in ("bbox", "sort", "hl"))))
    with _computing[hash(key) % len(_computing)]:
        with _cache_lock:
            hit = _map_full.get(key)
            if hit:
                _map_full.move_to_end(key)
        if not hit or time.monotonic() - hit[0] >= 45:
            full = search.map_points(conn, query_from(request), int(time.time()), read=_read_catalog)
            hit = time.monotonic(), full
            with _cache_lock:
                _map_full[key] = hit
                while len(_map_full) > _MAP_CACHE_ENTRIES:
                    _map_full.popitem(last=False)
    full = hit[1]
    try:
        la1, lo1, la2, lo2 = (float(x) for x in qp.get("bbox", "").split(","))
        box = (min(la1, la2), min(lo1, lo2), max(la1, la2), max(lo1, lo2))
    except ValueError:
        box = None
    inside = (lambda o: box[0] <= o["lat"] <= box[2] and box[1] <= o["lon"] <= box[3]) if box else (lambda o: True)
    pts = [p for p in full.get("points", []) if inside(p)]
    cxs = [c for c in full.get("complexes", []) if inside(c)]
    out = {k: v for k, v in full.items() if k not in ("points", "complexes")}
    out["guest"] = True
    if box and len(pts) + sum(c.get("n", 1) for c in cxs) <= GUEST_MAP_POINTS:
        out["points"], out["complexes"], out["agg"] = pts, cxs, []
        return JSONResponse(out)
    # кружки по сетке: шаг — 1/10 видимой области (или ~2 км на весь город)
    step = max((box[2] - box[0]) / 10, (box[3] - box[1]) / 14, 0.002) if box else 0.02
    cells: dict = {}
    for o in pts + cxs:
        k = (round(o["lat"] / step), round(o["lon"] / step))
        c = cells.setdefault(k, [0.0, 0.0, 0])
        n = o.get("n", 1)
        c[0] += o["lat"] * n
        c[1] += o["lon"] * n
        c[2] += n
    out["points"], out["complexes"] = [], []
    out["agg"] = [{"lat": round(a / n, 5), "lon": round(b / n, 5), "n": n} for a, b, n in cells.values()]
    return JSONResponse(out)


def api_map(request: Request, body: dict | None = None):
    if _is_guest(request):
        return _guest_map(request)
    hider = _hider(request)
    if hider:
        qr = query_from(request)
        qr.hide_user = hider
        return JSONResponse(search.map_points(db.get(), qr, int(time.time()), read=_read_catalog))
    return _cached(request, lambda: search.map_points(db.get(), query_from(request), int(time.time()), read=_read_catalog), ttl=45)


def api_districts_map(request: Request, body: dict | None = None):
    """Контуры районов для слоя на карте поиска (для всех; © OpenStreetMap и свои)."""
    r = JSONResponse({"districts": districtmap.public_polygons(db.get())})
    r.headers["Cache-Control"] = "public, max-age=600"
    return r


def api_stats(request: Request, body: dict | None = None):
    return _cached(request, _stats_snapshot, ttl=_STATS_TTL)


def _stats() -> dict:
    conn = db.get()
    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
    now = int(time.time())
    day = now - 86400
    catalog = search.catalog_counts(conn, now, read=_read_catalog)
    return ({
        "active": catalog["sale"] + catalog["rent"], **catalog,
        "messages_24h": one("SELECT COUNT(*) FROM messages WHERE ts >= ?", day),
        "duplicates_merged": one("SELECT COUNT(*) FROM listing_events WHERE match != 'new'"),
        "districts": one("SELECT COUNT(DISTINCT district) FROM listings WHERE is_active=1 AND district IS NOT NULL"),
        **_hero_counts(conn, day),
    })


def _hero_counts(conn, day: int) -> dict:
    requests = conn.execute(f"SELECT COUNT(*) FROM buyer_requests WHERE {buyers.PUBLIC_REQUEST}").fetchone()[0]
    # Склеенные повторы и чужие чаты не входят в число снятых за сутки объектов.
    removed = conn.execute(f"""SELECT COUNT(*) FROM listings WHERE is_active = 0 AND merged_into IS NULL AND removed_at >= ?
                              AND COALESCE(hidden_reason, '') NOT IN ({','.join('?' * len(_NOT_REMOVED))})""",
                           (day, *_NOT_REMOVED)).fetchone()[0]
    return {"requests": requests, "removed": removed}


_NOT_REMOVED = ("dup_same", "dup_repeat", "dup_text", "own_dup", "strely", "strely_photo", "appletv_chat", "chat", "rent_rule", "foreign")


# ─── промокод для коллег (временный) ───────────────────────────────────────
CONSENT_ERR = "Отметьте обе галочки — согласие на обработку персональных данных и пользовательское соглашение."


def _no_consent(body: dict | None) -> bool:
    """152-ФЗ (с 01.09.2025): согласие — отдельный документ и отдельная галочка; без неё не входим."""
    # 18.10 (приёмка п. 9): и согласие на ПДн, и соглашение — две отдельные галочки
    # третья галочка (показ номера в своих объявлениях + тексты и фото) — по желанию (25.10, Артём: «вход возможен и без неё»)
    b = body or {}
    return not (b.get("consent") and b.get("terms"))


def _save_consent(conn, user_id: int, request: Request | None = None, agent_opts: dict | None = None) -> None:
    conn.execute("UPDATE users SET consent_at = COALESCE(consent_at, ?), consent_ver = ? WHERE id = ?",
                 (int(time.time()), config.POLICY_DATE, user_id))
    conn.commit()
    # 25.10: галочки агента из окна входа (необязательные, отдельные от согласия на обработку) — запомнить и применить к номерам
    o = agent_opts or {}
    if o.get("publish") or o.get("license"):
        from . import consent
        ip = ""
        if request is not None:
            ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else ""))
        consent.at_signup(conn, user_id, bool(o.get("publish")), bool(o.get("license")), ip)


def _agent_opts(body: dict | None, request: Request | None = None) -> dict:
    """Галочки агента: из тела запроса или из адреса (вход по номеру проверяется GET-запросом)."""
    b = body or {}
    q = request.query_params if request is not None else {}
    one = bool(b.get("agent")) or q.get("agent") == "1"   # 25.10: одна галочка = оба согласия
    return {"publish": one or bool(b.get("publish")) or q.get("pub") == "1",
            "license": one or bool(b.get("license")) or q.get("lic") == "1"}


def api_login(request: Request, body: dict | None = None):
    if _too_often(request, "promo", 60, 600):
        return _err("Слишком много попыток — подождите 10 минут.", 429)
    body = body or {}
    if _no_consent(body):
        return _err(CONSENT_ERR)
    code = str(body.get("code", "")).strip().encode()  # bytes: код может быть по-русски
    if config.ACCESS_CODE and hmac.compare_digest(code, config.ACCESS_CODE.encode()):
        conn = db.get()
        user = current_user(request) or accounts.create_promo_user(conn)
        _save_consent(conn, user["id"], request, _agent_opts(body))
        token = accounts.create_session(conn, user["id"], request.headers.get("user-agent", ""))
        resp = _session_response(request, {"ok": True, "me": accounts.me(conn, accounts.get_user(conn, user["id"]))},
                                 token)
        resp.set_cookie(COOKIE, _sign(config.ACCESS_CODE), max_age=180 * 86400, httponly=True, samesite="lax",
                        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https")
        return resp
    return JSONResponse({"ok": False, "detail": "Код не подошёл. Проверьте и введите ещё раз."}, status_code=403)


# ─── вход через Telegram ───────────────────────────────────────────────────
def api_tg_start(request: Request, body: dict | None = None):
    if not tg_alive() or not bot_username():
        return _err("Вход через Telegram пока не настроен.", 503)
    if _too_often(request, "tg", 20, 600):
        return _err("Слишком много попыток — подождите немного.", 429)
    body = body or {}
    purpose = "link" if body.get("link") else "login"
    if purpose == "login" and _no_consent(body):
        return _err(CONSENT_ERR)
    user = current_user(request)
    if purpose == "link" and user is None:
        return _err("Сначала войдите.", 401)
    token = accounts.new_tg_token(db.get(), purpose, user["id"] if purpose == "link" else None)
    return JSONResponse({"token": token, "url": f"https://t.me/{_bot_name or config.TELEGRAM_BOT_USERNAME}?start={purpose}_{token}"})


def api_tg_status(request: Request, body: dict | None = None):
    conn = db.get()
    row = accounts.tg_token(conn, request.query_params.get("t", ""))
    if row is None:
        return JSONResponse({"status": "expired"})
    if row["status"] == "ok" and row["result_user"]:
        conn.execute("UPDATE tg_tokens SET status = 'used' WHERE token = ?", (row["token"],))
        conn.commit()
        user = accounts.get_user(conn, row["result_user"])
        _save_consent(conn, user["id"], request, _agent_opts(None, request))   # галочки — с начала входа (api_tg_start)
        token = accounts.create_session(conn, user["id"], request.headers.get("user-agent", ""))
        return _session_response(request, {"status": "ok", "me": accounts.me(conn, user)}, token)
    return JSONResponse({"status": row["status"]})


# ─── вход по почте ─────────────────────────────────────────────────────────
def api_email_start(request: Request, body: dict | None = None):
    if not mailer.available():
        return _err("Вход по почте пока не настроен.", 503)
    body = body or {}
    if _no_consent(body):
        return _err(CONSENT_ERR)
    email = str(body.get("email", ""))[:200]
    # лимит — на адрес почты (5 кодов в час), общий по сайту — только от явного перебора
    if _too_often(request, "email", 5, 3600, who=email.strip().lower()) or _too_often(request, "email_all", 300, 3600):
        return _err("Слишком много запросов кода — попробуйте через час.", 429)
    code, err = accounts.new_email_code(db.get(), email)
    if err:
        return _err(err)
    # Отправка письма — в фоне: пока почта отвечает, сайт для остальных не подвисает
    if not mailer.send_code(email.strip().lower(), code):
        return _err("Письмо не отправилось. Попробуйте ещё раз через минуту или войдите через Telegram.", 502)
    return JSONResponse({"ok": True})


def api_email_verify(request: Request, body: dict | None = None):
    body = body or {}
    conn = db.get()
    email = str(body.get("email", ""))[:200]
    if _too_often(request, "email_verify", 20, 600, who=email.strip().lower()):
        return _err("Слишком много попыток — подождите 10 минут.", 429)
    if _no_consent(body):
        return _err(CONSENT_ERR)
    ok, err = accounts.check_email_code(conn, email, str(body.get("code", ""))[:12])
    if not ok:
        return _err(err)
    user = accounts.upsert_email_user(conn, email)
    if user["blocked"]:
        return _err("Аккаунт заблокирован.", 403)
    _save_consent(conn, user["id"], request, _agent_opts(body))
    if accounts.attach_referrer(conn, user["id"], request.cookies.get("ref") or str(body.get("ref") or "")):
        user = accounts.get_user(conn, user["id"])
    token = accounts.create_session(conn, user["id"], request.headers.get("user-agent", ""))
    return _session_response(request, {"ok": True, "me": accounts.me(conn, user)}, token)


def api_phone_login(request: Request, body: dict | None = None):
    """18.10: вход по номеру. POST {phone, consent} — начать (звонок со своего номера); GET ?tid= — статус,
    позвонил → входим (кука сессии), номер сразу подтверждён («Проверенный агент»)."""
    conn = db.get()
    if not callcheck.enabled():
        return _err("Вход по номеру ещё не подключён — войдите по почте.", 503)
    if request.method == "POST":
        body = body or {}
        if _no_consent(body):
            return _err(CONSENT_ERR)
        if _too_often(request, "phone_login", 10, 3600, who=str(body.get("phone", ""))[:40]):
            return _err("Слишком много попыток — подождите час или войдите по почте.", 429)
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else ""))[:45]
        res, why = agent.start_login_call(conn, str(body.get("phone", ""))[:40], ip)
        return JSONResponse(res) if res else _err(why)
    db.flush(conn)
    st, phone = agent.login_call_status(conn, request.query_params.get("tid", "")[:60])
    if st != "ok":
        return JSONResponse({"status": st})
    user = accounts.upsert_phone_user(conn, phone)
    if user["blocked"]:
        return _err("Аккаунт заблокирован.", 403)
    _save_consent(conn, user["id"], request, _agent_opts(None, request))   # галочки — в адресе опроса (?pub=1&lic=1)
    if accounts.attach_referrer(conn, user["id"], request.cookies.get("ref") or ""):
        user = accounts.get_user(conn, user["id"])
    accounts.reward_referrer(conn, user["id"])   # номер подтверждён звонком — пригласившему бонус
    token = accounts.create_session(conn, user["id"], request.headers.get("user-agent", ""))
    return _session_response(request, {"status": "ok", "me": accounts.me(conn, user)}, token)


def api_account_email(request: Request, body: dict | None = None):
    """18.10: привязать почту к аккаунту (вошли по номеру). {email} — прислать код; {email, code} — проверить и привязать.
    Почта уже у другого аккаунта (входили по почте раньше) — это тот же человек: аккаунты объединяются."""
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    body = body or {}
    email = str(body.get("email", "")).strip().lower()[:200]
    if body.get("code"):
        if _too_often(request, "email_verify", 20, 600, who=email):
            return _err("Слишком много попыток — подождите 10 минут.", 429)
        ok, why = accounts.check_email_code(conn, email, str(body.get("code"))[:12])
        if not ok:
            return _err(why)
        uid, merged = accounts.link_email(conn, user["id"], email)
        return JSONResponse({"ok": True, "merged": merged, "me": accounts.me(conn, accounts.get_user(conn, uid))})
    if not mailer.available():
        return _err("Почта пока не настроена.", 503)
    if _too_often(request, "email", 5, 3600, who=email):
        return _err("Слишком много запросов кода — попробуйте через час.", 429)
    code, why = accounts.new_email_code(conn, email)
    if why:
        return _err(why)
    db.flush(conn)
    if not mailer.send_code(email, code):
        return _err("Письмо не отправилось — попробуйте через минуту.", 502)
    return JSONResponse({"ok": True})


def api_logout(request: Request, body: dict | None = None):
    accounts.end_session(db.get(), request.cookies.get(SESSION))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION)
    resp.delete_cookie(COOKIE)  # и вход по коду коллег
    return resp


# ─── кабинет ───────────────────────────────────────────────────────────────
def _need_user(request: Request):
    user = current_user(request)
    return user, (None if user is not None else _err("Нужно войти.", 401))


def api_me(request: Request, body: dict | None = None):
    conn = db.get()
    user = current_user(request)
    me = accounts.me(conn, user)
    if me:
        me["counts"] = _counts(conn, user["id"]) if me["access"] else {"favorites": len(me["favorites"])}
        me["photo"] = settings.get(conn, user["id"]).get("pick_photo") or ""   # 17.10: фото из настроек — и фото аккаунта
    resp = JSONResponse({"me": me})
    tok = request.cookies.get(SESSION)
    if user and tok:   # продлить куку входа: заходите хотя бы раз в полгода — входить заново не нужно
        resp.set_cookie(SESSION, tok, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https")
    return resp


def _counts(conn: sqlite3.Connection, uid: int) -> dict:
    """Счётчики-подсказки: дела планера на сегодня (не сделанные), просроченные, объекты в работе, клиенты «пора связаться»."""
    now = int(time.time())
    msk = time.gmtime(now + 3 * 3600)
    day0 = now - (msk.tm_hour * 3600 + msk.tm_min * 60 + msk.tm_sec)
    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0] or 0  # noqa: E731
    return {
        "plan_today": one("SELECT COUNT(*) FROM planner_events WHERE user_id = ? AND done = 0 AND ts >= ? AND ts < ?", uid, day0, day0 + 86400),
        "plan_overdue": one("SELECT COUNT(*) FROM planner_events WHERE user_id = ? AND done = 0 AND ts < ?", uid, day0),
        "work": one("SELECT COUNT(*) FROM notes WHERE user_id = ? AND status IN ('call', 'show', 'think')", uid),
        "favorites": one("SELECT COUNT(*) FROM favorites WHERE user_id = ?", uid),
        "clients_due": one("""SELECT COUNT(*) FROM clients WHERE user_id = ? AND archived = 0 AND next_ts IS NOT NULL
                              AND next_ts < ? AND stage NOT IN ('deal', 'lost')""", uid, day0 + 86400),
        "clients": one("SELECT COUNT(*) FROM clients WHERE user_id = ? AND archived = 0 AND stage NOT IN ('deal', 'lost')", uid),
    }


def api_favorites(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    access = accounts.has_access(user)
    # Избранное работает без подписки. Объекты и статусы из CRM — с доступом.
    rows = db.get().execute(f"""
        SELECT l.*, n.status AS crm_status, n.text AS crm_note, COALESCE(n.ts, f.created) AS crm_ts,
               f.created AS fav_at, f.price_at AS fav_price, {search.VERIFIED} AS verified
        FROM listings l
        LEFT JOIN favorites f ON f.listing_id = l.id AND f.user_id = ?
        LEFT JOIN notes n ON l.id = n.listing_id AND n.user_id = ? AND ?
        WHERE (f.user_id IS NOT NULL OR n.status IS NOT NULL) AND l.hidden_reason IS NOT 'no_contact'
        ORDER BY crm_ts DESC""", (user["id"], user["id"], access)).fetchall()
    items = []
    pairs: dict[int, list] = {}
    for p in db.get().execute("""SELECT i.listing_id, c.id, c.name, i.status, i.reaction FROM client_items i
                                 JOIN clients c ON c.id = i.client_id WHERE c.user_id = ? AND ?""", (user["id"], access)):
        pairs.setdefault(p["listing_id"], []).append({"id": p["id"], "name": p["name"], "status": p["status"],
                                                       "label": clients.PAIR.get(p["status"], ""), "reaction": p["reaction"]})
    for r in rows:
        it = search.row_to_item(r, False)
        it.update(status=r["crm_status"], note=r["crm_note"] or "", favorite=r["fav_at"] is not None,
                  touched=r["crm_ts"], fav_price=r["fav_price"], clients=pairs.get(r["id"], []))
        items.append(it)
    return JSONResponse({"items": items, "tools_access": access})


def api_favorite_toggle(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    lid = int(request.path_params["id"])
    if not conn.execute("SELECT 1 FROM listings WHERE id = ?", (lid,)).fetchone():
        return _err("не найдено", 404)
    return JSONResponse({"favorite": accounts.toggle_favorite(conn, user["id"], lid)})


def api_promo(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    if _too_often(request, "promo_redeem", 10, 600):
        return _err("Слишком много попыток — подождите 10 минут.", 429)
    body = body or {}
    conn = db.get()
    ok, text = accounts.redeem_promo(conn, user["id"], str(body.get("code", ""))[:40])
    return JSONResponse({"ok": ok, "text": text, "me": accounts.me(conn, accounts.get_user(conn, user["id"]))},
                        status_code=200 if ok else 400)


def api_complaint(request: Request, body: dict | None = None):
    # 29.10 (Артём): жалоба — только вошедшим (админ видит, кто подал и с какого номера)
    user, err = _need_user(request)
    if err:
        return _err("Чтобы сообщить об ошибке, войдите — это займёт минуту.", 401)
    if _too_often(request, "complaint", 10, 3600):
        return _err("Слишком много жалоб — попробуйте позже.", 429)
    body = body or {}
    conn = db.get()
    lid = _num(body.get("listing_id"), int)
    text = str(body.get("text", ""))[:1000]
    if body.get("photos") and lid:   # «фото не от этого объекта» — только фото самого объекта
        row = conn.execute("SELECT photos FROM listings WHERE id = ?", (lid,)).fetchone()
        own = set(json.loads(row["photos"] or "[]")) if row else set()
        picked = [str(u) for u in body["photos"] if str(u) in own][:12]
        if picked:
            text = (text + "\n" if text else "") + "\n".join(f"Фото: {u}" for u in picked)
    # 02.11 (Артём): жалоба НЕ снимает, не скрывает и не отправляет объект в архив — только запись для админа,
    # решение принимает админ после разбора (вкладка «Жалобы» или блок «Админ» в окне объекта)
    cur = conn.execute("INSERT INTO complaints (listing_id, user_id, reason, text, ts) VALUES (?,?,?,?,?)",
                       (lid, user["id"] if user is not None else None,
                        str(body.get("reason", ""))[:40], text[:3000], int(time.time())))
    if lid and body.get("reason") == "address":   # 16.11: «неверный адрес или район» — объект в очередь разбора «Жалобы на адрес»
        conn.execute("UPDATE listings SET addr_complaint = ? WHERE id = ? AND addr_complaint IS NULL", (cur.lastrowid, lid))
    conn.commit()
    return JSONResponse({"ok": True})


# 16.11 (Артём): обратная связь и советы по улучшению — форма в «Поддержке» (/contacts#feedback). Приходит админу во вкладку
# «Жалобы» (та же таблица complaints, listing_id пустой, reason 'feedback:<вид>'), только вошедшим — видно, кто написал.
FEEDBACK_KINDS = {"idea": "Идея", "ux": "Неудобно", "bug": "Ошибка на сайте", "other": "Другое"}


def api_feedback(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return _err("Войдите, чтобы написать и получить уведомление о решении.", 401)
    if _too_often(request, "feedback", 8, 3600):
        return _err("Вы уже написали несколько сообщений — спасибо! Попробуйте ещё раз через час.", 429)
    body = body or {}
    kind = str(body.get("kind") or "other")
    kind = kind if kind in FEEDBACK_KINDS else "other"
    text = re.sub(r"[ \t]+\n", "\n", str(body.get("text") or "")).strip()[:3000]
    if len(text) < 10:
        return _err("Напишите чуть подробнее — хотя бы одно предложение.")
    where = str(body.get("page") or "").strip()[:300]
    lines = [text]
    if where:
        lines.append(f"Где: {where}")
    if body.get("call_me"):
        lines.append("Можно связаться для уточнения: да")
    conn = db.get()
    conn.execute("INSERT INTO complaints (listing_id, user_id, reason, text, ts) VALUES (NULL,?,?,?,?)",
                 (user["id"], f"feedback:{kind}", "\n".join(lines)[:3500], int(time.time())))
    conn.commit()
    return JSONResponse({"ok": True})


# ─── оплата (подготовлено, выключено) ──────────────────────────────────────
def api_pay(request: Request, body: dict | None = None):
    """GET — тарифы и последний платёж (страница /pay); POST {days} — создать платёж и вернуть ссылку ЮKassa."""
    user, err = _need_user(request)
    if err:
        return err
    if request.method == "GET":
        return JSONResponse({"plans": payments.plans(db.get(), user["id"] if user else None), "enabled": payments.available(),
                             "last": payments.last_status(db.get(), user["id"]) if request.query_params.get("check") else None})
    if not payments.available():
        return _err("Оплата скоро появится.", 503)
    try:
        return JSONResponse({"url": payments.create(db.get(), user["id"], _num((body or {}).get("days"), int))})
    except payments.PayError as e:
        return _err(str(e), 502)


def pay_page(request: Request, body: dict | None = None):
    return _page("pay.html")


def api_yookassa(request: Request, body: dict | None = None):
    """Уведомление ЮKassa. Статус перепроверяется запросом к API ЮKassa."""
    if not payments.available():
        return Response(status_code=404)
    body = body or {}
    pid = str((body.get("object") or {}).get("id", ""))[:64]
    if pid:
        payments.confirm(db.get(), pid)
    return Response(status_code=200)


# ─── админка ───────────────────────────────────────────────────────────────
def _need_admin(request: Request):
    user = current_user(request)
    if user is None or not user["is_admin"]:
        return None, _err("Только для администратора.", 403)
    return user, None


ONLINE_S = 150   # «на сайте сейчас» — был сигнал за последние 2,5 минуты


SESSION_GAP_S = 30 * 60   # перерыв дольше 30 минут — новая сессия (как в статистике Тильды)
_BOT_UA = re.compile(r"bot|crawl|spider|preview|slurp|facebookexternalhit|whatsapp|telegram|curl|python|headless", re.I)


def api_ping(request: Request, body: dict | None = None):
    """Сигнал «я на сайте» раз в минуту с открытой страницы (для админки: кто сейчас на сайте и посещения по дням).
    Ничего лишнего не храним: ключ — хеш сессии, или метка браузера (если человек принял необязательные cookie), или —
    27.10, чтобы считать и гостей без согласия — анонимная метка ДНЯ: хеш (секрет + дата + адрес + браузер); сам адрес не
    хранится, а метка меняется каждые сутки — одного человека в разные дни не связать. presence — сутки, visits_daily — 90 дней."""
    body = body or {}
    ua = request.headers.get("user-agent", "")
    if _BOT_UA.search(ua):
        return JSONResponse({"ok": True})   # роботы и превью ссылок — не посетители
    tok = request.cookies.get(SESSION)
    user = current_user(request) if tok else None
    msk_day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))
    g = str(body.get("g") or "")[:40]
    if user:
        raw = "s:" + tok
    elif len(g) >= 6:
        raw = "g:" + g
    else:
        raw = "a:" + config.SECRET_KEY + msk_day + _ip_key(request) + ua[:200]
    key = hashlib.sha256(raw.encode()).hexdigest()[:24]
    path = str(body.get("path") or "/")[:60].split("?")[0]
    mobile = 1 if re.search(r"Mobi|Android|iPhone", request.headers.get("user-agent", "")) else 0
    now = int(time.time())
    conn = db.get()
    try:
        conn.execute("INSERT OR REPLACE INTO presence (key, user_id, ts, path, mobile) VALUES (?,?,?,?,?)",
                     (key, user["id"] if user else None, now, path, mobile))
        # 27.10 (Артём: «обновляю страницу — счётчик растёт; считать сессии как у Тильды, 30 мин»): сессия — новый заход после
        # перерыва больше SESSION_GAP_S; обновления и переходы внутри 30 минут — та же сессия. Просмотр — только открытие страницы
        # (load=1 в первом сигнале), а не сигнал «я ещё тут» раз в минуту.
        load = 1 if body.get("load") else 0
        conn.execute("""INSERT INTO visits_daily (day, key, user_id, mobile, sessions, last_ts, views) VALUES (?,?,?,?,1,?,?)
                        ON CONFLICT (day, key) DO UPDATE SET pages = pages + 1, views = views + excluded.views,
                          sessions = sessions + (CASE WHEN excluded.last_ts - COALESCE(visits_daily.last_ts, 0) > ? THEN 1 ELSE 0 END),
                          last_ts = excluded.last_ts,
                          user_id = COALESCE(excluded.user_id, visits_daily.user_id)""",
                     (msk_day, key, user["id"] if user else None, mobile, now, load, SESSION_GAP_S))
        conn.execute("INSERT OR IGNORE INTO live_buckets (bucket, key) VALUES (?, ?)", (now // PULSE_STEP, key))
        if now % 50 == 0:
            conn.execute("DELETE FROM live_buckets WHERE bucket < ?", (now // PULSE_STEP - 24,))
            conn.execute("DELETE FROM presence WHERE ts < ?", (now - 86400,))
            conn.execute("DELETE FROM visits_daily WHERE day < ?",
                         (time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600 - 90 * 86400)),))
        conn.commit()
    except sqlite3.OperationalError:   # база занята — не беда, отметимся через минуту
        conn.rollback()
    return JSONResponse({"ok": True})


def _visit_days(conn: sqlite3.Connection, now: int, n: int) -> list[dict]:
    """Посещения по дням (день по Москве) за n дней, новые первыми; дни без посещений — нулями (на графике нет «дыр»)."""
    start = time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600 - (n - 1) * 86400))
    got = {r["day"]: dict(r) for r in conn.execute(
        """SELECT day, SUM(sessions) AS sessions, COUNT(*) AS total, COUNT(DISTINCT user_id) AS users, SUM(user_id IS NULL) AS guests,
                  SUM(mobile) AS mobile, SUM(views) AS views FROM visits_daily WHERE day >= ? GROUP BY day""", (start,))}
    out = []
    for i in range(n):
        d = time.strftime("%Y-%m-%d", time.gmtime(now + 3 * 3600 - i * 86400))
        out.append(got.get(d) or {"day": d, "sessions": 0, "total": 0, "users": 0, "guests": 0, "mobile": 0, "views": 0})
    return out


def _online(conn: sqlite3.Connection) -> dict:
    now = int(time.time())
    rows = conn.execute("""SELECT p.user_id, p.ts, p.path, p.mobile, u.email, u.name, u.is_admin FROM presence p
                           LEFT JOIN users u ON u.id = p.user_id WHERE p.ts >= ? ORDER BY p.ts DESC""", (now - ONLINE_S,)).fetchall()
    users = [r for r in rows if r["user_id"]]
    seen, people = set(), []
    for r in users:
        if r["user_id"] in seen:
            continue
        seen.add(r["user_id"])
        people.append({"name": r["name"] or (r["email"] or "").split("@")[0] or f"#{r['user_id']}", "email": r["email"],
                       "path": r["path"], "mobile": bool(r["mobile"]), "ago": now - r["ts"], "admin": bool(r["is_admin"])})
    day = conn.execute("SELECT COUNT(DISTINCT COALESCE(user_id, key)) FROM presence WHERE ts >= ?", (now - 86400,)).fetchone()[0]
    hour = conn.execute("SELECT COUNT(DISTINCT COALESCE(user_id, key)) FROM presence WHERE ts >= ?", (now - 3600,)).fetchone()[0]
    return {"now": len(seen) + sum(1 for r in rows if not r["user_id"]), "users": len(seen),
            "guests": sum(1 for r in rows if not r["user_id"]), "mobile": sum(1 for r in rows if r["mobile"]),
            "hour": hour, "day": day, "people": people[:50],
            # 27.10: посещения по дням за 30 дней — сессии (перерыв > 30 мин), разные люди (вошедшие + гости), с телефона, просмотры
            "days": _visit_days(conn, now, 30),
            "pages": [dict(r) for r in conn.execute("""SELECT path, COUNT(*) AS n FROM presence WHERE ts >= ?
                                                       GROUP BY path ORDER BY n DESC LIMIT 8""", (now - ONLINE_S,))]}


def api_admin_online(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    return JSONResponse(_online(db.get()))


def api_admin_billing(request: Request, body: dict | None = None):
    """18.10: «Оплатил» — {key, period?} → следующее напоминание через период."""
    _, err = _need_admin(request)
    if err:
        return err
    from . import billing
    body = body or {}
    if not billing.mark_paid(db.get(), str(body.get("key", "")), _num(body.get("period"), int)):
        return _err("Нет такого сервиса.")
    return JSONResponse({"ok": True, "items": billing.status(db.get())})


def api_admin_queue(request: Request, body: dict | None = None):
    """18.10: сброс очереди сообщений — {older_h: 6} (старше 6 часов) или {all: true}."""
    _, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    conn = db.get()
    if body.get("all"):
        n = ingest.skip_queue(conn)
    else:
        h = _num(body.get("older_h"), float)
        if not h or h <= 0:
            return _err("Укажите, старше скольких часов пропустить.")
        n = ingest.skip_queue(conn, h)
    left = conn.execute("SELECT COUNT(*) FROM messages WHERE status = 'new'").fetchone()[0]
    return JSONResponse({"ok": True, "skipped": n, "left": left})


def api_admin_mailtest(request: Request, body: dict | None = None):
    """Админ проверяет почту: письмо с тестовым кодом на любой адрес — и сразу видно, что ответил почтовый сервер."""
    _, err = _need_admin(request)
    if err:
        return err
    to = str((body or {}).get("to") or "").strip()[:120]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
        return _err("Впишите адрес почты.")
    if not mailer.available():
        return JSONResponse({"ok": False, "error": "Почта не настроена: в .env нет SMTP_USER / SMTP_PASSWORD."})
    import secrets
    ok = mailer.send_code(to, f"{secrets.randbelow(900000) + 100000}")   # «123456» фильтры считают тестовым спамом
    return JSONResponse({"ok": ok, "sender": mailer.sender(), "host": config.SMTP_HOST,
                         "error": None if ok else mailer.last_error.get("error")})


def api_admin_overview(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
    now = int(time.time())
    prices = p0fix.prices_report(conn, examples=40)
    p0_report = (json.loads(db.get_state(conn, "p0_report") or "null") or {}) | {
        "prices": prices["mismatch"], "price_examples": prices["examples"],
    }
    catalog = search.catalog_counts(conn, now)
    return JSONResponse({
        "listings": one(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE}"),
        "property_total": catalog["sale"] + catalog["rent"],
        "offer_total": catalog["sale_offers"] + catalog["rent_offers"],
        "pipeline": stats.pipeline(conn, now),
        "life": __import__("app.lifecheck", fromlist=["report"]).report(conn, now),
        "own_match": json.loads(db.get_state(conn, "own_match_report") or "null"),
        "agent_consent": __import__("app.consent", fromlist=["overview"]).overview(conn),   # 19.10: доля подтвердивших агентов
        "billing": __import__("app.billing", fromlist=["status"]).status(conn, now),
        "rules_fix": json.loads(db.get_state(conn, "rules_fix_report") or "null"),
        "datafix": _json_or_none(db.get_state(conn, "datafix_1110_report")),   # 10.11: аренда ×1000, «50/50», другие города
        "rent_leak": json.loads(db.get_state(conn, "rent_leak_report") or "null"),
        "media_strict": _json_or_none(db.get_state(conn, "media_strict_report")),
        "llm_on": __import__("app.llm", fromlist=["available"]).available(),
        # 17.10: фильтр «Ремонт» — сколько объектов разобрано (квартиры и дома на сайте)
        "repair": {k: one(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE} AND l.type IN ('flat','new','house','room') AND {cond}")
                   for k, cond in (("yes", "l.repair = 'yes'"), ("no", "l.repair = 'no'"), ("none", "l.repair IS NULL"))},
        "listings_no_place": one("""SELECT COUNT(*) FROM listings WHERE is_active=1 AND district IS NULL AND complex IS NULL
                                    AND street IS NULL AND settlement IS NULL"""),
        "listings_no_district": one(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE} AND l.district IS NULL"),
        "listings_no_map": one(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE} AND l.lat IS NULL"),
        "listings_feed": one("SELECT COUNT(*) FROM listings WHERE is_active=1 AND source='feed'"),
        "queue": one("SELECT COUNT(*) FROM messages WHERE status='new'"),
        "users": one("SELECT COUNT(*) FROM users"),
        "users_access": one("SELECT COUNT(*) FROM users WHERE MAX(trial_until, paid_until) > ? OR is_admin=1", now),
        "users_paid": one("SELECT COUNT(*) FROM users WHERE paid_until > ?", now),
        "views_24h": one("SELECT COUNT(*) FROM phone_views WHERE ts >= ?", now - 86400),
        "complaints_new": one("SELECT COUNT(*) FROM complaints WHERE status='new'"),
        "optouts": one("SELECT COUNT(*) FROM optout_phones"),
        "wappi_enabled": config.WAPPI_ENABLED, "payments": payments.available(),
        "price": config.SUB_PRICE, "period_days": config.SUB_DAYS,
        "p0_report": p0_report,
        "cx_report": json.loads(db.get_state(conn, "cx_norm_report") or "null"),
        "price_report": json.loads(db.get_state(conn, "price_fix_report") or "null"),
        "geo_cleanup": json.loads(db.get_state(conn, "geo_cleanup_report") or "null"),
        "geo_daily": json.loads(db.get_state(conn, "geo_daily_report") or "null"),
        "feed_synced": int(db.get_state(conn, "feed_synced") or 0),
    })


def api_admin_stats(request: Request, body: dict | None = None):
    """Подробная статистика: добавлено/снято по дням, причины, чаты, качество разбора, пользователи."""
    _, err = _need_admin(request)
    if err:
        return err
    return JSONResponse(stats.collect(db.get()))


def api_admin_users(request: Request, body: dict | None = None):
    """24.10 (Артём: «в админке должны быть видны все пользователи, дата последнего захода и все данные»): все аккаунты
    страницами по 100, сортировка — по последнему заходу (sort=last) или по регистрации (sort=new), сводка сверху."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    qp = request.query_params
    q = f"%{qp.get('q', '').strip().lower()}%"
    order = "COALESCE(u.last_seen, u.created) DESC" if qp.get("sort", "last") == "last" else "u.id DESC"
    page = max(1, _num(qp.get("page"), int) or 1)
    size = 100
    where = """lower(COALESCE(u.tg_username,'') || ' ' || COALESCE(u.email,'') || ' ' || COALESCE(u.phone,'') || ' ' ||
               COALESCE(u.name,'') || ' ' || u.id) LIKE ?"""
    now = int(time.time())
    # 02.11 (Артём: «пользователи — удобнее»): быстрые фильтры-плитки сверху
    flt = {"new7": f"u.created > {now - 7 * 86400}", "seen1": f"u.last_seen > {now - 86400}",
           "seen7": f"u.last_seen > {now - 7 * 86400}", "access": f"MAX(u.trial_until, u.paid_until) > {now}",
           "paid": f"u.paid_until > {now}", "verified": "EXISTS (SELECT 1 FROM agent_phones a WHERE a.user_id = u.id)",
           "noaccess": f"MAX(u.trial_until, u.paid_until) <= {now} AND u.is_admin = 0", "admin": "u.is_admin = 1",
           "blocked": "u.blocked = 1"}.get(qp.get("f", ""))
    if flt:
        where += f" AND {flt}"
    total = conn.execute(f"SELECT COUNT(*) FROM users u WHERE {where}", (q,)).fetchone()[0]
    rows = conn.execute(f"""SELECT u.*,
            (SELECT group_concat(phone, ', ') FROM agent_phones a WHERE a.user_id = u.id) AS verified_phones,
            (SELECT COUNT(*) FROM clients c WHERE c.user_id = u.id) AS n_clients,
            (SELECT COUNT(*) FROM collections k WHERE k.user_id = u.id) AS n_picks,
            (SELECT COUNT(*) FROM favorites f WHERE f.user_id = u.id) AS n_fav,
            (SELECT COUNT(*) FROM saved_searches s WHERE s.user_id = u.id) AS n_saved,
            (SELECT COUNT(*) FROM planner_events e WHERE e.user_id = u.id) AS n_events,
            (SELECT COUNT(*) FROM sessions se WHERE se.user_id = u.id) AS n_sessions,
            (SELECT COALESCE(SUM(amount), 0) FROM payments p WHERE p.user_id = u.id AND p.status = 'succeeded') AS paid_sum,
            (SELECT COUNT(*) FROM listings l WHERE l.owner_user_id = u.id AND l.source = 'own') AS n_own,
            (SELECT r.email FROM users r WHERE r.id = u.referred_by) AS ref_email
        FROM users u WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?""", (q, size, (page - 1) * size)).fetchall()
    one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    summary = {"total": one("SELECT COUNT(*) FROM users"),
               "new_1d": one("SELECT COUNT(*) FROM users WHERE created > ?", now - 86400),
               "new_7d": one("SELECT COUNT(*) FROM users WHERE created > ?", now - 7 * 86400),
               "seen_1d": one("SELECT COUNT(*) FROM users WHERE last_seen > ?", now - 86400),
               "seen_7d": one("SELECT COUNT(*) FROM users WHERE last_seen > ?", now - 7 * 86400),
               "access": one("SELECT COUNT(*) FROM users WHERE MAX(trial_until, paid_until) > ?", now),
               "paid": one("SELECT COUNT(*) FROM users WHERE paid_until > ?", now),
               "verified": one("SELECT COUNT(DISTINCT user_id) FROM agent_phones"),
               "noaccess": one("SELECT COUNT(*) FROM users WHERE MAX(trial_until, paid_until) <= ? AND is_admin = 0", now),
               "admin": one("SELECT COUNT(*) FROM users WHERE is_admin = 1"),
               "blocked": one("SELECT COUNT(*) FROM users WHERE blocked = 1")}
    items = []
    for r in rows:
        d = accounts.user_public_row(r)
        try:
            st = json.loads(r["settings"] or "{}")
        except (TypeError, ValueError):
            st = {}
        d.update({k: r[k] for k in ("verified_phones", "n_clients", "n_picks", "n_fav", "n_saved", "n_events", "n_sessions",
                                    "paid_sum", "n_own", "ref_email", "consent_at")},
                 mail_off=bool(st.get("mail_off")), login="телефон" if r["phone"] and not r["email"] else
                 "почта" if r["email"] else "Telegram" if r["tg_id"] else "промокод")
        items.append(d)
    return JSONResponse({"items": items, "total": total, "page": page, "pages": (total + size - 1) // size, "summary": summary})


def api_admin_user_action(request: Request, body: dict | None = None):
    admin, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    uid = int(request.path_params["id"])
    if accounts.get_user(conn, uid) is None:
        return _err("не найдено", 404)
    body = body or {}
    action = body.get("action")
    if action == "extend":
        accounts.extend(conn, uid, max(1, min(_num(body.get("days"), int) or 7, 3650)))
    elif action == "reset":
        conn.execute("UPDATE users SET paid_until = 0, trial_until = 0 WHERE id = ?", (uid,))
    elif action in ("block", "unblock"):
        if uid == admin["id"]:
            return _err("Нельзя заблокировать себя.")
        conn.execute("UPDATE users SET blocked = ? WHERE id = ?", (1 if action == "block" else 0, uid))
        if action == "block":
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
    elif action in ("admin", "unadmin"):
        if uid == admin["id"]:
            return _err("Нельзя снять права с себя.")
        conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if action == "admin" else 0, uid))
    else:
        return _err("Неизвестное действие.")
    conn.commit()
    return JSONResponse({"ok": True, "user": accounts.user_public_row(accounts.get_user(conn, uid))})


def api_admin_promos(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        body = body or {}
        try:
            code = accounts.create_promo(conn, max(1, min(_num(body.get("days"), int) or 7, 3650)),
                                         max(1, min(_num(body.get("max_uses"), int) or 1, 100000)),
                                         str(body.get("note", ""))[:200], (str(body.get("code") or "")[:40] or None))
        except Exception:  # noqa: BLE001 — например, такой код уже есть
            return _err("Не получилось создать промокод (возможно, такой уже есть).")
        return JSONResponse({"code": code})
    if request.method == "DELETE":
        conn.execute("DELETE FROM promo_codes WHERE code = ?", (request.query_params.get("code", "").upper(),))
        conn.commit()
        return JSONResponse({"ok": True})
    rows = conn.execute("SELECT * FROM promo_codes ORDER BY created DESC").fetchall()
    return JSONResponse({"items": [dict(r) for r in rows]})


def api_admin_optouts(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        body = body or {}
        if body.get("remove"):
            conn.execute("DELETE FROM optout_phones WHERE phone = ?", (str(body["remove"]),))
            conn.commit()
        elif not accounts.add_optout(conn, str(body.get("phone", "")), "admin"):
            return _err("Не похоже на номер телефона.")
        return JSONResponse({"ok": True})
    rows = conn.execute("SELECT * FROM optout_phones ORDER BY ts DESC").fetchall()
    return JSONResponse({"items": [dict(r) for r in rows]})


def api_admin_complaints(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        body = body or {}
        res = complaint_decide(conn, _num(body.get("id"), int) or 0,
                               str(body.get("action") or ("hide" if body.get("hide_listing") else "done")))
        if res.get("error"):
            return _err(res["error"])
        _bump_cache()
        return JSONResponse(res)
    qp = request.query_params
    show = qp.get("status", "new")
    lid = _num(qp.get("listing"), int)
    where, args = ("c.listing_id = ?", [lid]) if lid else \
        ("c.status = 'new'", []) if show == "new" else ("c.status != 'new'", []) if show == "done" else \
        ("c.reason LIKE 'feedback:%'", []) if show == "feedback" else ("1", [])
    counts = {r[0]: r[1] for r in conn.execute(
        "SELECT CASE WHEN status = 'new' THEN 'new' ELSE 'done' END, COUNT(*) FROM complaints GROUP BY 1")}
    fb = conn.execute("SELECT COUNT(*) FROM complaints WHERE reason LIKE 'feedback:%' AND status = 'new'").fetchone()[0]
    return JSONResponse({"items": complaints_list(conn, where, args),
                         "counts": {"new": counts.get("new", 0), "done": counts.get("done", 0), "feedback": fb}})


# 02.11 (Артём): жалобу разбирает админ. Решения: оставить как есть / исправлено / снять с сайта / удалить навсегда / вернуть на сайт
COMPLAINT_ACTIONS = {"keep": "kept", "reject": "rejected", "done": "done", "hide": "hidden",
                     "delete": "deleted", "restore": "restored", "reopen": "new"}


def _record_complaint_decisions(conn, status: str, where: str, params: tuple) -> None:
    decided_at = None if status == "new" else int(time.time())
    rows = conn.execute(f"""UPDATE complaints SET status = ?, decided_at = ?
                            WHERE status != ? AND ({where})
                            RETURNING id, listing_id, user_id, reason, text""",
                        (status, decided_at, status, *params)).fetchall()
    for row in rows:
        notices.complaint_result(conn, row, status)


def complaint_decide(conn, cid: int, action: str) -> dict:
    status = COMPLAINT_ACTIONS.get(action)
    if status is None:
        return {"error": "Неизвестное действие."}
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT listing_id FROM complaints WHERE id = ?", (cid,)).fetchone()
        if row is None:
            return {"error": "Жалоба не найдена."}
        lid = row["listing_id"]
        listing = conn.execute("SELECT is_active, hidden_reason FROM listings WHERE id = ?", (lid,)).fetchone() if lid else None
        bulk = action in ("hide", "delete", "restore")
        if bulk and not listing:
            return {"error": "Объект не найден."}
        if action == "hide":
            conn.execute("""UPDATE listings SET is_active = 0, hidden_reason = 'admin' WHERE id = ? AND is_active = 1""", (lid,))
        elif action == "delete":
            ingest.ban_listing(conn, lid, commit=False)
        elif action == "restore":
            if conn.execute("SELECT 1 FROM banned WHERE listing_id = ?", (lid,)).fetchone():
                ingest.unban_listing(conn, lid, commit=False)
            elif not listing["is_active"]:
                if listing["hidden_reason"] not in (None, "", "admin"):
                    return {"error": "Объект нельзя вернуть из этой жалобы."}
                conn.execute("UPDATE listings SET is_active = 1, hidden_reason = NULL WHERE id = ?", (lid,))
        if bulk:
            _record_complaint_decisions(conn, status, "listing_id = ? AND (status = 'new' OR id = ?)", (lid, cid))
        else:
            _record_complaint_decisions(conn, status, "id = ?", (cid,))
        if lid and status != "new":
            conn.execute("""UPDATE listings SET addr_complaint = NULL WHERE id = ? AND EXISTS
                            (SELECT 1 FROM complaints c WHERE c.id = listings.addr_complaint AND c.status != 'new')""", (lid,))
        active = (action == "restore") if bulk else bool(listing and listing["is_active"])
        return {"ok": True, "status": status, "listing_active": active}


def complaints_list(conn, where: str = "1", args=(), limit: int = 300) -> list[dict]:
    # 29.10 (Артём: «в жалобах должно быть видно, какой номер её подаёт»): кто подал — имя, почта, номер аккаунта и подтверждённые номера
    rows = conn.execute(f"""SELECT c.*, l.title, l.photos, l.price, l.deal, l.is_active AS l_active, l.hidden_reason AS l_reason,
                                  (SELECT COUNT(*) FROM complaints c2 WHERE c2.listing_id = c.listing_id) AS n_same,
                                  u.name AS u_name, u.email AS u_email, u.phone AS u_phone,
                                  (SELECT GROUP_CONCAT(a.phone, ',') FROM agent_phones a WHERE a.user_id = c.user_id) AS u_phones
                           FROM complaints c LEFT JOIN listings l ON l.id = c.listing_id LEFT JOIN users u ON u.id = c.user_id
                           WHERE {where} ORDER BY c.status = 'new' DESC, c.ts DESC LIMIT ?""", (*args, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        phones = list(dict.fromkeys([p for p in [d.pop("u_phone")] + (d.pop("u_phones") or "").split(",") if p]))
        d["who"] = {"name": d.pop("u_name"), "email": d.pop("u_email"), "phones": [_pretty_phone(p) for p in phones],
                    "tel": phones} if d.get("user_id") else None
        d["listing_state"] = None if d["l_active"] is None else "active" if d["l_active"] else \
            "deleted" if d["l_reason"] == "admin" and conn.execute("SELECT 1 FROM banned WHERE listing_id = ?", (d["listing_id"],)).fetchone() \
            else "hidden" if d["l_reason"] == "admin" else "gone"
        out.append(d)
    return out


# ─── заметки и подписки на поиск ───────────────────────────────────────────
def api_note(request: Request, body: dict | None = None):
    user, err = _need_access(request, "CRM")
    if err:
        return err
    body = body or {}
    hooks.set_note(db.get(), user["id"], int(request.path_params["id"]),
                   str(body["text"]) if "text" in body else None,
                   str(body.get("status") or "") if "status" in body else "keep")
    return JSONResponse({"ok": True})


def api_worklog(request: Request, body: dict | None = None):
    """Журнал работы по объекту: POST {listing_id, text, kind, client_id?, pick_id?}; DELETE {id}; GET ?listing=."""
    user, err = _need_access(request, "Журнал работы")
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "DELETE":
        worklog.delete(conn, user["id"], _num(body.get("id"), int) or 0)
        return JSONResponse({"ok": True})
    if request.method == "POST":
        if _too_often(request, "worklog", 600, 3600):
            return _err("Слишком часто — попробуйте позже.", 429)
        res = worklog.add(conn, user["id"], _num(body.get("listing_id"), int) or 0, str(body.get("text") or ""),
                          str(body.get("kind") or "note"), body.get("client_id"), body.get("pick_id"))
        if "error" in res:
            return _err(res["error"])
    lid = _num(request.query_params.get("listing") or body.get("listing_id"), int) or 0
    return JSONResponse({"items": worklog.for_listing(conn, user["id"], lid), "ctx": worklog.context(conn, user["id"], lid)})


def api_saved(request: Request, body: dict | None = None):
    user, err = _need_access(request, "Сохранённые поиски")
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "POST":
        if _too_often(request, "saved", 30, 3600):
            return _err("Слишком часто — попробуйте позже.", 429)
        res, why = hooks.save_search(conn, user, str(body.get("query", ""))[:2000], TYPE_LABELS,
                                     str(body.get("page", ""))[:2000])
        if res is None:
            return _err(why)
        return JSONResponse({"saved": res, "text": why, "items": hooks.list_saved(conn, user["id"])})
    if request.method == "DELETE":
        hooks.delete_saved(conn, user["id"], _num(body.get("id"), int) or 0)
    return JSONResponse({"items": hooks.list_saved(conn, user["id"])})


def _notify_kinds() -> list[dict]:
    return [{"kind": k, "title": t, "hint": h} for k, t, h in notices.USER_KINDS]


def api_notices(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    access = accounts.has_access(user)
    if request.method == "POST":
        notices.mark_read(conn, user["id"], _num((body or {}).get("id"), int), access=access)
        return JSONResponse({"ok": True, "unread": notices.unread(conn, user["id"], access=access)})
    if access:
        try:
            hooks.check_user(conn, user["id"])   # не ждём фоновой проверки
        except sqlite3.OperationalError:
            log.warning("уведомления: база занята, покажу то, что есть")
    favs = conn.execute("""SELECT COUNT(*), SUM(l.is_active) FROM favorites f JOIN listings l ON l.id = f.listing_id
                           WHERE f.user_id = ?""", (user["id"],)).fetchone()
    own = conn.execute("SELECT COUNT(*) FROM listings WHERE owner_user_id = ? AND is_active = 1", (user["id"],)).fetchone()[0]
    st = settings.get(conn, user["id"])
    return JSONResponse({"items": notices.items(conn, user["id"], access=access),
                         "unread": notices.unread(conn, user["id"], access=access), "access": access,
                         "saved": hooks.list_saved(conn, user["id"]) if access else [],
                         "favorites": favs[0], "favorites_active": favs[1] or 0,
                         "own": own, "email": user["email"], "access_until": accounts.access_until(user),
                         "is_admin": bool(user["is_admin"]), "notify_kinds": _notify_kinds(),
                         "notify_off": st["notify_off"], "mail_off": bool(st["mail_off"])})


def api_notices_peek(request: Request, body: dict | None = None):
    """Для колокольчика в шапке: сколько непрочитанных и 3 самых свежих непрочитанных (быстро, без проверок)."""
    user = current_user(request)
    if user is None:   # гость: ответ «не вошёл» без ошибки — колокольчик перестаёт спрашивать
        return JSONResponse({"guest": True, "unread": 0, "latest": []})
    conn = db.get()
    access = accounts.has_access(user)
    return JSONResponse({"unread": notices.unread(conn, user["id"], access=access),
                         "latest": notices.items(conn, user["id"], 3, access=access, unread_only=True)})


def notices_page(request: Request, body: dict | None = None):
    return _page("notify.html")


def _need_access(request: Request, feature: str = "Подборки для клиентов"):
    """Вошёл и есть доступ (подписка / пробный период / админ)."""
    user, err = _need_user(request)
    if err:
        return None, err
    if not accounts.has_access(user):
        return None, JSONResponse({"detail": f"{feature} — по подписке. Оформите доступ.",
                                   "subscription_required": True}, status_code=403)
    return user, None


def api_picks(request: Request, body: dict | None = None):
    """Мои подборки: GET — список; POST — создать/изменить {id?, title, note, contact_name, contact_phone, listing_id?};
    DELETE {id}."""
    user, err = _need_access(request)
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "DELETE":
        picks.delete(conn, user["id"], int(body.get("id") or 0))
        return JSONResponse({"ok": True})
    if request.method == "POST":
        if _too_often(request, "picks", 300, 3600):
            return _err("Слишком часто — попробуйте позже.", 429)
        if body.get("sent_token"):   # 24.10b: ссылку скопировали / отправили — «Добавлен» → «Отправлен»
            return JSONResponse({"ok": True, "sent": picks.mark_sent(conn, user["id"], str(body["sent_token"])[:40])})
        if "client_name" in body and not body.get("id"):   # 24.10: новая подборка = клиент (есть — его подборка)
            res = picks.for_client_name(conn, user, body.get("client_name"))
        else:
            res = picks.save(conn, user, body)
        return _err(res["error"]) if "error" in res else JSONResponse({"pick": res})
    lid = _num(request.query_params.get("listing"), int)
    return JSONResponse({"items": picks.mine(conn, user["id"]),
                         "with": picks.with_listing(conn, user["id"], lid) if lid else []})


def api_pick_items(request: Request, body: dict | None = None):
    """Объект в подборку / из подборки {listing_id, add, note?} или порядок {order: [...]}."""
    user, err = _need_access(request)
    if err:
        return err
    body = body or {}
    cid = int(request.path_params["id"])
    if "order" in body:
        res = picks.move(db.get(), user["id"], cid, [int(x) for x in body["order"] if str(x).isdigit()])
    elif "replace" in body:   # снятый объект → похожий на то же место
        res = picks.replace(db.get(), user["id"], cid, _num(body.get("replace"), int) or 0, _num(body.get("listing_id"), int) or 0)
    elif "photo" in body or "photo_del" in body:   # свои фото к объекту в подборке
        res = picks.item_photo(db.get(), user["id"], cid, int(body.get("listing_id") or 0),
                               data_url=body.get("photo"), remove=body.get("photo_del"))
    elif "photo_order" in body or "photo_hide" in body or "photo_unhide" in body:   # 18.10: порядок фото для клиента
        po = body.get("photo_order")
        res = picks.item_photo(db.get(), user["id"], cid, int(body.get("listing_id") or 0),
                               order=[str(x) for x in po][:60] if isinstance(po, list) else None,
                               hide=str(body.get("photo_hide") or "") or None, unhide=str(body.get("photo_unhide") or "") or None)
    elif "point" in body or "point_off" in body or "point_reset" in body:   # 24.10f: точка объекта для клиента
        res = picks.item_point(db.get(), user["id"], cid, int(body.get("listing_id") or 0), point=body.get("point"),
                               off=bool(body["point_off"]) if "point_off" in body else None, reset=bool(body.get("point_reset")))
    elif "status" in body:   # статус объекта в подборке клиента (понравился, не подходит, показ…)
        res = picks.set_status(db.get(), user["id"], cid, int(body.get("listing_id") or 0), str(body["status"]))
    else:
        price = None
        if "price" in body:   # своя цена для клиента: число в рублях, 0 / пусто — как в объявлении
            price = _num(body.get("price"), int) or 0
        res = picks.set_item(db.get(), user["id"], cid, int(body.get("listing_id") or 0), bool(body.get("add", True)),
                             body.get("note"), text=body["text"] if "text" in body else None,
                             price=price, hide_price=bool(body["hide_price"]) if "hide_price" in body else None)
    return _err(res["error"]) if "error" in res else JSONResponse(res)


# Роботы, которые открывают ссылку ради превью (WhatsApp, Telegram, VK…), и поисковики — это не клиент
_PREVIEW_BOT = re.compile(r"bot\b|bot/|crawl|spider|preview|whatsapp/|telegrambot|facebookexternalhit|vkshare|skypeuripreview|"
                          r"slack|discord|viber|yandex|google|bing|headless|python|curl|wget|okhttp|java/", re.I)
PV_COOKIE = "pv"


def api_pick_similar(request: Request, body: dict | None = None):
    """Снятый объект в подборке → 3 похожих на сайте (агенту, для замены в один клик)."""
    user, err = _need_access(request)
    if err:
        return err
    return JSONResponse({"items": picks.similar(db.get(), user["id"], int(request.path_params["id"]),
                                                _num(request.query_params.get("listing"), int) or 0)})


def api_pick_react(request: Request, body: dict | None = None):
    """Ответ клиента со страницы подборки: {listing_id, kind: like|no|want_show|question, text?, phone?}."""
    if _too_often(request, "react", 120, 3600):
        return _err("Слишком часто — попробуйте позже.", 429)
    body = body or {}
    device, _ = _device(request)
    conn = db.get()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        res = picks.react(conn, request.path_params["token"], _num(body.get("listing_id"), int) or 0, str(body.get("kind") or ""),
                          str(body.get("text") or ""), str(body.get("phone") or ""), device)
    if "error" in res:
        return _err(res["error"])
    resp = JSONResponse(res)
    if request.cookies.get(PV_COOKIE) != device and request.cookies.get("ck") == "all":
        resp.set_cookie(PV_COOKIE, device, max_age=365 * 86400, httponly=True, samesite="lax",
                        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https")
    return resp


def _device(request: Request) -> tuple[str, bool]:
    """Метка устройства клиента подборки: с согласием на cookie — кука pv (надолго); без согласия — ничего не храним
    в браузере, метка считается из браузера и адреса (только для «уже ответил» и уникальных просмотров)."""
    d = request.cookies.get(PV_COOKIE) or ""
    if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", d):
        return d, False
    if request.cookies.get("ck") == "all":
        return secrets.token_urlsafe(16), True
    import hashlib
    raw = "|".join((request.headers.get("user-agent", ""), request.headers.get("accept-language", ""),
                    request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "")))
    return "h" + hashlib.sha256((config.SECRET_KEY + raw).encode()).hexdigest()[:22], False


def api_cookie_consent(request: Request, body: dict | None = None):
    """17.10: согласие на cookie (web/cookies.js). all — можно необязательные (статистика, приглашение коллеги);
    need — только необходимые: необязательные удаляем. Выбор пишем в журнал (когда, что, кто) — подтверждение согласия."""
    body = body or {}
    choice = "all" if body.get("choice") == "all" else "need"
    u = current_user(request)
    conn = db.get()
    conn.execute("INSERT INTO cookie_consents (ts, choice, user_id) VALUES (?,?,?)", (int(time.time()), choice, u["id"] if u else None))
    conn.commit()
    resp = JSONResponse({"ok": True, "choice": choice})
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie("ck", choice, max_age=365 * 86400, samesite="lax", secure=secure)   # читает и cookies.js
    if choice == "all":
        ref = re.sub(r"[^\w-]", "", str(body.get("ref") or ""))[:20]
        if ref:
            resp.set_cookie("ref", ref, max_age=30 * 86400, httponly=True, samesite="lax", secure=secure)
    else:
        resp.delete_cookie("ref")
        resp.delete_cookie(PV_COOKIE)
    return resp


def api_pick_public(request: Request, body: dict | None = None):
    """Подборка для клиента. Открытие засчитываем честно: не агент («Как видит клиент» — ?as=agent), не вошедший
    пользователь сервиса, не робот-превью мессенджера; уникальные — по метке устройства (кука pv), раз в день."""
    ua = request.headers.get("user-agent", "")
    count = (current_user(request) is None and request.query_params.get("as") != "agent"
             and bool(ua) and not _PREVIEW_BOT.search(ua))
    device, new_device = _device(request)
    new_device = new_device and count
    d = picks.public(db.get(), request.path_params["token"], count_view=count, device=device)
    if not d:
        return _err("Подборка не найдена или удалена.", 404)
    resp = JSONResponse(d)
    if new_device:
        resp.set_cookie(PV_COOKIE, device, max_age=365 * 86400, httponly=True, samesite="lax",
                        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https")
    return resp


def pick_page(request: Request, body: dict | None = None):
    """Страница подборки для клиента + превью ссылки в мессенджерах (название, число объектов, фото)."""
    host = request.headers.get("host", "").split(":")[0].lower()
    if config.PICK_DOMAIN and host != config.PICK_DOMAIN:   # клиент не должен видеть адрес сервиса
        return RedirectResponse(f"{config.PICK_URL}/c/{request.path_params['token']}", status_code=301)
    html_text = (WEB / "pick.html").read_text(encoding="utf-8")
    d = picks.public(db.get(), request.path_params["token"], count_view=False)
    if d:
        esc = lambda v: html.escape(str(v), quote=True)  # noqa: E731
        n = len(d["items"])
        photo = d["style"]["cover"] or next((i["photos"][0] for i in d["items"] if i["photos"]), "/static/house.svg")
        if photo.startswith("/"):
            photo = config.PICK_URL + photo
        who = f" · {d['contact_name']}" if d["contact_name"] else ""
        desc = f"{n} {'объект' if n % 10 == 1 and n % 100 != 11 else 'объекта' if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else 'объектов'}{who}"
        meta = (f'<meta property="og:type" content="website"><meta property="og:title" content="{esc(d["title"])}">'
                f'<meta property="og:description" content="{esc(desc)}"><meta property="og:image" content="{esc(photo)}">')
        html_text = html_text.replace("<title>Подборка</title>", f"<title>{esc(d['title'])}</title>{meta}", 1)
    return Response(html_text, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


def cabinet_page(request: Request, body: dict | None = None):
    return _page("cabinet.html")


def picks_page(request: Request, body: dict | None = None):
    return _page("picks.html")


def work_page(request: Request, body: dict | None = None):
    return _page("work.html")


def compare_page(request: Request, body: dict | None = None):
    return _page("compare.html")


def settings_page(request: Request, body: dict | None = None):
    return _page("settings.html")


def service_worker(request: Request, body: dict | None = None):
    """Помощник приложения на телефоне (web/sw.js) — с корня сайта, всегда свежий."""
    return FileResponse(WEB / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


def my_page(request: Request, body: dict | None = None):
    return _page("my.html")   # «Мои объекты» и правка объявления (/my/edit) — одна страница, вид выбирает my.js


def api_settings(request: Request, body: dict | None = None):
    """Настройки аккаунта: GET — всё; POST {поля} — сохранить; {cover: dataURL} — обложка подборок;
    {action: "logout_all"} — выйти на всех устройствах (кроме этого)."""
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "POST":
        if body.get("action") == "logout_all":
            keep = accounts._hash(request.cookies.get(SESSION) or "")
            n = conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user["id"], keep)).rowcount
            conn.commit()
            return JSONResponse({"ok": True, "closed": n})
        if "cover" in body or "photo" in body:   # обложка подборок или ваше фото рядом с номером (видит клиент)
            if _too_often(request, "cover", 20, 3600):
                return _err("Слишком много фото за час.", 429)
            url, why = settings.save_cover(str(body.get("cover") or body.get("photo") or ""))
            if not url:
                return _err(why)
            body = {"pick_cover" if "cover" in body else "pick_photo": url}
        settings.save(conn, user["id"], body)
    st = settings.get(conn, user["id"])
    sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user["id"],)).fetchone()[0]
    return JSONResponse({"settings": st, "name": accounts.get_user(conn, user["id"])["name"] or "", "notify_kinds": _notify_kinds(),
                         "email": user["email"], "colors": settings.COLORS, "pick_url": config.PICK_URL,
                         "pick_domain": bool(config.PICK_DOMAIN), "session_days": accounts.SESSION_DAYS, "sessions": sessions})


def requests_page(request: Request, body: dict | None = None):
    # 19.10: страница открыта всем — без подписки на ней приглашение (число запросов есть, самих запросов нет)
    return _page("requests.html")


def api_requests(request: Request, body: dict | None = None):
    """Лента запросов покупателей. 19.10 (Артём): всем с подпиской (было — только админу); админ удаляет запрос
    (POST {id, delete: true}). Без подписки — только число запросов и приглашение оформить доступ."""
    user = current_user(request)
    conn = db.get()
    if request.method == "POST":
        if not user or not user["is_admin"]:
            return _err("Только для администратора.", 403)
        rid = _num((body or {}).get("id"), int) or 0
        return JSONResponse({"ok": buyers.remove(conn, rid)})
    if not user or not accounts.has_access(user):
        s = buyers.summary(conn, None)
        return JSONResponse({"locked": True, "guest": not user, "total": s["total"], "new_24h": s["new_24h"],
                             "items": [], "stale_days": buyers.STALE_DAYS})
    q = request.query_params
    d = buyers.feed(conn, True, q.get("deal", ""), q.get("district", ""), _num(q.get("rooms"), int), q.get("q", ""),
                    _num(q.get("page"), int) or 1, user_id=user["id"], first=_num(q.get("id"), int))
    d["admin"] = bool(user["is_admin"])
    d["publish"] = buyers.publish_state(conn, user["id"])   # 24.10b: «Опубликовать свой запрос»
    return JSONResponse(d)


def api_export_requests(request: Request, body: dict | None = None):
    """11.11: новые запросы покупателей для Google Таблицы рассылки (Apps Script забирает сам по расписанию).
    Только с ключом EXPORT_KEY из .env (заголовок X-Export-Key); ключа нет или короче 20 знаков — выгрузки нет."""
    key = config.EXPORT_KEY
    if len(key) < 20:
        return _err("Не найдено.", 404)
    if _too_often(request, "export", 120, 3600, who=_ip_key(request)):
        return _err("Слишком часто.", 429)
    if not hmac.compare_digest(request.headers.get("x-export-key", ""), key):
        return _err("Неверный ключ.", 403)
    q = request.query_params
    return JSONResponse(reqexport.export(db.get(), _num(q.get("after"), int) or 0, _num(q.get("limit"), int) or 200))


def planner_page(request: Request, body: dict | None = None):
    return _page("planner.html")


def api_planner(request: Request, body: dict | None = None):
    """Планер: GET — всё для страницы; POST — сохранить событие {…} / отметить {id, done}; DELETE {id}."""
    user, err = _need_access(request, "Планер")
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "DELETE":
        planner.delete_event(conn, user["id"], int(body.get("id") or 0))
        return JSONResponse({"ok": True})
    if request.method == "POST":
        if set(body) == {"id", "done"}:
            planner.set_done(conn, user["id"], int(body["id"]), bool(body["done"]))
            return JSONResponse({"ok": True})
        if set(body) == {"id", "ts"}:   # перетащили на другой день
            ok = planner.move(conn, user["id"], int(body["id"]), int(body["ts"]))
            return JSONResponse({"ok": True}) if ok else _err("Не получилось перенести.")
        if _too_often(request, "planner", 300, 3600):
            return _err("Слишком часто — попробуйте позже.", 429)
        res = planner.save_event(conn, user["id"], body)
        return _err(res["error"]) if "error" in res else JSONResponse({"event": res})
    q = request.query_params
    if q.get("from") and q.get("to"):
        frm, to = int(q["from"]), int(q["to"])
        return JSONResponse({"events": planner.events(conn, user["id"], frm, to),
                             "stats": planner.month_stats(conn, user["id"], frm, to)})
    return JSONResponse(planner.overview(conn, user["id"]))


def api_planner_note(request: Request, body: dict | None = None):
    user, err = _need_access(request, "Планер")
    if err:
        return err
    if _too_often(request, "pnote", 600, 3600):
        return _err("Слишком часто — попробуйте позже.", 429)
    res = planner.save_note(db.get(), user["id"], body or {})
    return _err(res["error"]) if "error" in res else JSONResponse({"note": res})


def api_planner_ics(request: Request, body: dict | None = None):
    """Одно событие .ics (кнопка «В календарь телефона»)."""
    user, err = _need_access(request, "Планер")
    if err:
        return err
    text = planner.ics(db.get(), user["id"], int(request.path_params["id"]))
    return Response(text, media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="1plus1-{request.path_params["id"]}.ics"'})


def planner_feed(request: Request, body: dict | None = None):
    """Подписка календаря телефона: /planner/<id>-<подпись>.ics — без входа, по секретной ссылке."""
    uid, token = int(request.path_params["uid"]), request.path_params["token"]
    if not planner.check_feed(uid, token):
        return Response("not found", status_code=404)
    conn = db.get()
    if not accounts.has_access(accounts.get_user(conn, uid)):
        return Response("Планер доступен с подпиской.", status_code=403)
    return Response(planner.ics(conn, uid), media_type="text/calendar; charset=utf-8")


def market_page(request: Request, body: dict | None = None):
    return _page("market.html")


def api_market(request: Request, body: dict | None = None):
    """Аналитика рынка: медианы по районам и ЖК, динамика. 18.10 (приёмка п. 11, решение Артёма — вариант Б): гостю и без
    доступа — только районы и цена по городу; ЖК и динамика за неделю/месяц — с подпиской (так и обещано на /pay)."""
    resp = _cached(request, lambda: market.report(db.get(), request.query_params.get("deal", "sale"),
                                                  rooms=_num(request.query_params.get("rooms"), int)), ttl=600)   # рынок меняется за сутки
    if has_access(request):
        return resp
    d = json.loads(resp.body)
    d["complexes"], d["locked"] = [], True
    for row in [d.get("city") or {}] + (d.get("districts") or []):
        row["ch7"] = row["ch30"] = None
    return JSONResponse(d)


def saved_off_page(request: Request, body: dict | None = None):
    q = request.query_params
    ok = hooks.unsubscribe(db.get(), _num(q.get("s"), int) or 0, q.get("t", ""))
    text = "Готово — письма по этому поиску больше не придут." if ok else "Ссылка устарела или неверна."
    html = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>1+1</title><body style="font:18px system-ui;background:#035352;color:#F3E8BC;display:grid;'
            f'place-items:center;min-height:90vh;text-align:center;padding:16px"><div><h1>1+1</h1><p>{text}</p>'
            f'<p><a style="color:#F3E8BC" href="/">К поиску</a></p></div>')
    return Response(html, media_type="text/html; charset=utf-8")


# ─── кабинет агента ────────────────────────────────────────────────────────
def _agent_items(conn, user) -> list[dict]:
    from . import listingstats
    rows = agent.my_listings(conn, user["id"])
    stats = listingstats.for_listings(conn, [r for r in rows if r["is_active"]][:300])   # 19.10: просмотры, номер, подборки
    access = accounts.has_access(user)
    out = []
    for r in rows:
        it = search.row_to_item(r, access)
        it.update(listing_video.fields(r))
        it["can_edit"], it["edit_reason"] = agent.can_edit(conn, user, r)
        it["live_until"], it["delete_at"] = agent.lifecycle(r)
        it["stats"] = stats.get(r["id"])
        it["geo_mine"] = r["geo_src"] == "agent"   # точку поставил сам агент — её можно убрать
        it["geo_locked"] = r["geo_status"] in ("manual", "feed")
        if r["source"] == "own":
            it["own_repair"] = r["own_repair"]
            it["hot_enabled"] = bool(r["hot_enabled"])
            it["hot"] = hooks.is_hot(dict(r))
        out.append(it)
    return out


def _signup_choice(conn, user_id: int) -> dict | None:
    from . import consent
    return consent.signup_choice(conn, user_id)


def api_agent(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    return JSONResponse({
        "phones": agent.verified_phones(conn, user["id"]), "verify_number": config.VERIFY_NUMBER,
        "channels": config.VERIFY_CHANNELS, "access": accounts.has_access(user),
        # способы подтверждения номера: звонок — основной (если подключён SMS.ru), код в MAX — запасной
        "verify_methods": [m for m, on in (("call", callcheck.enabled()), ("max", bool(config.VERIFY_NUMBER))) if on],
        "own_days": config.OWN_LISTING_DAYS, "max_photos": config.MAX_PHOTOS, "items": _agent_items(conn, user),
        "archive_days": config.ARCHIVE_DAYS,
        "max_video_bytes": listing_video.MAX_BYTES, "max_draft_photo_data": agent.MAX_DRAFT_PHOTO_DATA, "point_box": agent.POINT_BOX,
        "signup_consent": _signup_choice(conn, user["id"]),
    })


def api_agent_consent(request: Request, body: dict | None = None):
    """19.10 (приёмка, раздел 7): согласие агента. GET — номера и их согласия; POST {phone, publish, license, show_name,
    allow_max} — сохранить (в журнал); POST {phone, revoke: true} — отозвать, номер скрыт сразу."""
    from . import consent
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        b = body or {}
        phone = str(b.get("phone", ""))[:40]
        if b.get("revoke"):
            res = consent.revoke(conn, user["id"], phone)
        else:
            ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else ""))
            res = consent.give(conn, user["id"], phone, bool(b.get("publish")), bool(b.get("license")),
                               bool(b.get("show_name", True)), bool(b.get("allow_max", True)), ip)
        if "error" in res:
            return _err(res["error"])
        _bump_cache()
        return JSONResponse({**res, "phones": consent.status(conn, user["id"])})
    return JSONResponse({"phones": consent.status(conn, user["id"]), "bonus_days": consent.BONUS_DAYS, "version": consent.VERSION,
                         "signup": consent.signup_choice(conn, user["id"]),
                         "verify_methods": [m for m, on in (("call", callcheck.enabled()), ("max", bool(config.VERIFY_NUMBER))) if on]})


def api_agent_verify(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    if request.method == "GET":
        ph = request.query_params.get("phone", "")
        if request.query_params.get("method") == "call":   # звонок: спрашиваем SMS.ru (не чаще раза в 3 с)
            db.flush(conn)
            return JSONResponse({"status": agent.call_status(conn, user["id"], ph) or "expired"})
        return JSONResponse({"status": agent.verification_status(conn, user["id"], ph)})
    if (body or {}).get("method") == "call":   # 17.10: подтвердить звонком (основной способ)
        if not callcheck.enabled():
            return _err("Подтверждение звонком ещё не подключено — подтвердите кодом в MAX.", 503)
        if _too_often(request, "agent_call", 6, 3600):
            return _err("Слишком много попыток — попробуйте через час.", 429)
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else ""))[:45]
        res, why = agent.start_call(conn, user["id"], str((body or {}).get("phone", ""))[:40], ip)
        return JSONResponse(res) if res else _err(why)
    if (body or {}).get("check"):   # «Я отправил — проверить»: читаем личку сразу, не ждём фонового цикла
        phone = str(body.get("phone", ""))[:40]
        if agent.verification_status(conn, user["id"], phone) != "pending":
            return JSONResponse(agent.check_result(conn, user["id"], phone, [], {}))
        if _too_often(request, "agent_check", 30, 900):
            return _err("Слишком часто — подождите пару минут.", 429)
        db.flush(conn)
        info = wappi.check_now(conn)
        res = agent.check_result(conn, user["id"], phone, wappi.seen_codes, info)
        if res.get("seen_code") and res["status"] == "pending":   # код пришёл, но не подошёл — сообщим админу
            db.flush(conn)
            notify.alert(conn, f"verify_phone:{user['id']}",
                         f"Агент (аккаунт {user['id']}) прислал код подтверждения, но номер не совпал или не виден: {res['detail']}",
                         every_s=3600)
        return JSONResponse(res)
    if not config.VERIFY_NUMBER:
        return _err("Подтверждение номера ещё не настроено. Напишите нам.", 503)
    if _too_often(request, "agent_verify", 10, 3600):
        return _err("Слишком много попыток — попробуйте через час.", 429)
    res, why = agent.start_verification(conn, user["id"], str((body or {}).get("phone", ""))[:40])
    return JSONResponse(res) if res else _err(why)


def api_agent_create(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    lid, why = agent.create_own(conn, user, body or {})
    if lid is None:
        return _err(why)
    return JSONResponse({"id": lid, "text": why, "items": _agent_items(conn, user)})


def api_agent_edit(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    ok, why = agent.edit_listing(conn, user, int(request.path_params["id"]), body or {})
    if not ok:
        return _err(why, 403 if "управляет" in why or "нет вашего" in why else 400)
    return JSONResponse({"ok": True, "text": why, "items": _agent_items(conn, user)})


def api_own_hot_preview(request: Request, body: dict | None = None):
    user, err = _need_access(request, "Проверка цены объявления")
    if err:
        return err
    conn = db.get()
    data = body or {}
    lid = _num(data.get("id"), int)
    if not lid and not agent.verified_phones(conn, user["id"]):
        return _err("Сначала подтвердите свой номер.", 403)
    result, why = agent.hot_preview(conn, user, lid, data)
    return JSONResponse(result) if result is not None else _err(why)


def api_address_point(request: Request, body: dict | None = None):
    user, err = _need_access(request, "Поиск точки по адресу")
    if err:
        return err
    conn = db.get()
    query = request.query_params
    listing_id = _num(query.get("id"), int)
    settlement = None
    if listing_id:
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        ok, why = agent.can_edit(conn, user, row)
        if not ok:
            return _err(why, 403)
        settlement = row["settlement"]
    point = agent.address_point(conn, query.get("street", "").strip()[:120], query.get("house", "").strip()[:120], settlement)
    return JSONResponse({"point": {"lat": point[0], "lon": point[1]} if point else None})


def api_agent_describe(request: Request, body: dict | None = None):
    """«Написать красиво»: продающее описание объекта нейросетью (только с доступом; не чаще 30 раз в час)."""
    user, err = _need_access(request, "Подготовка описаний")
    if err:
        return err
    if _too_often(request, "describe", 30, 3600):
        return _err("Слишком часто — попробуйте через несколько минут.", 429)
    db.flush(db.get())   # ждём нейросеть — базу не держим
    text, why = agent.describe(body or {})
    return JSONResponse({"text": text}) if text else _err(why, 503)


def api_agent_photo(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    conn = db.get()
    lid = int(request.path_params["id"])
    body = body or {}
    if request.method == "DELETE":
        photos, why = agent.remove_photo(conn, user, lid, str(body.get("url", "")))
    else:
        if _too_often(request, "agent_photo", 60, 3600):
            return _err("Слишком много фото за час.", 429)
        photos, why = agent.add_photo(conn, user, lid, str(body.get("data", "")))
    return JSONResponse({"photos": photos, "text": why}) if photos is not None else _err(why)


async def api_agent_video_upload(request: Request):
    """Принимаем двоичный файл отдельно от JSON формы и сразу пишем на диск."""
    lid = int(request.path_params["id"])

    def authorize():
        user, err = _need_user(request)
        if err:
            return None, err
        conn = db.get()
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
        ok, why = agent.can_edit(conn, user, row)
        if not ok:
            return None, _err(why, 403)
        if _too_often(request, "agent_video", 20, 3600, who=str(user["id"])):
            return None, _err("Слишком много загрузок видео за час.", 429)
        return user, None

    user, err = await run_in_threadpool(authorize)
    if err:
        return err
    if (_num(request.headers.get("content-length"), int) or 0) > listing_video.MAX_BYTES:
        return _err("Видео должно быть не больше 50 МБ.", 413)
    root = listing_video.root()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        upload = Path(temp) / "upload"
        size = 0
        prefix = bytearray()
        try:
            with upload.open("wb") as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > listing_video.MAX_BYTES:
                        return _err("Видео должно быть не больше 50 МБ.", 413)
                    prefix.extend(chunk[:max(0, 1024 - len(prefix))])
                    if chunk:
                        await run_in_threadpool(out.write, chunk)
        except ClientDisconnect:
            return _err("Загрузка прервалась. Попробуйте снова.")
        extension = listing_video.identify(bytes(prefix))
        if not extension:
            return _err("Выберите видео в формате MP4 или WebM.", 415)
        values, why = await run_in_threadpool(lambda: agent.set_video(db.get(), user, lid, upload, extension))
    return JSONResponse(values) if values is not None else _err(why, 403)


def api_agent_video_remove(request: Request, body: dict | None = None):
    user, err = _need_user(request)
    if err:
        return err
    values, why = agent.set_video(db.get(), user, int(request.path_params["id"]))
    return JSONResponse(values) if values is not None else _err(why, 403)


def listing_video_file(request: Request, body: dict | None = None):
    lid, name = int(request.path_params["id"]), request.path_params["name"]
    if not listing_video.FILE_NAME.fullmatch(name):
        return _err("Не найдено.", 404)
    if not db.get().execute("SELECT 1 FROM listings WHERE id = ? AND video_file = ?", (lid, name)).fetchone():
        return _err("Не найдено.", 404)
    return _video_file_response(lid, name)


def pick_video_file(request: Request, body: dict | None = None):
    token, lid, name = (request.path_params[key] for key in ("token", "id", "name"))
    if not listing_video.FILE_NAME.fullmatch(name) or not picks.video_allowed(db.get(), token, lid, name):
        return _err("Не найдено.", 404)
    return _video_file_response(lid, name)


def _video_file_response(lid: int, name: str):
    path = listing_video.root() / str(lid) / name
    if not path.is_file():
        return _err("Не найдено.", 404)
    return FileResponse(path, media_type=listing_video.FILE_TYPES[path.suffix[1:]],
                        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"})


def agent_confirm_page(request: Request, body: dict | None = None):
    """Ссылка из письма «объект ещё актуален?»."""
    q = request.query_params
    res = agent.confirm(db.get(), _num(q.get("l"), int) or 0, q.get("a", ""), q.get("t", ""))
    text = {"yes": f"Готово! Объект продлён на {config.OWN_LISTING_DAYS} дней.",
            "no": "Готово! Объект снят с сайта. Спасибо, что сообщили.",
            "gone": "Объект уже удалён.", "bad": "Ссылка устарела или неверна."}.get(res, "Ссылка неверна.")
    html = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>1+1</title><body style="font:18px system-ui;background:#035352;color:#F3E8BC;display:grid;'
            f'place-items:center;min-height:90vh;text-align:center;padding:16px"><div><h1>1+1</h1><p>{text}</p>'
            f'<p><a style="color:#F3E8BC" href="/">К поиску</a></p></div>')
    return Response(html, media_type="text/html; charset=utf-8")


def photo_file(request: Request, body: dict | None = None):
    """Фото, загруженные агентами (data/photos/<объект>/<имя>; свои фото агента в подборках — data/photos/pk/<имя>).
    Имя — хеш содержимого, кэшируем надолго."""
    name, folder = request.path_params["name"], request.path_params["folder"]
    if not re.fullmatch(r"[0-9a-f]{16}(?:-s)?\.(?:jpg|png|webp)", name) or not re.fullmatch(r"[0-9]{1,10}|pk", folder):
        return _err("не найдено", 404)
    f = Path(config.PHOTOS_DIR) / folder / name
    if not f.is_file():
        return _err("не найдено", 404)
    return FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable"})


def api_admin_chats(request: Request, body: dict | None = None):
    """Чаты: какие берём, какие нет. POST {source, chat_id, blocked} — отключить/включить."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    q = request.query_params
    try:
        if request.method == "POST":
            body = body or {}
            res = region.set_blocked(conn, str(body.get("source", ""))[:10], str(body.get("chat_id", ""))[:200],
                                     bool(body.get("blocked")))
            return JSONResponse({"ok": True, **res})
        if q.get("chat_id"):
            return JSONResponse(region.chat_preview(conn, q.get("source", ""), q.get("chat_id", "")))
        return JSONResponse({"items": region.chats_for_admin(conn)})
    except sqlite3.OperationalError:
        log.exception("чаты: база занята")
        return _err("Сайт сейчас обновляет базу — попробуйте ещё раз через минуту.", 503)


def api_admin_geo(request: Request, body: dict | None = None):
    """Админ поправил точку объекта на карте. {lat, lon} — поставить; {hide: true} — убрать с карты;
    {auto: true} — вернуть автоматический поиск по адресу."""
    user, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    lid = int(request.path_params["id"])
    body = body or {}
    row = conn.execute("SELECT lat, lon, geo_status FROM listings WHERE id = ?", (lid,)).fetchone()
    if row is None:
        return _err("не найдено", 404)
    from . import brain
    src = brain.auto_source(conn, lid)
    if src and src.startswith("point:"):   # выборочная проверка: точку сдвинули дальше 50 м — сервис ошибся
        lat0, lon0 = _num(body.get("lat")), _num(body.get("lon"))
        brain.record_review(conn, lid, src, lat0 is not None and lon0 is not None and row["lat"] is not None
                            and geocode._km((row["lat"], row["lon"]), (lat0, lon0)) <= 0.05)
    if body.get("auto"):
        lat, lon, status = None, None, "pending"
    elif body.get("hide"):
        lat, lon, status = None, None, "manual"
    else:
        lat, lon = _num(body.get("lat")), _num(body.get("lon"))
        if lat is None or lon is None or not (40 < lat < 50 and 35 < lon < 45):
            return _err("Точка должна быть в Краснодарском крае.")
        lat, lon, status = round(lat, 6), round(lon, 6), "manual"
    conn.execute("UPDATE listings SET lat = ?, lon = ?, geo_status = ?, geo_src = NULL WHERE id = ?", (lat, lon, status, lid))
    # Учимся: эта точка — для того же дома и ЖК во всех объявлениях (сейчас и в будущем)
    applied = 0
    if lat is not None:
        full = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
        applied = geocode.learn(conn, full, lat, lon)
        if not full["district"] and not full["settlement"]:
            geocode._district_from_map(conn, full, (lat, lon))   # района нет — по вашим контурам районов
    conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new) VALUES (?,?,?,?,?,?)",
                 (lid, user["id"], int(time.time()), "geo", json.dumps([row["lat"], row["lon"]]), json.dumps([lat, lon])))
    conn.commit()
    return JSONResponse({"ok": True, "lat": lat, "lon": lon, "geo_status": status, "applied": applied,
                         "learned": [label for _, label in geocode.learn_keys(full)] if lat is not None else []})


_GEO_QUEUE = {
    # нет на карте: адрес в объявлении есть (иначе объект и на сайте не показывается), но точку не нашли
    "none": "l.lat IS NULL AND l.geo_status IN ('none', 'skip')",
    # примерные точки (по улице без дома, по району)
    "approx": "l.geo_status = 'approx'",
    # ещё ищем (геокодер не успел)
    "pending": "l.lat IS NULL AND l.geo_status = 'pending'",
    # точку поставил сервис сам (фид, ЖК на карте, центр района) — проверить выборочно
    "auto": "l.geo_src IN ('feed-house', 'feed-cx', 'map-cx', 'map-district', 'osm-house', 'osm-near', 'osm-street') AND l.geo_status NOT IN ('manual', 'feed')",
}
_VISIBLE = "l.is_active = 1 AND (l.district IS NOT NULL OR l.complex IS NOT NULL OR l.street IS NOT NULL OR l.settlement IS NOT NULL)"


def _parse_admin_price(v, deal: str) -> int | None:
    """«3,2» → 3 200 000 (продажа, млн); «35» → 35 000 (аренда, тыс.); «3200» → 3,2 млн; «3 200 000» — как есть."""
    from . import money
    x = money.to_rub(v, deal)
    return x if x and 1000 <= x <= 5_000_000_000 else None


def api_admin_place(request: Request, body: dict | None = None):
    """Админ поправил ЖК/район объекта и (по желанию) научил сервис.
    {complex, district, learn: {addr, alias, cx_district}}"""
    from .ingest import _reindex, make_search_text, make_title
    user, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    lid = int(request.path_params["id"])
    body = body or {}
    row = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    if row is None:
        return _err("не найдено", 404)
    cx = str(body.get("complex") or "").strip()[:120] or None
    if cx:
        rec = geo.resolve_complex(cx)
        cx = rec.name if rec else geo.pretty_name(re.sub(r"(?i)^\s*(?:жк|ж/к)\s+", "", cx))
    learning.sync_districts(conn)
    district = str(body.get("district") or "").strip() or None
    if district and not geo.canonical_district(district):
        return _err("Выберите район из списка.")
    district = geo.canonical_district(district) if district else None
    extra = []
    for x in body.get("extra") or []:
        x = geo.canonical_district(str(x))
        if x and x != district and x not in extra:
            extra.append(x)
    # ТЗ «админка-гео» P0.1: подтверждение без изменений правил не создаёт; правила района — только безопасные
    want = dict(body.get("learn") or {})
    unchanged = cx == row["complex"] and district == row["district"] and extra == json.loads(row["extra_districts"] or "[]")
    from . import brain
    src = brain.auto_source(conn, lid)
    if src and src.startswith("district:"):   # выборочная проверка: без правок района = «сервис решил верно»
        brain.record_review(conn, lid, src, district == row["district"])
    elif src:   # решение о точке: «верно», если следом экран разбора не сдвинет метку (тогда /geo запишет «поправил»)
        brain.record_review(conn, lid, src, True)
    skipped = []
    if unchanged:
        want = {}
    elif want.get("street") or want.get("cx_district"):
        ok = learning.allowed(learning.safety(conn, row), district)
        for k in ("street", "cx_district"):
            if want.get(k) and not ok[k][0]:
                want.pop(k)
                skipped.append(f"{'улица' if k == 'street' else 'ЖК'} → район не выучено: {ok[k][1]}")
    learned = learning.learn(conn, row, cx, district, want, extra)
    if body.get("price") not in (None, ""):
        price = _parse_admin_price(body.get("price"), row["deal"])
        if price is None:
            return _err("Цена не распознана. Пишите «3,2» (млн) или «3200000».")
        if price != row["price"] or row["price_doubt"] or p0fix.pending_price_gap(
            row["price"], row["description"], row["deal"], row["price_gap_reviewed"],
        ) is not None:
            ingest.set_price(conn, lid, price, user["id"])
            learned = learned + [f"цена → {_price_text(price, row['deal'])}"]
    d = {**dict(row), "complex": cx, "district": district}
    d["title"] = make_title(d)
    d["search_text"] = make_search_text(d)
    if row["addr_complaint"]:   # 16.11: жалоба «неверный адрес» разобрана на экране разбора
        _record_complaint_decisions(conn, "done", "id = ? AND status = 'new'", (row["addr_complaint"],))
    conn.execute("""UPDATE listings SET complex = ?, district = ?, extra_districts = ?, search_text = ?, admin_fixed = 1,
                    district_src = NULL, place_conflict = NULL, parse_dispute = NULL, agent_fixed = NULL, addr_complaint = NULL, geo_status = CASE WHEN geo_status IN ('manual', 'learned', 'feed') THEN geo_status ELSE 'pending' END
                    WHERE id = ?""", (cx, district, json.dumps(extra, ensure_ascii=False), d["search_text"], lid))
    _reindex(conn, lid, d["search_text"])
    for field, old, new in (("complex", row["complex"], cx), ("district", row["district"], district)):
        if old != new:
            conn.execute("INSERT INTO listing_edits (listing_id, user_id, ts, field, old, new) VALUES (?,?,?,?,?,?)",
                         (lid, user["id"], int(time.time()), field, json.dumps(old, ensure_ascii=False),
                          json.dumps(new, ensure_ascii=False)))
    conn.commit()
    applied = learning.apply_to_existing(conn, skip_id=lid) if learned else 0
    # Группа (тот же ЖК / дом / улица) — та же правка сразу для всех её объектов.
    # ЖК меняем только в группе «тот же ЖК / тот же дом»; в группе «улица» — только район.
    same_place = body.get("group_same_place") is True
    for gid in [int(x) for x in (body.get("group_ids") or []) if str(x).isdigit()][:500]:
        g = conn.execute("SELECT * FROM listings WHERE id = ? AND is_active = 1", (gid,)).fetchone()
        if g is None or gid == lid:
            continue
        gd = {**dict(g), "district": district, "complex": cx if same_place else g["complex"]}
        gd["title"] = make_title(gd)
        gd["search_text"] = make_search_text(gd)
        conn.execute("""UPDATE listings SET complex = ?, district = ?, extra_districts = ?, title = ?, search_text = ?,
                        admin_fixed = 1, district_src = NULL,
                        geo_status = CASE WHEN geo_status IN ('manual', 'learned', 'feed') THEN geo_status ELSE 'pending' END
                        WHERE id = ?""", (gd["complex"], district, json.dumps(extra, ensure_ascii=False), gd["title"],
                                          gd["search_text"], gid))
        _reindex(conn, gid, gd["search_text"])
        applied += 1
    conn.commit()
    changed = {}
    if body.get("fields"):   # 18.10: все характеристики в одном окне (тип, комнаты, площадь, этаж, адрес, ремонт…)
        res = ingest.set_fields(conn, lid, body["fields"], user["id"])
        if "error" in res:
            return _err(res["error"])
        changed = res["changed"]
        if changed:
            learned = learned + ["характеристики: " + ", ".join(ingest.FIELD_SPEC[k][1] for k in changed)]
    price = conn.execute("SELECT price FROM listings WHERE id = ?", (lid,)).fetchone()[0]
    return JSONResponse({"ok": True, "complex": cx, "district": district, "extra": extra, "learned": learned, "skipped": skipped,
                         "applied": applied, "price": price, "changed": changed})


_PLACE_QUEUE = {
    "nodistrict": "l.district IS NULL AND l.settlement IS NULL AND l.admin_fixed = 0",
    "nocomplex": "l.complex IS NULL AND l.type IN ('flat', 'new') AND l.district IS NOT NULL AND l.admin_fixed = 0",
    "fixed": "l.admin_fixed = 1",
    # район поставил сервис сам (по карте районов или по соседним объявлениям) — проверить выборочно
    "auto": "l.district_src IS NOT NULL AND l.admin_fixed = 0",
}


def api_admin_place_queue(request: Request, body: dict | None = None):
    """Разбор ЖК/районов: объекты без района, квартиры без ЖК; выученные правила (GET); забыть правило (POST {forget})."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        learning.forget(conn, _num((body or {}).get("forget"), int) or 0)
        return JSONResponse({"ok": True})
    kind = request.query_params.get("kind", "nodistrict")
    where = _PLACE_QUEUE.get(kind, _PLACE_QUEUE["nodistrict"])
    counts = {k: conn.execute(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE} AND {w}").fetchone()[0]
              for k, w in _PLACE_QUEUE.items()}
    counts["rules"] = conn.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0]
    rows = conn.execute(
        f"""SELECT l.id, l.title, l.district, l.complex, l.street, l.house, l.settlement,
                   substr(COALESCE(l.fragment, l.description, ''), 1, 300) AS text
            FROM listings l WHERE {_VISIBLE} AND {where} ORDER BY l.last_seen DESC LIMIT 200""").fetchall()
    return JSONResponse({"items": [dict(r) for r in rows], "counts": counts, "rules": learning.list_rules(conn)})


def _fix_safe(what: str, fn, default=None):
    """17.11: подсказка экрана разбора упала — объект всё равно открывается, ошибка — в журнал и админу на экран."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        log.exception("Экран разбора: не получилось «%s»", what)
        if getattr(_fix_err, "list", None) is not None:
            _fix_err.list.append(f"{what}: {type(e).__name__}: {e}"[:300])
        return default


_fix_err = threading.local()   # ошибки подсказок текущего запроса (у каждого потока — свои)


def _fix_item(conn, lid: int, *, price_only: bool = False) -> dict | None:
    r = conn.execute("SELECT * FROM listings WHERE id = ? AND hidden_reason IS NOT 'no_contact'", (lid,)).fetchone()
    if r is None:
        return None
    text_price = p0fix.pending_price_gap(r["price"], r["description"], r["deal"], r["price_gap_reviewed"]) if price_only else None
    text = r["fragment"] or r["description"] or ""
    if price_only and r["description"]:
        if text_price is not None:
            text = r["description"]
        elif r["source"] != "chat":
            text = r["description"]
    phones = phonegroups.listing_phones(r)
    if phonegroups.primary_contact(phones):
        text = parser.strip_phones(text)
    photos = json.loads(r["photos"] or "[]")
    S = _fix_safe
    item = {k: r[k] for k in ("id", "title", "price", "deal", "type", "rooms", "area", "floor", "floors", "complex",
                             "district", "street", "house", "settlement", "lat", "lon", "geo_status", "admin_fixed",
                             "source", "room_kind", "repair", "price_doubt")} | {
        "title": partner_text(r["title"]), "text": partner_text(text[:2000]),
        "photo": photos[0] if photos else None, "photos": photos[:12], "land": r["land"],
        "phones": phones,
        "extra_districts": json.loads(r["extra_districts"] or "[]"),
    }
    if price_only:
        return item | {"text_price": text_price}
    return item | {
        "suggest": S("подсказки районов", lambda: _fix_suggest(conn, r, text), {"districts": [], "complexes": []}),
        "learned": S("выученное", lambda: [label for _, label in geocode.learn_keys(r)], []),
        "geo_src": autolearn.GEO_SRC.get(r["geo_src"] or "") if r["geo_src"] != "geocoder" else None,
        "district_src": autolearn.DISTRICT_SRC.get(r["district_src"] or ""),
        "was_district": S("район до перепроверки", lambda: _was_district(conn, r)),
        "conflict": (r["place_conflict"] or "").split(":", 1)[-1] or None,
        "zone": S("контур района", lambda: _zone(conn, r["district"])),
        # распределение улицы и ЖК по районам — какие правила безопасно учить
        "learn_stats": S("безопасность правил", lambda: learning.safety(conn, r), {}),
        # 31.10: очередь «Ремонт» — как сервис решил, что сработало и что выключено
        "repair_why": S("разбор ремонта", lambda: ingest.explain_repair(conn, r), {"steps": []}),
        "dispute": S("спор правил и нейросети", lambda: json.loads(r["parse_dispute"]) if r["parse_dispute"] else None),
        "complaint": S("жалоба", lambda: _fix_complaint(conn, r["addr_complaint"])),   # 16.11: жалоба «неверный адрес»
        "agent_edit": S("правка агента", lambda: _fix_agent_edit(conn, r)),             # 16.11: что поправил агент
    }


_PLACE_FIELDS_RU = {"district": "район", "complex": "ЖК", "street": "улица", "house": "дом", "point": "точка на карте"}


def _fix_complaint(conn, cid) -> str | None:
    if not cid:
        return None
    c = conn.execute("SELECT text, ts FROM complaints WHERE id = ?", (cid,)).fetchone()
    return (c["text"] or "без комментария").strip()[:500] if c else None


def _fix_agent_edit(conn, r) -> dict | None:
    if not r["agent_fixed"]:
        return None
    u = conn.execute("SELECT name, email FROM users WHERE id = ?", (r["agent_fixed"],)).fetchone()
    phones = [x[0] for x in conn.execute("SELECT phone FROM agent_phones WHERE user_id = ?", (r["agent_fixed"],))]
    ch = []
    for e in conn.execute("""SELECT field, old, new FROM listing_edits WHERE listing_id = ? AND user_id = ? AND reverted = 0
                             AND field IN ('district', 'complex', 'street', 'house', 'point') ORDER BY id""",
                          (r["id"], r["agent_fixed"])):
        if e["field"] == "point":
            ch.append("точка на карте")
            continue
        old, new = json.loads(e["old"] or "null"), json.loads(e["new"] or "null")
        ch.append(f"{_PLACE_FIELDS_RU[e['field']]}: «{old or '—'}» → «{new or '—'}»")
    return {"who": (u and (u["name"] or u["email"])) or "агент", "phones": phones, "changes": list(dict.fromkeys(ch))}


def _was_district(conn, r) -> str | None:
    """Район, который был до перепроверки сервисом (если сервис его поменял и это не откатили)."""
    e = conn.execute("""SELECT old FROM listing_edits WHERE listing_id = ? AND user_id = ? AND field = 'district'
                        AND reverted = 0 ORDER BY id DESC LIMIT 1""", (r["id"], autolearn.SERVICE_UID)).fetchone()
    old = json.loads(e[0]) if e else None
    return old if old and old != r["district"] else None


def _fix_suggest(conn, r, text: str) -> dict:
    """Подсказки районов: сначала по вашей карте районов и соседним объявлениям, потом по тексту и справочнику."""
    sug = geo.suggestions(text, r["street"], r["complex"])
    seen: dict = {}
    was = _was_district(conn, r)
    for h in autolearn.hints(conn, r) + sug["districts"] + ([{"name": was, "why": "было до перепроверки"}] if was else []):
        if h["name"] in seen:
            seen[h["name"]]["why"] += " · " + h["why"]
        else:
            seen[h["name"]] = dict(h)
    sug["districts"] = list(seen.values())[:8]
    return sug


def _zone(conn, name: str | None) -> dict | None:
    """Контур района (для карты на экране разбора)."""
    if not name:
        return None
    for n, kind, polys, _a, _bb in districtmap._polys(conn):
        if kind == "district" and n == name:
            return {"name": n, "polys": polys}
    return None


def _group_key(mode: str, kind: str, r) -> tuple[str, str] | None:
    """Группа объектов, которые решаются одной правкой: (ключ, подпись)."""
    cx = learning.cx_key(r["complex"])
    house = learning.addr_key(r["street"], r["house"], r["settlement"])
    street = learning.street_key(r["street"], r["settlement"])
    if mode == "geo":   # точка ЖК переносит все его объекты (geocode.learn) — группа по ЖК, без ЖК — по дому
        if cx:
            return cx, f"ЖК {r['complex']}"
        return (house, f"дом ул. {r['street']}, {r['house']}") if house else None
    if kind == "nocomplex":
        return (house, f"дом ул. {r['street']}, {r['house']}") if house else None
    if cx:
        return cx, f"ЖК {r['complex']}"
    return (street, f"ул. {r['street']}") if street else None


def _fix_groups(conn, mode: str, kind: str, where: str, exclude: set) -> list[dict]:
    """Очередь группами: самая большая группа — первой (одна правка решает сразу много объектов)."""
    rows = conn.execute(f"""SELECT l.id, l.complex, l.street, l.house, l.settlement FROM listings l
                            WHERE {_VISIBLE} AND {where} ORDER BY l.last_seen DESC LIMIT 5000""").fetchall()
    groups: dict[str, dict] = {}
    for r in rows:
        if r["id"] in exclude:
            continue
        g = _group_key(mode, kind, r) or (f"id:{r['id']}", "")
        groups.setdefault(g[0], {"key": g[0], "label": g[1], "ids": []})["ids"].append(r["id"])
    return sorted(groups.values(), key=lambda g: -len(g["ids"]))


def _group_of(conn, mode: str, kind: str, where: str, r, exclude: set) -> dict | None:
    g = _group_key(mode, kind, r)
    if not g:
        return None
    for grp in _fix_groups(conn, mode, kind, where, exclude - {r["id"]}):
        if grp["key"] == g[0]:
            return grp if len(grp["ids"]) > 1 and r["id"] in grp["ids"] else None
    return None


def api_admin_districts(request: Request, body: dict | None = None):
    """Добавить район (POST {name, aliases}) / список (GET)."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    learning.sync_districts(conn)
    body = body or {}
    if request.method == "POST" and body.get("action") == "rename":
        res = learning.rename_district(conn, str(body.get("old", "")), str(body.get("new", "")))
        return JSONResponse({**res, "districts": geo.all_district_names()})
    if request.method == "POST" and body.get("action") == "move":
        res = learning.move(conn, "complex" if body.get("kind") == "complex" else "street", str(body.get("name", "")),
                            body.get("from") or None, str(body.get("to", "")),
                            [x for x in (body.get("extra") or []) if geo.canonical_district(x)])
        return JSONResponse(res)
    if request.method == "POST":
        aliases = [a.strip() for a in str(body.get("aliases", "")).split(",") if a.strip()]
        name = learning.add_district(conn, str(body.get("name", "")), aliases)
        if not name:
            return _err("Напишите название района.")
        return JSONResponse({"name": name, "districts": geo.all_district_names()})
    if request.query_params.get("name"):
        return JSONResponse(learning.district_detail(conn, request.query_params["name"]))
    if request.query_params.get("dir") in ("complex", "street"):
        return JSONResponse({"items": learning.directory(conn, request.query_params["dir"]),
                             "districts": geo.all_district_names()})
    counts = dict(conn.execute("""SELECT name, COUNT(*) FROM (
                                      SELECT district AS name FROM listings WHERE is_active = 1 AND district IS NOT NULL
                                      UNION ALL SELECT j.value FROM listings, json_each(listings.extra_districts) j
                                      WHERE is_active = 1) GROUP BY name""").fetchall())
    custom = {r[0] for r in conn.execute("SELECT name FROM custom_districts")}
    names = geo.all_district_names()
    return JSONResponse({"districts": names,
                         "items": [{"name": n, "count": counts.get(n, 0), "custom": n in custom} for n in names]})


def api_admin_dir(request: Request, body: dict | None = None):
    """Справочник: GET ?kind=district|complex|street — список; &name= — карточка; POST {action, ...} — изменения."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    learning.sync_districts(conn)
    q = request.query_params
    kind = q.get("kind") if q.get("kind") in ("district", "complex", "street") else "district"
    if request.method == "GET":
        if q.get("name"):
            return JSONResponse(learning.dir_item(conn, kind, q["name"]))
        return JSONResponse({"items": learning.dir_list(conn, kind), "districts": geo.all_district_names()})
    body = body or {}
    action = body.get("action")
    try:
        if action == "delete_district":
            res = learning.delete_district(conn, str(body.get("name", "")), body.get("to") or None)
        elif action == "rename_district":
            res = learning.rename_district(conn, str(body.get("name", "")), str(body.get("to", "")))
        elif action == "rename_complex":
            res = learning.rename_complex(conn, str(body.get("name", "")), (str(body.get("to") or "").strip() or None))
        elif action == "move":
            res = learning.move(conn, "complex" if body.get("kind") == "complex" else "street", str(body.get("name", "")),
                                body.get("from") or None, str(body.get("to", "")))
        else:
            return _err("Неизвестное действие.")
    except ValueError as e:
        return _err(str(e))
    return JSONResponse({**res, "districts": geo.all_district_names()})


def api_admin_reconcile(request: Request, body: dict | None = None):
    """Сверка с картой районов: GET — расхождения; POST {action: import|accept|ignore|fill_empty}."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    learning.sync_districts(conn)
    body = body or {}
    action = body.get("action")
    try:
        if action == "import":   # файл карты районов (YMapsML/KML-подобный), полученный с разрешения владельца
            if not body.get("xml"):
                return _err("Нужен файл карты районов.")
            res = districtmap.import_map(conn, str(body["xml"]).encode("utf-8"))
            return JSONResponse({**res, **districtmap.reconcile(conn)})
        if action == "import_osm":
            res = districtmap.import_osm(conn)
            return JSONResponse(res)
        if action == "save_polygon":
            name = str(body.get("name", "")).strip()
            kind = "complex" if body.get("kind") == "complex" else "district"
            if kind == "district":
                name = geo.canonical_district(name) or name
            pid = districtmap.save_polygon(conn, name, kind, body.get("rings") or [])
            return JSONResponse({"id": pid, "name": name})
        if action == "delete_polygon":
            districtmap.delete_polygon(conn, _num(body.get("id"), int) or 0)
            return JSONResponse({"ok": True})
        if action == "accept":
            res = districtmap.accept(conn, body.get("kind", ""), str(body.get("name", "")), body.get("district"))
            return JSONResponse(res)
        if action == "ignore":
            districtmap.ignore(conn, str(body.get("key", "")))
            return JSONResponse({"ok": True})
        if action == "fill_empty":
            return JSONResponse({"listings": districtmap.fill_empty(conn)})
        if action == "set_districts":   # выбранные галочками объекты → район по карте
            return JSONResponse(districtmap.set_districts(conn, body.get("items") or [], body.get("remember_complex"),
                                                          body.get("remember_street")))
    except (ValueError, OSError) as e:
        return _err(f"Не получилось: {e}")
    if request.query_params.get("polygons"):
        counts = dict(conn.execute("""SELECT district, COUNT(*) FROM listings WHERE is_active = 1 AND district IS NOT NULL
                                      GROUP BY district""").fetchall())
        return JSONResponse({"polygons": districtmap.all_polygons(conn), "districts": geo.all_district_names(),
                             "counts": counts})
    return JSONResponse(districtmap.reconcile(conn))


def districts_map_page(request: Request, body: dict | None = None):
    return _page("districts.html")


def api_admin_listing_action(request: Request, body: dict | None = None):
    """Действия администратора над объявлением, включая разделение карточек."""
    from .ingest import _reindex, make_search_text, make_title
    admin_user, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    lid = int(request.path_params["id"])
    body = body or {}
    act = body.get("action")
    if act == "delete":
        res = ingest.ban_listing(conn, lid)
    elif act == "price":
        r = conn.execute("SELECT deal FROM listings WHERE id = ?", (lid,)).fetchone()
        price = _parse_admin_price(body.get("price"), r["deal"] if r else "sale")
        if price is None:
            return _err("Цена не распознана. Пишите «3,2» (млн) или «3200000».")
        res = ingest.set_price(conn, lid, price, admin_user["id"])
    elif act == "restore":
        ingest.unban_listing(conn, lid)
        res = {"ok": True}
    elif act == "photo":   # убрать одно фото у объекта (и не возвращать его из фида/чатов)
        res = ingest.remove_photo(conn, lid, str(body.get("url") or ""))
    elif act in ("detach_offer", "undo_merge"):
        pid = body.get("pair_id")
        if act == "undo_merge" and (type(pid) is not int or pid <= 0):
            return _err("Не указано объединение.")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            res = (dupreview.undo_card_merge(conn, lid, pid, admin_user["id"]) if act == "undo_merge"
                   else dupreview.detach_offer(conn, lid, admin_user["id"]))
        if not res["ok"]:
            return _err(res.get("error") or "Карточка уже изменилась.", 409 if res.get("stale") else 400)
    elif act == "deal" and body.get("deal") in ("sale", "rent"):
        r = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
        if r is None:
            return _err("не найдено", 404)
        d = {**dict(r), "deal": body["deal"]}
        d["title"] = make_title(d)
        d["search_text"] = make_search_text(d)
        conn.execute("""UPDATE listings SET deal = ?, deal_fixed = 1, title = ?, search_text = ?,
                        is_active = CASE WHEN hidden_reason = 'rent_rule' THEN 1 ELSE is_active END,
                        hidden_reason = CASE WHEN hidden_reason = 'rent_rule' THEN NULL ELSE hidden_reason END
                        WHERE id = ?""", (body["deal"], d["title"], d["search_text"], lid))
        _reindex(conn, lid, d["search_text"])
        conn.commit()
        ingest.learn_listing_fix(conn, lid, "frag_deal", {"deal": body["deal"]},
                                 f"{d['title']}: {'аренда' if body['deal'] == 'rent' else 'продажа'}")
        res = {"ok": True, "deal": body["deal"], "title": d["title"]}
    else:
        return _err("Неизвестное действие.")
    if "error" in res:
        return _err(res["error"], 404)
    _bump_cache()
    return JSONResponse(res)


def api_admin_phone_ban(request: Request, body: dict | None = None):
    """Админ: {phone, action: ban | unban} — всё от номера скрыть/удалить и не принимать, или вернуть."""
    _, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    conn = db.get()
    if body.get("action") == "unban":
        res = ingest.unban_phone(conn, str(body.get("phone") or ""))
    else:
        res = ingest.ban_phone(conn, str(body.get("phone") or ""), block=body.get("action") != "delete")
        if "error" in res:
            return _err(res["error"])
    _bump_cache()
    return JSONResponse(res)


def api_admin_phones(request: Request, body: dict | None = None):
    """База номеров: ?phone= — всё по номеру (объекты, запросы, сообщения); иначе список номеров (?q= — поиск по цифрам)."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    q = request.query_params
    banned = ingest.banned_phones(conn)
    if q.get("deleted"):   # 01.11: «Удалённые номера» — кто удалён и что можно вернуть
        return JSONResponse({"items": ingest.deleted_phones(conn), "stale_days": config.STALE_DAYS})
    if q.get("phone"):
        from . import rules as _rules
        phone = _rules.normalize_phone(q["phone"]) or q["phone"]
        phone = phonegroups.primary_contact((phone,)) or phone
        rows = conn.execute("""SELECT l.id, l.title, l.price, l.deal, l.district, l.complex, l.street, l.house, l.is_active,
                                      l.hidden_reason, l.first_seen, l.last_seen, l.seen_count, l.source, l.photos
                               FROM listings l, json_each(listing_contact_phones(l.phones,l.phone_roles)) j
                               WHERE j.value = ? ORDER BY l.is_active DESC, l.last_seen DESC""",
                            (phone,)).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            ph = json.loads(d.pop("photos") or "[]")
            d["photo"] = ph[0] if ph else None
            items.append(d)
        reqs = conn.execute("""SELECT b.id, b.text, b.last_seen, b.is_active FROM buyer_requests b, json_each(b.phones) j
                               WHERE j.value = ? ORDER BY b.last_seen DESC LIMIT 50""", (phone,)).fetchall()
        senders = phonegroups.contact_numbers(phone)
        sender_filter = " OR ".join("sender LIKE ?" for _ in senders)
        msgs = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {sender_filter}",
                            tuple(f"%{number[-10:]}%" for number in senders)).fetchone()[0]
        wiped = bool(conn.execute("SELECT 1 FROM banned WHERE kind = 'phone_wipe' AND key = ?", (phone,)).fetchone())
        return JSONResponse({"phone": phone, "banned": phone in banned, "wiped": wiped, "listings": items,
                             "requests": [dict(r) for r in reqs], "messages": msgs})
    digits = re.sub(r"\D", "", q.get("q", ""))[-10:]
    if primary := phonegroups.primary_contact((digits,)):
        digits = primary[-10:]
    rows = conn.execute(f"""SELECT j.value AS phone, COUNT(*) AS n, SUM(l.is_active) AS active, MAX(l.last_seen) AS last_seen
                            FROM listings l, json_each(listing_contact_phones(l.phones,l.phone_roles)) j
                            {"WHERE j.value LIKE ?" if digits else ""}
                            GROUP BY j.value ORDER BY active DESC, n DESC LIMIT 300""",
                         ([f"%{digits}%"] if digits else [])).fetchall()
    return JSONResponse({"items": [{**dict(r), "banned": r["phone"] in banned} for r in rows]})


def api_admin_banned(request: Request, body: dict | None = None):
    """Удалённые админом объекты — список для «Восстановить»."""
    _, err = _need_admin(request)
    if err:
        return err
    rows = db.get().execute("""SELECT l.id, l.title, l.price, l.deal, l.district, l.complex, MAX(b.ts) AS ts, COUNT(b.key) AS keys
                               FROM banned b JOIN listings l ON l.id = b.listing_id GROUP BY l.id ORDER BY ts DESC LIMIT 500""").fetchall()
    phones = db.get().execute("""SELECT b.key AS phone, b.ts,
                                     (SELECT COUNT(*) FROM listings l WHERE l.hidden_reason = 'phone' AND (
                                       EXISTS (SELECT 1 FROM json_each(l.phones) j WHERE j.value = b.key)
                                       OR EXISTS (SELECT 1 FROM json_each(listing_contact_phones(l.phones,l.phone_roles)) j
                                                  WHERE j.value = b.key))) AS listings
                                  FROM banned b WHERE b.kind = 'phone' ORDER BY b.ts DESC""").fetchall()
    return JSONResponse({"items": [dict(r) for r in rows], "phones": [dict(r) for r in phones]})


def api_admin_repair_phrase(request: Request, body: dict | None = None):
    """24.10d: очередь «Ремонт» — запомнить слова для всех объявлений: POST {phrase, repair: yes|no|none}."""
    user, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    res = ingest.learn_repair_phrase(db.get(), str(body.get("phrase") or ""), str(body.get("repair") or ""))
    if res.get("error"):
        return _err(res["error"])
    _bump_cache()
    return JSONResponse(res)


def api_admin_place_phrase(request: Request, body: dict | None = None):
    """16.11: «Объяснить адрес» — POST {phrase, district|complex|street,house|settlement|lat,lon|none} → правило для всех
    объявлений с этими словами (placehints.learn_phrase): сейчас — только пустые поля, правленые вами не трогаются."""
    user, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    from . import placehints
    res = placehints.learn_phrase(db.get(), str(body.get("phrase") or ""), body, user["id"])
    if res.get("error"):
        return _err(res["error"])
    _bump_cache()
    return JSONResponse(res)


def api_admin_unparsed(request: Request, body: dict | None = None):
    """16.11: «Сервис не понял» — строки, похожие на адрес, которые сервис не прочитал (app/unparsed.py)."""
    _, err = _need_admin(request)
    if err:
        return err
    from . import unparsed
    items = unparsed.report(db.get(), fresh=request.query_params.get("fresh") == "1")
    return JSONResponse({"items": items[:120], "total": len(items)})


def api_admin_fix(request: Request, body: dict | None = None):
    """Экран разбора /fix: следующий объект очереди (без уже разобранных и пропущенных в этой сессии)
    или конкретный объект (?id=). mode: place (ЖК/район) | geo (карта)."""
    _, err = _need_admin(request)
    if err:
        return err
    _fix_err.list = []
    try:
        res = _admin_fix(request, body)
    except Exception as e:  # noqa: BLE001 — 17.11: вместо «вечной загрузки» — понятная ошибка на экране
        log.exception("Экран разбора упал")
        return _err(f"Экран разбора: ошибка сервера — {type(e).__name__}: {str(e)[:200]}", 500)
    if _fix_err.list and isinstance(res, JSONResponse) and res.status_code == 200:
        data = json.loads(res.body)
        data["warnings"] = list(_fix_err.list)
        return JSONResponse(data)
    return res


def _admin_fix(request: Request, body: dict | None = None):
    conn = db.get()
    learning.sync_districts(conn)
    q = request.query_params
    kind = brain.queue_key(q.get("mode"), q.get("kind"))   # одна очередь «Обучения» (старые ссылки тоже понимаем)
    queue = brain.QUEUE[kind]
    mode, where = queue["mode"], queue["where"]
    visible = queue.get("base", _VISIBLE)
    if q.get("at"):   # район под точкой (метку двигают на карте разбора)
        try:
            lat, lon = (float(x) for x in q["at"].split(",")[:2])
        except ValueError:
            return _err("Неверная точка.")
        hit = districtmap.district_at(conn, lat, lon)
        return JSONResponse({"district": hit[0] if hit and hit[1] == "district" else None,
                             "complex": districtmap.complex_at(conn, lat, lon)})
    exclude = {int(x) for x in q.get("exclude", "").split(",") if x.strip().isdigit()}
    if request.method == "POST":   # разобранные/пропущенные — в теле запроса, не в адресе (длина адреса ограничена)
        exclude |= {int(x) for x in ((body or {}).get("exclude") or []) if str(x).isdigit()}
    group = None
    if q.get("id"):
        item = _fix_item(conn, _num(q.get("id"), int) or 0, price_only=mode == "price")
        if item and kind not in ("auto", "fixed", "price"):
            row = conn.execute("SELECT * FROM listings WHERE id = ?", (item["id"],)).fetchone()
            group = _group_of(conn, mode, kind, where, row, exclude)
    elif kind in ("auto", "fixed", "price"):   # проверка по одному
        ex = list(exclude)[:2000]
        ph = ",".join("?" * len(ex)) or "0"
        order = "l.first_seen DESC, l.id DESC" if mode == "price" else "l.last_seen DESC"
        row = conn.execute(f"""SELECT l.id FROM listings l WHERE {visible} AND {where} AND l.id NOT IN ({ph})
                               ORDER BY {order} LIMIT 1""", ex).fetchone()
        item = _fix_item(conn, row[0], price_only=mode == "price") if row else None
    else:
        groups = _fix_groups(conn, mode, kind, where, exclude)
        item = _fix_item(conn, groups[0]["ids"][0]) if groups else None
        if groups and len(groups[0]["ids"]) > 1:
            group = groups[0]
    if group:
        gi = group["ids"][:500]
        ph = ",".join("?" * min(len(gi), 60))
        rows_g = conn.execute(f"SELECT id, title, street, house, complex, district FROM listings WHERE id IN ({ph})", gi[:60]).fetchall()
        group = {"label": group["label"], "ids": gi, "count": len(group["ids"]),
                 "same_place": not group["key"].startswith("street:"),
                 "items": [{"id": g["id"], "title": g["title"], "addr": ", ".join(x for x in (g["street"], g["house"]) if x),
                            "complex": g["complex"], "district": g["district"]} for g in rows_g]}
    complexes = [] if mode == "price" else sorted({c.name for _, c in geo._complexes()} | {r[0] for r in conn.execute(
        "SELECT DISTINCT complex FROM listings WHERE complex IS NOT NULL AND is_active = 1")},
        key=lambda x: x.lower().replace("ё", "е"))
    counts = brain.counts(conn)
    return JSONResponse({"item": item, "group": group, "left": counts[kind], "mode": mode, "kind": kind, "counts": counts,
                         "queues": [{"key": x["key"], "label": x["label"], "hint": x["hint"], "mode": x["mode"]}
                                    for x in brain.QUEUES],
                         "districts": geo.all_district_names(), "complexes": complexes})


def fix_page(request: Request, body: dict | None = None):
    return _page("fix.html")


def api_admin_geo_queue(request: Request, body: dict | None = None):
    """Объекты, которые не попали на карту (или стоят примерно), — разбирать по одному и учить сервис."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    kind = request.query_params.get("kind", "none")
    where = _GEO_QUEUE.get(kind, _GEO_QUEUE["none"])
    after = _num(request.query_params.get("after"), int)   # «следующий» после этого объекта
    counts = {k: conn.execute(f"SELECT COUNT(*) FROM listings l WHERE {_VISIBLE} AND {w}").fetchone()[0]
              for k, w in _GEO_QUEUE.items()}
    counts["learned"] = conn.execute("SELECT COUNT(*) FROM geo_learned").fetchone()[0]
    rows = conn.execute(
        f"""SELECT l.id, l.title, l.price, l.deal, l.district, l.complex, l.street, l.house, l.settlement, l.geo_status,
                   substr(COALESCE(l.fragment, l.description, ''), 1, 300) AS text
            FROM listings l WHERE {_VISIBLE} AND {where} {"AND l.id < ?" if after else ""}
            ORDER BY l.id DESC LIMIT 200""", ([after] if after else [])).fetchall()
    learned = [dict(r) for r in conn.execute("SELECT key, label, lat, lon, n, ts FROM geo_learned ORDER BY ts DESC LIMIT 200")]
    return JSONResponse({"items": [dict(r) for r in rows], "counts": counts, "learned": learned})


def api_clients(request: Request, body: dict | None = None):
    """CRM: GET — доска клиентов (?q=), ?id= — карточка; POST — сохранить клиента / {id, stage}; DELETE {id}."""
    user, err = _need_access(request, "CRM")
    if err:
        return err
    conn = db.get()
    body = body or {}
    if request.method == "DELETE":
        clients.delete(conn, user["id"], _num(body.get("id"), int) or 0)
        return JSONResponse({"ok": True})
    if request.method == "POST":
        if _too_often(request, "clients", 600, 3600):
            return _err("Слишком часто — попробуйте позже.", 429)
        if set(body) == {"id", "stage"}:
            res = clients.set_stage(conn, user["id"], _num(body["id"], int) or 0, str(body["stage"]))
        else:
            # у нового клиента сразу своя подборка (подборки — с доступом)
            res = clients.save(conn, user["id"], body, user)
        return _err(res["error"]) if "error" in res else JSONResponse(res)
    q = request.query_params
    if q.get("id"):
        res = clients.detail(conn, user["id"], _num(q["id"], int) or 0)
        return _err(res["error"], 404) if "error" in res else JSONResponse(res)
    if q.get("listing"):
        return JSONResponse({"items": clients.for_listing(conn, user["id"], _num(q["listing"], int) or 0),
                             "clients": [{"id": c["id"], "name": c["name"], "stage": c["stage"]}
                                         for c in clients.board(conn, user["id"])["items"] if not c["archived"]]})
    return JSONResponse(clients.board(conn, user["id"], q.get("q", "").strip()[:100]))


def api_client_action(request: Request, body: dict | None = None):
    """POST /api/clients/{id}/items {listing_id, status|null} — объект клиенту; /note {text} — заметка; GET /match — подбор."""
    user, err = _need_access(request, "CRM")
    if err:
        return err
    conn = db.get()
    cid = int(request.path_params["id"])
    what = request.path_params["what"]
    body = body or {}
    if what == "match":
        d = clients.detail(conn, user["id"], cid)
        if "error" in d:
            return _err(d["error"], 404)
        qp = request.query_params
        page = max(1, _num(qp.get("page"), int) or 1)
        sort = qp.get("sort") if qp.get("sort") in ("new", "price_asc", "market", "budget") else "new"
        c = d["client"]
        target = c.get("budget_max") or c.get("budget_min")
        qr = clients.query_for(c, user["id"], size=60, page=page, sort=sort, since=_num(qp.get("since"), int),
                               with_photo=qp.get("photo") == "1", budget_near=target,
                               **({"not_first": True} if qp.get("not_first") == "1" else {}))
        res = search.search(conn, qr, int(time.time()), True, group_offers=True)
        # уже связанные с клиентом и «не подходит» в подбор не попадают — счётчик честный
        return JSONResponse({"items": res["items"], "total": res.get("total"), "linked": len(d["items"]), "offer_total": res["offer_total"],
                             "hidden": d["hidden"], "more": page * 60 < (res.get("total") or 0), "page": page})
    if what == "publish":   # 19.10: запрос клиента — всем подписчикам (без имени и номера клиента, с контактом агента)
        d = clients.detail(conn, user["id"], cid)
        if "error" in d:
            return _err(d["error"], 404)
        if request.method == "GET":
            return JSONResponse({"published": buyers.published(conn, user["id"], cid)})
        if body.get("off"):
            return JSONResponse({"ok": buyers.unpublish(conn, user["id"], cid), "published": None})
        if not buyers.publish_state(conn, user["id"])["consent"] and buyers.publish_state(conn, user["id"])["verified"]:
            return JSONResponse({"detail": "Дайте согласие на показ вашего номера коллегам — страница «Ваш номер на 1+1».",
                                 "need_consent": True}, status_code=400)
        res = buyers.publish(conn, user["id"], d["client"], str(body.get("comment", ""))[:600])
        if "error" in res:
            return JSONResponse({"detail": res["error"], "need_verify": bool(res.get("need_verify"))}, status_code=400)
        return JSONResponse({**res, "published": buyers.published(conn, user["id"], cid)})
    if what == "hidden":   # «Не подходит» — список, чтобы вернуть
        rows = conn.execute("""SELECT l.* , 0 AS verified FROM client_hidden h JOIN listings l ON l.id = h.listing_id
                               JOIN clients c ON c.id = h.client_id
                               WHERE h.client_id = ? AND c.user_id = ? AND l.hidden_reason IS NOT 'no_contact'
                               ORDER BY h.ts DESC LIMIT 200""", (cid, user["id"])).fetchall()
        return JSONResponse({"items": [search.row_to_item(r, False) for r in rows]})
    if what in ("hide", "unhide"):
        res = clients.hide(conn, user["id"], cid, [int(x) for x in (body.get("ids") or []) if str(x).isdigit()], what == "hide")
        return _err(res["error"]) if "error" in res else JSONResponse(res)
    if what == "add":   # «Клиенту ▾»: объект — в активную подборку клиента
        res = clients.add_to_client(conn, user, cid, _num(body.get("listing_id"), int) or 0)
        return _err(res["error"]) if "error" in res else JSONResponse(res)
    if what == "topick":   # «Всё в подборку» — новые под клиента одной кнопкой
        res = clients.to_pick(conn, user, cid, [int(x) for x in (body.get("ids") or []) if str(x).isdigit()])
    elif what == "items":
        res = clients.set_item(conn, user["id"], cid, _num(body.get("listing_id"), int) or 0, body.get("status"))
    elif what == "note":
        res = clients.add_note(conn, user["id"], cid, body.get("text", ""))
    else:
        return _err("Неизвестное действие.", 404)
    return _err(res["error"]) if "error" in res else JSONResponse(res)


def clients_page(request: Request, body: dict | None = None):
    return _page("clients.html")


def api_dashboard(request: Request, body: dict | None = None):
    """Кабинет одним запросом: день, CRM, уведомления, рынок, погода, ставки."""
    user, err = _need_user(request)
    if err:
        return err
    return JSONResponse(dashboard.build(db.get(), user))


def api_widgets(request: Request, body: dict | None = None):
    """Погода и ставки — и для гостей (главная, кабинет до входа)."""
    return JSONResponse(widgets.all_widgets(db.get()))


def api_admin_banks(request: Request, body: dict | None = None):
    """Ставки банков по ипотеке (ведёт админ): POST {items: [{bank, secondary, new, family, ihc}]} — сохранить;
    {text, program} — разобрать вставленный текст обзора (ничего не сохраняет: админ проверяет и жмёт «Сохранить»)."""
    _, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    if "text" in body:
        db.flush(db.get())   # разбор может спросить нейросеть — базу не держим
        res = bankrates.parse(str(body.get("text") or ""), str(body.get("program") or "secondary"))
        return JSONResponse(res)
    return JSONResponse(widgets.set_banks(db.get(), body.get("items") or [], body.get("avg")))


def api_admin_learn(request: Request, body: dict | None = None):
    """«Обучение»: сводка, единая очередь с числами, цепочка решений, выученное, перепроверка."""
    _, err = _need_admin(request)
    if err:
        return err
    return JSONResponse(brain.overview(db.get()))


def api_admin_knowledge(request: Request, body: dict | None = None):
    """Всё выученное одним списком (GET ?kind=&q=); забыть (POST {type: rule|point, id})."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        b = body or {}
        return JSONResponse({"ok": brain.forget(conn, str(b.get("type", "")), b.get("id"))})
    q = request.query_params
    return JSONResponse({"items": brain.knowledge(conn, q.get("kind", ""), q.get("q", "").strip()),
                         "kinds": brain.KNOW_KINDS})


def learn_page(request: Request, body: dict | None = None):
    return _page("learn.html")


def dups_page(request: Request, body: dict | None = None):
    return _page("dups.html")


def api_admin_dups(request: Request, body: dict | None = None):
    """Очередь пар; POST {id, verdict: repeat|diff|market|reopen} сохраняет решение.
    {keep_id} — какую карточку оставить при объединении.
    {id, split} — разделить старую склейку; {id, ai} — проверить пару и применить уверенное решение.
    {id, question, answer} — записать уточнение и обновить подсказку.
    {phone_groups: текст} — номера одного агента (строка — группа), {phone_group_add: [номера]} — добавить группу."""
    user, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        b = body or {}
        if "candidates" in b or b.get("trust"):
            return _err("Обновите страницу. Решение сохраняется по одной паре.", 409)
        if "phone_groups" in b or "phone_group_add" in b:   # 25.10: «Один агент — несколько номеров»
            from . import phonegroups
            if "phone_groups" in b:
                phonegroups.save(conn, str(b.get("phone_groups") or ""))
            else:
                phonegroups.add(conn, [str(x) for x in (b.get("phone_group_add") or [])][:10])
            # перепроверка — в фоновой работе (курсор сброшен в phonegroups.save): сайт базу надолго не занимает
            _bump_cache()
            return JSONResponse({"ok": True, "phone_groups": phonegroups.listing(conn), "merged": 0})
        try:
            pid = int(b.get("id") or 0)
        except (TypeError, ValueError):
            return _err("Нет пары")
        if "answer" in b:
            saved = dupreview.answer_question(conn, pid, user["id"], b.get("question"), b["answer"])
            if not saved["ok"]:
                return JSONResponse(saved, status_code=409 if saved.get("stale") else 400)
            result = dupreview.review_queue_hint(conn, pid)
            return JSONResponse({"answers": saved["answers"], **result})
        if b.get("ai"):
            return JSONResponse(dupreview.review_queue_hint(conn, pid))
        if b.get("split"):
            ok = dupreview.split(conn, pid, user["id"])
        else:
            verdict = str(b.get("verdict") or "")
            keep_id = b.get("keep_id") if verdict in ("repeat", "same") else None
            if verdict in ("repeat", "same") and "keep_id" in b and type(keep_id) is not int:
                return _err("Выберите карточку, которую нужно оставить.")
            note = dup_learning.lesson(b.get("explanation"), b.get("field"), b.get("reuse_explanation"))
            feedback = b.get("ai_feedback")
            if feedback not in (None, "accepted", "rejected"):
                return _err("Неизвестная оценка подсказки.")
            res = dupreview.save_manual_decision(conn, pid, verdict, user["id"], keep_id,
                                                lesson=note, ai_feedback=feedback, seen_verdict=b.get("seen_verdict"))
            if not res["ok"]:
                return JSONResponse(res, status_code=409 if res.get("stale") else 400)
            _bump_cache()
            return JSONResponse(res)
        conn.commit()
        _bump_cache()
        return JSONResponse({"ok": ok})
    q = request.query_params
    status = q.get("status", "open")
    if status not in ("open", "manual", "offers", "price", "auto", "done"):
        return _err("Неизвестная очередь.")
    try:
        off = max(0, int(q.get("offset") or 0))
    except ValueError:
        off = 0
    skip = [int(value) for value in q.get("skip", "").split(",")[:150] if value.isascii() and value.isdigit() and len(value) <= 18]
    view = q.get("view")
    current = q.get("current", "")
    current = (int(current) if view == "summary" and status in ("open", "manual", "offers", "price")
               and current.isascii() and current.isdigit() and len(current) <= 18 else None)
    limit = 30
    if view == "summary":
        limit = 0
    elif view == "pair" and status in ("open", "manual", "offers", "price"):
        limit = 1
    return JSONResponse(dupreview.pairs(conn, status, limit, off, skip, reviewer_id=user["id"], current=current))


def api_admin_recheck(request: Request, body: dict | None = None):
    """Перепроверка всех объектов по справочнику адресов и нарисованным районам: {action: run | rollback}."""
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if (body or {}).get("action") == "rollback":
        n = autolearn.rollback_recheck(conn)
        _bump_cache()
        return JSONResponse({"ok": True, "reverted": n})
    rep = autolearn.recheck_all(conn)
    _bump_cache()
    return JSONResponse({"ok": True, **rep})


def api_admin_geo_audit(request: Request, body: dict | None = None):
    """ТЗ «админка-гео» P0.0: GET — отчёт (ничего не меняет); POST {rules: [id], junk: [имя], labels: bool} — применить
    выбранное админом (каждое изменение объекта — в журнал правок, откат по объекту)."""
    _, err = _need_admin(request)
    if err:
        return err
    from . import geoaudit
    conn = db.get()
    if request.method == "POST":
        body = body or {}
        res = geoaudit.apply(conn, [int(x) for x in body.get("rules") or [] if str(x).isdigit()],
                             [str(x) for x in body.get("junk") or []], bool(body.get("labels")),
                             broken=[int(x) for x in body.get("broken") or [] if str(x).isdigit()],
                             points=[str(x) for x in body.get("points") or []],
                             cx_points=[str(x) for x in body.get("cx_points") or []],
                             dupes=[str(x) for x in body.get("dupes") or []])
        _bump_cache()
        return JSONResponse({"ok": True, **res})
    return JSONResponse(geoaudit.report(conn))


def api_admin_geo_quality(request: Request, body: dict | None = None):
    """Панель качества на /learn: сейчас, неделю назад, по дням."""
    _, err = _need_admin(request)
    if err:
        return err
    from . import geoquality
    if request.query_params.get("outside"):   # карта районов: точки домов вне всех контуров
        return JSONResponse({"items": geoquality.outside_points(db.get())})
    return JSONResponse(geoquality.dashboard(db.get()))


def api_admin_edits(request: Request, body: dict | None = None):
    _, err = _need_admin(request)
    if err:
        return err
    conn = db.get()
    if request.method == "POST":
        ok = agent.revert_edit(conn, _num((body or {}).get("id"), int) or 0)
        if ok:
            _bump_cache()
        return JSONResponse({"ok": ok})
    lid = _num(request.query_params.get("listing"), int)
    if lid:   # история одного объекта: что, кем/чем, когда (ТЗ «админка-гео» P0.3)
        rows = conn.execute("""SELECT e.*, u.name AS u_name, u.email AS u_email FROM listing_edits e
                               LEFT JOIN users u ON u.id = e.user_id WHERE e.listing_id = ? ORDER BY e.id DESC LIMIT 200""",
                            (lid,)).fetchall()
        return JSONResponse({"items": [{"id": r["id"], "ts": r["ts"], "field": r["field"], "old": json.loads(r["old"] or "null"),
                                        "new": json.loads(r["new"] or "null"), "reverted": r["reverted"],
                                        "who": r["src"] or ("сервис" if r["user_id"] == 0 else (r["u_name"] or r["u_email"] or "пользователь"))}
                                       for r in rows]})
    qp = request.query_params
    return JSONResponse(agent.edits_for_admin(conn, who=qp.get("who", "agent"), q=qp.get("q", ""),
                                              page=max(1, _num(qp.get("page"), int) or 1)))


# ─── отладка (только админ) ────────────────────────────────────────────────
def api_parse(request: Request, body: dict | None = None):
    """Проверить разбор текста, ничего не сохраняя (только админ: тратит запросы к нейросети)."""
    _, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    kind, objs = parser.parse(str(body.get("text", ""))[:8000])
    return JSONResponse({"kind": kind, "objects": [o.to_dict() for o in objs]})


def api_add_message(request: Request, body: dict | None = None):
    """Добавить сообщение вручную (например, переслать объект, которого нет в чатах). Только админ."""
    _, err = _need_admin(request)
    if err:
        return err
    body = body or {}
    conn = db.get()
    mid = ingest.add_message(conn, source="manual", text=str(body.get("text", ""))[:8000], chat_name="вручную")
    if mid is None:
        return JSONResponse({"status": "duplicate"})
    return JSONResponse(ingest.process_message(conn, mid))



def robots_txt(request: Request, body: dict | None = None):
    """Поисковикам: главная, объекты и открытые страницы — можно; кабинеты, админка, API и подборки клиентов — нет."""
    lines = ["User-agent: *", "Allow: /", "Disallow: /api/", "Disallow: /admin", "Disallow: /fix", "Disallow: /learn",
             "Disallow: /c/", "Disallow: /cabinet", "Disallow: /clients", "Disallow: /picks", "Disallow: /planner",
             "Disallow: /work", "Disallow: /my", "Disallow: /settings", "Disallow: /notifications", "Disallow: /pay",
             "Disallow: /*?ref=", "Disallow: /*?open=", "Disallow: /*&open=", "", f"Sitemap: {config.SITE_URL}/sitemap.xml"]
    return Response("\n".join(lines) + "\n", media_type="text/plain; charset=utf-8")


def sitemap_xml(request: Request, body: dict | None = None):
    """Карта сайта: открытые страницы и все объекты на сайте (до 45 000)."""
    from xml.sax.saxutils import escape
    base = config.SITE_URL
    urls = [(f"{base}/", None), (f"{base}/how", None), (f"{base}/market", None), (f"{base}/privacy", None), (f"{base}/terms", None),
            (f"{base}/offer", None), (f"{base}/consent", None), (f"{base}/contacts", None),
            (f"{base}/requests", None), (f"{base}/agent", None)]   # 10.11: и запросы покупателей, и страница для агентов
    # карточки объектов в карту сайта не входят: в них данные агентов из чатов — в поиск только открытые страницы
    body_xml = "".join(f"<url><loc>{escape(u)}</loc>"
                       + (f"<lastmod>{time.strftime('%Y-%m-%d', time.gmtime(ts))}</lastmod>" if ts else "") + "</url>"
                       for u, ts in urls)
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + body_xml + "</urlset>", media_type="application/xml; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=3600"})


def favicon_ico(request: Request, body: dict | None = None):
    """Старые браузеры и Яндекс просят /favicon.ico — отдаём значок 1+1 (PNG подходит)."""
    return FileResponse(WEB / "icon-192.png", media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


_NOT_FOUND_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Страница не найдена · 1+1</title>
<meta name="robots" content="noindex"><link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#03302f;color:#f3e8bc;
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;text-align:center;padding:16px}
a{color:#035352;background:#f3e8bc;border-radius:999px;padding:10px 20px;text-decoration:none;font-weight:600;display:inline-block;margin:6px}
a.l{background:transparent;color:#f3e8bc;border:1px solid rgba(243,232,188,.4)}b{font-size:56px;display:block;line-height:1}</style></head>
<body><main><b>404</b><h1>Такой страницы нет</h1><p>Возможно, ссылка устарела или объект уже снят с продажи.</p>
<a href="/">К поиску объектов</a><a class="l" href="/how">Как это работает</a></main></body></html>"""


async def _not_found(request: Request, exc: Exception):
    """404: для страниц — понятная страница с шапкой и ссылкой на поиск; для API — как раньше, JSON."""
    if request.url.path.startswith(("/api/", "/static/", "/photos/")):
        return JSONResponse({"detail": "не найдено"}, status_code=404)
    return Response(_NOT_FOUND_HTML, status_code=404, media_type="text/html; charset=utf-8")


routes = [
    Route("/", threaded(index)),
    Route("/admin", threaded(admin_page)),
    Route("/how", threaded(how_page)),
    Route("/privacy", threaded(privacy_page)),
    Route("/terms", threaded(terms_page)),
    Route("/offer", threaded(offer_page)),
    Route("/consent", threaded(consent_page)),
    Route("/contacts", threaded(contacts_page)),
    Route("/api/meta", threaded(api_meta)),
    Route("/api/listings", threaded(api_listings)),
    Route("/api/listings/hot-preview", threaded(api_own_hot_preview), methods=["POST"]),
    Route("/api/listings/address-point", threaded(api_address_point)),
    Route("/api/listings/{id:int}/similar", threaded(api_similar_listings)),
    Route("/api/listings/{id:int}", threaded(api_listing)),
    Route("/api/facets", threaded(api_facets)),
    Route("/api/map", threaded(api_map)),
    Route("/api/districts/map", threaded(api_districts_map)),
    Route("/api/admin/recheck", threaded(api_admin_recheck), methods=["POST"]),
    Route("/api/admin/learn", threaded(api_admin_learn)),
    Route("/api/dashboard", threaded(api_dashboard)),
    Route("/api/clients", threaded(api_clients), methods=["GET", "POST", "DELETE"]),
    Route("/api/clients/{id:int}/{what}", threaded(api_client_action), methods=["GET", "POST"]),
    Route("/clients", threaded(clients_page)),
    Route("/api/widgets", threaded(api_widgets)),
    Route("/api/admin/banks", threaded(api_admin_banks), methods=["POST"]),
    Route("/api/admin/learn/knowledge", threaded(api_admin_knowledge), methods=["GET", "POST"]),
    Route("/learn", threaded(learn_page)),
    Route("/dups", threaded(dups_page)),
    Route("/api/admin/dups", threaded(api_admin_dups), methods=["GET", "POST"]),
    Route("/api/stats", threaded(api_stats)),
    Route("/api/live", threaded(api_live)),
    Route("/api/login", threaded(api_login), methods=["POST"]),
    Route("/api/auth/tg/start", threaded(api_tg_start), methods=["POST"]),
    Route("/api/auth/tg/status", threaded(api_tg_status)),
    Route("/api/auth/email/start", threaded(api_email_start), methods=["POST"]),
    Route("/api/auth/email/verify", threaded(api_email_verify), methods=["POST"]),
    Route("/api/auth/logout", threaded(api_logout), methods=["POST"]),
    Route("/api/auth/phone", threaded(api_phone_login), methods=["GET", "POST"]),
    Route("/api/account/email", threaded(api_account_email), methods=["POST"]),
    Route("/api/me", threaded(api_me)),
    Route("/api/favorites", threaded(api_favorites)),
    Route("/api/hidden", threaded(api_hidden), methods=["GET", "POST"]),
    Route("/api/recent", threaded(api_recent)),
    Route("/api/favorites/{id:int}", threaded(api_favorite_toggle), methods=["POST"]),
    Route("/api/promo", threaded(api_promo), methods=["POST"]),
    Route("/api/complaints", threaded(api_complaint), methods=["POST"]),
    Route("/api/feedback", threaded(api_feedback), methods=["POST"]),
    Route("/api/pay", threaded(api_pay), methods=["GET", "POST"]),
    Route("/pay", threaded(pay_page)),
    Route("/api/payments/yookassa", threaded(api_yookassa), methods=["POST"]),
    Route("/api/admin/overview", threaded(api_admin_overview)),
    Route("/api/admin/mailtest", threaded(api_admin_mailtest), methods=["POST"]),
    Route("/api/admin/billing", threaded(api_admin_billing), methods=["POST"]),
    Route("/api/admin/queue", threaded(api_admin_queue), methods=["POST"]),
    Route("/api/admin/online", threaded(api_admin_online)),
    Route("/api/ping", threaded(api_ping), methods=["POST"]),
    Route("/api/admin/stats", threaded(api_admin_stats)),
    Route("/api/admin/users", threaded(api_admin_users)),
    Route("/api/admin/users/{id:int}", threaded(api_admin_user_action), methods=["POST"]),
    Route("/api/admin/promos", threaded(api_admin_promos), methods=["GET", "POST", "DELETE"]),
    Route("/api/admin/optouts", threaded(api_admin_optouts), methods=["GET", "POST"]),
    Route("/api/admin/complaints", threaded(api_admin_complaints), methods=["GET", "POST"]),
    Route("/api/parse", threaded(api_parse), methods=["POST"]),
    Route("/api/messages", threaded(api_add_message), methods=["POST"]),
    Route("/api/notes/{id:int}", threaded(api_note), methods=["POST"]),
    Route("/api/worklog", threaded(api_worklog), methods=["GET", "POST", "DELETE"]),
    Route("/api/saved", threaded(api_saved), methods=["GET", "POST", "DELETE"]),
    Route("/api/notices", threaded(api_notices), methods=["GET", "POST"]),
    Route("/notifications", threaded(notices_page)),
    Route("/api/notices/peek", threaded(api_notices_peek)),
    Route("/market", threaded(market_page)),
    Route("/planner", threaded(planner_page)),
    Route("/requests", threaded(requests_page)),
    Route("/api/requests", threaded(api_requests), methods=["GET", "POST"]),
    Route("/api/export/requests", threaded(api_export_requests)),
    Route("/picks", threaded(picks_page)),
    Route("/work", threaded(work_page)),
    Route("/compare", threaded(compare_page)),
    Route("/settings", threaded(settings_page)),
    Route("/sw.js", threaded(service_worker)),
    Route("/my", threaded(my_page)),
    Route("/my/edit", threaded(my_page)),
    Route("/api/settings", threaded(api_settings), methods=["GET", "POST"]),
    Route("/cabinet", threaded(cabinet_page)),
    Route("/c/{token}", threaded(pick_page)),
    Route("/api/picks", threaded(api_picks), methods=["GET", "POST", "DELETE"]),
    Route("/api/picks/{id:int}/items", threaded(api_pick_items), methods=["POST"]),
    Route("/api/picks/{id:int}/similar", threaded(api_pick_similar)),
    Route("/api/c/consent", threaded(api_cookie_consent), methods=["POST"]),
    Route("/api/c/{token}", threaded(api_pick_public)),
    Route("/api/c/{token}/video/{id:int}/{name}", threaded(pick_video_file)),
    Route("/api/c/{token}/react", threaded(api_pick_react), methods=["POST"]),
    Route("/planner/{uid:int}-{token}.ics", threaded(planner_feed)),
    Route("/api/planner", threaded(api_planner), methods=["GET", "POST", "DELETE"]),
    Route("/api/planner/notes", threaded(api_planner_note), methods=["POST"]),
    Route("/api/planner/{id:int}.ics", threaded(api_planner_ics)),
    Route("/api/market", threaded(api_market)),
    Route("/saved/off", threaded(saved_off_page)),
    Route("/api/agent", threaded(api_agent)),
    Route("/api/agent/verify", threaded(api_agent_verify), methods=["GET", "POST"]),
    Route("/api/agent/listings", threaded(api_agent_create), methods=["POST"]),
    Route("/api/agent/listings/{id:int}", threaded(api_agent_edit), methods=["POST"]),
    Route("/api/agent/listings/{id:int}/photos", threaded(api_agent_photo), methods=["POST", "DELETE"]),
    Route("/api/agent/listings/{id:int}/video", api_agent_video_upload, methods=["POST"]),
    Route("/api/agent/listings/{id:int}/video", threaded(api_agent_video_remove), methods=["DELETE"]),
    Route("/api/agent/describe", threaded(api_agent_describe), methods=["POST"]),
    Route("/agent/confirm", threaded(agent_confirm_page)),
    Route("/agent", threaded(agent_num_page)),
    Route("/consent-publish", threaded(consent_publish_page)),
    Route("/license", threaded(license_page)),
    Route("/api/agent/consent", threaded(api_agent_consent), methods=["GET", "POST"]),
    Route("/api/admin/edits", threaded(api_admin_edits), methods=["GET", "POST"]),
    Route("/api/admin/chats", threaded(api_admin_chats), methods=["GET", "POST"]),
    Route("/api/admin/listings/{id:int}/geo", threaded(api_admin_geo), methods=["POST"]),
    Route("/api/admin/geo-quality", threaded(api_admin_geo_quality)),
    Route("/api/admin/geo-queue", threaded(api_admin_geo_queue)),
    Route("/api/admin/fix", threaded(api_admin_fix), methods=["GET", "POST"]),
    Route("/api/admin/repair-phrase", threaded(api_admin_repair_phrase), methods=["POST"]),
    Route("/api/admin/place-phrase", threaded(api_admin_place_phrase), methods=["POST"]),
    Route("/api/admin/unparsed", threaded(api_admin_unparsed)),
    Route("/api/admin/geo-audit", threaded(api_admin_geo_audit), methods=["GET", "POST"]),
    Route("/api/admin/dir", threaded(api_admin_dir), methods=["GET", "POST"]),
    Route("/api/admin/reconcile", threaded(api_admin_reconcile), methods=["GET", "POST"]),
    Route("/admin/map", threaded(districts_map_page)),
    Route("/api/admin/districts", threaded(api_admin_districts), methods=["GET", "POST"]),
    Route("/fix", threaded(fix_page)),
    Route("/api/admin/listings/{id:int}/action", threaded(api_admin_listing_action), methods=["POST"]),
    Route("/api/admin/banned", threaded(api_admin_banned)),
    Route("/api/admin/phones/ban", threaded(api_admin_phone_ban), methods=["POST"]),
    Route("/api/admin/phones", threaded(api_admin_phones)),
    Route("/api/admin/listings/{id:int}/place", threaded(api_admin_place), methods=["POST"]),
    Route("/api/admin/place-queue", threaded(api_admin_place_queue), methods=["GET", "POST"]),
    Route("/robots.txt", threaded(robots_txt)),
    Route("/sitemap.xml", threaded(sitemap_xml)),
    Route("/favicon.ico", threaded(favicon_ico)),
    Mount("/static", StaticFiles(directory=WEB), name="static"),
    Route("/photos/{folder}/{name}", threaded(photo_file)),
    Route("/listing-videos/{id:int}/{name}", threaded(listing_video_file)),
]

async def _server_error(request: Request, exc: Exception):
    """Любая непредвиденная ошибка — понятный ответ (а не «Ошибка 500») и подробности в журнал."""
    log.error("ошибка %s %s", request.method, request.url.path, exc_info=exc)
    if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc):
        return _err("Сайт сейчас обновляет базу — попробуйте ещё раз через минуту.", 503)
    return _err(f"Что-то пошло не так на сервере ({type(exc).__name__}). Попробуйте ещё раз; если повторится — "
                f"пришлите скриншот.", 500)


# Защита браузера от чужих скриптов (CSP): код, стили и шрифты — только с самого сайта (18.10: шрифты и карта —
# свои копии в web/vendor, браузер посетителя не обращается к Google/Cloudflare); встроенных
# обработчиков onclick и eval нет. Стили inline разрешены (style="…" в разметке), картинки — с любых https (фото фида).
CSP = ("default-src 'self'; "
       "script-src 'self'; "
       "style-src 'self' 'unsafe-inline'; "
       "font-src 'self' data:; "
       "img-src 'self' data: blob: https:; "
       "connect-src 'self'; media-src 'self'; frame-src 'self' https://kinescope.io/embed/; "
       "frame-ancestors 'self'; worker-src 'self'; manifest-src 'self'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'")


class _CSP:
    """Добавляет заголовок CSP ко всем ответам сайта."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)

        async def send2(msg):
            if msg["type"] == "http.response.start":
                headers = [h for h in msg.get("headers", []) if h[0].lower() != b"content-security-policy"]
                headers.append((b"content-security-policy", CSP.encode()))
                msg = {**msg, "headers": headers}
            await send(msg)
        return await self.inner(scope, receive, send2)


@asynccontextmanager
async def _lifespan(app):
    stop = threading.Event()
    if catalog_cache.directory() is not None:
        threading.Thread(target=catalog_cache.warm, args=(stop,), name="catalog-cache", daemon=True).start()
    try:
        yield
    finally:
        stop.set()


app = _CSP(Starlette(routes=routes, lifespan=_lifespan, exception_handlers={404: _not_found, Exception: _server_error}))
