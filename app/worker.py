"""Фоновый цикл: Wappi → разбор → склейка → координаты → архив устаревших.

Запуск: python -m app.worker
"""
from __future__ import annotations

import logging
import json
import threading
import time

from . import admin_digest, agent, applet, config, db, feed, geocode, hooks, ingest, llm, mailer, notify, phonegroups, region, wappi

log = logging.getLogger("worker")


def _mail(conn):
    """Отправка письма: сначала закончить запись в базу (SMTP может думать секунды)."""
    if not mailer.available():
        return None

    def send(*a, **kw):
        db.flush(conn)
        return mailer.send_text(*a, **kw)
    return send


class _Laps:
    """18.10: сколько секунд занял каждый шаг цикла — в журнал попадают шаги дольше 2 с (искать, что грузит процессор)."""

    def __init__(self) -> None:
        self.t = time.monotonic()
        self.cpu = time.process_time()
        self.slow: dict = {}

    def __call__(self, name: str) -> None:
        now, cpu = time.monotonic(), time.process_time()
        if now - self.t > 2:
            self.slow[name] = f"{now - self.t:.0f}с (проц. {cpu - self.cpu:.0f}с)"
        self.t, self.cpu = now, cpu


def tick(conn) -> dict:
    lap = _Laps()
    from . import repeat_refs
    try:
        repaired_refs = repeat_refs.repair(conn)
    except Exception:  # noqa: BLE001
        repaired_refs = 0
        log.exception("сохранённые ссылки объединённых карточек не обновились")
    stats = {}
    if repaired_refs:
        stats["repeat_refs"] = repaired_refs
    purged = region.purge_blocked(conn)   # отключённые чаты: удалить их сообщения и объекты только оттуда
    if purged["chats"]:
        stats["purged"] = purged
    catalog = applet.maybe_sync(conn)
    if catalog:
        stats["appletv"] = catalog
    try:
        if primary_contacts := phonegroups.backfill_listing_contacts(conn):
            stats["primary_contact_listings"] = primary_contacts
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("не удалось применить основной номер к существующим объявлениям")
    if not db.get_state(conn, "recovered_llm_import_errors"):
        recovered = ingest.requeue_failed_llm_import(conn)
        db.set_state(conn, "recovered_llm_import_errors", "1")
        if recovered:
            stats["requeued_llm_errors"] = recovered
            log.info("Возвращено в очередь после ошибки разбора: %s", recovered)
    try:
        disputes = ingest.resolve_parse_disputes(conn)
        if disputes:
            stats["ai_disputes"] = disputes
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("не удалось применить сохранённые ответы DeepSeek")
    lap("каталог и исправления")
    from . import media
    if media.trim_chat_photos(conn):   # один раз: у объявлений из чатов — по одному фото
        stats["photos_trimmed"] = True
    from . import thumbs
    made = thumbs.run()   # 10.11: маленькие копии фото для карточек (лента грузится быстрее)
    if made:
        stats["thumbs"] = made
    lap("фото")
    stats["queue"] = conn.execute("SELECT COUNT(*) FROM messages WHERE status='new'").fetchone()[0]
    from . import autolearn, osmaddr
    if osmaddr.maybe_refresh(conn):   # справочник адресов OSM — раз в месяц (≈20 с)
        stats["osm_addr"] = osmaddr.loaded(conn)
    from . import aiplace, placehints
    if placehints.maybe_refresh(conn):   # 16.11: ориентиры OSM (ТЦ, рынки, парки, школы…) — раз в месяц
        stats["osm_places"] = True
    learned = autolearn.run(conn, periodic=True)
    lap("самообучение")
    ai = aiplace.run(conn)   # 16.11: нейросеть выбирает место из списков (только объявления без района; один раз каждое)
    if ai:
        stats["aiplace"] = ai
    lap("нейросеть: место")
    nb = placehints.maybe_border(conn)   # 16.11: дом на стыке районов — ищется по обоим (раз в час)
    if nb:
        stats["border"] = nb
    if learned.get("points") or learned.get("districts") or learned.get("recheck"):
        stats["autolearn"] = learned
    stats["geocoded"] = geocode.run(conn, limit=40)
    lap("геокодер")
    stats["life"] = ingest.life_fix(conn) or None   # один раз: день появления на 1+1, вернуть снятых раньше срока
    stats["archived"] = ingest.archive_stale(conn)
    own = agent.expire_own(conn, _mail(conn))
    if any(own.values()):
        stats["own"] = own
    from . import planner
    reminded = planner.remind(conn, _mail(conn))   # показы и созвоны: напомнить заранее
    if reminded:
        stats["reminders"] = reminded
    from . import buyers
    buyer_notices = buyers.notify_daily_digest(conn)
    if buyer_notices:
        stats["buyer_notices"] = buyer_notices
    # «Новое под клиента» — раз в 15 минут
    if time.time() - float(db.get_state(conn, "client_match_at") or 0) > 900:
        db.set_state(conn, "client_match_at", str(int(time.time())))
        from . import clients
        n = clients.new_matches(conn)
        if n:
            stats["client_matches"] = n
    # подписки на поиск, избранное (цена, снят с сайта), окончание доступа — на сайте и письмом
    sent = hooks.run(conn, _mail(conn))
    lap("уведомления")
    if sent and any(sent.values()):
        stats["notices"] = sent
    try:
        from . import widgets
        widgets.refresh(conn)   # погода, ставка ЦБ, курсы, ипотека — заранее, чтобы кабинет открывался мгновенно
    except Exception:  # noqa: BLE001
        log.exception("виджеты кабинета не обновились")
    lap("виджеты")
    try:
        from . import bankrates
        if bankrates.remind(conn):   # ставки банков устарели — напомнить админу
            notify.alert(conn, "banks", "Ставки банков в кабинете устарели — вставьте свежий обзор ставок в «Ставки банков».",
                         every_s=6 * 86400)
    except Exception:  # noqa: BLE001
        log.exception("напоминание о ставках не отправилось")
    if not db.get_state(conn, "deposit_v1"):   # один раз (акт 14.10): «под задатком» — с сайта сразу
        db.set_state(conn, "deposit_v1", str(ingest.hide_deposits(conn)))
    from . import pricefix
    pf = pricefix.maybe_run(conn)   # один раз (акт 14.10, Б1–Б2): цены в тысячах и перебитые склейкой — отчёт в «Обзоре»
    if pf:
        stats["price_fix"] = pf["scale"] + pf["text"]
    from . import geoaudit
    try:
        gd = geoaudit.daily(conn)   # раз в сутки: явно ошибочные правила, ЖК-мусор, одно написание ЖК
        if gd:
            stats["geo_daily"] = gd.get("rules", 0)
        from . import autolearn as _al
        stats["unstacked"] = _al.maybe_unstack(conn) or None
        stats["repair"] = ingest.backfill_repair(conn) or None
        stats["rules_fix"] = ingest.rules_fix(conn) or None   # 18.10: старые объекты — по исправленным правилам (разово)
        from . import media as _media
        _ms = _media.strict_cleanup(conn)   # каждое фото объявлений из чатов — только подпись к нему (разово, фид не трогаем)
        stats["media_strict"] = _ms and _ms["removed"]
        from . import billing
        stats["billing"] = billing.remind(conn) or None       # напоминания об оплате сервисов (раз в сутки)
    except Exception:  # noqa: BLE001
        log.exception("ежедневная уборка гео не прошла")
    lap("уборка/свои объекты")
    gc = geoaudit.auto_cleanup(conn)   # один раз (акт 14.10): уборка правил и справочников, отчёт — в «Обзоре»
    if gc:
        stats["geo_cleanup"] = gc.get("listings", 0)
    from . import dupreview
    try:
        if not db.get_state(conn, "contactless_chat_v2"):
            stats["contactless_hidden"] = ingest.hide_contactless_chat_listings(conn)
            db.set_state(conn, "contactless_chat_v2", "1")
        dr = dupreview.run(conn)
        if dr.get("queued") or dr.get("gone"):
            stats["dups"] = dr
    except Exception:  # noqa: BLE001
        log.exception("проверка повторов не прошла")
    try:
        if not db.get_state(conn, dupreview.PRICE_REVISION_SCAN):
            stats["price_revisions"] = dupreview.scan_price_revisions(conn, apply=True)
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("перепроверка версий с разной ценой не прошла")
    try:
        offer_check = dupreview.recheck_offers(conn)
        if offer_check:
            stats["offer_check"] = offer_check
        changed_pairs = dupreview.recheck_changed(conn)
        if changed_pairs:
            stats["dup_changed"] = changed_pairs
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("перепроверка похожих предложений не прошла")
    try:
        exact = dupreview.resolve_exact_repeats(conn)
        if exact["merged"]:
            stats["exact_repeats"] = exact
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("авторазбор точных повторов не прошёл")
    try:
        old_price_reviews = dupreview.auto_price_review(conn, include_open=False)
        if old_price_reviews:
            stats["price_ai"] = old_price_reviews
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("перепроверка старых решений по цене не прошла")
    from . import properties
    try:
        if prop := properties.refresh(conn):
            stats["properties"] = prop
    except Exception:  # noqa: BLE001
        conn.rollback()
        log.exception("Не удалось сохранить группы предложений")
    lap("повторы")
    from . import cxnorm
    cx = cxnorm.maybe_run(conn)   # один раз (ТЗ v2, P1.7): одно название на один ЖК, отчёт — в админке
    if cx:
        stats["cx_norm"] = cx["listings"]
    if not db.get_state(conn, "p0_phones_v1"):   # один раз (ТЗ v2, P0): вырезать номера из описаний, отчёт — в админке
        from . import p0fix
        ph = p0fix.phones_report(conn, apply=True, examples=10)
        pr = p0fix.prices_report(conn, examples=40)
        db.set_state(conn, "p0_report", json.dumps({"ts": int(time.time()), "phones": ph["with_phone_in_text"],
                                                    "phone_examples": ph["examples"], "prices": pr["mismatch"],
                                                    "price_examples": pr["examples"]}, ensure_ascii=False))
        db.set_state(conn, "p0_phones_v1", "1")
        stats["p0_phones"] = ph["with_phone_in_text"]
    if not db.get_state(conn, "rent_rule_v1"):   # один раз: новое правило аренды («+ком платежи»)
        stats["rent_rule"] = ingest.fix_rent_rule(conn)
        db.set_state(conn, "rent_rule_v1", "1")
    if not db.get_state(conn, "test_purge_v1"):   # один раз (приёмка 18.10): тестовые данные проверяющего
        from . import clients as _cl
        db.set_state(conn, "test_purge_v1", json.dumps(_cl.purge_test_data(conn)))
    if not db.get_state(conn, "settle_v1"):   # один раз (приёмка 18.10): станицам — без района города по улице
        db.set_state(conn, "settle_v1", str(ingest.fix_settlement_districts(conn)))
    if not db.get_state(conn, "sold_v1"):   # один раз (приёмка 18.10): «Квартира продана» — с сайта
        stats["sold"] = ingest.hide_sold(conn)
        db.set_state(conn, "sold_v1", str(stats["sold"]))
    if not db.get_state(conn, "region_adj_v1"):   # 24.10: «Ставропольская», «Ростовское шоссе» — Краснодар, не чужой город
        db.set_state(conn, "region_adj_v1", json.dumps(region.unhide_streets(conn)))
    if not db.get_state(conn, "price_doubt_fix_v1"):   # 24.10: цену поправил админ — «Цена уточняется» снять
        n = conn.execute("UPDATE listings SET price_doubt = NULL WHERE price_fixed = 1 AND price_doubt = 1").rowcount
        db.set_state(conn, "price_doubt_fix_v1", str(n))
    from . import datafix   # 10.11, один раз: аренда ×1000, «50/50» как этаж, объекты других городов (отчёт в «Обзоре»)
    df = datafix.maybe_run(conn)
    if df:
        stats["datafix_1110"] = {k: df[k] for k in ("rent", "price_doubt", "floor", "foreign")}
    if not db.get_state(conn, "rent_v2"):   # один раз (приёмка 18.10): «сдам / сдаю / аренда» — аренда без условий
        stats["rent_v2"] = ingest.fix_rent_v2(conn)["moved"]
        db.set_state(conn, "rent_v2", "1")
    if not db.get_state(conn, "rent_leak_v1"):   # один раз: продажи, ставшие арендой из-за соседнего объекта портянки
        stats["rent_leak"] = ingest.fix_rent_leak(conn)
        db.set_state(conn, "rent_leak_v1", "1")
    if not db.get_state(conn, "buyers_v2"):   # «запросить по номеру» — не запрос: удалить и разобрать заново
        stats["buyers_recheck"] = buyers.recheck(conn)
        db.set_state(conn, "buyers_v2", "1")
    if not db.get_state(conn, "buyers_v3"):   # 19.10: «сейф/прайс по запросу», портянки, «продам» — объявления, не запросы
        res = buyers.recheck(conn)
        stats["buyers_recheck_v3"] = res
        db.set_state(conn, "buyers_v3", json.dumps(res))
    if not db.get_state(conn, "buyers_ads_v1"):   # один раз (19.10): явная реклама — с ленты запросов
        db.set_state(conn, "buyers_ads_v1", str(buyers.hide_ads(conn)))
    if not db.get_state(conn, "buyers_v1"):   # один раз: запросы из уже разобранных сообщений
        stats["buyers_backfill"] = buyers.backfill(conn)
        db.set_state(conn, "buyers_v1", "1")
    if db.get_state(conn, "cleanup_day") != time.strftime("%Y-%m-%d"):
        stats["buyers_archived"] = buyers.archive(conn)
        stats["cleanup"] = ingest.cleanup_old(conn)
        db.set_state(conn, "cleanup_day", time.strftime("%Y-%m-%d"))
    stage = json.loads(db.get_state(conn, "pipeline_parser") or "{}")
    # Уведомления читают последнее завершение профиля, даже пока новый опрос ждёт ответа провайдера.
    collector_errors = {}
    for profile in config.WAPPI_PROFILES:
        report = json.loads(db.get_state(conn, f"pipeline_collector:{profile}") or "{}")
        if error := report.get("error"):
            collector_errors[profile] = error
    notify.check_health(conn, collector_errors, stage.get("failures", 0))
    lap("разовые задачи")
    notify.daily_summary(conn)
    try:
        from . import geoquality
        if geoquality.snapshot(conn):   # раз в сутки — качество гео-данных (динамика на /learn)
            stats["geo_quality"] = True
        if geoquality.weekly(conn):     # раз в неделю — отчёт админу: что сервис поменял сам, очереди, правила
            stats["geo_weekly"] = True
    except Exception:  # noqa: BLE001
        log.exception("качество гео-данных не посчитано")
    try:
        from . import market
        if market.snapshot(conn):   # раз в сутки — медианы рынка для динамики
            stats["market_snapshot"] = True
    except Exception:  # noqa: BLE001
        log.exception("снимок рынка не записался")
    try:
        from . import backup
        name = backup.maybe_backup(conn)   # раз в сутки ночью — копия базы в data/backups
        if name:
            stats["backup"] = name
    except Exception as e:  # noqa: BLE001
        log.exception("резервная копия не сделана")
        notify.alert(conn, "backup", f"Резервная копия базы не сделана: {e!r}"[:400], every_s=86400)
    lap("прочее")
    if lap.slow:
        stats["долго"] = lap.slow
    db.set_state(conn, "worker_tick", str(int(time.time())))   # для админки: фоновая работа жива
    return stats


def _collect_messages(conn, profile, refresh_chats=False) -> bool:
    if refresh_chats and wappi.refresh_chat_names(conn) is not None:
        log.info("Другие города: %s", region.hide_foreign(conn))
    source = profile.partition(":")[0]
    added = wappi.poll_active_profile(conn, profile)
    unavailable = sum(key.startswith(f"{profile}:") for key in wappi.chat_errors.copy())
    db.set_state(conn, f"pipeline_collector:{profile}", json.dumps({
        "ts": int(time.time()), "added": added, "error": wappi.errors.get(profile),
        "unavailable_chats": unavailable,
    }))
    log.info("Сбор %s: сохранено %d сообщений, недоступных чатов %d", source, added, unavailable)
    return bool(added)


def _parse_messages(conn) -> bool:
    count = ingest.process_pending(conn, limit=600, budget_s=12, catch_up=True)
    now = int(time.time())
    previous = json.loads(db.get_state(conn, "pipeline_parser") or "{}")
    if now - previous.get("ts", 0) >= 30:
        db.set_state(conn, "pipeline_parser", json.dumps({
            "ts": now, "failures": llm.failures, "ai": llm.parsed_messages,
        }))
        if llm.failures:
            log.warning("Разбор: %d ошибок DeepSeek за последние 30 секунд", llm.failures)
        llm.failures = llm.parsed_messages = 0
    return bool(count)


def _attach_photos(conn) -> bool:
    from . import media

    media.recover_pending_captions(conn)
    result = media.attach(conn)
    if result["photos"]:
        log.info("Фото: %s", result)
    return bool(result["photos"])


def _review_history(conn) -> bool:
    from . import dupreview

    result = dupreview.review_history(conn)
    if result and result["checked"]:
        log.info("Историческая сверка предложений: %s", result)
    return bool(result and result["checked"])


def _scan_offer_candidates(conn) -> bool:
    from . import offer_scan

    result = offer_scan.run(conn)
    if result:
        log.info("Сверка предложений с каталогом: %s", result)
    return bool(result)


def _sync_partner_feed(conn) -> None:
    if result := feed.maybe_sync(conn):
        log.info("Сверка каталога «Стрелы»: %s", result)


def _pipeline_loop(stop, task, interval: float, *args, busy_delay: float | None = None):
    conn = None
    try:
        while not stop.is_set():
            started = time.monotonic()
            delay = interval
            try:
                if conn is None:
                    conn = db.connect()
                worked = task(conn, *args)
                db.flush(conn)
                if worked and busy_delay is not None:
                    delay = busy_delay
                else:
                    delay = max(0.5, interval - (time.monotonic() - started))
            except Exception as error:  # noqa: BLE001
                if conn is not None:
                    conn.rollback()
                admin_digest.record_lock(task.__name__, error)
                log.exception("Сбой этапа %s, этап повторится", task.__name__)
            stop.wait(delay)
    finally:
        if conn is not None:
            conn.close()


def _review_loop(stop: threading.Event, offer_queue=None, *, cached_only=False) -> None:
    """Готовые решения применяются независимо от запросов к DeepSeek."""
    from . import dupreview

    conn = None
    newest_first = True
    name = "готовые решения" if cached_only else "предложения агентов" if offer_queue else "повторы"
    try:
        while not stop.is_set():
            worked = False
            try:
                if conn is None:
                    conn = db.connect()
                stats = dupreview.auto_review(conn, limit=48 if cached_only else 12, budget_s=8, learned=True,
                                              offer_queue=offer_queue, newest_first=newest_first,
                                              cached_only=cached_only, fresh_only=not cached_only)
                if any(stats.values()):
                    log.info("DeepSeek · %s · %s", name, stats)
                worked = bool(stats.get("applied") or stats.get("manual"))
            except Exception as error:  # noqa: BLE001
                if conn is not None:
                    conn.rollback()
                admin_digest.record_lock("review", error)
                log.exception("Авторазбор DeepSeek не прошёл (%s)", name)
            newest_first = not newest_first
            stop.wait(0.3 if worked else 2)
    finally:
        if conn is not None:
            conn.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = db.connect()
    if not config.WAPPI_ENABLED:
        log.warning("Сбор из Wappi на паузе (WAPPI_ENABLED=false) — разбираю только уже скачанное")
    elif not config.WAPPI_PROFILES or not any(config.WAPPI_TOKENS.values()):
        log.warning("WAPPI_TOKEN / WAPPI_PROFILES не заданы — новые сообщения забираться не будут")
    if not llm.available():
        log.warning("DEEPSEEK_API_KEY не задан — разбор только правилами (хуже для сложных постов)")
    else:
        log.info("DeepSeek: модель %s", config.DEEPSEEK_MODEL)
    # Один раз после обновления: исправить в базе то, что раньше терялось при фильтрах (см. app/audit.py)
    if db.get_state(conn, "audit_fix") != "4":
        try:
            from . import audit
            audit.run(fix=True, conn=conn)
            db.set_state(conn, "audit_fix", "4")
        except Exception:  # noqa: BLE001
            log.exception("исправление базы не удалось")
    stop = threading.Event()
    if config.FEED_URL:
        threading.Thread(target=_pipeline_loop, args=(stop, _sync_partner_feed, 30),
                         name="strely-feed", daemon=True).start()
    if admin_digest.enabled():
        threading.Thread(target=admin_digest.run, args=(stop,), name="admin-digest", daemon=True).start()
    if config.WAPPI_ENABLED:
        profiles = tuple(dict.fromkeys(config.WAPPI_PROFILES))
        first_wa = next((p for p in profiles if p.startswith("wa:")), None)
        for profile in profiles:
            threading.Thread(target=_pipeline_loop,
                             args=(stop, _collect_messages, config.WAPPI_POLL_SECONDS, profile, profile == first_wa),
                             name=f"collect-{profile.partition(':')[0]}", daemon=True).start()
    else:
        threading.Thread(target=_pipeline_loop, args=(stop, wappi.poll_verify_only, config.WAPPI_POLL_SECONDS),
                         name="verify-phones", daemon=True).start()
    threading.Thread(target=_pipeline_loop, args=(stop, _parse_messages, 2),
                     kwargs={"busy_delay": 0.15}, name="parse", daemon=True).start()
    threading.Thread(target=_pipeline_loop, args=(stop, _scan_offer_candidates, 20),
                     name="offer-candidates", daemon=True).start()
    if config.WAPPI_ENABLED:
        threading.Thread(target=_pipeline_loop, args=(stop, _attach_photos, 15),
                         name="photos", daemon=True).start()
    if llm.available():
        threading.Thread(target=_pipeline_loop, args=(stop, _review_history, 20),
                         name="offers-history", daemon=True).start()
        for queue, cached in ((None, True), (False, False), (True, False)):
            threading.Thread(target=_review_loop, args=(stop, queue), kwargs={"cached_only": cached},
                             daemon=True).start()
    while True:
        started = time.time()
        stats: dict = {}
        try:
            stats = tick(conn)
            db.flush(conn)
            log.info("цикл: %s", stats)
        except Exception as e:  # noqa: BLE001
            log.exception("ошибка цикла")
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            try:
                if not admin_digest.record_lock("main", e):
                    notify.alert(conn, "worker", f"Ошибка в фоновой работе сайта: {e!r}"[:500], every_s=3600)
            except Exception:  # noqa: BLE001
                pass
        # Период обработки карт, индексов и других обслуживающих задач независим от опроса Wappi.
        time.sleep(max(5, 60 - (time.time() - started)))


if __name__ == "__main__":
    main()
