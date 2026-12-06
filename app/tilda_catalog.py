"""Опубликованный каталог «Стрелы» и сверка с выгрузкой Тильды."""
from __future__ import annotations

import json
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urljoin

SITE = "https://arrowsrealty.ru/"
HOSTS = {"arrowsrealty.ru", "www.arrowsrealty.ru"}
_ENDPOINT = "https://store.tildacdn.com/api/getproductslist/"
_PART = "874801441142"
_RECORD = "858533649"
_PAGE_SIZE = 100
_MAX_PRODUCTS = 10_000
_HEADERS = {"User-Agent": "1plus1-search/1.0", "Cache-Control": "no-cache"}


def get(url: str) -> bytes:
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read()


def published_products() -> dict[str, dict]:
    products = {}
    total = None
    part = 1
    while True:
        query = urlencode({"storepartuid": _PART, "recid": _RECORD, "getparts": "true",
                           "getoptions": "false", "slice": part, "size": _PAGE_SIZE})
        page = json.loads(get(f"{_ENDPOINT}?{query}"))
        count, items = page.get("total"), page.get("products")
        if (str(page.get("partuid")) != _PART or type(count) is not int or not 0 <= count <= _MAX_PRODUCTS
                or (total is not None and total != count) or not isinstance(items, list)
                or len(items) != min(_PAGE_SIZE, count - len(products))):
            raise ValueError(f"Неполная страница каталога «Стрелы» №{part}")
        total = count
        for item in items:
            uid = str(item.get("uid") or "")
            if not uid.isascii() or not uid.isdecimal() or uid in products:
                raise ValueError(f"Некорректный или повторный ID на странице «Стрелы» №{part}")
            products[uid] = item
        next_part = page.get("nextslice")
        if len(products) == total and next_part in (None, 0, ""):
            return products
        if next_part != part + 1 or len(products) >= total:
            raise ValueError(f"Обрыв списка «Стрелы» на странице №{part}")
        part += 1


def reconcile(products: dict[str, dict], yml: list[ET.Element]) -> list[ET.Element]:
    by_id = {element.get("id"): element for element in yml}
    return [_offer(uid, products[uid], by_id.get(uid)) for uid in sorted(products)]


def _offer(uid: str, product: dict, yml: ET.Element | None) -> ET.Element:
    element = ET.Element("offer", id=uid)
    values = {"description": product.get("descr") or product.get("text"),
              "price": product.get("price"), "vendorCode": product.get("sku"),
              "vendor": product.get("brand"), "name": product.get("title"),
              "url": urljoin(SITE, product["url"]) if product.get("url") else None}
    for key, value in values.items():
        if value in (None, "") and yml is not None:
            value = yml.findtext(key)
        if value not in (None, ""):
            ET.SubElement(element, key).text = str(value)

    gallery = product.get("gallery")
    if isinstance(gallery, str):
        try:
            gallery = json.loads(gallery)
        except ValueError:
            gallery = None
    if isinstance(gallery, list):
        pictures = [item.get("img") for item in gallery if isinstance(item, dict)]
    else:
        pictures = [picture.text for picture in yml.findall("picture")] if yml is not None else []
    for url in pictures:
        if isinstance(url, str) and url.startswith("https://"):
            ET.SubElement(element, "picture").text = url

    params = {p.get("name"): p.text for p in yml.findall("param")} if yml is not None else {}
    for item in product.get("characteristics") or []:
        if item.get("title"):
            params[item["title"]] = item.get("value")
    for name, value in sorted((key, val) for key, val in params.items() if key):
        ET.SubElement(element, "param", name=name).text = "" if value is None else str(value)
    return element
