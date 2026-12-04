"""Один запрос к DeepSeek на одно сообщение.

Старая система гоняла каждое сообщение через 5–7 последовательных запросов, и
каждый следующий мог потерять или исказить найденное предыдущим. Здесь — один
запрос со строгой схемой ответа, а всё, что надёжнее делается правилами
(справочник районов/ЖК, телефоны, единицы площади), делается правилами.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from . import config

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """Ты разбираешь сообщения из риелторских чатов Краснодара.
Строки сообщения пронумерованы: «12| текст».
Верни ТОЛЬКО JSON без пояснений:
{"kind": "listing" | "request" | "other",
 "objects": [{
   "lines": [первая, последняя],
   "type": "flat" | "room" | "house" | "land" | "commercial",
   "deal": "sale" | "rent",
   "rooms": число или null (студия = 0),
   "area_m2": число или null,
   "land_sotki": число или null,
   "floor": число или null, "floors": число или null,
   "price_rub": целое число в рублях или null (для аренды — в месяц),
   "complex": "название ЖК" или null,
   "district": "район/микрорайон как написано" или null,
   "settlement": "населённый пункт, если не Краснодар" или null,
   "street": "улица без слова ул." или null, "house": "номер дома" или null
 }]}

Правила:
- kind=listing — продают или сдают объект(ы). kind=request — кто-то ищет/покупает. kind=other — всё остальное (реклама, болтовня, услуги). Для request и other objects = [].
- ОДИН объект = ОДНА квартира/дом/участок/помещение со своей ценой. Подборку («портянку») обязательно дели: каждый объект отдельно.
- lines — номера первой и последней строки, где описан ЭТОТ объект (от ЖК/адреса до цены и строк сразу после неё вроде «Заклад обсуждаем»). Диапазоны разных объектов не пересекаются. Общую шапку и контакты в конце в диапазон не включай.
- Несколько вариантов одного проекта с одной площадью («две спальни — 6,3 млн, три спальни — 6,6 млн») — это один объект, цена — меньшая.
- Пиши ТОЛЬКО то, что прямо есть в тексте. Не угадывай ЖК и район «по знанию города». Нет в тексте — null.
- «сот», «соток», «сотки» — это land_sotki, НЕ area_m2. «га» = 100 соток.
- Квартира в новостройке, переуступка, ДДУ — тоже type=flat (отдельного типа «новостройка» нет).
- Дом на участке: type=house, area_m2 — площадь дома, land_sotki — участок.
- Цена: «7,9 млн» = 7900000, «6500 т.р.» = 6500000, «7,8🍋» = 7800000. Риелторы пишут цену в тысячах:
  «Цена 3200» при продаже квартиры = 3200000, «5600 💰» = 5600000.
- НЕ цена объекта: обременение («Обрем 450 Сбербанк»), сумма в ДКП («В дкп 1350»), задаток, комиссия, кэшбэк, цена за м².
- «5/16» и «Этаж 5/16» — этаж/этажность; «ул. Домбайская 17/25», «39/2к7» — номер дома, не этаж.
"""


class LLMError(RuntimeError):
    pass


class LLMRejected(LLMError):
    pass


JSON_TEXT_LIMIT = 20_000
failures = 0  # сколько раз нейросеть не ответила (worker читает и обнуляет каждый цикл)
parsed_messages = 0


def available() -> bool:
    return bool(config.DEEPSEEK_API_KEY)


def vision_available() -> bool:
    return (available() and config.DEEPSEEK_URL.startswith("https://api.deepseek.com/")
            and config.DEEPSEEK_MODEL in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"))


def _request(body: dict) -> urllib.request.Request:
    body["model"] = config.DEEPSEEK_MODEL
    if config.DEEPSEEK_THINKING is not None:
        body["thinking"] = {"type": config.DEEPSEEK_THINKING}
    return urllib.request.Request(
        config.DEEPSEEK_URL,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )


def numbered(text: str, limit: int = 8000) -> str:
    """Текст с номерами строк: нейросеть отвечает «объект — строки 3–9» вместо
    переписывания текста (так ответ короткий и не обрезается на длинных подборках)."""
    out, size = [], 0
    for i, line in enumerate(text.splitlines(), 1):
        row = f"{i}| {line}"
        size += len(row) + 1
        if size > limit:
            break
        out.append(row)
    return "\n".join(out)


def parse_message(text: str, retries: int = 2, *, price_hints: tuple[str, ...] = ()) -> dict:
    """Возвращает словарь по схеме из SYSTEM_PROMPT. Бросает LLMError."""
    global failures, parsed_messages
    body = {
        "temperature": 0,
        "max_tokens": 4000,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT + ("\nПодтверждённые админом единицы цены:\n" + "\n".join(price_hints)
                                                         if price_hints else "")},
            {"role": "user", "content": numbered(text)},
        ],
    }
    req = _request(body)
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read())
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise LLMError("ответ не объект")
            parsed.setdefault("objects", [])
            parsed_messages += 1
            return parsed
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, LLMError) as e:
            last = e
            log.warning("DeepSeek: попытка %s не удалась: %s", attempt + 1, e)
            if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code not in (408, 429):
                break
            if attempt == retries:
                break
            time.sleep(2 * (attempt + 1))
    failures += 1
    raise LLMError(str(last))


def ask_json(system: str, user: str | list[dict], max_tokens: int = 3000) -> dict:
    """Запрос с ответом JSON. Блоки текста и изображений передаются целиком."""
    content = user[:JSON_TEXT_LIMIT] if isinstance(user, str) else user
    body = {"temperature": 0, "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
    req = _request(body)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        message = data["choices"][0]["message"]
        if message.get("refusal"):
            raise LLMRejected("DeepSeek отклонил содержимое запроса")
        parsed = json.loads(message["content"])
    except urllib.error.HTTPError as e:
        if e.code in (400, 413, 415, 422):
            raise LLMRejected(str(e)) from e
        raise LLMError(str(e)) from e
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
        raise LLMError(str(e)) from e
    if not isinstance(parsed, dict):
        raise LLMError("ответ не объект")
    return parsed


def ask_text(system: str, user: str, max_tokens: int = 1200, temperature: float = 0.7) -> str:
    """Один запрос с ответом-текстом (например, продающее описание объявления). Бросает LLMError."""
    body = {"temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user[:8000]}]}
    req = _request(body)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        text = str(data["choices"][0]["message"]["content"] or "").strip()
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
        raise LLMError(str(e)) from e
    if not text:
        raise LLMError("пустой ответ")
    return text
