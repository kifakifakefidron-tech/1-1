"""Примеры и пояснения администратора для сравнения объявлений."""
from __future__ import annotations

import json

from . import parser
from .rules import mask_phones

LABELS = ("repeat", "diff", "market")
REQUIRED = 300
CONFIDENCE = 0.90
LESSON_LIMIT = 600
FIELDS = {
    "address": ("населённый пункт", "ЖК", "улица", "дом и корпус", "номер квартиры"),
    "area": ("площадь, м²", "участок, соток"),
    "layout": ("комнаты", "планировка", "этаж", "этажей"),
    "price": ("цена, ₽",),
    "contact": ("общий контакт",),
    "description": ("совпало описание", "совпали фото"),
}


def progress(conn) -> dict:
    counts = dict.fromkeys(LABELS, 0)
    for label, count in conn.execute("""SELECT status, COUNT(*) FROM dup_pairs
        WHERE user_id > 0 AND status IN ('repeat','same','diff','market') GROUP BY status"""):
        counts["repeat" if label == "same" else label] += count
    return {"counts": counts, "required": REQUIRED, "ready": min(counts.values()) >= REQUIRED,
            "confidence": CONFIDENCE}


def revision(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(id),0) FROM dup_review_actions WHERE action='manual'").fetchone()[0]


def lesson(note, field, reuse) -> dict | None:
    if not isinstance(note, str) or not note.strip():
        return None
    text = mask_phones(parser.mask_names(note.strip()[:LESSON_LIMIT]), "[телефон]").strip()
    return {"note": text, "field": field if isinstance(field, str) and field in FIELDS else "",
            "reuse": reuse is not False} if text else None


def signals(comparison, *, shared_contact, matching_text=None, shared_photos=None) -> dict:
    """Структура совпадений и отличий, без привязки к конкретным адресам."""
    profile = {}
    for block in ("поля карточек", "распознано в исходниках"):
        for field, relation in comparison.get(block, {}).items():
            status = relation[2]
            if status.startswith("только "):
                status = "у одного"
            elif "в пределах допуска" in status:
                status = "в пределах допуска"
            elif "выше допуска" in status:
                status = "различается"
            if field not in profile or status != "у одного":
                profile[field] = status
    profile["общий контакт"] = "да" if shared_contact else "нет"
    if matching_text is not None:
        profile["совпало описание"] = "да" if matching_text else "нет"
    if shared_photos is not None:
        profile["совпали фото"] = "да" if shared_photos else "нет"
    return profile


def examples(conn, profile: dict, *, exclude_pair: int | None = None) -> list[dict]:
    """Подбирает похожие ручные решения по признакам сравнения, включая пояснения."""
    picked = []
    for label in LABELS:
        ranked = []
        for rid, raw in conn.execute("""SELECT r.id,r.snapshot FROM dup_review_actions r
            JOIN dup_pairs p ON p.id=r.pair_id
            WHERE r.action='manual' AND r.decision=? AND p.status=r.decision AND p.user_id>0
              AND p.id IS NOT ? AND r.id=(SELECT MAX(id) FROM dup_review_actions
                                         WHERE pair_id=p.id AND action='manual')
            ORDER BY r.id DESC LIMIT ?""", (label, exclude_pair, REQUIRED)):
            try:
                saved = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(saved, dict) or not isinstance(saved.get("comparison"), dict):
                continue
            note = saved.get("lesson") or {}
            if note.get("reuse") is False:
                continue
            previous = saved.get("signals") or signals(saved["comparison"], shared_contact=saved.get("shared_contact"))
            common = profile.keys() & previous.keys()
            if len(common) < 3:
                continue
            fields = FIELDS.get(note.get("field"), ())
            explanation = note.get("note") if not fields or any(f in common for f in fields) else None
            answers = saved.get("answers") or ()
            answer = answers[-1] if answers else None
            weights = {"улица": 2, "дом и корпус": 4, "номер квартиры": 4, "этаж": 3,
                       "общий контакт": 4, "совпало описание": 4, "совпали фото": 2}
            distance = sum(weights.get(k, 1) for k in common if profile[k] != previous[k])
            similarity = sum(weights.get(k, 1) for k in common if profile[k] == previous[k])
            if similarity < distance:
                continue
            ranked.append((similarity - distance + (5 if explanation else 0), rid,
                           {"ручное решение": label, "признаки": previous,
                            **({"пояснение": explanation} if explanation else {}),
                            **({"уточнение администратора": {"вопрос": answer["question"], "ответ": answer["answer"]}}
                               if answer else {})}))
        picked.extend(sorted(ranked, reverse=True)[:2])
    return [example for _, _, example in sorted(picked, reverse=True)]
