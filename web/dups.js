/* 1+1 · «Возможно, повтор» (/dups): сравнение двух карточек и решение по паре. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const n0 = (x) => Number(x || 0).toLocaleString("ru-RU");
  const confidenceFormat = new Intl.NumberFormat("ru-RU", {
    style: "percent", maximumFractionDigits: 2, roundingMode: "floor",
  });
  const percent = (value) => confidenceFormat.format(value).replace(/\s+%$/, "%");
  const ic = (n) => (window.ic ? window.ic(n) : "");
  const day = (ts) => ts ? new Date(ts * 1000).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "—";
  const mln = (p, deal) => !p ? "—" : deal === "rent" ? `${n0(Math.round(p / 1000))} тыс. ₽/мес`
    : `${(p / 1e6).toFixed(2).replace(/\.?0+$/, "").replace(".", ",")} млн ₽`;
  const TYPES = { flat: "Квартира", new: "Квартира", room: "Комната", house: "Дом", land: "Участок", commercial: "Коммерция" };
  const KIND_ROOM = { studio: "студия", euro: "евро", mini: "мини" };
  const nav = document.querySelector("header.nav");
  const reviewLayout = new ResizeObserver(syncReviewOffsets);

  let tab = "open", data = null, pairs = [], busy = false, loading = false, refreshingCounters = false;
  const skipped = new Set();
  const aiInFlight = new Set();
  const aiErrors = new Map();
  const corrections = new Map();
  const explanationDrafts = new Map();
  const answerDrafts = new Map();
  const KEYS = { "1": "repeat", "2": "diff", "3": "market", ArrowRight: "skip" };
  const comparing = () => ["open", "offers", "price"].includes(tab);
  const queueCount = () => tab === "open" ? data.counts.manual ?? data.counts.open : data.counts[tab];
  const AI_LABELS = {
    repeat: "1 · Один объект", diff: "2 · Разные объекты",
    market: "3 · Один объект, разные агенты",
    linked: "Один объект · агент уточняется", unsure: "Недостаточно данных",
  };
  const AI_EVIDENCE_LABELS = { address: "Адрес", unit: "Номер квартиры", floor: "Этаж", area: "Площадь",
    land: "Участок", price: "Цена", layout: "Планировка", view: "Вид из окон", condition: "Состояние", equipment: "Оснащение" };

  async function call(url, body) {
    const opts = { credentials: "same-origin", method: body ? "POST" : "GET" };
    if (body) { opts.headers = { "Content-Type": "application/json" }; opts.body = JSON.stringify(body); }
    try {
      let r = await fetch(url, opts);
      for (let i = 0; i < 4 && r.status === 503; i++) {
        await new Promise((res) => setTimeout(res, 1500 * (i + 1)));
        r = await fetch(url, opts);
      }
      const d = await r.json().catch(() => ({}));
      return { ok: r.ok, status: r.status, data: d };
    } catch {
      return { ok: false, status: 0, data: {} };
    }
  }

  function toast(text) {
    let t = $("dpToast");
    if (!t) { t = document.createElement("div"); t.id = "dpToast"; t.className = "toast"; t.setAttribute("popover", "manual"); document.body.append(t); }
    t.textContent = text;
    try { t.showPopover(); } catch { /* */ }
    clearTimeout(t._h);
    t._h = setTimeout(() => { try { t.hidePopover(); } catch { /* */ } }, 2600);
  }

  // ─── различия в тексте: слова, которых нет в другом тексте, подсвечены ───
  const norm = (w) => w.normalize("NFKC").toLowerCase().replace(/ё/g, "е").replace(/[^0-9a-zа-я]/g, "");
  function diffMarks(a, b) {
    const ta = a.split(/(\s+)/), tb = b.split(/(\s+)/);
    const wa = ta.map(norm), wb = tb.map(norm);
    const n = wa.length, m = wb.length;
    if (n * m > 400000) return [esc(a), esc(b)];   // очень длинные тексты — без подсветки
    const L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--)
      L[i][j] = wa[i] && wa[i] === wb[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
    const ka = new Uint8Array(n), kb = new Uint8Array(m);
    for (let i = 0, j = 0; i < n && j < m;) {
      if (wa[i] && wa[i] === wb[j]) { ka[i] = kb[j] = 1; i++; j++; }
      else if (L[i + 1][j] >= L[i][j + 1]) i++; else j++;
    }
    const out = (t, w, k) => t.map((s, i) => !w[i] || k[i] ? esc(s) : `<mark>${esc(s)}</mark>`).join("");
    return [out(ta, wa, ka), out(tb, wb, kb)];
  }

  // ─── характеристики ───
  function rows(a, b, areaInTolerance, sameAddress) {
    const room = (c) => c.rooms == null ? (c.room_kind === "studio" ? "студия" : null)
      : `${c.rooms}${c.room_kind && KIND_ROOM[c.room_kind] ? ` (${KIND_ROOM[c.room_kind]})` : ""}`;
    const fl = (c) => c.floor == null ? null : `${c.floor}${c.floors ? ` из ${c.floors}` : ""}`;
    const addr = (c) => [c.street, c.house].filter(Boolean).join(", ") || null;
    const R = [
      ["Тип", (c) => TYPES[c.type] || c.type, true],
      ["Комнаты", room], ["Площадь", (c) => c.area ? `${String(c.area).replace(".", ",")} м²` : null],
      ["Участок", (c) => c.land ? `${String(c.land).replace(".", ",")} сот.` : null],
      ["Этаж", fl], ["ЖК", (c) => c.complex], ["Улица, дом", addr], ["Район", (c) => c.district || c.settlement],
      ["Цена", (c) => mln(c.price, c.deal), false, true],
      ["Номер в тексте", (c) => (c.text_phones || []).join(", ") || null],
      ["Прислал", (c) => (c.sender_phones || [])[0] || c.sender_name || null],
    ];
    return R.map(([label, f, always, price]) => {
      const va = f(a), vb = f(b);
      if (va == null && vb == null && !always) return null;
      const key = (v) => String(v ?? "").toLowerCase().replace(/ё/g, "е").replace(/\s+/g, "");
      const cls = va == null || vb == null ? "miss" : key(va) === key(vb) || label === "Улица, дом" && sameAddress ? "eq"
        : label === "Площадь" && areaInTolerance ? "near" : price ? "warn" : "ne";
      return { label, va, vb, cls };
    }).filter(Boolean);
  }

  function side(c, marked, latest) {
    const used = [c.favorites && `в избранном у ${c.favorites}`, c.clients && `у клиентов: ${c.clients}`,
      c.picks && `в подборках: ${c.picks}`].filter(Boolean);
    return `<article class="dp-side" data-id="${c.id}">
      <label class="dp-version">
        <input type="radio" name="dpKeep" value="${c.id}"${latest ? " checked" : ""}>
        <span>Оставить № ${c.id}</span><b>${esc(mln(c.price, c.deal))}</b>
        ${latest ? `<small>Свежая версия · ${esc(day(c.version_ts))}</small>` : ""}
      </label>
      <a class="dp-title" href="/?open=${c.id}">${esc(c.title || `Объект ${c.id}`)}</a>
      <p class="dp-meta">Впервые ${esc(day(c.first_seen))} · последнее ${esc(day(c.last_seen))}
        · присылали ${n0(c.seen_count)} раз${c.chat ? ` · ${esc(c.chat)}` : ""}</p>
      ${used.length ? `<p class="dp-used">${used.map(esc).join(" · ")}</p>` : ""}
      <div class="dp-text">${marked}</div>
      <div class="dp-phones">
        <div class="dp-phone"><span>Номер в объявлении</span><b>${(c.text_phones || []).map(esc).join(", ") || "в тексте нет"}</b>${c.text_from === "card" ? `<small>в общей части сообщения</small>` : c.text_from === "catalog" || c.text_from === "feed" ? `<small>контакт из каталога</small>` : ""}</div>
        <div class="dp-phone snd"><span>Прислал в чат</span><b>${(c.sender_phones || []).map(esc).join(", ") || (c.sender_name ? esc(c.sender_name) : "не виден")}</b>${!(c.sender_phones || []).length && c.sender_name ? `<small>номер в чате скрыт</small>` : ""}</div>
      </div>
    </article>`;
  }

  function photosHTML(card) {
    const photos = (card.photos || []).filter((url) => /^https?:\/\/|^\/(?!\/)/i.test(url));
    return `<article class="dp-side">
      <a class="dp-title" href="/?open=${card.id}">Карточка № ${card.id} · ${n0(photos.length)} фото</a>
      <div class="dp-ph${photos.length ? "" : " none"}">${photos.length ? photos.map((url, i) =>
        `<a href="${esc(url)}" target="_blank" rel="noopener" aria-label="Открыть фото ${i + 1}"><img src="${esc(url)}" alt="" loading="lazy"></a>`).join("")
        : "<span>Фото нет</span>"}</div>
    </article>`;
  }

  function explanationHTML(p) {
    const draft = explanationDrafts.get(p.id) || {};
    const fields = [["", "Вся пара"], ["address", "Адрес"], ["area", "Площадь"], ["layout", "Этаж и планировка"],
      ["price", "Цена"], ["contact", "Контакты"], ["description", "Описание и фото"]];
    return `<details class="dp-explanation"${draft.text || corrections.has(p.id) ? " open" : ""}>
      <summary>Пояснить решение</summary>
      <label for="dpExplain">Какие отличия важны для решения?</label>
      <textarea id="dpExplain" rows="3" maxlength="600" placeholder="«к7» и «корп. 7» — один корпус. Учитывайте номер корпуса.">${esc(draft.text)}</textarea>
      <div class="dp-explanation-options">
        <label>Признак <select id="dpExplainField" data-native>${fields.map(([k, name]) => `<option value="${k}"${draft.field === k ? " selected" : ""}>${name}</option>`).join("")}</select></label>
        <label><input type="checkbox" id="dpExplainLocal"${draft.local ? " checked" : ""}> Только для этой пары</label>
      </div>
      <small>Пояснение сохранится вместе с вашим решением.</small>
    </details>`;
  }

  function pairHTML(p) {
    const [ma, mb] = p.same_text_notation ? [esc(p.a.text), esc(p.b.text)] : diffMarks(p.a.text || "", p.b.text || "");
    const R = rows(p.a, p.b, p.area_in_tolerance, p.same_address);
    const latestIsA = p.latest_listing_id === p.a.id;
    return `<section class="dp-pair" data-anchor="${p.a.id}" data-pid="${p.id}">
      <header class="dp-head">
        <span class="mark">${esc(p.kind_label)}</span>
        <span class="dp-count">Пар в очереди: ${n0(queueCount())}</span>
      </header>
      <div class="dp-acts" id="dpActions" role="group" aria-label="Решение по паре">
        <button type="button" class="pill" data-v="repeat" title="Оставить цену и текст выбранной карточки и объединить фото"><kbd>1</kbd> Один объект</button>
        <button type="button" class="pill light dp-diff" data-v="diff"><kbd>2</kbd> Разные объекты</button>
        <button type="button" class="pill light dp-mkt" data-v="market"><kbd>3</kbd> Один объект · разные агенты</button>
        <button type="button" class="pill light dp-skip" data-v="skip"><kbd>→</kbd> Пропустить</button>
        <button type="button" class="pill light dp-ai-jump" id="dpAiJump" aria-controls="dpAssistant">DeepSeek</button>
      </div>
      <div class="dp-workspace">
        <div class="dp-content">
          <section aria-labelledby="dpTextTitle">
            <h2 id="dpTextTitle">Тексты объявлений</h2>
            <div class="dp-sides" role="group" aria-label="Какую карточку оставить при объединении">${side(p.a, ma, latestIsA)}${side(p.b, mb, !latestIsA)}</div>
          </section>
          <section aria-labelledby="dpPhotosTitle">
            <h2 id="dpPhotosTitle">Фотографии</h2>
            <div class="dp-sides">${photosHTML(p.a)}${photosHTML(p.b)}</div>
          </section>
          <section aria-labelledby="dpCompareTitle">
            <h2 id="dpCompareTitle">Сравнение характеристик</h2>
            <div class="dp-table"><div class="dp-tr dp-th"><span></span><span>Карточка № ${p.a.id}</span><span>Карточка № ${p.b.id}</span></div>
              ${R.map((r) => `<div class="dp-tr ${r.cls}"><span>${esc(r.label)}</span><b>${esc(r.va ?? "не указано")}</b><b>${esc(r.vb ?? "не указано")}</b></div>`).join("")}
            </div>
            <p class="note dp-legend"><i class="eq"></i> совпало <i class="ne"></i> различается <i class="miss"></i> указано не у обоих
              ${p.area_in_tolerance ? `<i class="near"></i> разница площади в пределах ${n0(data.area_tolerance)} м²` : ""}</p>
            <div class="chips dp-why">${(p.why || []).map((w) => `<span class="chip">${esc(w)}</span>`).join("")}
              ${p.shared_photos ? `<span class="chip">Совпали фото: ${n0(p.shared_photos)}</span>` : ""}</div>
          </section>
        </div>
        <aside class="dp-assistant" id="dpAssistant" aria-label="Подсказка DeepSeek и пояснение" tabindex="-1">
          <div id="dpAiNote" aria-live="polite">${aiHTML(p)}</div>
          <div id="dpQuestion">${questionHTML(p)}</div>
          ${explanationHTML(p)}
          <div id="dpAssess">${assessHTML(p)}</div>
        </aside>
      </div>
    </section>`;
  }

  function evidenceHTML(ai) {
    const citations = (ai?.evidence || []).filter(({ kind, left_line, right_line }) =>
      Object.hasOwn(AI_EVIDENCE_LABELS, kind) && Number.isInteger(left_line) && Number.isInteger(right_line));
    if (!citations.length) return "";
    const source = (id, line, quote) => `<small><span>№ ${esc(id)} · строка ${esc(line)}</span> ${esc(quote)}</small>`;
    return `<details class="dp-evidence"><summary>Строки объявлений</summary><ul>${citations.map((e) => `
      <li><b>${AI_EVIDENCE_LABELS[e.kind]}</b>
        ${source(e.left_id, e.left_line, e.left)}${source(e.right_id, e.right_line, e.right)}</li>`).join("")}</ul></details>`;
  }

  function photoEvidenceHTML(ai) {
    const vision = ai?.vision;
    if (vision?.status === "rejected") return "<small>DeepSeek вернул подсказку по текстам после отклонения фотографий.</small>";
    if (vision?.status !== "compared") return "";
    const frames = new Map(vision.frames.map((frame) => [frame.key, frame]));
    const caption = (frame) => `№ ${frame.listing_id} · фото ${frame.photo}${frame.crop ? ` · кадр ${frame.crop}` : ""}`;
    const matches = vision.matches.filter((match) => frames.has(match.a) && frames.has(match.b));
    if (!matches.length) return `<small>Изображений проверено · ${n0(frames.size)}. Общие детали не подтверждены.</small>`;
    return `<details class="dp-evidence"><summary>Сравнение фотографий · ${n0(frames.size)}</summary><ul>${matches.map((match) => `
      <li><b>${esc(caption(frames.get(match.a)))} ↔ ${esc(caption(frames.get(match.b)))}</b>
        <small>${esc(match.details.join(" · "))}</small></li>`).join("")}</ul></details>`;
  }

  function aiHTML(p) {
    const verdict = AI_LABELS[p.ai?.verdict];
    if (verdict) {
      const kept = p.ai.verdict === "repeat" && p.ai.keep_id;
      const confidence = p.ai.confidence == null || p.ai.verdict === "unsure" ? "" :
        `<small class="dp-ai-confidence">Уверенность модели ${percent(p.ai.confidence)}</small>`;
      const reason = p.ai.manual_reason || (p.manual_override ? "Пара возвращена на ручную проверку."
        : p.learning_slot === 2 && p.ai.applied === false ? "Эта пара оставлена для ручной проверки."
          : "Пара ждёт фоновой проверки.");
      return `<div class="dp-ai ${p.ai.verdict}">${ic("sparkle")}<div class="dp-ai-copy">
        <span class="dp-ai-label">DeepSeek предлагает</span><strong>${verdict}</strong>
        ${kept ? `<small class="dp-ai-fresh">Свежая версия № ${kept} · ${esc(day(p.ai.keep_version_ts))}</small>` : ""}
        ${p.ai.why ? `<small>${esc(p.ai.why)}</small>` : ""}${confidence}${evidenceHTML(p.ai)}${photoEvidenceHTML(p.ai)}
        <small class="dp-ai-hold">${esc(reason)}</small>
        ${corrections.has(p.id) ? "<small>Выберите правильный вариант сверху. Сохраним его как исправление.</small>" : ""}
      </div></div>`;
    }
    if (!data.ai_enabled) return "<p class=\"note\">DeepSeek не подключён.</p>";
    const error = aiErrors.get(p.id);
    if (p.manual_override && !error && !aiInFlight.has(p.id)) {
      return `<button type="button" class="chip dp-askai" data-ai="${p.id}">Проверить DeepSeek</button>`;
    }
    return `<div class="dp-ai">${ic("sparkle")}<div class="dp-ai-copy"><span>${error ? esc(error) : "DeepSeek сравнивает карточки…"}</span>
      ${error ? `<button type="button" class="chip dp-askai" data-ai="${p.id}">Повторить запрос</button>` : ""}</div></div>`;
  }

  function assessHTML(p) {
    if (!p.ai) return "";
    const confirming = ["repeat", "diff", "market"].includes(p.ai.verdict) && !p.ai.question;
    return `<div class="dp-ai-actions">
      ${confirming ? '<button type="button" class="pill" data-ai-feedback="accepted">Подтвердить подсказку</button>' : ""}
      <button type="button" class="pill light" data-ai-feedback="rejected">Выбрать другой ответ</button>
    </div>`;
  }

  function answersHTML(answers) {
    if (!answers?.length) return "";
    return `<details class="dp-evidence"><summary>Ответы на вопросы</summary><ul>${answers.map((entry) =>
      `<li><b>${esc(entry.question)}</b><small>${esc(entry.answer)}</small></li>`).join("")}</ul></details>`;
  }

  function questionHTML(p) {
    const question = p.ai?.question;
    if (!question) return answersHTML(p.answers);
    return `<form id="dpReply" class="dp-question">
      <span>Вопрос DeepSeek</span>
      <label for="dpAnswer">${esc(question)}</label>
      <textarea id="dpAnswer" rows="2" maxlength="600" required placeholder="Уточните этот факт">${esc(answerDrafts.get(p.id))}</textarea>
      <button type="submit" class="chip">${aiInFlight.has(p.id) ? "Проверяем ответ…" : "Ответить"}</button>
    </form>${answersHTML(p.answers)}`;
  }

  function renderAI(p) {
    $("dpAiNote").innerHTML = aiHTML(p);
    $("dpQuestion").innerHTML = questionHTML(p);
    $("dpAssess").innerHTML = assessHTML(p);
    const jump = $("dpAiJump");
    const option = ["repeat", "diff", "market"].indexOf(p.ai?.verdict) + 1;
    jump.textContent = p.ai?.question ? "Вопрос DeepSeek" : option ? `DeepSeek · ${option}` : "DeepSeek";
    jump.classList.toggle("attention", Boolean(p.ai));
    updateActions();
  }

  async function requestAI(p, { retry = false, reply = null } = {}) {
    if (!p || !comparing() || !data.ai_enabled || (!reply && p.ai) || aiInFlight.has(p.id)
        || ((p.manual_override || aiErrors.has(p.id)) && !retry && !reply)) return;
    aiInFlight.add(p.id);
    aiErrors.delete(p.id);
    const current = () => comparing() && pairs[0]?.id === p.id;
    if (current() && $("dpAiNote")) renderAI(p);
    let result = await call("/api/admin/dups", reply
      ? { id: p.id, question: p.ai.question, answer: reply }
      : { id: p.id, ai: true });
    if (result.data.answers?.length) {
      p.answers = result.data.answers;
      if (reply) answerDrafts.delete(p.id);
    }
    for (let i = 0; current() && result.data.pending && i < 10; i++) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      if (!current()) break;
      result = await call("/api/admin/dups", { id: p.id, ai: true });
    }
    aiInFlight.delete(p.id);
    if (current() && result.data.applied) {
      corrections.delete(p.id);
      explanationDrafts.delete(p.id);
      answerDrafts.delete(p.id);
      toast(result.data.price_updated ? `Цена обновлена. Оставлена карточка № ${result.data.keep_id}.`
        : "DeepSeek применил решение автоматически.");
      if (!busy && !loading) return load();
      return;
    }
    if (current() && result.data.stale) {
      toast(result.data.error || "Пара уже изменилась.");
      if (!busy && !loading) return load();
      return;
    }
    if (result.data.answers) p.answers = result.data.answers;
    if (result.data.ai) {
      p.ai = result.data.ai;
      if (reply) corrections.delete(p.id);
    } else {
      const error = result.data.error || (result.data.pending ? "DeepSeek ещё проверяет пару." : "DeepSeek пока не ответил.");
      if (reply && !p.answers?.some((entry) => entry.question === p.ai?.question)) toast(error);
      else {
        p.ai = null;
        aiErrors.set(p.id, error);
      }
    }
    if (current() && $("dpAiNote")) {
      const choice = pairs[0];
      Object.assign(choice, { ai: p.ai, answers: p.answers });
      renderAI(choice);
    }
  }

  // ─── «Один агент — несколько номеров» ───
  function groupsHTML(G) {
    return `${G.length ? G.map((g, i) => `<div class="dp-group" data-gi="${i}">
        <div class="dp-gnums">${g.phones.map((n) => `<span class="chip">${esc(n.pretty)} <small>${n.n} на сайте</small></span>`).join("")}</div>
        <button type="button" class="pill light" data-gdel="${i}">Убрать группу</button></div>`).join("")
      : `<p class="dp-empty sm">Групп пока нет.</p>`}
      <form class="dp-gadd" id="dpGAdd">
        <label for="dpGIn">Новая группа — номера одного агента через запятую</label>
        <div class="dp-grow"><input id="dpGIn" type="text" inputmode="tel" autocomplete="off"
          placeholder="+7 918 000-00-00, +7 960 000-00-00">
        <button type="submit" class="pill">Добавить</button></div>
      </form>`;
  }
  const groupsText = (G) => G.map((g) => g.phones.map((n) => n.phone).join(", ")).join("\n");
  async function saveGroups(body, msg) {
    const r = await call("/api/admin/dups", body);
    if (!r.ok || r.data.ok === false) { toast(r.data.error || "Не сохранилось"); return; }
    data.phone_groups = r.data.phone_groups || [];
    toast(`${msg} · карточки с этими номерами перепроверятся в течение пары минут`);
    load();
  }

  const STATUS = { auto: "Старые автосклейки", same: "Вы: один объект", diff: "Вы: разные", split: "Разделено",
    repeat: "Версии одного объявления", market: "Один объект · разные агенты",
    linked: "Один объект · агент уточняется", unconfirmed: "Оставлено раздельно" };
  function listHTML() {
    if (!pairs.length) return `<p class="dp-empty">${tab === "auto" ? "Сервис пока ничего не склеивал сам." : "Решений пока нет."}</p>`;
    return `<div class="dp-list">${pairs.map((p) => {
      const kept = p.keep === p.b.id ? p.b : p.a;
      const archived = kept === p.a ? p.b : p.a;
      const autoPrice = p.kind === "auto_price_revision";
      const caption = autoPrice ? day(p.decided_at)
        : [p.kind_label, (p.why || []).slice(0, 3).join(", "), day(p.decided_at)].filter(Boolean).join(" · ");
      const label = p.ai_applied ? "Решение DeepSeek"
        : autoPrice ? "Цена обновлена автоматически" : p.merged ? "Объединено" : STATUS[p.status] || p.status;
      return `<div class="dp-row${autoPrice ? " dp-row-price" : ""}" data-pid="${p.id}">
      <span class="mark">${esc(label)}</span>
      <div class="dp-row-t"><a href="/?open=${kept.id}">${esc(kept.title)}</a>
        <small>${esc(caption)}</small>
        <small>${autoPrice ? `№ ${archived.id} ${esc(mln(archived.price, archived.deal))} → № ${kept.id} ${esc(mln(kept.price, kept.deal))}`
          : `№ ${p.a.id} ${esc(mln(p.a.price, p.a.deal))} · № ${p.b.id} ${esc(mln(p.b.price, p.b.deal))}`}</small>
        ${p.status === "unconfirmed" && p.ai?.closure_reason ? `<small>${esc(p.ai.closure_reason)}</small>` : ""}
        ${p.feedback ? `<small>${p.feedback === "accepted" ? "Подсказка подтверждена" : "Подсказка исправлена"}</small>` : ""}
        ${p.lesson?.note ? `<small>${esc(p.lesson.note)}</small>` : ""}
        ${p.ai?.verdict ? `<small>${p.ai_applied ? `${esc(AI_LABELS[p.ai.verdict])} · ${percent(p.ai.confidence)}`
          : `DeepSeek предлагал ${esc(AI_LABELS[p.ai.verdict])}`}</small>` : ""}${evidenceHTML(p.ai)}${photoEvidenceHTML(p.ai)}</div>
      ${["auto", "same"].includes(p.status) ? `<button type="button" class="pill light" data-split="${p.id}">Разделить</button>`
        : (["diff", "market", "repeat", "linked", "unconfirmed"].includes(p.status) || p.kind === "manual_unlink")
          ? `<button type="button" class="pill light" data-reopen="${p.id}" data-reopen-tab="${p.offer_review ? "offers" : "open"}">${p.merged ? "Отменить объединение" : "Проверить вручную"}</button>` : ""}
    </div>`;
    }).join("")}</div>`;
  }

  function statsHTML(stats) {
    return stats.map((s) => `<div class="dp-stat"><strong>${esc(s.label)}</strong>
      <small>Версии ${n0(s.repeat)} · разные агенты ${n0(s.market)}${s.linked ? ` · агент уточняется ${n0(s.linked)}` : ""}
        · разные объекты ${n0(s.diff)}${s.unconfirmed ? ` · раздельно ${n0(s.unconfirmed)}` : ""}
        ${s.split ? ` · разъединено ${n0(s.split)}` : ""}
        · в очереди ${n0(s.open)}</small></div>`).join("");
  }

  function trainingHTML(training, review) {
    const active = data.ai_enabled;
    const state = active ? "Авторазбор включён" : "DeepSeek не подключён";
    const rule = active
      ? `DeepSeek разбирает предложения агентов от ${percent(training.offer_confidence)}. Порог для обычных повторов — ${percent(training.confidence)}.`
      : "Ручные решения сохраняются как примеры для DeepSeek.";
    return `<header class="dp-training-head">
      <h2 id="dpTrainingTitle">Обучение DeepSeek</h2>
      <span class="chip${active ? " on" : ""}">${state}</span>
    </header>
    <div class="dp-training-main">
      <div class="dp-training-score">
        <span>Совпадение подсказок с вашими решениями</span>
        <strong>${review?.compared ? percent(review.agreed / review.compared) : "—"}</strong>
        <small>${review?.compared ? `${n0(review.agreed)} из ${n0(review.compared)} сравнённых подсказок`
          : "Пока нет решений с подсказкой для сравнения."}</small>
      </div>
      <div class="dp-training-counts" role="group" aria-label="Ваши ручные решения">
        ${["repeat", "diff", "market"].map((label) => {
          const count = training.counts[label];
          const amount = n0(count);
          return `<div class="dp-training-item">
            <span>${esc(AI_LABELS[label])}</span>
            <b>${amount}</b>
          </div>`;
        }).join("")}
      </div>
    </div>
    <p class="note">${rule}</p>
    ${active ? `<p class="note">В очереди DeepSeek ${n0(data.ai_waiting)} · Решено автоматически ${n0(data.ai_auto)}
      ${data.ai_retry_at > Date.now() / 1000 ? ` · Новые запросы приостановлены до ${esc(day(data.ai_retry_at))}` : ""}</p>` : ""}`;
  }

  function tabSpecs() {
    return [["open", "Ручной разбор", data.counts.manual ?? data.counts.open],
      ["offers", "Предложения агентов", data.counts.offers ?? 0], ["price", "Только цена", data.counts.price],
      ["auto", "Старые автосклейки", data.counts.auto],
      ["done", "История решений", data.counts.done], ["training", "Обучение"]];
  }

  function renderCounters() {
    const training = data.training;
    $("dpLead").textContent = data.ai_enabled && data.ai_recent != null
      ? `В очереди DeepSeek ${n0(data.ai_waiting)} · за последний час применено ${n0(data.ai_recent)} решений.`
      : data.ai_waiting ? `В очереди DeepSeek ${n0(data.ai_waiting)} пар.`
        : "Решения и пояснения сохраняются как примеры для DeepSeek.";
    $("dpTraining").hidden = !training || (!comparing() && tab !== "training");
    $("dpTraining").innerHTML = training ? trainingHTML(training, data.ai_review) : "";
    for (const [key, , count] of tabSpecs()) {
      const badge = $("dpTabs").querySelector(`[data-tab="${key}"] b`);
      if (badge) badge.textContent = n0(count);
    }
    $("dpStats").innerHTML = statsHTML(data.stats || []);
    $("dpAiStats").textContent = [
      data.ai_enabled ? `Решения DeepSeek · ${n0(data.ai_auto)} применено · ${n0(data.ai_by_action?.repeat || 0)} объединено · ${n0((data.ai_by_action?.market || 0) + (data.ai_by_action?.linked || 0))} связано · ${n0(data.ai_by_action?.diff || 0)} разных объектов.` : "",
      `Автоматически обновлено цен ${n0(data.price_auto)}.`,
      data.price_excluded ? `Исключено из очереди ${n0(data.price_excluded)} пар с разницей цен от 400 000 ₽.` : "",
    ].filter(Boolean).join(" ");
  }

  function render() {
    $("dpInfo").hidden = tab !== "training";
    $("dpTabs").innerHTML = tabSpecs().map(([k, l, n]) =>
      `<button type="button" class="chip${tab === k ? " on" : ""}" data-tab="${k}">${l}${n == null ? "" : ` <b>${n0(n)}</b>`}</button>`).join("");
    renderCounters();
    document.body.classList.toggle("dp-comparing", comparing() && pairs.length > 0);
    reviewLayout.disconnect();
    if (comparing()) {
      renderComparison();
    } else $("dpBody").innerHTML = tab === "training" ? "" : listHTML();
    if (!document.activeElement || document.activeElement.id !== "dpGIn") $("dpGroups").innerHTML = groupsHTML(data.phone_groups || []);
  }

  function renderComparison() {
    const pair = pairs[0];
    $("dpBody").innerHTML = pair ? pairHTML(pair) : queueCount()
      ? `<div class="dp-empty"><p>Остались пропущенные пары.</p><button type="button" class="pill" data-reset>Вернуться к пропущенным</button></div>`
      : data.ai_waiting ? `<p class="dp-empty">В очереди DeepSeek ${n0(data.ai_waiting)} пар. Здесь появятся пары, которым нужно ручное решение.</p>`
      : tab === "price" && !data.price_scan_ready ? `<p class="dp-empty">Проверка опубликованных объявлений выполняется в фоне.</p>`
      : tab === "price" ? `<p class="dp-empty">${ic("check")} Нет пар, где отличается только цена.</p>`
      : tab === "offers" ? `<p class="dp-empty">${ic("check")} Предложения агентов сверены.</p>`
      : `<p class="dp-empty">${ic("check")} Все пары разобраны.</p>`;
    if (tab === "price" && data.price_auto && !pair) {
      $("dpBody").insertAdjacentHTML("afterbegin", `<p class="note">Автоматически объединено версий <strong>${n0(data.price_auto)}</strong>
        · <button type="button" class="chip" data-tab="done">История решений</button></p>`);
    }
    if (pair) {
      renderAI(pair);
      reviewLayout.observe($("dpActions"));
      reviewLayout.observe(nav);
      syncReviewOffsets();
    }
    updateActions();
  }

  function syncReviewOffsets() {
    const actions = $("dpActions");
    if (!actions) return;
    const navHeight = nav.offsetHeight;
    const navTop = Number.parseFloat(getComputedStyle(nav).top) || 0;
    const pair = actions.parentElement;
    pair.style.setProperty("--dp-nav-bottom", `${navHeight ? navHeight + navTop : 0}px`);
    pair.style.setProperty("--dp-actions-height", `${actions.offsetHeight}px`);
  }

  function updateActions() {
    for (const control of $("dpBody").querySelectorAll('[data-v], [data-ai-feedback], input[name="dpKeep"]')) control.disabled = busy || loading;
    const replyButton = $("dpReply")?.querySelector("button");
    if (replyButton) replyButton.disabled = busy || loading || aiInFlight.has(pairs[0]?.id);
  }

  async function load() {
    loading = true;
    updateActions();
    const query = new URLSearchParams({ status: tab === "open" ? "manual" : tab === "training" ? "open" : tab });
    if (tab === "training") query.set("view", "summary");
    if (comparing()) {
      query.set("view", "pair");
      if (skipped.size) query.set("skip", [...skipped].slice(-150).join(","));
    }
    const r = await call(`/api/admin/dups?${query}`);
    loading = false;
    if (r.status === 401 || r.status === 403) { $("dpDenied").hidden = false; return; }
    if (!r.ok || !r.data.counts) {
      toast(r.data.error || "Очередь не загрузилась. Попробуйте ещё раз.");
      updateActions();
      return;
    }
    $("dpApp").hidden = false;
    data = r.data;
    pairs = data.pairs || [];
    if (comparing() && pairs.length) window.scrollTo(0, 0);
    render();
    if (comparing()) requestAI(pairs[0]);
  }

  async function refreshCounters() {
    const previous = data;
    const current = comparing() ? pairs[0]?.id : null;
    const query = new URLSearchParams({ view: "summary", status: tab === "open" ? "manual" : tab });
    if (current) query.set("current", current);
    refreshingCounters = true;
    const result = await call(`/api/admin/dups?${query}`);
    refreshingCounters = false;
    if (!result.ok || !result.data.counts || data !== previous || busy || loading) return;
    const hadPairs = comparing() ? queueCount() : 0;
    data = { ...result.data, pairs };
    if (comparing() && (result.data.current_manual === false || (!pairs.length && queueCount() > hadPairs))) return load();
    renderCounters();
  }

  async function decide(v, feedback = corrections.has(pairs[0]?.id) ? "rejected" : null) {
    const p = pairs[0];
    if (!comparing() || !p || busy || loading) return;
    if (v === "skip") {
      skipped.add(p.id);
      return load();
    }
    const body = { id: p.id, verdict: v, seen_verdict: p.ai?.verdict || "" };
    if (v === "repeat") body.keep_id = Number($("dpBody").querySelector('input[name="dpKeep"]:checked').value);
    if (feedback === "rejected" && v === corrections.get(p.id)) {
      toast("Выберите другой вариант или подтвердите подсказку.");
      return;
    }
    if (feedback) {
      body.ai_feedback = feedback;
      body.seen_verdict = feedback === "rejected" ? corrections.get(p.id) : p.ai?.verdict;
    }
    const draft = explanationDrafts.get(p.id);
    if (draft?.text.trim()) Object.assign(body, { explanation: draft.text, field: draft.field, reuse_explanation: !draft.local });
    busy = true;
    updateActions();
    const r = await call("/api/admin/dups", body);
    busy = false;
    if (!r.ok || !r.data.ok) {
      toast(r.data.error || (r.data.stale ? "Пара уже изменилась. Загружаем следующую." : "Решение не сохранилось."));
      if (r.data.stale) return load();
      updateActions();
      return;
    }
    corrections.delete(p.id);
    explanationDrafts.delete(p.id);
    answerDrafts.delete(p.id);
    toast(v === "repeat" ? `Карточка № ${r.data.keep_id} сохранена · перенесено фото: ${n0(r.data.photos_added)}`
      : v === "market" ? "Предложения агентов связаны" : "Решение сохранено");
    return load();
  }

  document.addEventListener("click", async (e) => {
    const t = e.target.closest("[data-tab], [data-v], [data-ai], [data-ai-feedback], #dpAiJump, [data-split], [data-reopen], [data-gdel], [data-reset]");
    if (!t || busy || loading) return;
    if (t.hasAttribute("data-reset")) { skipped.clear(); return load(); }
    if (t.dataset.gdel) {
      const G = (data.phone_groups || []).filter((_, i) => i !== Number(t.dataset.gdel));
      if (!confirm("Убрать группу? Уже склеенные карточки останутся склеенными, новые объявления с этих номеров — отдельно.")) return;
      return saveGroups({ phone_groups: groupsText(G) }, "Группа убрана");
    }
    if (t.dataset.tab) { tab = t.dataset.tab; return load(); }
    if (t.id === "dpAiJump") {
      const assistant = $("dpAssistant");
      assistant.scrollIntoView({ block: "start" });
      assistant.focus({ preventScroll: true });
      return;
    }
    if (t.dataset.v) return decide(t.dataset.v);
    if (t.dataset.aiFeedback) {
      const p = pairs[0];
      if (!p?.ai?.verdict) return;
      if (t.dataset.aiFeedback === "accepted") return decide(p.ai.verdict, "accepted");
      corrections.set(p.id, p.ai.verdict);
      renderAI(p);
      $("dpBody").querySelector(".dp-explanation").open = true;
      $("dpExplain").focus();
      return;
    }
    if (t.dataset.ai) {
      return requestAI(pairs.find((p) => p.id === Number(t.dataset.ai)), { retry: true });
    }
    if (t.dataset.split) {
      if (!confirm("Разделить? Копия снова станет отдельной карточкой, пара запомнится как «разные». Избранное и клиенты останутся на основной.")) return;
      const r = await call("/api/admin/dups", { id: Number(t.dataset.split), split: true });
      toast(r.data.ok ? "Разделено" : "Не получилось разделить");
      return load();
    }
    if (t.dataset.reopen) {
      const id = Number(t.dataset.reopen);
      busy = true;
      const r = await call("/api/admin/dups", { id, verdict: "reopen" });
      busy = false;
      if (r.ok && r.data.ok) {
        skipped.delete(id);
        tab = t.dataset.reopenTab || "open";
      }
      toast(r.ok ? "Пара открыта для ручной проверки" : r.data.error || "Статус пары уже изменился");
      return load();
    }
  });
  document.addEventListener("input", (e) => {
    if (!pairs[0]) return;
    if (e.target.id === "dpAnswer") { answerDrafts.set(pairs[0].id, e.target.value); return; }
    if (!e.target.closest(".dp-explanation")) return;
    explanationDrafts.set(pairs[0].id, { text: $("dpExplain").value, field: $("dpExplainField").value, local: $("dpExplainLocal").checked });
  });
  document.addEventListener("submit", (e) => {
    if (e.target.id === "dpReply") {
      e.preventDefault();
      const reply = $("dpAnswer").value.trim();
      if (reply) requestAI(pairs[0], { reply });
      return;
    }
    if (e.target.id !== "dpGAdd") return;
    e.preventDefault();
    const v = $("dpGIn").value.trim();
    const n = v.split(/[,;\n]/).filter((x) => x.replace(/\D/g, "").length >= 10).length;
    if (n < 2) { toast("Впишите хотя бы два номера через запятую"); return; }
    $("dpGIn").blur();
    const G = groupsText(data.phone_groups || []);
    saveGroups({ phone_groups: (G ? G + "\n" : "") + v }, "Группа добавлена");
  });
  document.addEventListener("keydown", (e) => {
    const v = KEYS[e.key];
    if (!v || e.repeat || !comparing() || e.target.closest('input:not([name="dpKeep"]), textarea, select, [contenteditable=true]')
        || (e.key === "ArrowRight" && e.target.name === "dpKeep")
        || e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
    e.preventDefault();
    decide(v);
  });
  setInterval(() => {
    if (!data?.ai_enabled || (!comparing() && tab !== "training") || refreshingCounters || busy || loading
        || document.hidden) return;
    if (comparing() && !pairs.length && data.ai_waiting) load();
    else refreshCounters();
  }, 15000);
  load();
})();
