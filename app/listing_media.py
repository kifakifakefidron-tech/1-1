"""Публичные ссылки на материалы своего объекта."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlencode, urlsplit

FIELDS = {"photo_drive_url": "Фото на диске", "video_drive_url": "Видео на диске"}
MAX_URL_LENGTH = 500
LINK_ERROR = "Разрешены только публичные ссылки Google Диска и Яндекс Диска."
_GOOGLE_HOST = "drive.google.com"
_YANDEX_HOSTS = {"disk.yandex.ru", "disk.yandex.com", "yadi.sk"}
_TOKEN = r"[A-Za-z0-9_-]{1,200}"
_GOOGLE_FILE = re.compile(rf"/file/(?:u/[0-9]+/)?d/({_TOKEN})(?:/(?:view|preview|edit))?/?")
_GOOGLE_FOLDER = re.compile(rf"/drive/(?:u/[0-9]+/)?folders/({_TOKEN})/?")
_YANDEX_SHARE = re.compile(rf"/[adi]/{_TOKEN}/?")
_TEXT_URL = re.compile(
    r"""(?:[a-z][a-z0-9+.-]*://|//|(?<!\w)(?:tg|telegram|whatsapp|viber|mailto):)[^\s<>'"\x60]+
        |(?<![\w.@/-])(?:[a-zа-яё0-9-]+\.)+(?:xn--[a-z0-9-]+|[a-z]{2,63}|рф|рус|москва|дети)
         (?![\w-])(?:[/:?#][^\s<>'"\x60]+)?""",
    re.IGNORECASE | re.VERBOSE,
)


def drive_url(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(LINK_ERROR)
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_URL_LENGTH or "\\" in value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(LINK_ERROR)

    parts = urlsplit(value)
    host = parts.netloc.lower()
    if parts.scheme != "https":
        raise ValueError(LINK_ERROR)
    if host in _YANDEX_HOSTS and _YANDEX_SHARE.fullmatch(parts.path):
        return f"https://{host}{parts.path.rstrip('/')}"
    if host != _GOOGLE_HOST:
        raise ValueError(LINK_ERROR)

    params = parse_qs(parts.query, keep_blank_values=True)
    query = {}
    if file := _GOOGLE_FILE.fullmatch(parts.path):
        path = f"/file/d/{file[1]}/view"
    elif folder := _GOOGLE_FOLDER.fullmatch(parts.path):
        path = f"/drive/folders/{folder[1]}"
    elif parts.path.rstrip("/") == "/open":
        path = "/open"
        query["id"] = _query_token(params, "id")
    elif parts.path.rstrip("/") == "/uc":
        path = f"/file/d/{_query_token(params, 'id')}/view"
    else:
        raise ValueError(LINK_ERROR)
    if "resourcekey" in params:
        query["resourcekey"] = _query_token(params, "resourcekey")
    return f"https://{host}{path}" + ("?" + urlencode(query) if query else "")


def _query_token(params: dict, key: str) -> str:
    values = params.get(key, [])
    if len(values) != 1 or not re.fullmatch(_TOKEN, values[0]):
        raise ValueError(LINK_ERROR)
    return values[0]


def normalize_description_links(text: str) -> str:
    def replace(match: re.Match) -> str:
        raw = match[0].rstrip(".,;!?)}…")
        if raw.startswith("//"):
            value = "https:" + raw
        elif "://" not in raw and ":" not in raw.split("/", 1)[0]:
            value = "https://" + raw
        else:
            value = raw
        return drive_url(value) + match[0][len(raw):]

    return _TEXT_URL.sub(replace, text)


def split_description(description: str | None) -> tuple[str, dict[str, str]]:
    text = (description or "").rstrip()
    links = {}
    while text:
        before, _, line = text.rpartition("\n")
        label, _, value = line.partition(" — ")
        field = next((key for key, name in FIELDS.items() if name == label), None)
        if not field:
            break
        try:
            url = drive_url(value)
        except ValueError:
            break
        if not url:
            break
        links.setdefault(field, url)
        text = before.rstrip()
    return text, links


def format_description(text: str, links: dict) -> str:
    media = "\n".join(f"{name} — {links[key]}" for key, name in FIELDS.items() if links.get(key))
    return "\n\n".join(part for part in (text, media) if part)
