/* 1+1 · поиск объектов — страница поиска.
   Фильтры → /api/listings, /api/facets, /api/map; карточка → /api/listings/{id};
   вход для коллег → /api/login. Состояние фильтров хранится в адресе страницы,
   поэтому ссылкой на поиск можно поделиться. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const ic = (n) => (window.ic ? window.ic(n) : "");   // тонкие иконки (web/icons.js)
  const PAGE_SIZE = 32;  // делится и на 4 (компьютер), и на 2 (телефон)
  const compactScreen = matchMedia("(max-width: 640px)");
  // ?embed=1 — окно объекта поверх другой страницы сайта (web/objview.js): показываем только окно объекта,
  // ссылки уводят всю вкладку, а закрытие окна сообщаем странице, которая его открыла
  const EMBED = new URLSearchParams(location.search).has("embed") && window.parent !== window;
  if (EMBED) {
    document.documentElement.classList.add("embed");
    const base = document.createElement("base");
    base.target = "_top";
    document.head.appendChild(base);
  }
  const toParent = (msg) => { if (EMBED) window.parent.postMessage({ ov: msg }, location.origin); };

  const state = {
    q: "", deal: "sale", types: [], rooms: [],
    priceMin: "", priceMax: "", areaMin: "", areaMax: "", landMin: "", landMax: "",
    notFirst: false, notLast: false, fresh: "", hot: false, districts: [], complexes: [], repair: "", photo: "", street: "", house: "",
    sort: "new", view: "list",
  };
  const DEFAULTS = JSON.parse(JSON.stringify(state));
  let savedList = [];       // сохранённые поиски («🔔 Следить»)
  let facetComplexes = [];  // ЖК с числом объектов — для выпадающих списков
  let activeSaved = 0;      // открыт сохранённый поиск
  let hitSince = 0;         // из уведомления: выделить объекты, появившиеся после этого времени
  let meta = { types: {}, access: false, access_required: false };
  let initialMeta = null;
  let accountLoading = true;
  let page = 1;
  let reqSeq = 0;
  let map = null, cluster = null;
  let favMode = false;      // показываем избранное вместо поиска
  let tgPoll = 0;           // ожидание входа через Telegram
  let loadedAt = 0;         // время сервера, когда загрузили список (для «новых объектов»)

  // ─── форматирование ──────────────────────────────────────────────────────
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const numberFormats = new Map();
  const num = (x, d = 0) => {
    if (!numberFormats.has(d)) numberFormats.set(d, new Intl.NumberFormat("ru-RU", { maximumFractionDigits: d }));
    return numberFormats.get(d).format(x);
  };

  function fmtPrice(p, deal) {
    if (p == null) return "Цена не указана";
    if (deal === "rent") return `${num(p)} ₽/мес`;
    if (p >= 1e6) return `${num(p / 1e6, 2)} млн ₽`;
    return `${num(p)} ₽`;
  }
  function fmtShortPrice(p, deal) {
    if (p == null) return "—";
    if (deal === "rent") return `${num(p / 1000, 0)} т.₽`;
    return p >= 1e6 ? `${num(p / 1e6, 1)} млн` : `${num(p / 1000)} т.₽`;
  }
  function fmtAgo(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000), now = new Date();
    const days = Math.floor((new Date(now.toDateString()) - new Date(d.toDateString())) / 864e5);
    if (days <= 0) return "сегодня";
    if (days === 1) return "вчера";
    if (days < 7) return `${days} ${plural(days, "день", "дня", "дней")} назад`;
    return d.toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
  }
  function fmtDate(ts) {
    return new Date(ts * 1000).toLocaleString("ru-RU",
      { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  }
  function plural(n, one, few, many) {
    const m10 = n % 10, m100 = n % 100;
    if (m10 === 1 && m100 !== 11) return one;
    if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
    return many;
  }
  function headline(o) {
    if (o.complex) return `ЖК ${o.complex}`;
    if (o.district) return o.district;
    if (o.street) return `ул. ${o.street}${o.house ? ", " + o.house : ""}`;
    return o.settlement || "";
  }
  // Адрес под параметрами — без того, что уже стоит в заголовке
  function address(o) {
    const head = headline(o);
    const street = o.street ? `ул. ${o.street}${o.house ? ", " + o.house : ""}` : "";
    const ds = [o.district, ...(o.extra_districts || [])].filter(Boolean).join(" / ");
    return [...new Set([ds, o.settlement, street].filter((x) => x && x !== head))].join(" · ");
  }
  function place(o) {
    const street = o.street ? `ул. ${o.street}${o.house ? ", " + o.house : ""}` : "";
    return [o.complex && `ЖК ${o.complex}`, o.district, o.settlement, street].filter(Boolean).join(" · ");
  }
  // Цена в фильтре: продажа — в миллионах, аренда — в тысячах в месяц
  const priceMul = () => (state.deal === "rent" ? 1000 : 1e6);
  const toNum = (v) => {
    const n = parseFloat(String(v).replace(/\s/g, "").replace(",", "."));
    return Number.isFinite(n) ? n : null;
  };

  // ─── адрес страницы ↔ фильтры ────────────────────────────────────────────
  const URL_KEYS = {
    q: "q", deal: "deal", types: "type", rooms: "rooms", priceMin: "pmin", priceMax: "pmax",
    areaMin: "amin", areaMax: "amax", landMin: "lmin", landMax: "lmax", notFirst: "nf", repair: "rep", photo: "ph",
    notLast: "nl", fresh: "fresh", hot: "hot", districts: "district", complexes: "complex", sort: "sort", view: "view",
    street: "street", house: "house",   // 19.10: «следить за этим домом»
  };
  function readUrl() {
    const sp = new URLSearchParams(location.search);
    for (const [k, u] of Object.entries(URL_KEYS)) {
      if (!sp.has(u)) continue;
      const v = sp.get(u);
      if (Array.isArray(state[k])) state[k] = v.split("|").filter(Boolean);
      else if (typeof state[k] === "boolean") state[k] = v === "1";
      else state[k] = v;
    }
    state.rooms = state.rooms.map(Number).filter((n) => n >= 0 && n <= 4);
    if (state.deal !== "rent") state.deal = "sale";
    if (state.view !== "map") state.view = "list";
  }
  function writeUrl() {
    const sp = new URLSearchParams();
    for (const [k, u] of Object.entries(URL_KEYS)) {
      const v = state[k];
      if (Array.isArray(v)) { if (v.length) sp.set(u, v.join("|")); }
      else if (typeof v === "boolean") { if (v) sp.set(u, "1"); }
      else if (v !== "" && !(k === "deal" && v === "sale") && !(k === "sort" && v === "new")
               && !(k === "view" && v === "list")) sp.set(u, v);
    }
    if (openedId && $("detail").open) sp.set("open", openedId);   // открытый объект остаётся ссылкой в адресе
    const s = sp.toString();
    history.replaceState(null, "", s ? `?${s}` : location.pathname);
  }

  function apiParams(extra = {}) {
    const p = new URLSearchParams();
    if (state.q.trim()) p.set("q", state.q.trim());
    p.set("deal", state.deal);
    if (state.types.length) p.set("type", state.types.join(","));
    if (state.rooms.length) p.set("rooms", state.rooms.join(","));
    const pm = toNum(state.priceMin), px = toNum(state.priceMax);
    if (pm != null) p.set("price_min", Math.round(pm * priceMul()));
    if (px != null) p.set("price_max", Math.round(px * priceMul()));
    for (const [k, api] of [["areaMin", "area_min"], ["areaMax", "area_max"], ["landMin", "land_min"], ["landMax", "land_max"]]) {
      const n = toNum(state[k]);
      if (n != null) p.set(api, n);
    }
    if (state.notFirst) p.set("not_first", "1");
    if (state.repair === "yes" || state.repair === "no") p.set("cond", state.repair === "yes" ? "repair" : "norepair");
    if (state.photo === "yes" || state.photo === "no") p.set("photo", state.photo);   // 26.10: с фото / без фото
    if (state.hot) p.set("hot", "1");   // «🔥 Горячее»
    if (state.fresh === "new1") p.set("new_days", "1");   // «Новое сегодня»: впервые появились за сутки
    else if (state.fresh) p.set("fresh_days", state.fresh);
    for (const d of state.districts) p.append("district", d);
    for (const c of state.complexes) p.append("complex", c);
    if (state.street) { p.set("street", state.street); if (state.house) p.set("house", state.house); }
    p.set("sort", state.sort);
    if (hitSince) p.set("hl", hitSince);
    for (const [k, v] of Object.entries(extra)) p.set(k, v);
    return p;
  }

  // Запросы с тихими повторами: связь моргнула или сервер на миг занят — пробуем ещё,
  // и только если не вышло 3 раза — показываем ошибку. Ждём не дольше 15 секунд.
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function fetchRetry(url, opts = {}, tries = 3) {
    const idempotent = !opts.method || opts.method === "GET";
    let last;
    for (let i = 0; i < (idempotent ? tries : 1); i++) {
      if (opts.signal?.aborted) throw new DOMException("Запрос отменён", "AbortError");
      const ctl = new AbortController();
      const abort = () => ctl.abort();
      opts.signal?.addEventListener("abort", abort, { once: true });
      const timer = setTimeout(abort, 15000);
      try {
        const r = await fetch(url, { credentials: "same-origin", ...opts, signal: ctl.signal });
        if (r.status < 500 || i === tries - 1) return r;
        last = r;
      } catch (e) {
        if (opts.signal?.aborted) throw e;
        last = e;
      } finally {
        clearTimeout(timer);
        opts.signal?.removeEventListener("abort", abort);
      }
      if (i + 1 < (idempotent ? tries : 1)) await sleep(500 * (i + 1) * (i + 1));
    }
    if (last instanceof Response) return last;
    throw last;
  }

  async function getJSON(url, opts) {
    const r = await fetchRetry(url, opts);
    if (!r.ok) throw new Error(`${r.status}`);
    return r.json();
  }

  const pendingReads = new Map();

  function cancelRead(key) {
    pendingReads.get(key)?.controller.abort();
    pendingReads.delete(key);
  }

  function readLatest(key, url, send = getJSON) {
    const previous = pendingReads.get(key);
    if (previous?.url === url) return previous.promise;
    cancelRead(key);
    const controller = new AbortController();
    const request = { url, controller };
    request.promise = send(url, { signal: controller.signal }).finally(() => {
      if (pendingReads.get(key) === request) pendingReads.delete(key);
    });
    pendingReads.set(key, request);
    return request.promise;
  }

  // POST/GET с понятной ошибкой: { ok, status, data }
  async function call(url, body, method, options = {}) {
    const opts = { credentials: "same-origin", ...options, method: method || (body !== undefined ? "POST" : "GET") };
    if (body !== undefined) { opts.headers = { "Content-Type": "application/json" }; opts.body = JSON.stringify(body); }
    try {
      const r = await fetchRetry(url, opts);
      let data = {};
      try { data = await r.json(); } catch { /* пустой ответ */ }
      return { ok: r.ok, status: r.status, data };
    } catch {
      return { ok: false, status: 0, data: { detail: "Нет связи с сайтом. Проверьте интернет." } };
    }
  }
  const me = () => meta.me || null;
  // Логотип «1+1» (план квартиры) — показываем почаще, чтобы нас запоминали
  const LOGO = `<svg class="logo" viewBox="0 0 100 100" aria-hidden="true">
    <g class="walls" fill="none" stroke="currentColor" stroke-width="5" stroke-linecap="round" stroke-linejoin="round">
      <path pathLength="1" d="M4 40V4h92v92H4V60"/><path pathLength="1" d="M49 4v12"/>
      <path pathLength="1" d="M49 27v13h47"/><path pathLength="1" d="M49 59h13"/>
      <path pathLength="1" d="M72 59h24"/><path pathLength="1" d="M49 59v37"/></g>
    <text class="logo-txt" x="27" y="56.5" text-anchor="middle">1+1</text></svg>`;
  const brandLine = (text) => `<div class="brand-line">${LOGO}<span><b>1+1</b> · ${text}</span></div>`;
  const HEART = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.3s-7.6-4.7-9.3-9.6C1.5 7.1 4 3.9 7.4 3.9c2 0 3.6 1.2 4.6 2.8 1-1.6 2.6-2.8 4.6-2.8 3.4 0 5.9 3.2 4.7 6.8-1.7 4.9-9.3 9.6-9.3 9.6z"/></svg>`;
  const fmtDay = (ts) => new Date(ts * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });

  // ─── отрисовка фильтров ─────────────────────────────────────────────────
  function houseChip() {   // 19.10: фильтр «только этот дом» (из «Следить за этим домом») — видно и снимается крестиком
    const c = $("houseChip");
    if (!c) return;
    c.hidden = !state.street;
    if (state.street) c.innerHTML = `${ic("home")}Только дом: ул. ${esc(state.street)}${state.house ? `, ${esc(state.house)}` : ""}
      <button type="button" class="chip" data-house-clear aria-label="Убрать фильтр дома">✕</button>`;
  }
  function syncControls() {
    houseChip();
    $("q").value = state.q;
    document.querySelectorAll("[data-deal]").forEach((b) => b.classList.toggle("on", b.dataset.deal === state.deal));
    document.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("on", b.dataset.view === state.view));
    document.querySelectorAll("[data-room]").forEach((b) => {
      const on = state.rooms.includes(Number(b.dataset.room));
      b.classList.toggle("on", on); b.setAttribute("aria-pressed", on);
    });
    document.querySelectorAll("[data-type]").forEach((b) => {
      const on = state.types.includes(b.dataset.type);
      b.classList.toggle("on", on); b.setAttribute("aria-pressed", on);
    });
    for (const k of ["priceMin", "priceMax", "areaMin", "areaMax", "landMin", "landMax"]) $(k).value = state[k];
    $("notFirst").checked = state.notFirst;
    $("repair").value = state.repair;
    $("photoF").value = state.photo || "";
    $("fresh").value = state.fresh;
    $("newTodayBtn").classList.toggle("on", state.fresh === "new1");
    $("newTodayBtn").setAttribute("aria-pressed", state.fresh === "new1");
    $("hotBtn").classList.toggle("on", state.hot);
    $("hotBtn").setAttribute("aria-pressed", state.hot);
    $("sort").value = state.sort;
    const rent = state.deal === "rent";
    setSliderFromState();
    renderComplexChosen();
    const fc = filtersCount();
    $("filterBadge").hidden = !fc;
    $("filterBadge").textContent = fc;
    // сколько выбрано среди «ещё фильтров» — видно на кнопке, даже когда они свёрнуты
    const mc = [state.areaMin || state.areaMax, state.landMin || state.landMax, state.notFirst, state.fresh, state.repair, state.photo]
      .filter(Boolean).length + state.districts.length + state.complexes.length;
    $("moreN").hidden = !mc;
    $("moreN").textContent = mc;
    $("resetBtn").hidden = !(fc - (state.deal === "rent" ? 1 : 0)) && !state.q;  // кнопка на виду, когда есть что сбрасывать
  }

  // ─── ползунок цены ──────────────────────────────────────────────────────
  // Шаги: мелкие там, где большинство цен, крупные — дальше. Края — «без ограничения».
  function range(from, to, step) { const a = []; for (let x = from; x <= to + 1e-9; x += step) a.push(+x.toFixed(2)); return a; }
  const STEPS = {
    sale: [...range(0, 10, 0.5), ...range(11, 20, 1), ...range(22, 40, 2), ...range(45, 60, 5), ...range(70, 100, 10)],
    rent: [...range(0, 60, 5), ...range(70, 150, 10), ...range(175, 300, 25)],
  };
  const steps = () => STEPS[state.deal === "rent" ? "rent" : "sale"];
  const nearest = (v) => { const st = steps(); let best = 0; st.forEach((x, i) => { if (Math.abs(x - v) < Math.abs(st[best] - v)) best = i; }); return best; };

  function priceText() {
    const unit = state.deal === "rent" ? "тыс. ₽/мес" : "млн";
    const a = toNum(state.priceMin), b = toNum(state.priceMax);
    const f = (x) => num(x, 1);
    if (a == null && b == null) return "любая";
    if (a != null && b != null) return `${f(a)} – ${f(b)} ${unit}`;
    return a != null ? `от ${f(a)} ${unit}` : `до ${f(b)} ${unit}`;
  }

  function paintSlider() {
    const max = steps().length - 1;
    const lo = +$("psMin").value, hi = +$("psMax").value;
    $("psFill").style.left = `${(lo / max) * 100}%`;
    $("psFill").style.right = `${100 - (hi / max) * 100}%`;
    $("priceValue").textContent = priceText();
  }

  function setSliderFromState() {
    const st = steps(), max = st.length - 1;
    $("psMin").max = $("psMax").max = max;
    const a = toNum(state.priceMin), b = toNum(state.priceMax);
    $("psMin").value = a == null ? 0 : nearest(a);
    $("psMax").value = b == null ? max : nearest(b);
    paintSlider();
  }

  function onSlider(which) {
    const st = steps(), max = st.length - 1;
    let lo = +$("psMin").value, hi = +$("psMax").value;
    if (lo > hi) { if (which === "min") lo = hi; else hi = lo; $("psMin").value = lo; $("psMax").value = hi; }
    state.priceMin = lo > 0 ? String(st[lo]) : "";
    state.priceMax = hi < max ? String(st[hi]) : "";
    paintSlider();
    refresh(350);
  }

  function renderTypes() {
    $("types").innerHTML = Object.entries(meta.types || {}).map(([k, label]) =>
      `<button type="button" class="chip" data-type="${esc(k)}" aria-pressed="false">${esc(label)}</button>`).join("");
  }

  function renderDistrictChosen() {
    $("districts").innerHTML = state.districts.map((d) =>
      `<button type="button" class="chip on x" data-district="${esc(d)}" aria-label="Убрать район ${esc(d)}">${esc(d)}</button>`).join("");
  }
  function renderComplexChosen() {
    $("complexChosen").innerHTML = state.complexes.map((c) =>
      `<button type="button" class="chip on x" data-complex="${esc(c)}" aria-label="Убрать ЖК ${esc(c)}">${esc(c)}</button>`).join("");
  }

  const facetOrder = new Intl.Collator("ru", { sensitivity: "base", numeric: true });
  const facetName = (name) => name.replace(/^(жк|мкр)\s+/i, "").replace(/[«»"]/g, "");

  async function loadFacets() {
    const seq = reqSeq;
    const params = apiParams();
    params.delete("sort");
    params.delete("hl");
    let f;
    try { f = await readLatest("facets", `/api/facets?${params}`); } catch { return; }
    if (seq !== reqSeq) return;
    const counts = new Map(f.districts.map((d) => [d.name, d.n]));
    districtCounts = counts;
    // 24.10g (Артём): районы и ЖК в фильтрах — по алфавиту (ё = е, без «ЖК» и кавычек)
    const abc = (a, b) => facetOrder.compare(facetName(a), facetName(b));
    const names = [...f.districts.map((d) => d.name), ...state.districts.filter((d) => !counts.has(d))].sort(abc);
    // районы и ЖК — список с поиском и галочками (pickers.js); выбранные — ещё и чипами ниже (✕ — убрать)
    $("fDistricts").innerHTML = names.map((n) => `<option value="${esc(n)}" data-meta="${counts.get(n) ?? 0}"${state.districts.includes(n) ? " selected" : ""}>${esc(n)}</option>`).join("");
    facetComplexes = f.complexes;   // для выпадающего списка ЖК
    if ($("hotN")) { $("hotN").hidden = f.hot == null; $("hotN").textContent = f.hot ?? ""; }   // 29.10: число на кнопке
    const cx = [...f.complexes, ...state.complexes.filter((c) => !f.complexes.some((x) => x.name === c)).map((c) => ({ name: c, n: 0 }))]
      .sort((a, b) => abc(a.name, b.name));
    $("fComplexes").innerHTML = cx.map((c) => `<option value="${esc(c.name)}" data-meta="${c.n}"${state.complexes.includes(c.name) ? " selected" : ""}>${esc(c.name)}</option>`).join("");
    renderDistrictChosen();
  }

  // ─── сравнение 2–3 объектов ─────────────────────────────────────────────
  const CMP_MAX = 10;
  let cmp = [];
  try { cmp = JSON.parse(localStorage.getItem("cmp") || "[]").filter(Number.isInteger).slice(0, CMP_MAX); } catch { cmp = []; }
  const cmpSave = () => { try { localStorage.setItem("cmp", JSON.stringify(cmp)); } catch { /* приватный режим */ } };
  function toggleCompare(id) {
    if (cmp.includes(id)) cmp = cmp.filter((x) => x !== id);
    else {
      if (cmp.length >= CMP_MAX) { toast(`Сравнить можно до ${CMP_MAX} объектов — уберите один`); return; }
      cmp.push(id);
    }
    cmpSave();
    document.querySelectorAll(`[data-cmp="${id}"]`).forEach((b) => {
      const active = cmp.includes(id);
      b.classList.toggle("on", active);
      if (b.hasAttribute("aria-pressed")) b.setAttribute("aria-pressed", String(active));
    });
    renderCmpBar();
    if (cmp.length === 1 && cmp.includes(id)) toast("Добавлено к сравнению — выберите ещё 1–2 объекта", 2600);
  }
  function renderCmpBar() {
    $("cmpBar").hidden = !cmp.length;
    $("cmpText").textContent = `⚖ К сравнению: ${cmp.length} из ${CMP_MAX}`;
    $("cmpOpen").disabled = cmp.length < 2;
    document.body.classList.toggle("has-cmp", cmp.length > 0);   // уведомления — выше плашки сравнения
  }
  async function openCompare() {
    const dlg = $("cmpDlg");
    $("cmpBody").innerHTML = `<p class="note">Загружаем…</p>`;
    openDlg(dlg);
    const list = (await Promise.all(cmp.map((id) => getJSON(`/api/listings/${id}`).catch(() => null)))).filter(Boolean);
    list.forEach((o) => known.set(o.id, o));
    const best = (vals, low = true) => {
      const xs = vals.filter((v) => v != null);
      if (xs.length < 2 || xs.every((v) => v === xs[0])) return null;   // всё одинаково — подсвечивать нечего
      return low ? Math.min(...xs) : Math.max(...xs);
    };
    const row = (label, get, fmt, pick) => {
      const vals = list.map(get);
      if (vals.every((v) => v == null || v === "")) return "";   // у всех пусто — строку не показываем
      const b = pick ? best(vals, pick === "low") : null;
      return `<tr><th>${esc(label)}</th>${vals.map((v) => `<td${b != null && v === b ? ' class="best"' : ""}>${v == null || v === "" ? "—" : esc(fmt ? fmt(v) : v)}</td>`).join("")}</tr>`;
    };
    const rooms = (o) => (o.rooms == null ? null : o.rooms === 0 ? "студия" : `${o.rooms}`);
    const floor = (o) => (o.floor ? `${o.floor}${o.floors ? " из " + o.floors : ""}` : null);
    $("cmpBody").innerHTML = `<div class="cmp-wrap"><table class="cmp-t">
      <thead><tr><th></th>${list.map((o) => `<td>
        ${o.photos && o.photos[0] ? `<img src="${esc(o.photos[0])}" alt="" loading="lazy">` : `<div class="cmp-nophoto">${LOGO}</div>`}
        <button type="button" class="link" data-open-id="${o.id}">${esc(headline(o) || o.title)}</button>
        <button type="button" class="cmp-x" data-cmp-del="${o.id}" aria-label="Убрать из сравнения">✕</button></td>`).join("")}</tr></thead>
      <tbody>
        ${row("Цена", (o) => o.price, (v) => fmtPrice(v, list[0].deal), "low")}
        ${row("Цена за м²", (o) => (o.deal !== "rent" ? o.price_m2 : null), (v) => `${num(v)} ₽`, "low")}
        ${row("Рынок", (o) => (o.market ? o.market.diff : null), (v) => (v < 0 ? `дешевле на ${-v}%` : v > 0 ? `дороже на ${v}%` : "по рынку"), "low")}
        ${row("Что", (o) => o.title)}
        ${row("Комнат", rooms)}
        ${row("Площадь", (o) => o.area, (v) => `${num(v, 1)} м²`, "high")}
        ${row("Участок", (o) => o.land, (v) => `${num(v, 1)} сот.`, "high")}
        ${row("Этаж", floor)}
        ${row("ЖК", (o) => o.complex)}
        ${row("Район", (o) => o.district)}
        ${row("Адрес", (o) => (o.street ? `ул. ${o.street}${o.house ? ", " + o.house : ""}` : o.settlement))}
        ${row("На 1+1", (o) => daysOnSale(o), (v) => daysText(v), "high")}
        ${row("Цена менялась", (o) => (o.price_history && o.price_history.length > 1 ? o.price_history.length - 1 : null), (v) => `${v} раз`)}
        ${row("Фото", (o) => (o.photos ? o.photos.length : 0) || null, (v) => `${v}`)}
      </tbody></table></div>
      <p class="note">Подсвечено лучшее значение в строке. Нажмите на название — откроется объект.</p>`;
  }

  // Статусы по объекту — простая CRM агента (видит только он)
  const STATUSES = { call: "📞 Звонил", show: "👀 Показ", think: "🤔 Думает", refuse: "❌ Отказ" };
  let favItems = [], favStatus = "";
  const myStatus = (id) => (me() && me().statuses ? me().statuses[id] : null);

  // ─── результаты ─────────────────────────────────────────────────────────
  // Отметки на карточке: новое за сутки, цена снизилась (за 2 недели), заметно ниже рынка
  const marketLabel = (diff) => diff <= -3 ? `Ниже рынка на ${-diff}%` : diff >= 3 ? `Выше рынка на ${diff}%` : "По рынку";
  const publishedAfter = (o, ts) => !o.catalog_migrated && o.first_seen > ts;

  function badgesHTML(o, inSearch = false) {
    const now = loadedAt || Date.now() / 1000;
    const b = [];
    const st = myStatus(o.id);
    if (st) b.push(`<span class="mark crm crm-${st}">${STATUSES[st]}</span>`);
    if (o.source === "feed" && !o.appletv) b.push(`<span class="mark partner" title="Объект партнёра «СТРЕЛЫ»">${STRELY}СТРЕЛЫ</span>`);
    if (o.verified && o.source !== "feed") b.push(`<span class="mark verified" title="Агент подтвердил свой номер в 1+1">✓ ${innerWidth < 640 ? "Проверен" : "Проверенный агент"}</span>`);
    if (publishedAfter(o, now - 86400)) b.push(`<span class="mark new">Новое</span>`);
    if (o.prev_price && o.price && o.prev_price > o.price && o.price_changed_at > now - 14 * 86400 && o.hot !== "drop") {   // у горячей — строка под ценой
      b.push(`<span class="mark down">Цена ↓ ${esc(fmtShortPrice(o.prev_price - o.price, o.deal))}</span>`);
    }
    // у горячей карточки «ниже рынка» показывает шкала под ценой — отметкой не дублируем
    if (inSearch && o.market) b.push(`<span class="mark${o.market.diff <= -3 ? " good" : ""}" title="${esc(o.market.base)}">${marketLabel(o.market.diff)}</span>`);
    else if (o.market_diff != null && !o.hot) b.push(`<span class="mark good" title="${o.market_n ? `сравнили с ${o.market_n} похожими объектами` : ""}">${marketLabel(o.market_diff)}</span>`);
    if (o.price_doubt) b.push(`<span class="mark doubt" title="Цена в объявлении записана неоднозначно — уточните у агента">цена под вопросом</span>`);
    return b.length ? `<div class="marks">${b.join("")}</div>` : "";
  }

  // Сколько дней объект в продаже (с первого появления у нас)
  const daysOnSale = (o) => Math.max(0, Math.floor(((loadedAt || Date.now() / 1000) - o.first_seen) / 86400));
  const daysText = (n) => (n < 1 ? "меньше суток" : `${n} ${plural(n, "день", "дня", "дней")}`);
  // «На 1+1 — 5 дней»: сколько объявление уже у нас (с первого появления в чатах риелторов)
  const onSite = (n) => (n < 1 ? "Новое на 1+1" : `На 1+1 — ${daysText(n)}`);
  const updated = (ts) => { const a = fmtAgo(ts); return a ? `обновлено ${a}` : ""; };

  // знак «СТРЕЛЫ» — две стрелки (бренд агентства-партнёра)
  const STRELY = `<svg class="strely-ic" viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 12.5L8 7M8 7V11M8 7H4"/><path d="M7.5 9.5L13 4M13 4V8M13 4H9"/></svg>`;

  // «Клиенту ▾» (ТЗ v2): одна кнопка вместо «В подборку» и «Клиенту». Выбрали клиента — объект в его подборке
  // (статус «Добавлен»), «Перейти в подборку» — сразу к ней. Новый клиент — прямо здесь. Подборки без клиента нет (24.10c).
  const PAIR_L = { matched: "подобран", added: "добавлен", sent: "отправлен", opened: "открыл", liked: "понравился", rejected: "не подходит",
    show: "показ", talks: "переговоры", deal: "сделка", lost: "отказ" };
  let cmData = null, cmFor = 0, cmDone = null;
  function cmDlg() {
    let dlg = $("clientDlg");
    if (!dlg) {
      dlg = document.createElement("dialog");
      dlg.id = "clientDlg";
      dlg.className = "small-dlg client-dlg";
      document.body.appendChild(dlg);
    }
    return dlg;
  }
  async function openClientMenu(id) {
    cmFor = id; cmDone = null;
    const dlg = cmDlg();
    const o = known.get(id) || {};
    dlg.innerHTML = `<div class="dlg-body"><div class="cm-head"><h2>Клиенту</h2>
        <button type="button" class="close" data-close-dlg aria-label="Закрыть">✕</button></div>
      ${o.title ? `<p class="cm-obj">${esc(headline(o) || o.title)} · ${esc(fmtPrice(o.price, o.deal))}</p>` : ""}
      <label class="cm-search">${ic("search")}<input id="cmQ" placeholder="Найти клиента" autocomplete="off" aria-label="Найти клиента"></label>
      <div class="cm-done" id="cmDone" hidden></div>
      <div class="cm-list"><p class="note">Загружаем…</p></div>
      <details class="cm-newbox"><summary>${ic("plus")}Новый клиент</summary>
        <form class="cm-new-f" id="cmNew" autocomplete="off"><input name="name" maxlength="80" placeholder="Имя" required>
          <input name="phone" maxlength="30" inputmode="tel" placeholder="Телефон (необязательно)">
          <button type="submit" class="pill">Создать и добавить</button></form></details></div>`;
    if (!dlg.open) dlg.showModal();
    const r = await call(`/api/clients?listing=${id}`);
    if (!r.ok) { dlg.querySelector(".cm-list").innerHTML = `<p class="note">Не получилось загрузить клиентов.</p>`; return; }
    cmData = r.data;
    cmRender();
    $("cmQ").addEventListener("input", cmRender);
    $("cmNew").addEventListener("submit", cmCreate);
  }
  function cmRender() {
    const box = cmDlg().querySelector(".cm-list");
    const q = ($("cmQ") && $("cmQ").value.trim().toLowerCase()) || "";
    const has = new Map(cmData.items.map((x) => [x.id, x.status]));
    const list = cmData.clients.filter((c) => !q || c.name.toLowerCase().includes(q))
      .sort((a, b) => (has.has(b.id) ? 1 : 0) - (has.has(a.id) ? 1 : 0));
    // 17.10 (Артём): отправленному клиенту — золотая галочка и плашка статуса, только что добавленный — вспышкой
    box.innerHTML = list.length ? list.map((c) => `<button type="button" class="cm-it${has.has(c.id) ? " on" : ""}${cmDone && cmDone.id === c.id ? " just" : ""}" data-client-add="${c.id}">
        <span class="cm-ava">${has.has(c.id) ? ic("check") : esc((c.name || "К")[0].toUpperCase())}</span><span class="cm-name">${esc(c.name)}</span>
        ${has.has(c.id) ? `<span class="sent-badge">${esc((PAIR_L[has.get(c.id)] || has.get(c.id)).replace(/^./, (x) => x.toUpperCase()))}</span>`
          : `<small class="cm-add">${ic("plus")}в подборку</small>`}</button>`).join("")
      : `<p class="note">${cmData.clients.length ? "Никого не нашли." : "Клиентов пока нет — создайте ниже."}</p>`;
    const done = $("cmDone");
    done.hidden = !cmDone;
    if (cmDone) done.innerHTML = `${ic("check")}<span>Добавлено: <b>${esc(cmDone.name)}</b> — в подборке «${esc(cmDone.pick.title || "")}»</span>
      <a class="pill" href="/picks?open=${cmDone.pick.id || ""}">${ic("stack")}Перейти в подборку</a>`;
  }
  async function cmAdd(cid) {
    const r = await call(`/api/clients/${cid}/add`, { listing_id: cmFor });
    if (!r.ok) { toast(r.data.detail || "Не получилось", 3500); return; }
    const c = cmData.clients.find((x) => x.id === cid) || { name: "" };
    cmDone = { id: cid, name: c.name, pick: r.data.pick || {} };
    const rr = await call(`/api/clients?listing=${cmFor}`);
    if (rr.ok) cmData = rr.data;
    cmRender();
  }
  async function cmCreate(e) {
    e.preventDefault();
    const f = e.target;
    const r = await call("/api/clients", { name: f.name.value.trim(), phone: f.phone.value });
    if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
    cmData.clients.unshift({ id: r.data.client.id, name: r.data.client.name });
    f.reset(); f.closest("details").open = false;
    await cmAdd(r.data.client.id);
  }

  // 29.10 (Артём: «совмести 3 и 4»): горячая карточка — золотая рамка и лента «Горячее»; под ценой — шкала к рынку,
  // а если горячее из-за снижения цены — сколько и когда снизили
  // 29.10 (Артём): живой огонёк — на кнопке «Горячие предложения» и на ленте карточки (мерцание — glass.css .flame)
  const FLAME = `<svg class="flame" viewBox="0 0 16 20" aria-hidden="true"><g class="f-body"><path class="f-out" d="M8 19.5c3.6 0 6-2.5 6-5.9 0-3.7-2.8-5.7-3.8-9.3-.6 2.1-1.7 3.4-2.9 3.9.3-2.8-.9-5.6-3.1-7.2.1 3.4-2.5 5.8-2.5 9.7 0 4.4 2.8 8.8 6.3 8.8z"/></g><circle class="f-spark" cx="12.6" cy="4.6" r=".75"/><circle class="f-spark" cx="3.4" cy="6.4" r=".6"/><circle class="f-spark" cx="9.5" cy="2.5" r=".55"/><circle class="f-spark" cx="5.8" cy="3.2" r=".5"/></svg>`;
  function hotHTML(o) {
    if (!o.hot) return "";
    const parts = [];
    if (o.market_diff != null) {
      const pos = Math.max(4, Math.min(96, 50 + o.market_diff));   // −45 % → 5 % шкалы, средняя — посередине
      parts.push(`<div class="hot-mkt" title="${esc(`На ${Math.abs(o.market_diff)} % дешевле средней цены за м²${o.market_median ? ` (${num(o.market_median)} ₽)` : ""}${o.market_base ? ` — ${o.market_base}` : ""}${o.market_n ? `, по ${o.market_n} похожим` : ""}`)}">
        <div class="hot-mkt-t"><span><b>−${Math.abs(o.market_diff)} %</b> к похожим</span>
          ${o.market_price ? `<span>${esc(fmtShortPrice(o.market_price, o.deal))}</span>` : ""}</div>
        <div class="hot-mkt-bar"><s></s><i style="left:${pos}%"></i></div></div>`);
    }
    if (o.prev_price && o.price && o.prev_price > o.price && o.hot === "drop") {
      parts.push(`<p class="hot-why">Цена ↓ ${esc(fmtShortPrice(o.prev_price - o.price, o.deal))} за неделю</p>`);
    }
    return parts.join("");
  }

  function openObjectButton(group) {
    const count = group?.offers.length;
    if (!count) return `<button type="button" class="pill item-open" data-open-object aria-haspopup="dialog">Открыть объект</button>`;
    const partial = group.matching < count;
    const number = partial ? `${group.matching} из ${count}` : count;
    const word = partial ? "подходит" : plural(count, "предложение", "предложения", "предложений");
    const label = partial ? `Открыть объект, подходит ${number} предложений` : `Открыть объект, ${number} ${word}`;
    return `<button type="button" class="pill item-open item-open-split" data-open-object aria-haspopup="dialog" aria-label="${esc(label)}">
      <span class="item-open-label">Открыть объект</span>
      <span class="item-open-count" aria-hidden="true"><b>${esc(number)}</b><small>${esc(word)}</small></span>
    </button>`;
  }

  function catalogClientButton(id) {
    return `<button type="button" class="cmp-btn cli-btn" data-client-open="${id}" title="Клиенту: в подборку клиента" aria-label="Клиенту">${ic("users")}</button>`;
  }

  function syncCatalogAccount() {
    const u = me();
    const ids = new Set(u?.favorites || []);
    $("results").querySelectorAll(".item[data-id]").forEach((card) => {
      const id = Number(card.dataset.id);
      const button = card.querySelector(".fav-btn");
      const favorite = ids.has(id);
      button.disabled = false;
      button.classList.toggle("on", favorite);
      button.setAttribute("aria-label", favorite ? "Убрать из избранного" : "В избранное");
      if (u?.access && !card.querySelector(".cli-btn")) {
        card.querySelector("[data-cmp]").insertAdjacentHTML("beforebegin", catalogClientButton(id));
      }
    });
  }

  function itemHTML(o) {
    const group = favMode ? null : o.offer_group;
    const hit = hitSince && publishedAfter(o, hitSince);   // новое в этом поиске — выделяем один раз
    const price = group ? group.min_price : o.price;
    const ownPrice = price === o.price && !group?.price_range;
    const tag = (hit ? `<div class="marks"><span class="mark hit">Новое в вашем поиске</span></div>` : "") +
      badgesHTML(ownPrice ? o : { ...o, prev_price: null }, true);
    const m2 = ownPrice && o.price_m2 && o.deal !== "rent" ? `<div class="price-m2">${num(o.price_m2)} ₽/м²</div>` : "";
    const priceLabel = (group ? price == null && o.price_doubt : o.price_doubt) ? "Цена уточняется"
      : `${group?.price_range ? "от " : ""}${fmtPrice(price, o.deal)}`;
    const n = (o.photos || []).length;
    const photo = n
      ? `<div class="item-photo" data-ph="0"><img src="${esc(pic(o, 0))}" data-full="${esc(o.photos[0])}" alt="${esc(o.title)}" loading="lazy" decoding="async">${n > 1 ? `
          <button type="button" class="ph-nav prev" data-ph-step="-1" aria-label="Предыдущее фото">${ic("chevron-left")}</button>
          <button type="button" class="ph-nav next" data-ph-step="1" aria-label="Следующее фото">${ic("chevron")}</button>
          <span class="ph-count">1 / ${n}</span>` : ""}</div>`
      : `<div class="item-photo none">${LOGO}<span>Фото у агента</span></div>`;
    const fav = me() && me().favorites.includes(o.id);
    const addr = address(o);
    // 31.10 (Артём): цену снизили — «Снижение» (стрелка вниз), заметно дешевле похожих — «Горячее» (огонёк)
    const hotRib = o.hot === "drop" ? `<span class="hot-ribbon drop" aria-label="Цена снижена">${ic("arrow-down")}Снижение</span>`
      : o.hot ? `<span class="hot-ribbon" aria-label="Горячее предложение">${FLAME}Горячее</span>` : "";
    return `<li class="item has-photo${hit ? " hit" : ""}${o.hot ? " hot" : ""}" tabindex="0" data-id="${o.id}">
      ${photo.replace('<div class="item-photo', `<div class="item-photo${o.hot ? " has-rib" : ""}`).replace(/(<div class="item-photo[^>]*>)/, `$1${hotRib}`)}
      <button type="button" class="fav-btn${fav ? " on" : ""}" data-fav="${o.id}"${accountLoading ? " disabled" : ""} aria-label="${fav ? "Убрать из избранного" : "В избранное"}">${HEART}</button>
      ${headline(o) ? `<h3 class="item-head">${esc(headline(o))}</h3>` : ""}
      <div class="item-price"><div class="price">${esc(priceLabel)}</div>${o.price_doubt ? "" : m2}</div>
      ${ownPrice && !o.market ? hotHTML(o) : ""}
      <div class="item-title">${esc(o.title)}</div>
      ${tag}
      ${addr ? `<div class="item-place">${esc(addr)}</div>` : ""}
      ${o.description ? `<p class="item-desc">${esc(o.description)}</p>` : ""}
      <div class="item-foot">
        <div class="item-meta" title="Когда объект появился и когда его обновили"><span class="on-sale">${esc(o.catalog_migrated ? "В каталоге 1+1" : onSite(daysOnSale(o)))}</span> · ${esc(updated(o.last_seen))}</div>
        ${favMode ? `<a class="plan-btn" href="/planner?add=show&listing=${o.id}" title="Запланировать показ или звонок" aria-label="Запланировать">📅</a>` : ""}
        ${me()?.access ? catalogClientButton(o.id) : ""}
        <button type="button" class="cmp-btn${cmp.includes(o.id) ? " on" : ""}" data-cmp="${o.id}" title="Сравнить" aria-label="Добавить к сравнению">⚖</button>
      </div>
      ${favMode ? "" : openObjectButton(group)}
    </li>`;
  }

  function skeletons(n) {
    return Array.from({ length: n }, () => `<li class="item skel" aria-hidden="true"><i></i><i></i><i></i><i></i></li>`).join("");
  }

  // Миниатюра для ленты (акт 14.10): у фото с сайта СТРЕЛ (Тильда) есть готовые уменьшенные копии — 480 px вместо 250–320 КБ.
  // Не загрузилась миниатюра — подставляем исходное фото (слушатель ошибок ниже).
  // 10.11: у фото из чатов сервер делает свою маленькую копию (thumbs.py) — o.thumbs; нет копии — как раньше
  function pic(o, i) {
    return (o.thumbs && o.thumbs[i]) || thumb(o.photos[i]);
  }
  function thumb(u) {
    const m = /^https:\/\/static\.tildacdn\.com\/([^/]+)\/([^/?#]+)$/.exec(u || "");
    return m ? `https://optim.tildacdn.com/${m[1]}/-/resize/480x/${m[2]}` : u;
  }
  document.addEventListener("error", (e) => {
    const img = e.target;
    if (img.tagName === "IMG" && img.dataset.full && img.src !== new URL(img.dataset.full, location.href).href) img.src = img.dataset.full;
  }, true);
  // галочка согласия на обработку ПДн в окне входа (152-ФЗ): без неё сервер вход не пропустит — подсказываем заранее
  // 18.10 (приёмка п. 9): две отдельные галочки — согласие на обработку ПДн отдельно от соглашения и оферты (закон с 01.09.2025)
  // 25.10: галочки агента из окна входа (по желанию) — уходят вместе со входом, дальше ничего подтверждать не нужно
  function agentOpts() {
    const on = !!($("agentChk") && $("agentChk").checked);   // 25.10: одна галочка (по желанию) = оба согласия
    return { agent: on, publish: on, license: on };
  }
  function consentOk() {
    const boxes = [["consentChk", "Отметьте согласие на обработку персональных данных — без него вход невозможен."],
      ["termsChk", "Отметьте, что принимаете пользовательское соглашение и оферту."]];
    for (const [id, text] of boxes) {
      const c = $(id);
      if (c && !c.checked) {
        const e = $("loginErr");
        if (e) { e.textContent = text; e.hidden = false; }
        c.closest(".consent-chk").classList.add("need");
        setTimeout(() => c.closest(".consent-chk").classList.remove("need"), 1600);
        return false;
      }
    }
    return true;
  }
  // «Пишите как в чате»: как сервис понял фразу из строки поиска — чипами; ✕ убирает эту часть из запроса
  function understoodHTML(u) {
    if (!u || (!u.chips.length && !u.text)) return "";
    return `<span class="understood"><span class="u-lbl">Поняли так:</span>${u.chips.map((c) =>
      `<button type="button" class="chip u-chip" data-u-drop="${esc(c.drop)}" title="Убрать из запроса">${esc(c.label)} <i>✕</i></button>`).join("")}
      ${u.text ? `<span class="u-text">и в тексте: «${esc(u.text)}»</span>` : ""}</span>`;
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-u-drop]");
    if (!b) return;
    const drop = b.dataset.uDrop.toLowerCase().replace(/ё/g, "е");
    const q = state.q.toLowerCase().replace(/ё/g, "е");
    const at = q.indexOf(drop);
    state.q = (at >= 0 ? state.q.slice(0, at) + state.q.slice(at + drop.length) : state.q).replace(/\s+/g, " ").trim();
    $("q").value = state.q;
    refresh();
  });
  async function loadList(append = false, keepFav = false, initial) {
    const seq = append ? reqSeq : ++reqSeq;
    if (!append) {
      page = 1;
      const res = $("results");
      if (!res.querySelector(".item:not(.skel)")) res.innerHTML = skeletons(8);
      else res.classList.add("busy");
    }
    let data;
    try {
      if (favMode) {
        if (!keepFav || !favItems.length) {
          const result = await readLatest("list", "/api/favorites");
          if (seq !== reqSeq) return;
          favItems = result.items;
        }
        const items = favStatus ? favItems.filter((o) => (favStatus === "none" ? !o.status : o.status === favStatus)) : favItems;
        data = { total: items.length, page: 1, pages: 1, items };
      } else {
        data = initial || await readLatest("list", `/api/listings?${apiParams({ page, size: PAGE_SIZE, group_offers: 1 })}`);
      }
    } catch (error) {
      if (seq === reqSeq && error.name !== "AbortError") {
        $("results").classList.remove("busy");
        $("count").textContent = "Не получилось загрузить. Обновите страницу.";
      }
      return;
    }
    if (seq !== reqSeq) return;
    $("results").classList.remove("busy");
    if (!append && !favMode) {
      loadedAt = data.now || Math.floor(Date.now() / 1000);
      hideNewPill();
    }
    const count = data.total;
    const countLabel = count ? `${num(count)} ${plural(count, "объект", "объекта", "объектов")}` : "";
    const offersLabel = Number.isFinite(data.offer_total) && data.offer_total !== count
      ? ` · ${num(data.offer_total)} ${plural(data.offer_total, "предложение", "предложения", "предложений")}` : "";
    $("sheetApply").textContent = countLabel ? `Показать ${countLabel}` : "Ничего не нашлось";
    $("count").innerHTML = favMode
      ? `Избранное: ${num(data.total)} <button type="button" class="link-btn" id="favExit">← ко всем объектам</button>
        <a class="link-btn" href="/picks">📁 Подборки для клиентов</a> <a class="link-btn" href="/planner">📅 Планер</a>${crmChips()}`
      : esc(countLabel ? countLabel + offersLabel : "Ничего не нашлось")
        + understoodHTML(data.understood);
    if (!append && data.understood && data.understood.deal && data.understood.deal !== state.deal) {   // «аренда 1к» — переключатель тоже на аренду
      state.deal = data.understood.deal;
      syncControls();
    }
    // Карточки появляются волной: у каждой своя небольшая задержка
    data.items.forEach((o) => known.set(o.id, o));
    const html = data.items.map((o, i) => {
      const card = itemHTML(o);
      return compactScreen.matches ? card : card.replace('<li class="item', `<li style="--d:${Math.min(i, 4) * 20}ms" class="item`);
    }).join("");
    if (append) $("results").insertAdjacentHTML("beforeend", html);
    else $("results").innerHTML = html || (favMode
      ? `<li class="empty"><span class="empty-logo">${LOGO}</span><b>Пока пусто</b>Нажмите ♡ на объекте, чтобы сохранить его сюда.</li>`
      : `<li class="empty"><span class="empty-logo">${LOGO}</span><b>Ничего не нашлось</b>Попробуйте убрать часть фильтров или изменить запрос.</li>`);
    if (!append && !favMode && !$("results").dataset.firstRenderMs) {
      $("results").dataset.firstRenderMs = String(Math.round(performance.now()));
    }
    $("loadMore").hidden = state.view !== "list" || data.page >= data.pages || !!data.guest_limit;
    // 18.10 (приёмка п. 8): гость долистал 5 страниц — дальше после входа
    const cta = $("guestMore");
    if (cta) cta.hidden = !(data.guest_limit || (!me() && !favMode && data.page >= 5 && data.pages > 5));
  }

  // Фильтр «Избранного» по статусам: сколько объектов в каждом
  function crmChips() {
    const n = (k) => favItems.filter((o) => (k === "none" ? !o.status : o.status === k)).length;
    const chip = (k, label) => `<button type="button" class="chip${favStatus === k ? " on" : ""}" data-crm-filter="${k}">${label} <b>${n(k) || ""}</b></button>`;
    const used = Object.keys(STATUSES).filter((k) => n(k));
    if (!used.length) return "";
    return `<div class="chips crm-chips"><button type="button" class="chip${favStatus ? "" : " on"}" data-crm-filter="">Все</button>
      ${used.map((k) => chip(k, STATUSES[k])).join("")}${n("none") ? chip("none", "Без статуса") : ""}</div>`;
  }

  // ─── карта ──────────────────────────────────────────────────────────────
  // 16.11 (Артём: «при фильтрации всё крутится, карта отдаляется и сбрасывается»): карта сама меняет масштаб ТОЛЬКО
  // 1) при первом показе; 2) когда сменили место поиска (район, ЖК, строка поиска, улица/дом); 3) когда в видимой
  // части не осталось ни одного найденного объекта. Нажатие на метку или район — карточка #mapCard (на телефоне
  // шторка снизу, на компьютере справа сверху); карта при этом не двигается и фильтры сами не меняются.
  const canHover = window.matchMedia ? window.matchMedia("(hover: hover) and (pointer: fine)").matches : true;
  const mapFiles = new Map();
  function loadMapFile(name, script = false) {
    if (!mapFiles.has(name)) {
      const el = document.createElement(script ? "script" : "link");
      const url = `/static/vendor/leaflet/${name}`;
      if (script) el.src = url;
      else { el.rel = "stylesheet"; el.href = url; }
      const loading = new Promise((resolve, reject) => {
        el.onload = resolve;
        el.onerror = () => { el.remove(); mapFiles.delete(name); reject(new Error("Не загрузился " + name)); };
      });
      mapFiles.set(name, loading);
      if (script) document.head.append(el);
      else document.head.insertBefore(el, document.head.querySelector('link[href^="/static/style.css"]'));
    }
    return mapFiles.get(name);
  }

  async function loadLeaflet(withClusters = false) {
    await Promise.all([loadMapFile("leaflet.min.css"), loadMapFile("leaflet.min.js", true)]);
    if (withClusters) {
      await Promise.allSettled([loadMapFile("MarkerCluster.min.css"), loadMapFile("leaflet.markercluster.min.js", true)]);
    }
  }

  let mapSel = "";                    // выбранная метка: "id:123" / "cx:<ЖК>" / "dz:<район>"
  const mapMarkers = new Map();       // ключ метки → маркер (чтобы подсветить выбранную)
  const mapPoints = new Map();        // id → точка карты (id, lat, lon, price, level)
  function ensureMap() {
    if (map || !window.L) return;
    map = L.map("mapBox", { scrollWheelZoom: true, zoomControl: false, attributionControl: false, wheelPxPerZoomLevel: 90 })
      .setView([45.035, 38.975], 11);
    L.control.zoom({ position: "bottomright", zoomInTitle: "Приблизить", zoomOutTitle: "Отдалить" }).addTo(map);
    // Подпись источника карты обязательна по условиям OpenStreetMap — оставляем маленькой, без флага и «Leaflet»
    L.control.attribution({ prefix: false, position: "bottomleft" })
      .addAttribution('© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>')
      .addTo(map);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, className: "map-tiles" }).addTo(map);
    // Группы объектов — круглые значки с числом; чем больше объектов, тем крупнее
    cluster = L.markerClusterGroup ? L.markerClusterGroup({
      showCoverageOnHover: false, maxClusterRadius: 55, spiderfyOnMaxZoom: true, spiderfyDistanceMultiplier: 1.6,
      iconCreateFunction: (c) => {
        const n = c.getAllChildMarkers().reduce((t, m) => t + (m.options.n || 1), 0);   // метка ЖК = её число объектов
        const size = n < 10 ? 40 : n < 50 ? 48 : 58;
        return L.divIcon({ className: "cl-wrap", iconSize: [size, size], html: `<div class="cl"><span>${n}</span></div>` });
      },
    }) : L.layerGroup();
    map.addLayer(cluster);
    districtLabels = L.layerGroup();
    initDistrictLayer();
    map.on("click", () => closeMapCard());   // нажали на пустое место — закрыть карточку, и только
    // размер карты поменялся (повернули телефон, открыли «Ещё фильтры») — дорисовать, не сдвигая
    if (window.ResizeObserver) new ResizeObserver(() => { if (map) map.invalidateSize({ pan: false }); }).observe($("mapBox"));
    else window.addEventListener("resize", () => map && map.invalidateSize({ pan: false }));
    bindMapCard();
  }

  // Слой районов: контуры поверх подложки, под метками. Наведение — название и число объектов (на компьютере),
  // нажатие — карточка района с кнопкой «Показать только этот район» (раньше нажатие сразу меняло фильтр, и любое
  // касание карты на телефоне уводило её к другому району). Включается кнопкой «Районы» на карте (запоминается).
  let districtLayer = null, districtShapes = [], districtCounts = new Map();
  let districtLabels = null;
  // Цвета — hex (Leaflet не понимает CSS-переменные): бирюза 1+1 и шампань
  const DZ_STYLE = { weight: 2, color: "#035352", opacity: .8, fillColor: "#e3cb8f", fillOpacity: .1, lineJoin: "round" };
  const DZ_HOVER = { weight: 3, color: "#035352", opacity: 1, fillColor: "#e3cb8f", fillOpacity: .26 };
  const DZ_ON = { weight: 3.5, color: "#b8892f", opacity: 1, fillColor: "#e3cb8f", fillOpacity: .32 };
  const DZ_HOVER_ON = { ...DZ_ON, fillOpacity: .42 };
  const dzOn = () => { try { return localStorage.getItem("mapDistricts") !== "0"; } catch { return true; } };
  function initDistrictLayer() {
    map.createPane("districts").style.zIndex = 350;
    map.on("zoomend", styleDistricts);
    const Ctl = L.Control.extend({
      onAdd() {
        const b = L.DomUtil.create("button", "dz-toggle");
        b.type = "button";
        b.innerHTML = `${ic("map")}<span>Районы</span>`;
        b.title = "Показать границы районов";
        b.classList.toggle("on", dzOn());
        L.DomEvent.disableClickPropagation(b);
        b.addEventListener("click", () => {
          const on = !dzOn();
          try { localStorage.setItem("mapDistricts", on ? "1" : "0"); } catch { /* */ }
          b.classList.toggle("on", on);
          showDistricts();
        });
        return b;
      },
    });
    new Ctl({ position: "topleft" }).addTo(map);
    showDistricts();
  }
  async function showDistricts() {
    if (!dzOn()) {
      if (districtLayer) districtLayer.remove();
      if (districtLabels) districtLabels.remove();
      if (mapSel.startsWith("dz:")) closeMapCard();
      return;
    }
    if (!districtLayer) {
      let d;
      try { d = await getJSON("/api/districts/map"); } catch { return; }
      districtLayer = L.layerGroup();
      districtShapes = d.districts.map((z) => {
        const shape = L.polygon(z.rings, { pane: "districts", ...DZ_STYLE, className: "dz-shape" });
        if (canHover) {   // на телефоне подсказка «по наведению» всплывала бы от каждого касания — там есть карточка
          shape.bindTooltip(() => {
            const n = districtCounts.get(z.name);
            return `<b>${esc(z.name)}</b><br>${n ? `${num(n)} ${plural(n, "объект", "объекта", "объектов")}` : "пока нет объектов"}`;
          }, { sticky: true, direction: "top", className: "dz-tip", opacity: 1 });
          shape.on("mouseover", () => shape.setStyle(state.districts.includes(z.name) ? DZ_HOVER_ON : DZ_HOVER));
          shape.on("mouseout", () => styleDistricts());
        }
        shape.on("click", (e) => {
          L.DomEvent.stop(e);
          if (mapSel) { closeMapCard(); return; }   // открыта карточка — касание мимо её просто закрывает
          showMapCard(`dz:${z.name}`, districtCardHTML(z.name));
        });
        shape.zoneName = z.name;
        districtLayer.addLayer(shape);
        // название района в его середине — видно при приближении (на всём городе — только у выбранных)
        const label = L.marker(shape.getBounds().getCenter(), { pane: "districts", interactive: false, keyboard: false,
          icon: L.divIcon({ className: "dz-label-wrap", iconSize: null, html: `<span class="dz-label">${esc(z.name)}</span>` }) });
        label.zoneName = z.name;
        districtLabels.addLayer(label);
        return shape;
      });
    }
    districtLayer.addTo(map);
    districtLabels.addTo(map);
    styleDistricts();
  }
  function styleDistricts() {
    for (const sh of districtShapes) sh.setStyle(state.districts.includes(sh.zoneName) ? DZ_ON : DZ_STYLE);
    const zoomed = map && map.getZoom() >= 13;
    if (districtLabels) districtLabels.eachLayer((l) => {
      const el = l.getElement();
      if (el) el.classList.toggle("show", zoomed || state.districts.includes(l.zoneName));
      if (el) el.classList.toggle("on", state.districts.includes(l.zoneName));
    });
  }

  // ─── карточка на карте ──────────────────────────────────────────────────
  // 16.11 (Артём: «карточку на карте сделать удобной, “Подробнее” — заметной, кнопка копирования сливалась»):
  // крупное фото, цена, адрес, номер с понятными кнопками «Копировать / Позвонить / MAX» и большая кнопка
  // «Открыть объект». Нажатие на свободное место карточки — тоже открывает объект.
  const prettyPhone = (p) => { const d = String(p).replace(/\D/g, ""); return d.length === 11 ? `+7 ${d.slice(1, 4)} ${d.slice(4, 7)}-${d.slice(7, 9)}-${d.slice(9)}` : p; };
  function cardPhones(o) {
    if (o.phones && o.phones.length) {
      const p = o.phones[0], m = (o.phones_meta || {})[p] || {};
      const more = o.phones.length - 1;
      return `<div class="mc2-phone">
        <div class="mc2-num"><a href="tel:${esc(p)}">${esc(prettyPhone(p))}</a>${m.confirmed ? `<span class="mc2-ok" title="Агент подтвердил номер">${ic("check")}проверен</span>` : ""}
          <button type="button" class="mc2-copy" data-copy-phone="${esc(prettyPhone(p))}" title="Скопировать номер">${ic("copy")}<span>Копировать</span></button></div>
        <div class="mc2-call${m.no_max ? " one" : ""}"><a class="mc2-btn gold" href="tel:${esc(p)}">${ic("phone")}Позвонить</a>
          ${m.no_max ? "" : `<button type="button" class="mc2-btn line" data-max="${esc(p)}">${ic("chat")}Написать в MAX</button>`}</div>
        ${more > 0 ? `<small class="mc2-more-ph">Ещё ${more} ${plural(more, "номер", "номера", "номеров")} — в карточке объекта</small>` : ""}
      </div>`;
    }
    if (o.phones_limit) return `<div class="mc2-phone locked"><small>На сегодня открыто максимум номеров — завтра лимит обновится.</small></div>`;
    if (o.phones_masked && o.phones_masked.length) {
      return `<div class="mc2-phone locked"><div class="mc2-num"><span>${esc(o.phones_masked[0])}</span></div>
        ${me() ? `<button type="button" class="mc2-btn gold wide" data-pay>Открыть номер — оформить подписку</button>`
          : `<button type="button" class="mc2-btn gold wide" data-login>Войти и открыть номер</button>`}</div>`;
    }
    return "";
  }
  function objCardHTML(p, o) {
    const deal = (o && o.deal) || state.deal;
    const head = o ? (o.complex ? `ЖК ${o.complex}` : (o.district || (o.street ? `ул. ${o.street}` : ""))) : "";
    const photos = (o && o.photos) || [];
    const fav = me() && (me().favorites || []).includes(p.id);
    const ph = photos.length
      ? `<div class="mc2-ph"><img src="${esc(pic(o, 0))}" data-full="${esc(photos[0])}" alt="${esc((o && o.title) || "")}" loading="lazy">${photos.length > 1 ? `<span class="mc2-n">${photos.length} фото</span>` : ""}</div>`
      : o ? `<div class="mc2-ph none" aria-hidden="true">${LOGO}<span>Фото у агента</span></div>` : `<div class="mc2-ph skel"></div>`;
    const addr = o ? address(o) : "";
    const approx = p.level && p.level !== "house";
    const adm = me() && me().is_admin
      ? `<div class="mc2-adm"><button type="button" data-geo-edit="${p.id}">${ic("pin")}Поправить точку</button><button type="button" class="off" data-geo-off="${p.id}">${ic("x-circle")}Убрать с карты</button></div>` : "";
    return `<div class="mc2" data-card-open="${p.id}">
      <div class="mc2-top">${ph}
        <div class="mc2-b">
          ${head ? `<div class="mc2-head">${esc(head)}</div>` : ""}
          <div class="mc2-price">${esc(fmtPrice(o ? o.price : p.price, deal))}</div>
          ${o && o.price_m2 && deal !== "rent" ? `<div class="mc2-m2">${esc(num(o.price_m2))} ₽/м²</div>` : ""}
          ${o ? (o.title ? `<div class="mc2-title">${esc(o.title)}</div>` : "") : `<div class="skel"><i></i><i></i></div>`}
        </div>
        <button type="button" class="fav-btn mc2-fav${fav ? " on" : ""}" data-fav="${p.id}" aria-label="${fav ? "Убрать из избранного" : "В избранное"}">${HEART}</button>
      </div>
      ${addr ? `<div class="mc2-addr">${ic("pin")}<span>${esc(addr)}</span></div>` : ""}
      ${approx ? `<div class="mc-approx">Место примерное — в объявлении нет точного адреса</div>` : ""}
      ${o ? cardPhones(o) : ""}
      <button type="button" class="mc2-open" data-open="${p.id}"><span>Открыть объект</span>${ic("chevron")}</button>
      ${adm}
    </div>`;
  }
  function cxCardHTML(c) {
    return `<div class="mc2 mc2-cx">
      <div class="mc2-head">Жилой комплекс</div>
      <div class="mc2-price">ЖК ${esc(c.complex)}</div>
      <div class="mc2-title">${num(c.n)} ${plural(c.n, "объект", "объекта", "объектов")}${c.price_min ? ` · от ${esc(fmtPrice(c.price_min, state.deal))}` : ""}</div>
      <div class="mc-approx">Точка — центр ЖК: дом в объявлениях не указан</div>
      <button type="button" class="mc2-open" data-cx-list="${esc(c.complex)}"><span>Показать ${c.n > 1 ? "все" : ""} списком</span>${ic("chevron")}</button>
      <button type="button" class="mc2-sec" data-map-zoom="${c.lat},${c.lon}">${ic("plus")}Приблизить сюда</button>
    </div>`;
  }
  function districtCardHTML(name) {
    const n = districtCounts.get(name) || 0;
    const on = state.districts.includes(name);
    return `<div class="mc2 mc2-cx">
      <div class="mc2-head">Район</div>
      <div class="mc2-price">${esc(name)}</div>
      <div class="mc2-title">${n ? `${num(n)} ${plural(n, "объект", "объекта", "объектов")} по вашему поиску` : "По вашему поиску здесь пока нет объектов"}</div>
      <button type="button" class="mc2-open" data-dz-toggle="${esc(name)}"><span>${on ? "Убрать район из поиска" : "Искать только в этом районе"}</span>${ic("chevron")}</button>
      <button type="button" class="mc2-sec" data-dz-zoom="${esc(name)}">${ic("plus")}Приблизить к району</button>
    </div>`;
  }

  function pinIcon(p, sel) {
    return L.divIcon({ className: "pin-wrap", iconSize: null,
      html: `<div class="pin${p.level && p.level !== "house" ? " approx" : ""}${sel ? " sel" : ""}">${esc(fmtShortPrice(p.price, state.deal))}</div>` });
  }
  function cxIcon(c, sel) {
    return L.divIcon({ className: "pin-wrap", iconSize: null,
      html: `<div class="pin cx${sel ? " sel" : ""}">${esc(c.complex.length > 22 ? c.complex.slice(0, 21) + "…" : c.complex)} · ${num(c.n)}</div>` });
  }
  function markSelected(key, on) {
    const mk = mapMarkers.get(key);
    if (mk && mk.selIcon) mk.setIcon(mk.selIcon(on));
    if (mk && on) mk.setZIndexOffset(1000); else if (mk) mk.setZIndexOffset(0);
  }
  function showMapCard(key, html) {
    if (mapSel && mapSel !== key) markSelected(mapSel, false);
    mapSel = key;
    markSelected(key, true);
    const box = $("mapCard");
    box.innerHTML = `<span class="mcard-grab" aria-hidden="true"></span>
      <button type="button" class="mcard-x" data-mc-close aria-label="Закрыть">${ic("x")}</button>${html}`;
    box.scrollTop = 0;
    if (box.hidden) {
      box.hidden = false;
      box.classList.remove("in"); void box.offsetWidth; box.classList.add("in");
    }
    document.body.classList.add("mc-open");
  }
  function closeMapCard() {
    if (!mapSel) return;
    markSelected(mapSel, false);
    mapSel = "";
    const box = $("mapCard");
    box.hidden = true;
    box.innerHTML = "";
    document.body.classList.remove("mc-open");
  }
  // Выбранная метка оказалась под карточкой — сдвигаем карту ровно настолько, чтобы её было видно (масштаб не меняем)
  function revealUnderCard(ll) {
    const box = $("mapCard");
    if (!map || box.hidden) return;
    const mr = $("mapBox").getBoundingClientRect(), cr = box.getBoundingClientRect();
    const pt = map.latLngToContainerPoint(ll);
    const card = { l: cr.left - mr.left - 24, r: cr.right - mr.left + 24, t: cr.top - mr.top - 56, b: cr.bottom - mr.top + 16 };
    if (pt.x < card.l || pt.x > card.r || pt.y < card.t || pt.y > card.b) return;
    const bottomSheet = cr.width > mr.width * 0.7;   // телефон: карточка снизу — метку поднимаем над ней
    const dx = bottomSheet ? 0 : pt.x - Math.max(60, card.l / 2);
    const dy = bottomSheet ? pt.y - Math.max(70, card.t / 2) : 0;
    if (dx || dy) map.panBy([dx, dy], { animate: true, duration: .35 });
  }
  // Объект: карточка сразу (цена с метки), остальное — из /api/listings/{id} (или уже загруженное списком)
  async function openPointCard(p) {
    const key = `id:${p.id}`;
    const cached = known.get(p.id);
    const full = cached && cached._full ? cached : null;
    showMapCard(key, objCardHTML(p, full));
    revealUnderCard([p.lat, p.lon]);
    if (full) return;
    const r = await call(`/api/listings/${p.id}`);
    if (mapSel !== key) return;   // пока грузили, выбрали другую метку
    if (!r.ok) { showMapCard(key, objCardHTML(p, { id: p.id, price: p.price, deal: state.deal })); return; }
    r.data._full = true;
    known.set(r.data.id, r.data);
    showMapCard(key, objCardHTML(p, r.data));
    revealUnderCard([p.lat, p.lon]);   // карточка выросла (фото, номер) — проверим ещё раз
  }
  function bindMapCard() {
    const box = $("mapCard");
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button, a");
      if (b && b.hasAttribute("data-mc-close")) { closeMapCard(); return; }
      if (b && b.dataset.open) { openDetail(Number(b.dataset.open)); return; }
      if (b && b.dataset.cxList) {   // метка ЖК → этот ЖК в фильтр и список
        if (!state.complexes.includes(b.dataset.cxList)) state.complexes.push(b.dataset.cxList);
        closeMapCard();
        state.view = "list";
        syncControls();
        refresh();
        return;
      }
      if (b && b.dataset.mapZoom) {
        const [la, lo] = b.dataset.mapZoom.split(",").map(Number);
        closeMapCard();
        map.setView([la, lo], Math.max(map.getZoom() + 2, 16), { animate: true });
        return;
      }
      if (b && b.dataset.dzToggle) {
        const name = b.dataset.dzToggle, had = state.districts.includes(name);
        toggle(state.districts, name);
        closeMapCard();
        toast(had ? `Район «${name}» убран из поиска` : `Ищем в районе «${name}»`);
        syncControls();
        refresh();
        return;
      }
      if (b && b.dataset.dzZoom) {
        const sh = districtShapes.find((s) => s.zoneName === b.dataset.dzZoom);
        closeMapCard();
        if (sh) map.fitBounds(sh.getBounds(), { padding: [24, 24], maxZoom: 15, animate: true });
        return;
      }
      if (b) return;   // номер, MAX, копирование, вход, избранное — у них свои обработчики
      const card = e.target.closest("[data-card-open]");
      if (card && !window.getSelection().toString()) openDetail(Number(card.dataset.cardOpen));
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && mapSel && !document.querySelector("dialog[open]")) closeMapCard();
    });
    // телефон: карточку можно смахнуть вниз
    let y0 = null, dy = 0;
    box.addEventListener("touchstart", (e) => {
      if (box.scrollTop > 0 || e.touches.length > 1) { y0 = null; return; }
      y0 = e.touches[0].clientY; dy = 0;
    }, { passive: true });
    box.addEventListener("touchmove", (e) => {
      if (y0 == null) return;
      dy = e.touches[0].clientY - y0;
      if (dy > 0) { box.style.transform = `translateY(${dy}px)`; box.style.transition = "none"; }
    }, { passive: true });
    box.addEventListener("touchend", () => {
      if (y0 == null) return;
      box.style.transition = ""; box.style.transform = "";
      if (dy > 70) closeMapCard();
      y0 = null;
    });
  }

  // 18.10 (приёмка п. 8): гостю сервер отдаёт карту по видимой области — на общем виде кружки «N объектов»,
  // приблизил — метки с ценами; сдвинул/приблизил карту — подгружаем эту область
  let mapFitted = false, guestMoveT = 0, guestMoveBound = false, mapPlaceKey = null;
  // «Место поиска»: сменилось — карта перелетает к найденному; остальные фильтры (комнаты, цена…) вид не трогают
  const placeKey = () => JSON.stringify([state.districts, state.complexes, state.q, state.street, state.house, state.deal]);
  // mode: "auto" — решить самой (см. выше), "fit" — показать всё найденное, "keep" — не двигать карту
  async function loadMap(mode = "auto") {
    const seq = reqSeq;
    if (!map) {
      try { await loadLeaflet(true); }
      catch {
        if (seq !== reqSeq || state.view !== "map") return;
        $("mapNote").textContent = "Карта не загрузилась. Откройте её ещё раз.";
        $("mapNote").hidden = false;
        return;
      }
      if (seq !== reqSeq || state.view !== "map") return;
    }
    ensureMap();
    if (!map) return;
    const guest = !me();
    let q = apiParams();
    if (guest && mode === "keep" && mapFitted) {
      const b = map.getBounds();
      q += `&bbox=${[b.getSouth(), b.getWest(), b.getNorth(), b.getEast()].map((x) => x.toFixed(4)).join(",")}`;
    }
    if (guest && !guestMoveBound) {
      guestMoveBound = true;
      map.on("moveend", () => { if (!me() && mapFitted && state.view === "map") { clearTimeout(guestMoveT); guestMoveT = setTimeout(() => loadMap("keep"), 350); } });
    }
    let res;
    try { res = await readLatest("map", `/api/map?${q}`); } catch { return; }
    if (seq !== reqSeq || state.view !== "map") return;
    const pts = res.points;
    const cxs = res.complexes || [];
    const agg = res.agg || [];
    // Сколько найденных объектов на карте — чтобы было видно, что ничего не потерялось
    const onMap = pts.length + cxs.reduce((s, c) => s + c.n, 0) + agg.reduce((s, c) => s + c.n, 0);
    const off = res.total - onMap;
    const vague = res.approx_hidden ? ` ${num(res.approx_hidden)} — адрес уточняется.` : "";
    // коротко — на телефоне видна только первая часть (.mn-more прячется)
    $("mapNote").innerHTML = off > 0
      ? `На карте ${num(onMap)} из ${num(res.total)}<span class="mn-more">.${esc(vague)} Остальные — в списке</span>`
      : `На карте все ${num(res.total)} ${plural(res.total, "объект", "объекта", "объектов")}`;
    if (agg.length && res.guest) $("mapNote").innerHTML += " · приблизьте, чтобы увидеть цены";
    $("mapNote").hidden = !res.total;
    cluster.clearLayers();
    mapMarkers.clear();
    mapPoints.clear();
    styleDistricts();
    const markers = pts.map((p) => {
      const key = `id:${p.id}`;
      const mk = L.marker([p.lat, p.lon], { icon: pinIcon(p, mapSel === key), riseOnHover: true, keyboard: true, title: fmtPrice(p.price, state.deal) });
      mk.selIcon = (on) => pinIcon(p, on);
      mk.on("click", () => openPointCard(p));
      mapMarkers.set(key, mk);
      mapPoints.set(p.id, p);
      return mk;
    });
    // ЖК без точного дома — одна метка ЖК с числом объектов (а не гора меток в одной точке)
    cxs.forEach((c) => {
      const key = `cx:${c.complex}`;
      const mk = L.marker([c.lat, c.lon], { icon: cxIcon(c, mapSel === key), riseOnHover: true, n: c.n });
      mk.selIcon = (on) => cxIcon(c, on);
      mk.on("click", () => { showMapCard(key, cxCardHTML(c)); revealUnderCard([c.lat, c.lon]); });
      mapMarkers.set(key, mk);
      markers.push(mk);
    });
    agg.forEach((c) => {   // гость, общий вид: кружок с числом объектов; нажатие — приблизить сюда
      const icon = L.divIcon({ className: "pin-wrap", iconSize: null, html: `<div class="pin agg">${num(c.n)}</div>` });
      markers.push(L.marker([c.lat, c.lon], { icon, n: c.n }).on("click", () => map.setView([c.lat, c.lon], Math.min(17, map.getZoom() + 2), { animate: true })));
    });
    if (cluster.addLayers) cluster.addLayers(markers); else markers.forEach((m) => cluster.addLayer(m));
    // выбранный объект пропал из поиска — карточку закрываем; остался — подсветка уже стоит
    if (mapSel.startsWith("id:") && !mapMarkers.has(mapSel)) closeMapCard();
    else if (mapSel.startsWith("cx:") && !mapMarkers.has(mapSel)) closeMapCard();
    else if (mapSel.startsWith("dz:")) showMapCard(mapSel, districtCardHTML(mapSel.slice(3)));
    if (mode === "keep" && mapFitted) return;
    const all = pts.map((p) => [p.lat, p.lon]).concat(cxs.map((c) => [c.lat, c.lon]), agg.map((c) => [c.lat, c.lon]));
    const chosen = districtShapes.filter((sh) => state.districts.includes(sh.zoneName));
    const pk = placeKey();
    const view = map.getBounds();
    const visible = all.some((ll) => view.contains(ll));
    const needFit = mode === "fit" || !mapFitted || pk !== mapPlaceKey || !visible;
    mapPlaceKey = pk;
    if (!needFit) return;
    const first = !mapFitted;
    mapFitted = true;
    const opts = { padding: [28, 28], maxZoom: 15, animate: !first, duration: .45 };
    if (all.length) map.fitBounds(coreBounds(all), opts);
    else if (chosen.length) map.fitBounds(chosen.reduce((b, sh) => b.extend(sh.getBounds()), L.latLngBounds([])), opts);   // объектов нет — к району
  }

  function applyView() {
    const isMap = state.view === "map";
    const was = document.body.classList.contains("map-mode");
    $("mapWrap").hidden = !isMap;
    if (!isMap) {
      cancelRead("map");
      $("mapNote").hidden = true;
      closeMapCard();
    }
    $("results").hidden = isMap;
    if (isMap) $("loadMore").hidden = true;
    // акт 14.10 / 16.11: карта — отдельный экран: на компьютере фильтры слева, карта справа на всю высоту;
    // на телефоне карта занимает всё место под строкой поиска, страница не прокручивается
    document.body.classList.toggle("map-mode", isMap);
    document.documentElement.classList.toggle("map-mode", isMap);
    if (isMap) measureNav();
    if (isMap !== was) {
      window.scrollTo(0, 0);
      if (map) requestAnimationFrame(() => map.invalidateSize({ pan: false }));
    }
    updateViewFab();
  }
  function switchView(v) {
    if (favMode) setFavMode(false);
    if (state.view === v) return;
    const go = () => {
      state.view = v;
      syncControls();
      writeUrl();
      applyView();
      setTab(v);
      if (v === "map") loadMap(); else loadList();
    };
    if (document.startViewTransition && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) document.startViewTransition(go);
    else go();
  }
  // высота шапки (на планшете она над картой) — чтобы панель фильтров и карта встали ровно под ней
  function measureNav() {
    const nav = document.querySelector("body > .nav");
    if (nav && nav.offsetHeight) document.body.style.setProperty("--map-navh", `${nav.offsetHeight}px`);
  }
  window.addEventListener("resize", () => { if (state.view === "map") measureNav(); });
  function updateViewFab() {
    const b = $("viewFab");
    if (!b) return;
    const isMap = state.view === "map";
    b.classList.toggle("is-map", isMap);
    b.hidden = favMode || EMBED;
    b.querySelector("span").textContent = isMap ? "Показать списком" : "Показать на карте";
    b.setAttribute("aria-label", isMap ? "Показать списком" : "Показать на карте");
  }
  // Масштаб карты — по основной массе точек: одна далёкая точка (Тимашевск, Выселки) не уводит карту за город
  function coreBounds(ll) {
    if (ll.length < 20) return L.latLngBounds(ll);
    const med = (a) => a.slice().sort((x, y) => x - y)[a.length >> 1];
    const c = [med(ll.map((p) => p[0])), med(ll.map((p) => p[1]))];
    const near = ll.map((p) => [Math.hypot(p[0] - c[0], (p[1] - c[1]) * 0.7), p]).sort((a, b) => a[0] - b[0]);
    return L.latLngBounds(near.slice(0, Math.ceil(near.length * 0.95)).map((x) => x[1]));
  }

  // ─── всё вместе ─────────────────────────────────────────────────────────
  let timer = 0;
  function refresh(delay = 0) {
    if (activeSaved && !applyingSaved()) { activeSaved = 0; setHits(0); renderSaved(); }
    clearTimeout(timer);
    timer = setTimeout(() => {
      writeUrl();
      applyView();
      loadList();
      loadFacets();
      if (state.view === "map") loadMap();
    }, delay);
  }

  // ─── карточка объекта ───────────────────────────────────────────────────
  function fact(label, value) {
    return value == null || value === "" ? "" : `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
  }
  const MATCH = { new: "первое сообщение", repost: "репост", "same-object": "тот же объект" };

  const detailIcon = (name) => `<span class="dv-acc-ic">${ic(name)}</span>`;
  const detailSectionLabel = (icon, title, hint) => `${detailIcon(icon)}<span class="dv-acc-label">
      <span class="dv-acc-t">${title}</span>${hint ? `<span class="dv-acc-h">${hint}</span>` : ""}</span>`;

  // Раскрывающаяся строка окна объекта
  const acc = (icon, title, hint, body, opts = {}) => body ? `<details class="dv-acc${opts.cls ? " " + opts.cls : ""}"${opts.open ? " open" : ""}>
      <summary>${detailSectionLabel(icon, title, hint)}<span class="dv-acc-arrow" aria-hidden="true">${ic("chevron")}</span></summary>
      <div class="dv-acc-b">${body}</div></details>` : "";

  // Журнал работы по объекту: заметка / звонок / показ — для клиента или подборки (видно и у клиента, и в подборке)
  const WK = { note: ["note", "Заметка"], call: ["phone", "Звонок"], show: ["home", "Показ"], meet: ["users", "Встреча"] };
  function journalHTML(o) {
    const work = o.work || [], ctx = o.work_ctx || { clients: [], picks: [] };
    const when = (ts) => new Date(ts * 1000).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    const opts = [`<option value="">Без привязки</option>`]
      .concat(ctx.clients.map((c) => `<option value="c:${c.id}">Клиент · ${esc(c.name)}${c.has ? " ✓" : ""}</option>`))
      .concat(ctx.picks.map((p) => `<option value="p:${p.id}">Подборка · ${esc(p.title)}${p.has ? " ✓" : ""}</option>`)).join("");
    return `<div class="dv-wk-head"><h3>Журнал</h3>
      <button type="button" class="wk-open" data-wk-open="${o.id}" aria-label="Новая запись" aria-controls="dv-wk-${o.id}">${ic("plus")}Запись</button></div>
      <form class="wk-add" id="dv-wk-${o.id}" data-wk-add="${o.id}" autocomplete="off" hidden>
        <div class="wk-kinds" role="radiogroup" aria-label="Что было">${Object.entries(WK).map(([k, [icon, t]], i) =>
          `<button type="button" role="radio" aria-checked="${i ? "false" : "true"}" class="${i ? "" : "on"}" data-wk-kind="${k}">${ic(icon)}${t}</button>`).join("")}</div>
        <textarea name="text" rows="2" maxlength="2000" placeholder="Что было: созвонились, показали, торг, ответ клиента…"></textarea>
        <div class="wk-row"><select name="to" aria-label="Для кого">${opts}</select></div>
        <div class="wk-acts"><button type="button" class="chip" data-wk-cancel>Отмена</button><button type="submit" class="pill">Записать</button></div>
        ${ctx.clients.length || ctx.picks.length ? "" : `<p class="note">Создайте клиента в «Клиентах» или подборку — заметки можно будет привязать к ним.</p>`}
      </form>
      ${work.length ? "" : `<p class="wk-empty">Записей пока нет.</p>`}
      <ul class="wk-list">${work.map((w) => `<li class="k-${esc(w.kind)}"><span class="wk-ic">${ic((WK[w.kind] || WK.note)[0])}</span>
        <div><p class="wk-h"><b>${(WK[w.kind] || WK.note)[1]}</b><time>${esc(when(w.ts))}</time>
          ${w.client_name ? `<a class="wk-tag" href="/clients?id=${w.client_id}" target="_top">${ic("user")}${esc(w.client_name)}</a>` : ""}
          ${w.pick_title ? `<a class="wk-tag" href="/picks?open=${w.collection_id}" target="_top">${ic("folder")}${esc(w.pick_title)}</a>` : ""}</p>
          ${w.text ? `<p class="wk-t">${esc(w.text)}</p>` : ""}</div>
        <button type="button" class="wk-del" data-wk-del="${w.id}" data-id="${o.id}" aria-label="Удалить запись">${ic("x")}</button></li>`).join("")}</ul>`;
  }

  function detailClientsHTML(o, fit, pairs) {
    const suggestions = fit.map((c) => {
      const initials = c.name.trim().split(/\s+/).slice(0, 2).map((word) => word[0]).join("").toLocaleUpperCase("ru-RU");
      return `<div class="pr-it fit">
        <p class="dv-fit-caption">По пожеланиям клиента</p>
        <a class="dv-fit-person" href="/clients?id=${c.id}" target="_top">
          <span class="dv-fit-avatar" aria-hidden="true">${initials ? esc(initials) : ic("user")}</span>
          <span><b>${esc(c.name)}</b><small data-fit-state>Ещё не отправлено</small></span></a>
        <small class="pr-st">${esc(c.stage_label)}</small>
        <button type="button" class="pill light pr-add" data-fit-add="${c.id}" data-fit-for="${o.id}">${ic("plus")}В подборку</button>
      </div>`;
    }).join("");
    const sent = pairs.map((p) => `<div class="pr-it"><a href="/clients?id=${p.id}" target="_top">${ic("user")}${esc(p.name)}</a>
      ${p.reaction ? `<span class="pr-re">ответ: ${esc({ like: "нравится", no: "не подходит", want_show: "хочет посмотреть", question: "вопрос" }[p.reaction] || "")}</span>` : ""}
      <select data-pair-set="${p.id}:${o.id}" aria-label="Статус для ${esc(p.name)}">${Object.entries(PAIR_L).map(([k, v]) =>
        `<option value="${k}"${p.status === k ? " selected" : ""}>${v[0].toUpperCase() + v.slice(1)}</option>`).join("")}</select></div>`).join("");
    return `<div class="dv-clients-layout">
      <div class="dv-client-stack">
        ${suggestions ? `<div class="pr-list dv-fit-list">${suggestions}</div>` : ""}
        ${sent ? `<h3>У клиентов</h3><div class="pr-list">${sent}</div>` : ""}
        ${sent || suggestions ? "" : '<p class="wk-empty">Объект ещё не отправлен ни одному клиенту.</p>'}
        <button type="button" class="wk-open dv-send" data-client-open="${o.id}">${ic("share")}Отправить клиенту</button>
      </div>
      <div class="dv-client-work">
        <div class="wk" data-wk="${o.id}">${journalHTML(o)}</div>
        <div class="dv-client-note">
          <label for="dv-note-${o.id}">Личная заметка <small>Только вы</small></label>
          <textarea id="dv-note-${o.id}" class="d-note-text wk-note" data-note="${o.id}" rows="2" maxlength="2000" placeholder="Например, торг 100 тыс. ₽, собственник один">${esc(o.note || "")}</textarea>
          <span class="note d-note-saved" role="status" hidden>Сохранено</span>
        </div>
      </div>
    </div>`;
  }

  function detailHTML(o) {
    const objectNumber = o.property_id ? `Объект №${o.property_id}` : `Объявление №${o.id}`;
    const rooms = o.rooms == null ? null : o.rooms === 0 ? "студия" : o.rooms >= 5 ? "5+" : String(o.rooms);
    const floor = o.floor ? (o.floors ? `${o.floor} из ${o.floors}` : String(o.floor)) : (o.floors ? `этажей: ${o.floors}` : null);
    const facts = [
      ["Комнат", rooms], ["Площадь", o.area ? `${num(o.area, 1)} м²` : null], ["Участок", o.land ? `${num(o.land, 1)} сот.` : null],
      ["Этаж", floor], ["Тип", (meta.types || {})[o.type] || null], ["Район", o.district], ["ЖК", o.complex],
      ["Посёлок", o.settlement && o.settlement !== o.district ? o.settlement : null], ["Адрес", o.street ? `ул. ${o.street}${o.house ? ", " + o.house : ""}` : null],
    ].filter(([, v]) => v != null && v !== "").map(([k, v]) => `<div${String(v).length > 13 ? ' class="wide"' : ""}><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("");
    const photos = o.photos || [];
    const galleryPhotos = o.loading ? photos.slice(0, 1) : photos;
    const gallery = galleryPhotos.length
      ? `<div class="dv-gal-wrap"><div class="dv-gal${photos.length === 1 ? " one" : ""}" data-lb="obj">${galleryPhotos.map((u, i) => `<a href="${esc(u)}" aria-label="Открыть фото ${i + 1}"><img src="${esc(compactScreen.matches || (o.loading && !o.initialPreview) ? pic(o, i) : u)}" data-full="${esc(u)}" alt="${esc(o.title)} — фото ${i + 1}" decoding="async" ${i ? 'loading="lazy"' : 'fetchpriority="high"'}></a>`).join("")}</div>
        ${galleryPhotos.length > 1 ? `<button type="button" class="ph-nav prev" data-gal-step="-1" aria-label="Назад">${ic("chevron-left")}</button>
          <button type="button" class="ph-nav next" data-gal-step="1" aria-label="Вперёд">${ic("chevron")}</button>` : ""}</div>`
      : "";
    const m = o.market;
    const marketTag = m && m.diff <= -3 ? `<span class="dv-tag good">−${-m.diff}% к рынку</span>` : m && m.diff >= 3 ? `<span class="dv-tag high">+${m.diff}% к рынку</span>` : "";
    const days = o.first_seen && !o.catalog_migrated ? daysOnSale(o) : null;
    const u = me();
    const toolsAccess = o.tools_access ?? !!u?.access;
    const admin = u && u.is_admin;
    const st = o.status || myStatus(o.id);
    const inCmp = cmp.includes(o.id);
    const actions = [
      toolsAccess ? `<a class="dv-act dv-show" href="/planner?add=show&listing=${o.id}" aria-label="Запланировать показ">
        ${detailIcon("calendar")}<span class="dv-show-arrow" aria-hidden="true">↗</span>
        <span class="dv-show-copy"><b>Показ</b><small>В планер</small></span></a>` : "",
      `<button type="button" class="dv-act${inCmp ? " on" : ""}" data-cmp="${o.id}" aria-pressed="${inCmp}">${detailIcon("scale")}<span>Сравнить</span></button>`,
      `<button type="button" class="dv-act" data-share="${o.id}" aria-label="Поделиться">${detailIcon("share")}<span class="dv-share-label">Поделиться</span><span class="dv-share-short" aria-hidden="true">Ссылка</span></button>`,
      !u || toolsAccess ? `<button type="button" class="dv-act" data-watch-open="${o.id}">${detailIcon("bell")}<span>Следить</span></button>` : "",
      u ? `<button type="button" class="dv-act" data-hide-open="${o.id}">${detailIcon("eye")}<span>Скрыть</span></button>` : "",
    ].join("");

    // раскрывающиеся строки
    const chart = priceChartHTML(o, true);
    const priceBody = (days != null ? `<p class="dv-line">⏳ ${days < 1 ? "<b>Новое на 1+1</b> — появилось сегодня" : `На 1+1 — <b>${esc(daysText(days))}</b>`}
          <small>считаем с первой публикации объявления на 1+1</small></p>` : "")
      + (m ? `<p class="dv-line"><b>${marketLabel(m.diff)}</b>
          <small>медиана цены м² — ${esc(num(m.median))} ₽ · ${esc(m.base)}, ${m.n} ${plural(m.n, "объект", "объекта", "объектов")}</small></p>` : "")
      + chart;
    const priceHint = m ? `<span${m.diff <= -3 ? ' class="dv-acc-market"' : ""}>${marketLabel(m.diff)}</span>`
      : [days != null ? `${days < 1 ? "новое" : days + " дн."}` : "", chart ? "график" : ""].filter(Boolean).join(" · ");
    const pairs = o.pairs || [];
    const fit = o.fit_clients || [];
    const clientHint = fit.length ? `<span class="dv-fit-count" data-fit-count>Подходит ${fit.length}</span>`
      : pairs.length ? `У клиентов: ${pairs.length}` : "Журнал и заметки";
    const notesBody = toolsAccess && !o.loading ? detailClientsHTML(o, fit, pairs) : "";
    const when = (ts) => new Date(ts * 1000).toLocaleString("ru-RU", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    const plans = (o.plans || []);
    const plansBody = plans.length ? `<ul class="dv-list">${plans.map((p) => `<li><a href="/planner?event=${p.id}">${PLAN_KINDS[p.kind] || ""} · ${esc(when(p.ts))}</a>${p.done ? " ✓" : ""}
      <small>${esc(p.title)}</small></li>`).join("")}</ul>` : "";
    const H = o.history || [];
    const hist = H.map((h, i) => {
      const who = meta.access ? [h.chat, h.sender].filter(Boolean).join(" · ") : "";
      const prev = i ? H[i - 1].price : null;
      const moved = prev && h.price && prev !== h.price;
      const tag = i === 0 ? `<em class="hs-tag first">Впервые заметили</em>` : i === H.length - 1 ? `<em class="hs-tag last">Последнее сообщение</em>` : "";
      const gap = i === 1 && (o.history_total || 0) > H.length ? `<li class="hs-gap">… ещё ${o.history_total - H.length} ${plural(o.history_total - H.length, "сообщение", "сообщения", "сообщений")} между ними</li>` : "";
      return `${gap}<li class="${i === 0 ? "hs-first" : i === H.length - 1 ? "hs-last" : ""}">${tag}<span>${esc(fmtDate(h.ts))}${h.price ? ` — <b class="${moved ? (h.price < prev ? "down" : "up") : ""}">${esc(fmtPrice(h.price, o.deal))}</b>` : ""}</span>
        <small>${esc(who || MATCH[h.match] || "")}</small></li>`;
    }).join("");
    const chats = (o.seen_count > 1 ? `Присылали ${o.seen_count} ${plural(o.seen_count, "раз", "раза", "раз")}` : "")
      + (o.chats > 1 ? ` в ${o.chats} ${plural(o.chats, "чат", "чата", "чатов")}` : "");
    const histBody = (hist ? `<ul class="dv-list dv-hist">${hist}</ul>` : "")
      + (meta.access && o.fragment ? `<p class="dv-sub-h">Исходное сообщение</p><pre class="d-source">${esc(o.fragment)}</pre>` : "");
    const geoNote = o.geo_status === "manual" ? "точка поставлена вручную" : o.geo_status === "learned" ? "точка из ваших прошлых правок"
      : o.geo_status === "feed" ? "точка из фида СТРЕЛ" : o.lat ? "точка найдена по адресу" : "точки нет";
    // 02.11 (Артём: «стилизуй и сделай удобнее раскрывающийся список админу»): разделы с подписями — жалобы, исправить, фото,
    // история правок (загружается сама при открытии), удалить; у каждого действия — что именно оно сделает
    const admTile = (attrs, icon, title, sub, cls = "") => `<button type="button" class="adm-t ${cls}" ${attrs}><i>${ic(icon)}</i><span><b>${title}</b><small>${sub}</small></span></button>`;
    const cms = o.complaints || [];
    const cmNew = cms.filter((c) => c.status === "new");
    const adminPhotos = admin && photos.length ? `<section class="adm-s"><p class="adm-sh">Фото <small>убрать лишнее — не вернётся из фида и чатов</small></p>
      <div class="adm-ph">${photos.map((u) => `<span><img src="${esc(u)}" alt="" loading="lazy">
        <button type="button" data-photo-del="${esc(u)}" data-id="${o.id}" aria-label="Удалить фото" title="Удалить фото">${ic("trash")}</button></span>`).join("")}</div></section>` : "";
    const adminCms = cms.length ? `<section class="adm-s adm-cms"><p class="adm-sh">Жалобы на объект <small>${cmNew.length ? `новых: ${cmNew.length} — объект на сайте, пока вы не решите` : "все разобраны"}</small></p>
      ${cms.map((c) => cmItemHTML(c, o.id)).join("")}</section>` : "";
    const merge = o.admin_last_merge;
    const canDetach = o.offer_group?.offers.length > 1;
    const adminSeparate = admin && !o.loading && (canDetach || merge)
      ? `<section class="adm-s"><p class="adm-sh">Разъединить карточки</p><div class="adm-grid">
        ${canDetach ? admTile(`data-card-separate="detach_offer" data-id="${o.id}"`, "swap",
          "Отделить это предложение", `Объявление № ${o.id} станет отдельной карточкой`) : ""}
        ${merge ? admTile(`data-card-separate="undo_merge" data-id="${o.id}" data-pair="${merge.id}"`, "history",
          `Вернуть карточку № ${merge.listing_id}`, `Отменить последнее слияние · ${esc(fmtPrice(merge.price, merge.deal))}`) : ""}
      </div></section>` : "";
    const adminBody = admin ? `<div class="adm-box">${adminCms}
      <section class="adm-s"><p class="adm-sh">Исправить</p><div class="adm-grid">
        ${admTile(`data-place-edit="${o.id}"`, "edit", `Все характеристики${o.admin_fixed ? " ✓" : ""}`, "тип, цена, площадь, этаж, адрес, ЖК, район, ремонт")}
        ${admTile(`data-geo-edit="${o.id}"`, "pin", "Точка на карте", esc(geoNote))}
        ${o.lat != null ? admTile(`data-geo-off="${o.id}"`, "x-circle", "Убрать с карты", "метки не будет, сервис сам её не вернёт")
          : o.geo_status === "manual" ? admTile(`data-geo-on="${o.id}"`, "map", "Вернуть на карту", "сервис снова найдёт точку по адресу") : ""}
        ${admTile(`data-admin-act="deal" data-deal="${o.deal === "rent" ? "sale" : "rent"}" data-id="${o.id}"`, "swap", o.deal === "rent" ? "Перенести в продажу" : "Перенести в аренду", "сервис запомнит для этого текста")}
      </div></section>
      ${adminSeparate}
      ${adminPhotos}
      <section class="adm-s"><p class="adm-sh">История правок <small>что, кем и когда — неверное можно откатить</small></p>
        <div class="dv-ed-list" id="dvEd${o.id}" data-hist-auto="${o.id}"><p class="note">Загружаем…</p></div></section>
      <section class="adm-s"><p class="adm-sh">Удалить</p><div class="adm-grid">
        ${admTile(`data-admin-act="delete" data-id="${o.id}"`, "trash", "Удалить навсегда", "тот же текст и объект больше не появятся", "danger")}
        ${(o.phones || []).map((p) => admTile(`data-ban-phone="${esc(p)}"`, "ban", `Всё от ${esc(p)}`, "все объекты номера, новые не принимать", "danger")).join("")}
      </div></section>
      ${chats ? `<p class="adm-foot">${esc(chats)}</p>` : ""}</div>` : "";

    // снят / продан: честно сверху, фото серые, вместо действий — «Похожие объекты» (17.10)
    const gone = o.is_active === 0 || o.is_active === false;
    const similarQ = new URLSearchParams({ deal: o.deal || "sale", ...(o.rooms != null ? { rooms: o.rooms } : {}),
      ...(o.complex ? { complex: o.complex } : o.district ? { district: o.district } : {}) }).toString();
    // 24.10 (Артём, образец «Постер + бенто»): фото → ЖК → крупная цена → плитки → описание целиком → контакт → действия →
    // раскрывающиеся плитки; внизу закреплены «Клиенту» и «Позвонить»
    const bigPrice = (() => {
      if (o.price_doubt) return `<b class="dv-big">Цена уточняется</b>`;
      if (o.price == null) return `<b class="dv-big sm">Цена не указана</b>`;
      const [v, unit] = o.deal === "rent" ? [num(o.price / 1000, 1), "тыс. ₽/мес"]
        : o.price >= 1e6 ? [num(o.price / 1e6, 2), "млн ₽"] : [num(o.price / 1000), "тыс. ₽"];
      return `<b class="dv-big">${esc(v)}</b><span class="dv-unit"><b>${unit}</b>${o.price_m2 && o.deal !== "rent" ? `<small>${esc(num(o.price_m2))} ₽/м²</small>` : ""}</span>`;
    })();
    const tile = (label, value, cls = "", href = "") => value == null || value === "" ? "" : href
      ? `<a class="dv-tile ${cls}" href="${esc(href)}" target="_blank" rel="noopener"><small>${esc(label)}</small><b>${esc(value)}<i>↗</i></b></a>`
      : `<div class="dv-tile ${cls}"><small>${esc(label)}</small><b>${esc(value)}</b></div>`;
    const short = o.street ? `${o.street}${o.house ? ", " + o.house : ""}` : o.complex ? `ЖК ${o.complex}` : o.district || o.settlement || "";
    const drop = o.prev_price && o.price && o.prev_price > o.price && o.price_changed_at > (Date.now() / 1000 - 30 * 86400) ? o.prev_price - o.price : 0;
    const tiles = [
      o.type === "land" ? tile("Участок", o.land ? `${num(o.land, 1)} сот.` : null)
        : tile(o.type === "commercial" ? "Тип" : "Комнаты", o.type === "commercial" ? "Коммерция" : rooms),
      tile("Площадь", o.area ? `${num(o.area, 1)} м²` : null),
      o.type === "land" ? tile("Тип", (meta.types || {})[o.type]) : tile("Этаж", o.floor ? (o.floors ? `${o.floor}/${o.floors}` : String(o.floor)) : null),
      o.type === "house" && o.land ? tile("Участок", `${num(o.land, 1)} сот.`) : "",
      m ? tile("К рынку", m.diff <= -3 ? `−${-m.diff}%` : m.diff >= 3 ? `+${m.diff}%` : "по рынку", m.diff <= -3 ? "good" : m.diff >= 3 ? "high" : "") : "",
      drop ? tile("Цена", `↓ ${fmtShortPrice(drop, o.deal)}`, "down") : days != null ? tile("На 1+1", days < 1 ? "сегодня" : daysText(days)) : "",
      short ? tile("На карте", short, "place", `https://yandex.ru/maps/35/krasnodar/?text=${encodeURIComponent(yaQuery(o))}`) : "",
    ].filter(Boolean).join("");
    const firstPhone = (o.phones || [])[0];
    const callBtn = firstPhone ? `<a class="dv-bar-b call" href="tel:${esc(firstPhone)}">${ic("phone")}Позвонить</a>`
      : o.phones_masked && o.phones_masked.length ? (u ? `<button type="button" class="dv-bar-b call" data-pay>${ic("phone")}Позвонить</button>`
        : `<button type="button" class="dv-bar-b call" data-login>${ic("phone")}Позвонить</button>`) : "";
    const bar = gone || o.loading ? "" : (toolsAccess || callBtn) ? `<div class="dv-bar">${toolsAccess ? `<button type="button" class="dv-bar-b client" data-client-open="${o.id}">${ic("users")}Клиенту</button>` : ""}${callBtn}</div>` : "";
    const header = `
      ${gone ? `<div class="dv-gone">${ic("alert")}<span><b>${esc((o.gone && o.gone.title) || "Объект снят с продажи")}</b>
        <small>${esc((o.gone && o.gone.text) || "")}${o.last_seen && !o.appletv ? ` Последнее сообщение — ${esc(new Date(o.last_seen * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" }))}.` : ""}</small></span>
        ${o.merged_into ? `<a class="pill" href="/?open=${o.merged_into}" target="_top">Открыть основную карточку</a>`
          : `<a class="pill" href="/?${similarQ}" target="_top">Похожие объекты</a>`}</div>` : ""}
      <div class="dv-hero${gone ? " dv-gone-gal" : ""}">${gallery}${photos.length > 1 ? `<span class="dv-count">${photos.length} фото</span>` : ""}</div>
      <div class="dv dv3">
        <div class="dv-head">
          <p class="dv-eyebrow" id="dTitle">${esc(headline(o) || o.title)}</p>
          ${badgesHTML(o)}
          <div class="dv-price">${bigPrice}</div>
          <p class="dv-subt">${esc([...new Set([headline(o) ? o.title : "", address(o)].filter(Boolean))].join(" · "))}</p>
          ${o.text_price ? `<p class="dv-tp">${ic("alert")}<span>В тексте объявления (от ${esc(new Date(o.text_price.ts * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" }))})
            другая цена — ${esc(fmtPrice(o.text_price.price, o.deal))}. В карточке — <b>${esc(fmtPrice(o.price, o.deal))}</b> (из более свежего сообщения). Уточните у агента.</span></p>` : ""}
          ${o.price_doubt ? `<p class="dv-tp">${ic("alert")}<span>Цена записана в объявлении неоднозначно (например, «5400» без «тыс.» или «млн»). Уточните у агента —
            в сортировках по цене и фильтрах этот объект не участвует.</span></p>` : ""}
        </div>
        ${tiles ? `<div class="dv-tiles">${tiles}</div>` : ""}`;
    if (o.loading) return `${header}<p class="dv-vague" role="status">Загружаем детали объекта…</p></div>`;
    return `${header}
        <section class="dv-sec"><div class="dv-desc-head">
          <p class="dv-sec-h">Описание</p>
          <button type="button" class="dv-number" data-copy-object-number="${esc(objectNumber)}"
            title="Скопировать номер для поиска">${esc(objectNumber)}${ic("copy")}</button>
        </div>
          ${o.description ? `<div class="dv-desc">${ListingDrive.descriptionHTML(o, esc)}</div>`
            : `<p class="dv-desc-none">Описание — у агента: в объявлении только параметры и цена.</p>`}</section>
        ${o.video_url || o.kinescope_url ? `<section class="dv-sec dv-videos" data-no-swipe>
          <p class="dv-sec-h">Видео</p>
          ${o.video_url ? `<video controls playsinline preload="none" src="${esc(o.video_url)}" aria-label="Видео объекта"></video>` : ""}
          ${o.kinescope_url ? `<iframe title="Видео объекта в Kinescope" src="${esc(o.kinescope_url)}" loading="lazy"
            allow="fullscreen; picture-in-picture; encrypted-media" allowfullscreen></iframe>` : ""}
        </section>` : ""}
        ${contactHTML(o)}
        ${gone ? "" : `<div class="dv-acts${toolsAccess ? " with-show" : ""}" role="group" aria-label="Действия с объектом">${actions}</div>`}
        ${o.lat && o.lon && !o.loading && ["street", "district"].includes(o.geo_level)
          ? `<p class="dv-vague">Адрес уточняется — в объявлении ${o.geo_hint ? `только ${o.geo_hint}` : o.geo_level === "street" ? "указана только улица" : "указан только район"}, поэтому на карте объекта нет.</p>` : ""}
        ${o.district_note && !o.loading ? `<p class="dv-vague">Район «${esc(o.district)}» определён примерно — ${esc(o.district_note)}. Уточните у агента.</p>` : ""}
        ${o.lat && o.lon && !o.loading && !["street", "district"].includes(o.geo_level) ? `<div class="dv-map-wrap"><div class="dv-map" id="dvMap" aria-label="Объект на карте"></div>
          ${o.geo_approx ? `<p class="note dv-map-note">Место примерное — в объявлении нет точного адреса</p>` : ""}</div>` : ""}
        <div class="dv-accs">
          ${acc("trend", "Цена и рынок", priceHint, priceBody)}
          ${acc("users", "Клиенты", clientHint, notesBody, { cls: "dv-clients" })}
          ${acc("calendar", "В планере", plans.length ? `${plans.length}` : "", plansBody)}
          ${acc("history", "История", hist ? `${o.history_total || H.length} ${plural(o.history_total || H.length, "сообщение", "сообщения", "сообщений")}` : "", histBody)}
          ${o.can_edit ? `<a class="dv-acc-btn" href="/my/edit?id=${o.id}" target="_top">${detailSectionLabel("edit", "Изменить моё объявление", "")}</a>` : ""}
          ${acc("sliders", "Админ", cmNew.length ? `<b class="adm-warn">${cmNew.length} ${plural(cmNew.length, "жалоба", "жалобы", "жалоб")}</b> · правка, точка, история`
            : "правка, точка, фото, история", adminBody, { cls: "admin" + (cmNew.length ? " has-cm" : "") })}
          ${reportHTML(o)}
        </div>
        <p class="dv-foot">${o.appletv ? `Обновлено ${esc(fmtAgo(o.last_seen))}`
          : `Появилось на 1+1: ${esc(fmtAgo(o.first_seen))} · последний раз присылали: ${esc(fmtAgo(o.last_seen))}`}</p>
        ${!gone && !o.loading && !o.price_doubt && o.price > 0 && (o.type === "land" ? o.land : o.area) > 0
          ? `<section class="dv-similar" data-no-swipe></section>` : ""}
        ${brandLine("поиск объектов Краснодара из риелторских чатов")}
      </div>
      ${bar}`;
  }



  // Мини-карта в окне объекта: где он (примерное место — кругом)
  let detailMap = null, detailMapObserver = null;
  function clearDetailMap() {
    detailMapObserver?.disconnect();
    detailMapObserver = null;
    if (detailMap) { detailMap.remove(); detailMap = null; }
  }
  function watchDetailMap(o) {
    const el = $("dvMap");
    if (!el) return;
    if (!window.IntersectionObserver) { drawDetailMap(el, o); return; }
    detailMapObserver = new IntersectionObserver(([entry], observer) => {
      if (!entry.isIntersecting) return;
      observer.disconnect();
      drawDetailMap(el, o);
    }, { root: $("detail") });
    detailMapObserver.observe(el);
  }
  async function drawDetailMap(el, o) {
    try { await loadLeaflet(); }
    catch { if (el.isConnected) el.textContent = "Карта не загрузилась"; return; }
    if (!el.isConnected || !$("detail").open) return;
    detailMap = L.map(el, { zoomControl: false, scrollWheelZoom: false, dragging: !L.Browser.mobile, attributionControl: false })
      .setView([o.lat, o.lon], o.geo_approx ? 14 : 16);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }).addTo(detailMap);
    L.control.attribution({ prefix: false }).addAttribution("© OpenStreetMap").addTo(detailMap);   // без флажка и «Leaflet»; подпись OSM обязательна по их правилам
    if (o.geo_approx) {
      // 17.10 (Артём): область примерного места заметнее — тёмная обводка под золотой, плотнее заливка, подпись в центре
      L.circle([o.lat, o.lon], { radius: 350, color: "#0f2f2e", weight: 6, opacity: .55, fill: false, interactive: false }).addTo(detailMap);
      L.circle([o.lat, o.lon], { radius: 350, color: "#f3d27a", weight: 3, dashArray: "8 6", fillColor: "#e3cb8f", fillOpacity: .3,
        className: "dv-approx", interactive: false }).addTo(detailMap);
      L.marker([o.lat, o.lon], { interactive: false, icon: L.divIcon({ className: "dv-approx-lbl-wrap", html: '<span class="dv-approx-lbl">где-то здесь</span>',
        iconSize: null }) }).addTo(detailMap);
    } else {
      L.marker([o.lat, o.lon], { icon: L.divIcon({ className: "dv-pin-wrap", html: '<span class="dv-pin"></span>', iconSize: [28, 28], iconAnchor: [14, 28] }) }).addTo(detailMap);
    }
    L.control.zoom({ position: "bottomright" }).addTo(detailMap);
    const drawn = detailMap;
    requestAnimationFrame(() => { if (detailMap === drawn) drawn.invalidateSize(); });
  }

  // «Скрыть для себя»: объект пропадает только у этого агента (продан, не сотрудничает…), вернуть — «В работе» → «Скрытые»
  function openHide(id) {
    let d = document.getElementById("hideDlg");
    if (!d) {
      d = document.createElement("dialog");
      d.id = "hideDlg";
      d.className = "small-dlg hide-dlg";
      document.body.appendChild(d);
    }
    d.innerHTML = `<div class="dlg-body"><h2>Скрыть объект для себя?</h2>
      <p class="note">Он пропадёт только у вас — в поиске и на карте. Остальные агенты его видят. Вернуть можно в «В работе» → «Скрытые».</p>
      <div class="hide-opts">
        <button type="button" class="hide-opt" data-hide-reason="sold" data-id="${id}">${ic("check-circle")}<span><b>Продан или снят</b><small>позвонил — объекта уже нет</small></span></button>
        <button type="button" class="hide-opt" data-hide-reason="no_coop" data-id="${id}">${ic("ban")}<span><b>Не сотрудничаю</b><small>с этим агентом или объектом не работаю</small></span></button>
        <button type="button" class="hide-opt" data-hide-reason="not_fit" data-id="${id}">${ic("x-circle")}<span><b>Не подходит</b><small>не мой формат — не показывать</small></span></button>
      </div>
      <div class="dlg-actions"><button type="button" class="pill light" data-close>Отмена</button></div></div>`;
    d.showModal();
  }
  async function hideListing(id, reason) {
    const r = await call("/api/hidden", { id, hide: true, reason });
    if (!r.ok) { toast("Не получилось — войдите и попробуйте ещё раз"); return; }
    const d = document.getElementById("hideDlg");
    if (d && d.open) d.close();
    if ($("detail").open) closeDlg($("detail"));
    document.querySelectorAll(`.item[data-id="${id}"]`).forEach((el) => { el.style.transition = "opacity .3s, transform .3s"; el.style.opacity = "0"; el.style.transform = "scale(.96)"; setTimeout(() => el.remove(), 300); });
    if (map) loadMap("keep");
    if (!favMode && state.view === "list") loadList();
    toast("Скрыто для вас. Вернуть — «В работе» → «Скрытые»", 3500);
  }

  // График цены: ступеньки по датам смены цены, до сегодня
  function priceChartHTML(o) {   // внутренность строки «Цена и рынок»
    // смены цены в пределах 10 минут — это одно сообщение, разобранное повторно: берём последнюю
    const h = [];
    for (const x of (o.price_history || []).filter((p) => p.price > 0)) {
      if (h.length && x.ts - h[h.length - 1].ts < 600) h[h.length - 1] = { ts: h[h.length - 1].ts, price: x.price };
      else if (!h.length || h[h.length - 1].price !== x.price) h.push(x);
    }
    if (h.length < 2) return "";
    const end = Math.max(loadedAt || Date.now() / 1000, h[h.length - 1].ts + 1);
    const pts = [...h, { ts: end, price: h[h.length - 1].price }];
    const t0 = pts[0].ts, t1 = pts[pts.length - 1].ts;
    const ps = pts.map((x) => x.price), lo = Math.min(...ps), hi = Math.max(...ps);
    const W = 320, H = 110, P = 8;
    const x = (t) => P + ((t - t0) / Math.max(1, t1 - t0)) * (W - 2 * P);
    const y = (p) => (hi === lo ? H / 2 : P + (1 - (p - lo) / (hi - lo)) * (H - 2 * P));
    let d = `M${x(pts[0].ts).toFixed(1)},${y(pts[0].price).toFixed(1)}`;
    for (let i = 1; i < pts.length; i++) d += ` H${x(pts[i].ts).toFixed(1)} V${y(pts[i].price).toFixed(1)}`;
    const dots = h.map((p) => `<circle cx="${x(p.ts).toFixed(1)}" cy="${y(p.price).toFixed(1)}" r="3.5"><title>${esc(fmtDate(p.ts))}: ${esc(fmtPrice(p.price, o.deal))}</title></circle>`).join("");
    const first = h[0].price, last = h[h.length - 1].price;
    const diff = last - first;
    const word = diff < 0 ? `снизилась на ${esc(fmtShortPrice(-diff, o.deal))}` : diff > 0 ? `выросла на ${esc(fmtShortPrice(diff, o.deal))}` : "вернулась к первой";
    const rows = h.slice().reverse().map((p) => `<li><span>${esc(fmtDate(p.ts))}</span><b>${esc(fmtPrice(p.price, o.deal))}</b></li>`).join("");
    return `<p class="dv-line">📈 Цена ${word} · ${h.length} ${plural(h.length, "изменение", "изменения", "изменений")}</p>
      <svg viewBox="0 0 ${W} ${H}" class="d-chart-svg" role="img" aria-label="График цены"><path d="${d}"/>${dots}</svg>
      <ul class="d-chart-list">${rows}</ul>`;
  }



  // Планер: что уже запланировано по объекту + «📅 Запланировать» (объект попадёт в избранное)
  const PLAN_KINDS = { show: "🏠 Показ", call: "📞 Созвон", meet: "🤝 Встреча", task: "✅ Задача" };


  // ─── админ: удалить навсегда / перенести продажа ↔ аренда ───
  async function adminAction(id, act, deal) {
    if (act === "delete" && !confirm("Удалить объект навсегда?\nПовторы этого объявления и тот же объект больше не появятся.\nВернуть можно в админке → «Удалённые».")) return;
    const r = await call(`/api/admin/listings/${id}/action`, act === "delete" ? { action: "delete" } : { action: "deal", deal });
    if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
    if (act === "delete") {
      closeDlg($("detail"));
      document.querySelectorAll(`.item[data-id="${id}"]`).forEach((el) => { el.classList.add("leaving"); setTimeout(() => el.remove(), 350); });
      toast("🗑 Удалено навсегда. Вернуть — админка → «Удалённые»", 3500);
    } else {
      toast(deal === "rent" ? "⇄ Перенесено в аренду" : "⇄ Перенесено в продажу", 2400);
      openDetail(id);
      refresh();
    }
  }

  async function separateCard(button) {
    if (button.disabled) return;
    const id = Number(button.dataset.id);
    const action = button.dataset.cardSeparate;
    const undo = action === "undo_merge";
    if (!confirm(undo ? "Отменить последнее слияние и вернуть вторую карточку?"
      : "Показать это предложение отдельной карточкой?")) return;
    button.disabled = true;
    const request = detailRequest;
    const body = undo ? { action, pair_id: Number(button.dataset.pair) } : { action };
    const r = await call(`/api/admin/listings/${id}/action`, body);
    button.disabled = false;
    if (!r.ok) {
      toast(r.data.detail || "Не удалось разъединить карточки");
      return;
    }
    toast(undo ? "Карточки разъединены" : "Предложение отделено");
    refresh();
    if (request !== detailRequest || !$("detail").open) return;
    await openDetail(id);
    if (openedId !== id || !$("detail").open) return;
    const panel = $("detailBody").querySelector(".dv-acc.admin");
    if (panel) {
      panel.open = true;
      panel.querySelector("summary")?.focus({ preventScroll: true });
      panel.scrollIntoView({ block: "nearest" });
    }
  }

  async function banPhone(phone) {
    if (!confirm(`Удалить всё от номера ${phone}?\nВсе его объекты и запросы скроются, сообщения удалятся, новые не будут приниматься.\nВернуть — админка → «Удалённые».`)) return;
    const r = await call("/api/admin/phones/ban", { phone });
    if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
    closeDlg($("detail"));
    toast(`🚫 Номер удалён: объектов ${r.data.listings}, сообщений ${r.data.messages}`, 3500);
    refresh();
  }

  // ─── подборки для клиента ───
  let pickFor = 0;
  async function openPicks(id) {
    pickFor = id;
    const r = await call(`/api/picks?listing=${id}`);
    if (r.status === 403) { toast(r.data.detail || "Подборки — по подписке", 3500); return; }
    if (!r.ok) { toast("Не получилось загрузить подборки"); return; }
    const inSet = new Set(r.data.with);
    const o = known.get(id) || {};
    $("pickFor").innerHTML = o.title ? `${o.photos && o.photos[0] ? `<img src="${esc(o.photos[0])}" alt="">` : ""}<span><b>${esc(headline(o) || o.title)}</b>
      <small>${esc(fmtPrice(o.price, o.deal))}</small></span>` : "";
    $("pickList").innerHTML = r.data.items.map((p) => `<li><button type="button" class="pk-tog${inSet.has(p.id) ? " on" : ""}" data-pick-tog="${p.id}">
      <span class="pk-tog-ic">${ic("folder")}</span><span class="pk-tog-t"><b>${esc(p.title)}</b>
      <small>${p.n} ${plural(p.n, "объект", "объекта", "объектов")}${p.views ? ` · клиент открывал ${p.views}` : ""}</small></span>
      <span class="pk-tog-mark">${ic("check")}</span></button></li>`).join("")
      || `<li class="pk-empty">Подборок пока нет — создайте первую ниже.</li>`;
    $("pickNewTitle").value = "";
    openDlg($("pickDlg"));
  }


  // Поделиться: на телефоне — системное меню (WhatsApp, Telegram…), на компьютере — копируем ссылку
  async function share(url, title) {
    let copied = false;
    try { await navigator.clipboard.writeText(url); copied = true; } catch { /* нет доступа к буферу */ }
    if (!copied) {   // старые браузеры: копируем через скрытое поле
      const ta = document.createElement("textarea");
      ta.value = url; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;opacity:0";
      document.body.appendChild(ta); ta.select();
      try { copied = document.execCommand("copy"); } catch { /* нет */ }
      ta.remove();
    }
    if (copied) toast("✓ Ссылка скопирована — вставьте её в чат", 3000);
    else prompt("Скопируйте ссылку на объект:", url);   // браузер не дал доступ к буферу обмена
    // На телефоне сразу предлагаем отправить (WhatsApp, Telegram…)
    if (navigator.share && window.matchMedia("(pointer: coarse)").matches) {
      try { await navigator.share({ url, title }); } catch { /* закрыли меню */ }
    }
  }

  // ─── админ: поправить точку объекта на карте ───────────────────────────
  let geoMap = null, geoMarker = null, geoId = 0;
  let geoQueue = "";        // разбираем очередь «Нет на карте» из админки
  const geoSkipped = new Set();
  // Что искать в Яндекс Картах: дом → ЖК → улица → район
  function yaQuery(o) {
    const place = o.settlement || "Краснодар";
    if (o.street) return `${place}, ${o.street}${o.house ? " " + o.house : ""}`;
    if (o.complex) return `ЖК ${o.complex}, Краснодар`;
    return `${o.district || ""} ${place}`.trim();
  }
  async function openGeoEdit(id) {
    const o = known.get(id) || {};
    geoId = id;
    const dlg = $("geoDlg");
    $("geoTitle").textContent = o.title || "Объект";
    $("geoAddr").textContent = address(o) || "адрес не указан";
    $("geoYa").href = `https://yandex.ru/maps/35/krasnodar/?text=${encodeURIComponent(yaQuery(o))}`;
    $("geoSave").disabled = $("geoCoords").disabled = true;
    $("geoNow").textContent = "Загружаем карту…";
    openDlg(dlg);
    try { await loadLeaflet(); }
    catch { toast("Карта не загрузилась"); return; }
    if (!dlg.open || geoId !== id) return;
    const start = o.lat ? [o.lat, o.lon] : [45.035, 38.975];
    if (!geoMap) {
      geoMap = L.map("geoMap", { zoomControl: true, attributionControl: false });
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }).addTo(geoMap);
      const icon = L.divIcon({ className: "geo-pin-wrap", iconSize: [36, 46], iconAnchor: [18, 44],
        html: `<div class="geo-pin">${LOGO}</div>` });
      geoMarker = L.marker(start, { draggable: true, icon }).addTo(geoMap);
      geoMap.on("click", (e) => { geoMarker.setLatLng(e.latlng); showGeoNow(); });   // нажали на карту — точка переезжает туда
      geoMarker.on("dragend", showGeoNow);
    }
    geoMarker.setLatLng(start);
    $("geoSave").disabled = $("geoCoords").disabled = false;
    $("geoCoords").value = "";
    $("geoSkip").hidden = !geoQueue;
    $("geoLeft").textContent = "";
    showGeoNow();
    // Окно открывается с анимацией — подстраиваем карту под его размер, когда оно раскрылось
    const fit = () => { geoMap.invalidateSize(); geoMap.setView(start, o.lat ? 16 : 12); };
    fit();
    setTimeout(fit, 120);
    setTimeout(fit, 500);
  }
  // Координаты из любого вида: «45.0355, 38.9753», «45,0355 38,9753», ссылка Яндекс Карт (ll=долгота,широта)
  // или Google Карт (@широта,долгота). Перепутанный порядок (долгота первой) исправляем сами.
  function parseCoords(text) {
    let t = String(text || "").trim();
    try { t = decodeURIComponent(t); } catch { /* не ссылка */ }
    let a, b;
    const ya = t.match(/[?&](?:pt|whatshere%5Bpoint%5D|whatshere\[point\])=(-?\d+\.\d+),(-?\d+\.\d+)/)   // метка
      || t.match(/[?&]ll=(-?\d+\.\d+),(-?\d+\.\d+)/);                                                      // центр карты
    const gm = t.match(/@(-?\d+\.\d+),(-?\d+\.\d+)/);
    if (ya) { a = +ya[2]; b = +ya[1]; }            // Яндекс: сначала долгота
    else if (gm) { a = +gm[1]; b = +gm[2]; }       // Google: сначала широта
    else {
      const nums = t.replace(/(\d),(\d)/g, "$1.$2").match(/-?\d+(?:\.\d+)?/g) || [];
      if (nums.length < 2) return null;
      a = +nums[0]; b = +nums[1];
    }
    if (a > 36 && a < 42 && b > 42 && b < 48) [a, b] = [b, a];
    if (!(a > 40 && a < 50 && b > 35 && b < 45)) return null;
    return [a, b];
  }
  function showGeoNow() {
    const ll = geoMarker.getLatLng();
    $("geoNow").textContent = `Сейчас: ${ll.lat.toFixed(6)}, ${ll.lng.toFixed(6)}`;
  }

  async function saveGeo(body) {
    const r = await call(`/api/admin/listings/${geoId}/geo`, body);
    if (!r.ok) { toast(r.data.detail || "Не получилось сохранить"); return; }
    const o = known.get(geoId);
    if (o) Object.assign(o, { lat: r.data.lat, lon: r.data.lon, geo_status: r.data.geo_status });
    closeDlg($("geoDlg"));
    const learned = r.data.learned || [];
    toast(body.auto ? "Точку найдём по адресу заново" : body.hide ? "Объект убран с карты"
      : `✓ Точка сохранена${learned.length ? ` и запомнена для: ${learned.join(", ")}` : ""}`
        + (r.data.applied ? `. Поправлено ещё объектов: ${r.data.applied}` : ""), 5000);
    if (geoQueue) { nextInQueue(); return; }
    if ($("detail").open && openedId === geoId) openDetail(geoId);
    if (state.view === "map") loadMap("keep");
  }
  // 10.11 (Артём): убрать метку объекта с карты одной кнопкой (Сочи, Адлер и т. п. вставали в центр Краснодара)
  async function geoOffOn(id, off) {
    const r = await call(`/api/admin/listings/${id}/geo`, off ? { hide: true } : { auto: true });
    if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
    const o = known.get(id);
    if (o) Object.assign(o, { lat: r.data.lat, lon: r.data.lon, geo_status: r.data.geo_status });
    toast(off ? "Метка убрана с карты — сервис сам её не вернёт" : "Вернули: точку найдём по адресу заново", 4000);
    if (map) map.closePopup();
    if ($("detail").open && openedId === id) openDetail(id);
    if (state.view === "map") loadMap("keep");
  }
  // Следующий объект из очереди админки
  async function nextInQueue() {
    const r = await call(`/api/admin/geo-queue?kind=${encodeURIComponent(geoQueue)}`);
    geoSkipped.add(geoId);
    const items = r.ok ? r.data.items || [] : [];
    const next = items.find((o) => !geoSkipped.has(o.id)) || items.find((o) => o.id !== geoId);
    if (!next) { toast("Очередь разобрана 🎉"); geoQueue = ""; return; }
    const left = r.data.counts[geoQueue];
    await openDetail(next.id);
    setTimeout(() => { openGeoEdit(next.id); $("geoLeft").textContent = `Осталось в очереди: ${left}`; }, 400);
  }

  // ─── админ: поправить ЖК и район и научить сервис ──────────────────────
  let placeId = 0, placeQueue = "";
  // 18.10: карта — в том же окне «Все характеристики»; точка сохраняется, только если её двигали.
  // 16.11 (Артём: «как в разборе»): на карте — ваши нарисованные районы; под меткой район подсвечивается и
  // предлагается кнопкой, района нет — ставится сам после переноса метки; район объекта — золотом.
  let placeMap = null, placeMarker = null, placeGeoDirty = false;
  let placeZones = [], placeZonesLoaded = false, placeAt = null, placeAtTimer = 0, placeAtSeq = 0;
  const PZ_ALL = { weight: 1.5, color: "#035352", opacity: .55, fillColor: "#e3cb8f", fillOpacity: .07, dashArray: "5 5" };
  const PZ_AT = { weight: 3, color: "#0f7d6c", opacity: 1, fillColor: "#5fd3b8", fillOpacity: .2, dashArray: null };
  const PZ_ON = { weight: 3.5, color: "#b8892f", opacity: 1, fillColor: "#e3cb8f", fillOpacity: .3, dashArray: null };
  // «п. Российский» и «Российский», «ё» и «е» — один район
  const pzKey = (s) => String(s || "").toLowerCase().replace(/ё/g, "е").replace(/^(п\.|пос\.|пос[её]лок|мкр\.?|микрорайон)\s*/, "").trim();
  async function placeLoadZones() {
    if (placeZonesLoaded || !placeMap) return;
    placeZonesLoaded = true;
    let d;
    try { d = await getJSON("/api/districts/map"); } catch { placeZonesLoaded = false; return; }
    placeMap.createPane("pzones").style.zIndex = 350;
    const layer = L.layerGroup().addTo(placeMap);
    placeZones = (d.districts || []).map((z) => {
      // контуры не ловят нажатия — нажатие на карту ставит метку, как раньше
      const shape = L.polygon(z.rings, { pane: "pzones", interactive: false, lineJoin: "round", ...PZ_ALL });
      const label = L.marker(shape.getBounds().getCenter(), { pane: "pzones", interactive: false, keyboard: false,
        icon: L.divIcon({ className: "dz-label-wrap", iconSize: null, html: `<span class="dz-label">${esc(z.name)}</span>` }) });
      layer.addLayer(shape);
      return { name: z.name, key: pzKey(z.name), shape, label };
    });
    placeMap.on("zoomend", stylePlaceZones);
    stylePlaceZones();
  }
  const placeZone = (name) => { const k = pzKey(name); return k ? placeZones.find((z) => z.key === k) : null; };
  function stylePlaceZones() {
    if (!placeMap) return;
    const on = pzKey($("placeDistrict").value), at = pzKey(placeAt && placeAt.district);
    const big = placeMap.getZoom() >= 13;
    for (const z of placeZones) {
      const st = z.key === on ? PZ_ON : z.key === at ? PZ_AT : PZ_ALL;
      z.shape.setStyle(st);
      if (st !== PZ_ALL) z.shape.bringToFront();
      const show = big || st !== PZ_ALL;
      if (show && !placeMap.hasLayer(z.label)) z.label.addTo(placeMap);
      else if (!show && placeMap.hasLayer(z.label)) z.label.remove();
      const el = z.label.getElement();
      if (el) el.classList.toggle("on", st !== PZ_ALL);
    }
  }
  function placeGeoNow() {
    const ll = placeMarker.getLatLng(), o = known.get(placeId) || {};
    const pos = placeGeoDirty ? `Новая точка: ${ll.lat.toFixed(6)}, ${ll.lng.toFixed(6)} — сохранится вместе с остальным`
      : o.lat ? `Сейчас: ${(+o.lat).toFixed(6)}, ${(+o.lon).toFixed(6)}${o.geo_status === "approx" ? " (примерно)" : ""}`
      : "Точки пока нет — метка в центре района, перетащите её на дом";
    let where = "";
    if (placeAt) {
      const parts = [placeAt.district && `район <b>${esc(placeAt.district)}</b>`, placeAt.complex && `ЖК <b>${esc(placeAt.complex)}</b>`].filter(Boolean);
      where = parts.length ? `<span class="pg-where">${ic("pin")} По вашей карте районов: ${parts.join(", ")}</span>`
        : `<span class="pg-where none">Метка вне нарисованных районов</span>`;
      const d = $("placeDistrict").value.trim();
      if (placeAt.district && d && pzKey(d) !== pzKey(placeAt.district))
        where += `<span class="pg-clash">У объекта район «${esc(d)}», а метка — в районе «${esc(placeAt.district)}». Проверьте.</span>`;
    }
    $("placeGeoNow").innerHTML = `<span class="pg-pos">${esc(pos)}</span>${where}`;
  }
  // Район и ЖК под меткой — тот же запрос, что на экране разбора (/fix)
  function placeLookup() {
    clearTimeout(placeAtTimer);
    const seq = ++placeAtSeq;
    placeAtTimer = setTimeout(async () => {
      const ll = placeMarker.getLatLng();
      const r = await call(`/api/admin/fix?at=${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`);
      if (seq !== placeAtSeq || !r.ok) return;
      placeAt = { district: r.data.district || null, complex: r.data.complex || null };
      // точку только что поставили/передвинули, а района нет — ставим район по точке сразу
      if (placeGeoDirty && placeAt.district && !$("placeDistrict").value.trim()) {
        $("placeDistrict").value = placeAt.district;
        placeAt.auto = true;
        renderPlaceLearn();
      }
      placePointChanged();
    }, 250);
  }
  // Подсказки под полями «Район» и «ЖК»: по точке на карте и как было в объявлении
  function renderPlaceChips() {
    const o = known.get(placeId) || {};
    const d = $("placeDistrict").value.trim(), cx = $("placeComplex").value.trim();
    const dc = [], cc = [];
    if (placeAt && placeAt.district) {
      if (pzKey(placeAt.district) === pzKey(d))
        dc.push(`<span class="pc-ok">${ic("check")} ${placeAt.auto ? "Поставлен по точке на карте" : "Совпадает с вашей картой районов"}</span>`);
      else dc.push(`<button type="button" class="chip by-point" data-pset="district" data-v="${esc(placeAt.district)}">${ic("pin")} ${esc(placeAt.district)} <small>по точке на карте</small></button>`);
    }
    if (o.district && pzKey(o.district) !== pzKey(d) && !(placeAt && pzKey(placeAt.district) === pzKey(o.district)))
      dc.push(`<button type="button" class="chip" data-pset="district" data-v="${esc(o.district)}">${esc(o.district)} <small>было</small></button>`);
    if (placeAt && placeAt.complex && pzKey(placeAt.complex) !== pzKey(cx))
      cc.push(`<button type="button" class="chip by-point" data-pset="complex" data-v="${esc(placeAt.complex)}">${ic("pin")} ЖК ${esc(placeAt.complex)} <small>по точке</small></button>`);
    if (o.complex && pzKey(o.complex) !== pzKey(cx))
      cc.push(`<button type="button" class="chip" data-pset="complex" data-v="${esc(o.complex)}">${esc(o.complex)} <small>было</small></button>`);
    $("placeDChips").innerHTML = dc.join("");
    $("placeCChips").innerHTML = cc.join("");
  }
  function placePointChanged() { renderPlaceChips(); stylePlaceZones(); placeGeoNow(); }
  function placeMove(ll, zoom) {
    placeMarker.setLatLng(ll);
    placeGeoDirty = true;
    if (zoom) placeMap.setView(ll, zoom);
    if (placeAt) placeAt.auto = false;
    placeGeoNow();
    placeLookup();
  }
  async function openPlaceMap(o) {
    placeGeoDirty = false;
    placeAt = null;
    ++placeAtSeq;
    $("placeCoords").value = "";
    try { await loadLeaflet(); }
    catch { $("placeGeoNow").textContent = "Карта не загрузилась"; return; }
    if (!$("placeDlg").open || (placeId !== o.id && o.id)) return;
    if (!placeMap) {
      placeMap = L.map("placeMap", { zoomControl: true, attributionControl: false });
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }).addTo(placeMap);
      const icon = L.divIcon({ className: "geo-pin-wrap", iconSize: [36, 46], iconAnchor: [18, 44], html: `<div class="geo-pin">${LOGO}</div>` });
      placeMarker = L.marker([45.035, 38.975], { draggable: true, icon, zIndexOffset: 1000 }).addTo(placeMap);
      placeMap.on("click", (e) => placeMove(e.latlng));
      placeMarker.on("dragend", () => placeMove(placeMarker.getLatLng()));
      placeMap.setView([45.035, 38.975], 12);
    }
    await placeLoadZones();
    if (!$("placeDlg").open || (placeId !== o.id && o.id)) return;   // пока грузились районы, открыли другой объект
    // точки нет — метка в центре района объекта (по вашей карте), карта — по контуру района
    const zone = !o.lat && placeZone(o.district);
    const zb = zone ? zone.shape.getBounds() : null;
    const start = o.lat ? [o.lat, o.lon] : zb ? zb.getCenter() : [45.035, 38.975];
    placeMarker.setLatLng(start);
    placePointChanged();
    if (o.lat || zone) placeLookup();
    const fit = () => {
      placeMap.invalidateSize();
      if (zb) placeMap.fitBounds(zb, { padding: [24, 24] }); else placeMap.setView(start, o.lat ? 16 : 12);
    };
    fit(); setTimeout(fit, 120); setTimeout(fit, 500);
  }
  function placeCoordsGo() {
    if (!placeMarker) return;
    const ll = parseCoords($("placeCoords").value);
    if (!ll) { toast("Не понял координаты. Пример: 45.0355, 38.9753"); return; }
    placeMove(ll, 17);
  }
  const placeSkipped = new Set();   // разобранные и пропущенные — в конец очереди
  function openPlaceEdit(id) {
    const o = known.get(id) || {};
    placeId = id;
    const f = $("placeForm");
    f.complex.value = o.complex || "";
    $("placeDistrict").value = o.district || "";
    // цена: продажа — в млн, аренда — в тыс. ₽/мес; поменяли — сервис запомнит для этого объявления
    const rent = o.deal === "rent";
    $("placePriceLabel").textContent = rent ? "Цена, тыс. ₽/мес (если разобралась неверно)" : "Цена, млн ₽ (если разобралась неверно)";
    f.price.value = o.price ? String(+(o.price / (rent ? 1000 : 1e6)).toFixed(rent ? 0 : 3)).replace(".", ",") : "";
    f.price.dataset.orig = f.price.value;
    f.price.dataset.money = rent ? "rent" : "sale";
    f.price.dataset.edited = "";
    if (window.moneyHints) window.moneyHints(document);
    // 18.10: все характеристики — в этом же окне
    const FV = { type: o.type === "new" ? "flat" : o.type, deal: o.deal || "sale", rooms: o.rooms == null ? "" : String(Math.min(o.rooms, 5)),
      room_kind: o.room_kind || "", area: o.area ?? "", land: o.land ?? "", floor: o.floor ?? "", floors: o.floors ?? "",
      street: o.street || "", house: o.house || "", settlement: o.settlement || "", repair: o.repair || "none" };
    for (const [k, v] of Object.entries(FV)) { const el = f[`f_${k}`]; if (el) { el.value = String(v).replace(".", ","); el.dataset.orig = el.value; } }
    $("placeInfo").textContent = [o.title, address(o), o.price ? fmtPrice(o.price, o.deal) : ""].filter(Boolean).join(" · ");
    // текст объявления — как на экране разбора: видно, что написал агент, пока правите поля
    const txt = o.description || o.text || "";
    $("placeText").textContent = txt;
    $("placeTextBox").hidden = !txt;
    $("placeFields").open = false;
    $("placeYa").href = `https://yandex.ru/maps/35/krasnodar/?text=${encodeURIComponent(yaQuery(o))}`;
    $("placeSkip").hidden = !placeQueue;
    $("placeLeft").textContent = "";
    renderPlaceLearn();
    renderPlaceChips();
    openDlg($("placeDlg"));
    openPlaceMap(o);
  }
  // Чему научить сервис — галочки зависят от того, что есть в объявлении и что поменяли
  function renderPlaceLearn() {
    const o = known.get(placeId) || {};
    const f = $("placeForm");
    const cx = f.complex.value.trim(), d = f.district.value;
    const box = [];
    if (o.street && d) box.push(["street", `Улица <b>${esc(o.street)}</b> → район <b>${esc(d)}</b> (для её объявлений без своего района)`]);
    if (o.street && o.house) box.push(["addr", `Запомнить для дома <b>ул. ${esc(o.street)}, ${esc(o.house)}</b>: ${cx ? "ЖК " + esc(cx) : "без ЖК"}${d ? ", " + esc(d) : ""}`]);
    if (o.complex && o.complex !== cx) box.push(["alias", cx
      ? `Везде, где агенты пишут <b>«${esc(o.complex)}»</b>, — это ЖК <b>${esc(cx)}</b>`
      : `<b>«${esc(o.complex)}»</b> — это не ЖК (больше не считать ЖК)`]);
    if (cx && d) box.push(["cx_district", `ЖК <b>${esc(cx)}</b> всегда в районе <b>${esc(d)}</b>`]);
    $("placeLearn").innerHTML = box.length
      ? `<p class="note">Научить сервис (подействует на все такие объявления — уже собранные и новые):</p>` +
        box.map(([k, t]) => `<label class="check"><input type="checkbox" name="learn_${k}" checked> <span>${t}</span></label>`).join("")
      : `<p class="note">Поправим только этот объект.</p>`;
  }
  async function savePlace() {
    const f = $("placeForm");
    const learn = {};
    ["addr", "alias", "cx_district", "street"].forEach((k) => { if (f[`learn_${k}`] && f[`learn_${k}`].checked) learn[k] = true; });
    const body = { complex: f.complex.value, district: f.district.value, learn };
    if (f.price.value.trim() && (f.price.value !== f.price.dataset.orig ||
        (known.get(placeId)?.price_doubt && f.price.dataset.edited))) body.price = f.price.value;
    const fields = {};
    f.querySelectorAll("[name^='f_']").forEach((el) => { if (el.value !== el.dataset.orig) fields[el.name.slice(2)] = el.value; });
    if (Object.keys(fields).length) body.fields = fields;
    const r = await call(`/api/admin/listings/${placeId}/place`, body);
    if (!r.ok) { toast(r.data.detail || "Не получилось сохранить"); return; }
    const o = known.get(placeId);
    if (o) Object.assign(o, { complex: r.data.complex, district: r.data.district, admin_fixed: 1, price: r.data.price });
    if (placeGeoDirty && placeMarker) {   // точку двигали — сохраняем её тем же путём, что и окно «Поправить точку»
      const ll = placeMarker.getLatLng();
      const g = await call(`/api/admin/listings/${placeId}/geo`, { lat: ll.lat, lon: ll.lng });
      if (!g.ok) toast(g.data.detail || "Характеристики сохранены, а точку сохранить не получилось");
      else if (o) Object.assign(o, { lat: g.data.lat, lon: g.data.lon, geo_status: g.data.geo_status });
      placeGeoDirty = false;
    }
    closeDlg($("placeDlg"));
    toast(`✓ Сохранено${r.data.learned.length ? `. Выучено: ${r.data.learned.join("; ")}` : ""}`
      + (r.data.applied ? `. Поправлено ещё объектов: ${r.data.applied}` : ""), 6000);
    if (placeQueue) { nextPlace(); return; }
    if ($("detail").open && openedId === placeId) openDetail(placeId);
    reloadList();
  }
  async function nextPlace() {
    const r = await call(`/api/admin/place-queue?kind=${encodeURIComponent(placeQueue)}`);
    placeSkipped.add(placeId);
    const items = r.ok ? r.data.items || [] : [];
    const next = items.find((o) => !placeSkipped.has(o.id)) || items.find((o) => o.id !== placeId);
    if (!next) { toast("Очередь разобрана 🎉"); placeQueue = ""; return; }
    await openDetail(next.id);
    setTimeout(() => { openPlaceEdit(next.id); $("placeLeft").textContent = `Осталось в очереди: ${r.data.counts[placeQueue]}`; }, 400);
  }

  // ─── сохранённые поиски у фильтров ──────────────────────────────────────
  // Совпадает ли текущий адрес с открытым сохранённым поиском (если человек поменял фильтры — уже нет)
  function applyingSaved() {
    const s = savedList.find((x) => x.id === activeSaved);
    if (!s) return false;
    const norm = (q) => { const p = new URLSearchParams(q); ["saved", "since", "view", "open", "sort"].forEach((k) => p.delete(k));
      return [...p.entries()].map((e) => e.join("=")).sort().join("&"); };
    writeUrl();
    return norm(location.search.slice(1)) === norm(s.url.split("?")[1] || "");
  }
  async function loadSavedSearches() {
    if (!me()) { savedList = []; renderSaved(); return; }
    const r = await call("/api/saved");
    savedList = r.ok ? r.data.items || [] : [];
    renderSaved();
  }
  let savedHidden = false;
  try { savedHidden = localStorage.getItem("savedHidden") === "1"; } catch { /* */ }
  function renderSaved() {
    $("savedRow").hidden = !savedList.length;
    $("savedRow").classList.toggle("collapsed", savedHidden);
    $("savedToggle").textContent = savedHidden ? `Показать · ${savedList.length}` : "Скрыть";
    $("savedChips").innerHTML = savedList.map((s) =>
      `<span class="saved-chip${s.id === activeSaved ? " on" : ""}">
        <button type="button" class="saved-open" data-saved="${s.id}" title="${esc(s.title)}${s.new_24h ? ` — новых за сутки: ${s.new_24h}` : ""}">${esc(s.title)}${s.new_24h ? ` <b class="saved-new">+${s.new_24h}</b>` : ""}</button>
        <button type="button" class="saved-x" data-unsave-chip="${s.id}" aria-label="Удалить поиск «${esc(s.title)}»" title="Удалить поиск">×</button>
      </span>`).join("");
  }
  // Применить фильтры сохранённого поиска (из адреса вида «/?rooms=2&district=ФМР»)
  function applySaved(id, since) {
    const s = savedList.find((x) => x.id === id);
    if (!s) return;
    const sp = new URLSearchParams(s.url.split("?")[1] || "");
    sp.delete("saved"); sp.delete("since");
    Object.assign(state, JSON.parse(JSON.stringify(DEFAULTS)), { view: state.view });
    history.replaceState(null, "", sp.toString() ? `?${sp}` : location.pathname);
    readUrl();
    $("q").value = state.q;
    activeSaved = id;
    setHits(since || 0, s.title);
    if (favMode) setFavMode(false);
    syncControls();
    renderSaved();
    refresh();
  }
  function setHits(since, title) {
    hitSince = since;
    $("hitNote").hidden = !since;
    if (since) $("hitNote").innerHTML = `Новые объекты по поиску «${esc(title || "")}» выделены
      <button type="button" class="chip" id="hitOff">Понятно</button>`;
  }

  async function watchSearch() {
    if (!me()) { openLogin("Чтобы получать уведомления о новых объектах по этому поиску, войдите."); return; }
    const r = await call("/api/saved", { query: apiParams().toString(), page: location.search });
    toast(r.data.text || r.data.detail || "Не получилось.", 3500);
    if (r.ok) { reloadMeta(); loadSavedSearches(); activeSaved = r.data.saved.id; }
  }

  // Телефон агента: открыт по подписке; иначе — скрыт с понятным следующим шагом
  function contactHTML(o) {
    if (o.loading) return `<div class="d-locked loading"><div class="skel"><i></i></div><p>Загружаем контакты…</p></div>`;
    if (o.phones && o.phones.length) {
      const pretty = (p) => { const d = p.replace(/\D/g, ""); return d.length === 11 ? `+7 ${d.slice(1, 4)} ${d.slice(4, 7)}-${d.slice(7, 9)}-${d.slice(9)}` : p; };
      // 19.10: выбор агента на /agent — без кнопки MAX; номер не подтверждён агентом — честная пометка и «Это мой номер»
      const pm = o.phones_meta || {};
      // 10.11: вариант 5 «Пропуск» — карточка номера: отметка «Проверенный / Не подтверждён», копирование,
      // «Прислал в чат» и «Это мой номер», кнопки «Позвонить» и «Написать в MAX»
      return `<div class="dv-contacts dv-pass-wrap"><span class="dv-contacts-h">${o.phones.length > 1 ? "Контакты агентов" : "Контакт агента"}</span>${o.phones.map((p, i) => {
        const m = pm[p] || {};
        const known = !!o.phones_meta;
        const st = m.confirmed ? `<span class="dv-pass-st ok">${ic("check")}Проверенный агент</span>`
          : known ? `<span class="dv-pass-st">Не подтверждён</span>` : "";
        const sub = [known && !m.confirmed ? `Номер из объявления · <a href="/agent" target="_top">это мой номер</a>` : "",
          i === 0 && o.sender_phone ? `прислал в чат <a href="tel:${esc(o.sender_phone)}">${esc(pretty(o.sender_phone))}</a>` : ""].filter(Boolean).join(" · ");
        return `<div class="dv-phone dv-pass">
          ${m.name ? `<p class="dv-pass-sub">${esc(m.name)}</p>` : ""}
          <div class="dv-pass-top"><div class="dv-pass-num"><a class="dv-phone-num" href="tel:${esc(p)}">${esc(pretty(p))}</a>
            <button type="button" class="dv-pass-copy" data-copy-phone="${esc(pretty(p))}" aria-label="Скопировать номер" title="Скопировать номер">${ic("copy")}</button></div>${st}</div>
          ${sub ? `<p class="dv-pass-sub">${sub}</p>` : ""}
          ${m.whatsapp ? `<div class="dv-pass-acts one"><a class="gold" href="https://wa.me/${esc(p.replace(/\D/g, ""))}" target="_blank" rel="noopener">${ic("chat")}Написать в WhatsApp</a></div>`
            : `<div class="dv-pass-acts${m.no_max ? " one" : ""}"><a class="gold" href="tel:${esc(p)}">${ic("phone")}Позвонить</a>
            ${m.no_max ? "" : `<button type="button" class="line" data-max="${esc(p)}">${ic("chat")}Написать в MAX</button>`}</div>`}</div>`;
      }).join("")}${o.url ? `<a class="dv-site${o.source === "feed" && !o.appletv ? " strely" : ""}" href="${esc(o.url)}" target="_blank" rel="noopener">${o.source === "feed" && !o.appletv
        ? `${STRELY}<span>Объект партнёра «СТРЕЛЫ» — смотреть на arrowsrealty.ru</span>${ic("external")}` : `${ic("link")}Объявление на сайте агентства`}</a>` : ""}</div>`;
    }
    if (o.phones_limit) {
      return `<div class="d-locked"><p>На сегодня открыто максимум номеров (${esc(me() && me().views_limit)}). Завтра лимит обновится.</p></div>`;
    }
    if (!o.phones_masked || !o.phones_masked.length) return "";
    const u = me();
    let text, btn;
    if (!u) {
      text = `Телефон агента открывается после входа. <b>Новым — ${meta.trial_days || 14} дней бесплатно.</b>`;
      btn = `<button type="button" class="pill" data-login>Войти и открыть номер</button>`;
    } else {
      text = `Доступ к номерам закончился. Подписка: <b>${meta.prices || `${meta.price} ₽ за ${meta.period_days} дней`}</b>.`;
      btn = `<button type="button" class="pill" data-pay>Оформить подписку</button>`;
    }
    return `<div class="d-locked">
      <div class="d-locked-num">${esc(o.phones_masked[0])}</div>
      <p>${text}</p>${btn}</div>`;
  }

  // 02.11: жалоба в блоке «Админ» окна объекта — причина, кто, когда, текст и решения (сама жалоба объект не снимает)
  const CM_REASON = { sold: "Продан или неактуален", wrong: "Неверные данные", address: "Неверный адрес или район", my_phone: "Это мой номер", photo: "Чужие фото", other: "Другое" };
  const CM_DONE = { kept: "Оставили как есть", done: "Исправлено", hidden: "Сняли с сайта", deleted: "Удалили навсегда", restored: "Вернули на сайт" };
  const cmWhen = (ts) => new Date(ts * 1000).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  function cmItemHTML(c, lid) {
    const w = c.who;
    const who = !w ? "гость" : [w.phones && w.phones[0], w.name, w.email].filter(Boolean).map(esc).join(" · ") || "пользователь";
    const text = (c.text || "").replace(/^Фото: .*$/gm, "").trim();
    const nph = ((c.text || "").match(/^Фото: /gm) || []).length;
    return `<div class="adm-cm${c.status === "new" ? " new" : ""}">
      <p class="adm-cm-m"><b>${esc(CM_REASON[c.reason] || c.reason || "Жалоба")}</b><span>${esc(cmWhen(c.ts))} · ${who}</span></p>
      ${text ? `<p class="adm-cm-t">${esc(text)}</p>` : ""}${nph ? `<p class="adm-cm-t sm">Отмечено фото: ${nph} — удалить их можно ниже, в «Фото».</p>` : ""}
      <div class="adm-cm-a">${c.status === "new" ? `
        <button type="button" class="chip" data-cm-act="keep" data-c="${c.id}" data-id="${lid}">${ic("check")}Оставить</button>
        <button type="button" class="chip" data-cm-act="done" data-c="${c.id}" data-id="${lid}">${ic("edit")}Исправлено</button>
        ${c.listing_state === "active" ? `<button type="button" class="chip warn" data-cm-act="hide" data-c="${c.id}" data-id="${lid}">${ic("eye")}Снять с сайта</button>` : ""}`
        : `<span class="adm-cm-done">${esc(CM_DONE[c.status] || c.status)}${c.decided_at ? ` · ${esc(cmWhen(c.decided_at))}` : ""}</span>
        ${["hidden", "deleted"].includes(c.listing_state) ? `<button type="button" class="chip" data-cm-act="restore" data-c="${c.id}" data-id="${lid}">${ic("history")}Вернуть на сайт</button>` : ""}`}</div></div>`;
  }

  function reportHTML(o) {
    // 29.10 (Артём): жалоба — только после входа (в админке видно, кто подал и с какого номера)
    // 02.11 (Артём): понятными словами — мы не рекламируем объекты и не отвечаем за то, что люди присылают в чаты;
    // по своему объекту или эксклюзиву — сначала к агенту; жалоба сама объект не снимает, решает администратор
    const about = `<div class="rp-about">${ic("shield")}<div>
        <p><b>1+1 не продаёт и не рекламирует объекты.</b> Сервис сам собирает объявления, которые риелторы присылают в общие чаты,
          и показывает их в одном месте. За содержание объявлений отвечает тот, кто его разместил, — не 1+1.</p>
        <p><b>Это ваш объект или ваш эксклюзив?</b> Сначала свяжитесь с агентом из объявления — он может исправить или снять его в своих чатах,
          тогда объявление уйдёт и отсюда. Если не получилось — напишите нам ниже.</p>
        <p class="rp-sm">Жалоба не снимает объект сразу: администратор проверит её и решит, что сделать.</p></div></div>`;
    const R = [["sold", "Продан или неактуален", "объекта уже нет"], ["address", "Неверный адрес или район", "не тот район, ЖК, улица или точка на карте"], ["wrong", "Неверные данные", "цена, этаж, площадь, комнаты"],
      ["my_phone", "Это мой номер", "уберите его или дайте управлять"], ...((o.photos || []).length ? [["photo", "Чужие фото", "не от этого объекта, с номером, реклама"]] : []),
      ["other", "Другое", "опишите ниже"]];
    const form = !me() ? `<div class="report-form">${about}
      <p class="note">Сообщить могут те, кто вошёл, — так мы сможем уточнить детали.</p>
      <button type="button" class="pill" data-login>Войти и сообщить</button></div>`
      : `<form class="report-form" data-report="${o.id}">
        ${about}
        <p class="rp-h">Что не так?</p>
        <div class="rp-reasons" role="radiogroup">${R.map(([v, t, s], i) => `<label class="rp-r"><input type="radio" name="reason" value="${v}"${i ? "" : " checked"}>
          <span><b>${t}</b><small>${s}</small></span></label>`).join("")}</div>
        ${(o.photos || []).length ? `<div class="rp-photos" data-photo-pick hidden><p class="note">Отметьте фото, которые не подходят:</p>
          <div class="rp-ph">${o.photos.map((u) => `<label><input type="checkbox" name="ph" value="${esc(u)}"><img src="${esc(u)}" alt="" loading="lazy"><i>${ic("check")}</i></label>`).join("")}</div></div>` : ""}
        <textarea name="text" rows="2" data-grow placeholder="Подробнее — необязательно. Например: продан 30 октября, цена 6,2 млн"></textarea>
        <p class="note" data-optout-hint hidden>Мы проверим и уберём номер. Хотите сами управлять своими объявлениями (цена, фото, «продано»)?
          Подтвердите номер в разделе <a href="/my" target="_top">«Мои объекты»</a>.</p>
        <div class="rp-go"><button type="submit" class="pill">Отправить администратору</button><small>Увидит только администратор 1+1</small></div>
      </form>`;
    return acc("alert", "Ошибка в объявлении?", "Сообщить администратору", form, { cls: "d-report" });
  }

  function openDlg(d) {
    if (!d.open) d.showModal();
    d.classList.remove("closing");
    d.style.transform = "";
  }

  function closeDlg(d) {   // 18.10: плавный уход делает сам dialog.close() (pickers.js) — на всех страницах одинаково
    if (d && d.open) d.close();
  }

  // Свайп вниз закрывает окно (телефон): тянем за верх, отпустили ниже 110px — закрыли
  function swipeToClose(d) {
    d.setAttribute("data-own-swipe", "");   // pickers.js не вешает второй свайп
    let y0 = null, dy = 0;
    let x0 = 0;
    d.addEventListener("touchstart", (e) => {
      // 31.10: просмотр фото, галерея и карта — свои жесты (раньше листание фото тянуло окно вниз и закрывало его)
      if (window.innerWidth > 640 || d.scrollTop > 0 || e.touches.length > 1
          || e.target.closest(".lb, .dv-gal, .leaflet-container, [data-no-swipe]")) { y0 = null; return; }
      y0 = e.touches[0].clientY; x0 = e.touches[0].clientX; dy = 0;
    }, { passive: true });
    d.addEventListener("touchmove", (e) => {
      if (y0 === null) return;
      const ddy = e.touches[0].clientY - y0;
      if (dy === 0 && (ddy < 0 || Math.abs(e.touches[0].clientX - x0) > Math.abs(ddy))) { y0 = null; return; }   // вверх или вбок — не закрываем
      dy = Math.max(0, ddy);
      if (dy > 4) { d.classList.add("dragging"); d.style.transform = `translateY(${dy}px)`; }
    }, { passive: true });
    d.addEventListener("touchend", () => {
      if (y0 === null) return;
      d.classList.remove("dragging");
      if (dy > 110) closeDlg(d);
      else { d.style.transition = "transform .3s cubic-bezier(.2,.9,.25,1)"; d.style.transform = "";
        setTimeout(() => { d.style.transition = ""; }, 320); }
      y0 = null;
    });
    d.addEventListener("cancel", (e) => { e.preventDefault(); closeDlg(d); });   // Esc — тоже плавно
    d.addEventListener("click", (e) => { if (e.target === d) closeDlg(d); });     // нажатие мимо окна
  }

  // Всплывающая подсказка внизу
  let toastTimer = 0;
  // Уведомление всегда поверх всего, в том числе поверх открытого окна объекта
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-copy-phone], [data-copy-object-number]");
    if (!b) return;
    e.preventDefault();
    const t = b.dataset.copyObjectNumber ?? b.dataset.copyPhone;
    let ok = false;
    try { ok = window.copyText ? await window.copyText(t) : (await navigator.clipboard.writeText(t), true); } catch { ok = false; }
    b.classList.toggle("done", ok);
    setTimeout(() => b.classList.remove("done"), 1400);
    toast(ok ? `Номер скопирован · ${t}` : "Не получилось скопировать номер");
  });

  function toast(text, ms = 2400) {
    const t = $("toast");
    t.textContent = text;
    if (t.showPopover) {
      try { t.hidePopover(); } catch { /* ещё не показан */ }
      try { t.showPopover(); } catch { /* старый браузер */ }
    } else {
      const dlg = document.querySelector("dialog[open]");   // запасной вариант: внутрь открытого окна
      (dlg || document.body).appendChild(t);
    }
    requestAnimationFrame(() => t.classList.add("show"));
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {   // уход — плавно (glass.css: .toast[popover], allow-discrete)
      t.classList.remove("show");
      if (t.hidePopover) { try { t.hidePopover(); } catch { /* */ } }
    }, ms);
  }

  // ─── новые объекты, пока человек на сайте ───────────────────────────────
  function hideNewPill() { $("newPill").classList.remove("show"); }

  let lastNewCheck = 0;
  async function checkNew() {
    if (document.hidden || favMode || !loadedAt || Date.now() - lastNewCheck < 20000) return;
    lastNewCheck = Date.now();
    const seq = reqSeq;
    const r = await call(`/api/listings?${apiParams({ size: 1, since: loadedAt, group_offers: 1 })}`);
    if (!r.ok || seq !== reqSeq || favMode) return;
    if (!r.data.offer_total) { hideNewPill(); return; }
    $("newCount").textContent = num(r.data.offer_total);
    $("newPill").hidden = false;
    $("newPill").classList.add("show");
  }

  function reloadList() {
    hideNewPill();
    const b = $("refreshBtn");
    b.classList.remove("spin"); void b.offsetWidth; b.classList.add("spin");
    window.scrollTo({ top: 0, behavior: "smooth" });
    loadList();
    loadFacets();
    if (state.view === "map") loadMap("keep");
  }

  // ─── шторка фильтров (телефон) ──────────────────────────────────────────
  function openSheet() { document.body.classList.add("sheet-open"); }
  function closeSheet() { document.body.classList.remove("sheet-open"); }
  // 17.10: шторка фильтров на телефоне — свайп вниз от верха закрывает (как окна)
  (() => {
    const f = $("filters");
    if (!f) return;
    let y0 = null, dy = 0;
    f.addEventListener("touchstart", (e) => {
      y0 = innerWidth <= 640 && f.scrollTop <= 0 && !e.target.closest("input, textarea, .pk-panel, .range, [data-no-swipe]") ? e.touches[0].clientY : null;
      dy = 0;
    }, { passive: true });
    f.addEventListener("touchmove", (e) => {
      if (y0 === null) return;
      dy = e.touches[0].clientY - y0;
      if (dy < 0) { y0 = null; f.style.transform = ""; return; }
      if (dy > 6) { f.style.transition = "none"; f.style.transform = `translateY(${dy}px)`; }
    }, { passive: true });
    f.addEventListener("touchend", () => {
      if (y0 === null) return;
      y0 = null;
      f.style.transition = ""; f.style.transform = "";
      if (dy > 100) closeSheet();
    });
  })();
  function filtersCount() {
    return state.types.length + state.rooms.length + state.districts.length + state.complexes.length
      + ["priceMin", "priceMax", "areaMin", "areaMax", "landMin", "landMax", "fresh", "repair", "photo"].filter((k) => state[k]).length
      + (state.notFirst ? 1 : 0) + (state.notLast ? 1 : 0) + (state.hot ? 1 : 0) + (state.deal === "rent" ? 1 : 0);
  }

  // ─── нижняя панель (телефон) ────────────────────────────────────────────
  function setTab(tab) {
    document.querySelectorAll(".tabbar [data-tab], .nav-links [data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
    updateViewFab();   // 16.11: заметная кнопка «Показать на карте / списком» внизу
  }

  const known = new Map();  // объекты, которые уже пришли списком/картой — для мгновенного открытия
  let openedId = 0;
  let detailRequest = 0;
  let detailGroup = null;
  let matchedOffers = null;
  // Переходы между объектами внутри окна («продают ещё N агентов») — со стрелкой «Назад»
  let detailStack = [];
  function setOpenParam(id) {
    const sp = new URLSearchParams(location.search);
    if (id) sp.set("open", id); else sp.delete("open");
    const s = sp.toString();
    history.replaceState(null, "", s ? `?${s}` : location.pathname);
  }

  function openSearchCard(id) {
    const item = known.get(id);
    const group = favMode ? null : item?.offer_group;
    const preferred = group?.offers.find((offer) => offer.site) || group?.offers.find((offer) => offer.matches);
    openDetail(preferred?.id || id, { group, deal: item?.deal, fromSearch: !favMode, metaReady: initialMeta });
  }

  function renderDetailOffers(deal) {
    const nav = $("detailOffers");
    const offers = detailGroup?.offers || [];
    const at = offers.findIndex((offer) => offer.id === openedId);
    nav.hidden = offers.length < 2 || at < 0;
    if (nav.hidden) return;
    const active = document.activeElement;
    const current = offers[at];
    const count = nav.querySelector(".offer-count");
    const number = `Предложение ${at + 1} из ${offers.length}`;
    if (count.textContent !== number) count.textContent = number;
    const status = nav.querySelector(".offer-status");
    const freshness = current.confirmed_at ? `Подтверждено ${fmtAgo(current.confirmed_at)}`
      : `Обновлено ${fmtAgo(current.last_seen)}`;
    if (status.textContent !== freshness) status.textContent = freshness;
    nav.querySelector('[data-offer-step="-1"]').disabled = at === 0;
    nav.querySelector('[data-offer-step="1"]').disabled = at === offers.length - 1;
    const rail = nav.querySelector(".offer-nav-prices");
    const signature = JSON.stringify([deal, offers.map(o => [o.id, o.price, o.site, o.matches])]);
    if (rail.dataset.offers !== signature) {
      rail.innerHTML = offers.map((offer, i) => `<button type="button"
        class="offer-price${offer.matches ? "" : " outside"}" data-offer-id="${offer.id}" aria-pressed="false">
        <span class="offer-source">${offer.site ? "СТРЕЛЫ" : offer.contact_unknown ? "Контакт уточняется" : `Агент ${i + 1}`}</span>
        <b>${esc(offer.price == null ? "Цена уточняется" : fmtPrice(offer.price, deal))}</b>
        ${offer.matches ? "" : '<small class="offer-outside">Вне фильтров</small>'}</button>`).join("");
      rail.dataset.offers = signature;
    }
    const previous = rail.querySelector('[aria-pressed="true"]');
    const selected = rail.children[at];
    if (previous !== selected) {
      previous?.setAttribute("aria-pressed", "false");
      selected.setAttribute("aria-pressed", "true");
      if (rail.scrollWidth > rail.clientWidth) {
        const left = selected.offsetLeft - rail.scrollLeft;
        const right = left + selected.offsetWidth;
        if (left < 0) rail.scrollLeft += left;
        else if (right > rail.clientWidth) rail.scrollLeft += right - rail.clientWidth;
      }
    }
    if ((nav.contains(active) && active.disabled) || (active?.dataset.offerId && !active.isConnected)) {
      selected.focus({ preventScroll: true });
    }
  }

  function stepOffer(step) {
    const offers = detailGroup?.offers;
    const at = offers?.findIndex((offer) => offer.id === openedId) ?? -1;
    if (at < 0 || !offers[at + step]) return false;
    openDetail(offers[at + step].id);
    return true;
  }

  function bindOfferNavigation(dialog) {
    $("detailOffers").addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (button?.dataset.offerStep) stepOffer(Number(button.dataset.offerStep));
      else if (button?.dataset.offerId && Number(button.dataset.offerId) !== openedId) openDetail(Number(button.dataset.offerId));
    });
    dialog.addEventListener("keydown", (event) => {
      if (event.target.closest("dialog") !== dialog || event.target.closest("input, textarea, select, [contenteditable], .dv-gal-wrap, .dv-similar, .leaflet-container")) return;
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (step && stepOffer(step)) event.preventDefault();
    });
    let start = null;
    dialog.addEventListener("touchstart", (event) => {
      const touch = event.touches[0];
      const rail = event.target.closest(".offer-nav-prices");
      const scrollable = rail && rail.scrollWidth > rail.clientWidth;
      start = event.touches.length === 1 && !scrollable && event.target.closest("#detailOffers, .dv-head")
        ? [touch.clientX, touch.clientY] : null;
    }, { passive: true });
    dialog.addEventListener("touchend", (event) => {
      if (!start) return;
      const touch = event.changedTouches[0];
      const dx = touch.clientX - start[0], dy = touch.clientY - start[1];
      start = null;
      if (Math.abs(dx) >= 46 && Math.abs(dx) > Math.abs(dy) * 1.5) stepOffer(dx < 0 ? 1 : -1);
    }, { passive: true });
    dialog.addEventListener("touchcancel", () => { start = null; });
  }

  let similarIntersection = null, similarResize = null;

  function clearDetailSimilar() {
    similarIntersection?.disconnect();
    similarResize?.disconnect();
    similarIntersection = similarResize = null;
  }

  function similarCardHTML(item) {
    const address = [item.settlement, item.street && [item.street, item.house].filter(Boolean).join(", ")].filter(Boolean).join(" · ")
      || (item.complex ? `ЖК ${item.complex}` : item.district || "");
    const distance = item.distance_m < 10 ? "Рядом"
      : `${item.approximate ? "≈ " : ""}${item.distance_m < 1000 ? `${num(item.distance_m)} м` : `${num(item.distance_m / 1000, 1)} км`}`;
    const label = item.same_house ? "В этом доме" : distance;
    const photo = item.photo
      ? `<span class="dv-similar-image" aria-hidden="true"><img src="${esc(item.preview || thumb(item.photo))}" data-full="${esc(item.photo)}" loading="lazy" decoding="async" alt=""></span>`
      : `<span class="dv-similar-image item-photo none">${LOGO}<span>Фото у агента</span></span>`;
    return `<li><button type="button" class="dv-similar-card${item.photo ? " with-photo" : ""}" data-similar-id="${esc(item.id)}">
      ${photo}
      <span class="dv-similar-info">
        <strong>${esc(fmtPrice(item.price, item.deal))}</strong>
        <span class="dv-similar-title">${esc(item.title)}</span>
        ${address ? `<span class="dv-similar-address">${esc(address)}</span>` : ""}
        <span class="dv-similar-label${item.strely ? " partner" : ""}">${esc(label)}${item.strely ? " · Стрелы" : ""}</span>
      </span></button></li>`;
  }

  function renderDetailSimilar(section, items, restore) {
    section.setAttribute("aria-labelledby", "dvSimilarTitle");
    section.innerHTML = `<div class="dv-similar-head"><h2 id="dvSimilarTitle">Похожие объекты</h2>
      <div class="dv-similar-controls">
        <button type="button" data-similar-step="-1" aria-label="Предыдущие похожие объекты" aria-controls="dvSimilarRail">${ic("chevron-left")}</button>
        <button type="button" data-similar-step="1" aria-label="Следующие похожие объекты" aria-controls="dvSimilarRail">${ic("chevron")}</button>
      </div></div>
      <ul class="dv-similar-rail" id="dvSimilarRail">${items.map(similarCardHTML).join("")}</ul>`;
    const rail = section.querySelector(".dv-similar-rail");
    const controls = section.querySelector(".dv-similar-controls");
    const [prev, next] = controls.querySelectorAll("button");
    const update = () => {
      const end = rail.scrollWidth - rail.clientWidth;
      controls.hidden = end <= 2;
      prev.disabled = rail.scrollLeft <= 2;
      next.disabled = rail.scrollLeft >= end - 2;
    };
    const scroll = (direction) => {
      const first = rail.firstElementChild;
      if (!first?.nextElementSibling) return;
      const step = first.nextElementSibling.offsetLeft - first.offsetLeft;
      rail.scrollBy({ left: direction * step, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
    };
    rail.addEventListener("scroll", update, { passive: true });
    if (window.ResizeObserver) {
      similarResize = new ResizeObserver(update);
      similarResize.observe(rail);
    }
    section.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (button?.dataset.similarStep) scroll(Number(button.dataset.similarStep));
      if (button?.dataset.similarId) {
        const id = Number(button.dataset.similarId);
        openDetail(id, { push: true, similar: { scroll: rail.scrollLeft, selectedId: id } });
      }
    });
    section.addEventListener("keydown", (event) => {
      const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (step) { event.preventDefault(); scroll(step); }
    });
    if (restore?.similar) {
      rail.scrollLeft = restore.similar.scroll;
      $("detail").scrollTop = restore.top;
      rail.querySelector(`[data-similar-id="${restore.similar.selectedId}"]`)?.focus({ preventScroll: true });
    }
    update();
  }

  function watchDetailSimilar(id, restore) {
    const section = $("detailBody").querySelector(".dv-similar");
    if (!section) return;
    const load = async () => {
      const result = await call(`/api/listings/${id}/similar`);
      if (!section.isConnected || !$("detail").open) return;
      if (result.ok && result.data.items?.length) renderDetailSimilar(section, result.data.items, restore);
      else section.remove();
    };
    if (restore?.similar || !window.IntersectionObserver) { load(); return; }
    similarIntersection = new IntersectionObserver(([entry], observer) => {
      if (!entry.isIntersecting) return;
      observer.disconnect();
      load();
    }, { root: $("detail"), rootMargin: "160px 0px" });
    similarIntersection.observe(section);
  }

  async function openDetail(id, opts = {}) {
    const dlg = $("detail");
    const body = $("detailBody");
    if (dlg.hasAttribute("data-detail-preview")) {
      dlg.removeAttribute("open");
      dlg.removeAttribute("data-detail-preview");
    }
    const request = ++detailRequest;
    if (opts.push && openedId && dlg.open && openedId !== id) {
      detailStack.push({ id: openedId, top: dlg.scrollTop, similar: opts.similar });
    }
    if (!dlg.open) detailStack = [];
    if (!dlg.open || opts.fromSearch || !detailGroup?.offers.some((offer) => offer.id === id)) {
      detailGroup = opts.group || null;
      matchedOffers = detailGroup ? new Set(detailGroup.offers.filter((offer) => offer.matches).map((offer) => offer.id)) : null;
    }
    openedId = id;
    $("detailBack").hidden = !detailStack.length;
    setOpenParam(id);
    clearDetailMap();
    clearDetailSimilar();
    const pre = opts.preview || known.get(id);
    const fb = $("detailFav");
    fb.disabled = true;
    delete fb.dataset.fav;
    body.setAttribute("aria-busy", "true");
    if (pre) {
      body.innerHTML = detailHTML({ ...pre, market: pre.offer_group ? null : pre.market,
        phones_masked: null, history: [], loading: true, initialPreview: !!opts.preview });
      body.dataset.previewRenderMs = String(Math.round(performance.now()));
    } else {
      body.innerHTML = `<div class="d-loading">${LOGO}<p id="dTitle">${pre ? esc(pre.title) : "Открываем объект…"}</p></div>`;
    }
    openDlg(dlg);
    renderDetailOffers(opts.deal || pre?.deal || detailGroup?.deal || state.deal);
    dlg.scrollTop = 0;
    const [r] = await Promise.all([
      readLatest("detail", `/api/listings/${id}`, (url, options) => call(url, undefined, "GET", options)),
      opts.metaReady,
    ]);
    if (request !== detailRequest) return;  // пока грузилось, открыли другой объект или закрыли окно
    body.removeAttribute("aria-busy");
    if (r.ok) {
      if (r.data.id && r.data.id !== id) {
        id = openedId = r.data.id;
        setOpenParam(id);
      }
      // Подменяем содержимое без прыжка: та же прокрутка, мягкое проявление догруженного
      const top = dlg.scrollTop;
      const { offer_group: group, ...listing } = r.data;
      if (group) {
        const ordered = new Map(group.offers.map((offer) => [offer.id, offer]));
        const offers = [];
        for (const previous of detailGroup?.offers || []) {
          if (ordered.has(previous.id)) offers.push(ordered.get(previous.id));
          ordered.delete(previous.id);
        }
        offers.push(...ordered.values());
        detailGroup = { deal: r.data.deal, offers: offers.map((offer) => ({ ...offer, matches: !matchedOffers || matchedOffers.has(offer.id) })) };
      } else detailGroup = null;
      known.set(id, { ...(known.get(id) || {}), ...listing });
      body.innerHTML = detailHTML(r.data);
      renderDetailOffers(r.data.deal);
      watchDetailMap(r.data);
      dlg.scrollTop = opts.restore?.top ?? top;
      watchDetailSimilar(id, opts.restore);
      if (!fb.innerHTML) fb.innerHTML = HEART;
      fb.disabled = false;
      fb.dataset.fav = id;
      fb.classList.toggle("on", !!r.data.favorite);
      fb.setAttribute("aria-label", r.data.favorite ? "Убрать из избранного" : "В избранное");
    } else if (r.status === 404) {
      body.innerHTML = EMBED
        ? `<p class="d-place">Этот объект уже сняли с продажи или удалили.</p>
          <button type="button" class="pill" data-close-dlg>Закрыть</button>`
        : `<p class="d-place">Этот объект уже сняли с продажи или обновили. Обновите список — он покажет актуальное.</p>
          <button type="button" class="pill" data-refresh-list>Обновить список</button>`;
      document.querySelectorAll(`.item[data-id="${id}"]`).forEach((el) => el.remove());
    } else {
      body.innerHTML = `<p class="d-place">Не получилось загрузить объект — похоже, пропала связь.</p>
        <button type="button" class="pill" data-retry="${id}">Повторить</button>`;
    }
  }

  // ─── вход и кабинет ─────────────────────────────────────────────────────
  function renderAccount() {
    const u = me();
    $("accountBtn").textContent = u ? "Кабинет" : "Войти";
    $("accountBtn").classList.toggle("on", !!u);

    const n = u ? u.favorites.length : 0;
    if ($("favBtn")) $("favBtn").innerHTML = `Избранное${n ? `<i class="nav-badge">${n}</i>` : ""}`;

    // 26.10 (Артём): блок с логотипом и числом объектов — всегда, и вошедшим (раньше вошедшим прятали — акт 14.10)
    if ($("heroLogin")) { $("heroLogin").hidden = !!u; $("heroCabinet").hidden = !u; }
    if (window.yaSelect) window.yaSelect(!!(u && u.is_admin));   // выделил адрес → «В Яндекс Картах»
    const unread = u ? u.unread || 0 : 0;
    $("bellMobile").hidden = !u;
    if (u && window.bellSet) window.bellSet(unread);   // колокольчик с числом (web/bell.js)

    $("optoutLink").hidden = false;   // 19.10 (приёмка п. 1): своя страница вместо бота — подтвердить или скрыть номер
    $("optoutLink").href = "/agent";
  }

  async function reloadMeta() {
    try { meta = await getJSON("/api/meta"); } catch { /* оставим как было */ }
    renderAccount();
  }

  // 18.10 (Артём): вход — большое окно в два шага (почта → код), слева — что даёт сервис и живые цифры
  let resendT = 0, lgMode = "email", phonePoll = 0, phoneTick = 0;
  function loginStep(n) {
    const ph = lgMode === "phone";
    $("phoneForm").hidden = !(ph && n === 1);
    $("phoneCall").hidden = !(ph && n === 2);
    $("emailForm").hidden = !(!ph && n === 1 && meta.email_login);
    $("codeForm").hidden = !(!ph && n === 2);
    $("lgS1").textContent = ph ? "1 · Номер" : "1 · Почта";
    $("lgS2").textContent = ph ? "2 · Звонок" : "2 · Код из письма";
    $("lgTabs").hidden = !(meta.phone_login && meta.email_login) || n !== 1;
    $("lgTabs").querySelectorAll("[data-lt]").forEach((b) => { const on = b.dataset.lt === lgMode; b.classList.toggle("on", on); b.setAttribute("aria-selected", on); });
    $("lgS1").classList.toggle("on", n === 1); $("lgS2").classList.toggle("on", n === 2);
    $("lgS1").classList.toggle("done", n === 2);
    $("loginDlg").classList.toggle("step2", n === 2);
  }
  function resendTimer(sec = 60) {
    const b = $("lgResend");
    clearInterval(resendT);
    b.disabled = true;
    const tick = () => { b.textContent = sec > 0 ? `Отправить ещё раз через ${sec} с` : "Отправить ещё раз"; b.disabled = sec > 0; if (sec-- <= 0) clearInterval(resendT); };
    tick(); resendT = setInterval(tick, 1000);
  }
  async function loginStats() {
    const box = $("lgStats");
    try {
      const s = await getJSON("/api/stats");
      const cell = (n, t) => (n ? `<span><b>${num(n)}</b>${t}</span>` : "");
      box.innerHTML = cell(s.sale_offers, "в продаже") + cell(s.rent_offers, "в аренде") + cell(s.new_offers_24h, "новых за сутки");
      box.hidden = !box.innerHTML;
    } catch { box.hidden = true; }
  }
  function stopPhone() { clearInterval(phonePoll); clearInterval(phoneTick); }
  // 18.10: вход по номеру — звонок со своего номера (SMS.ru), номер сразу «Проверенный агент»
  async function phoneStart(phone) {
    if (!consentOk()) return;
    const btn = $("phoneForm").querySelector(".lg-go");
    btn.disabled = true; btn.textContent = "Готовим номер для звонка…";
    $("loginErr").hidden = true;
    const r = await call("/api/auth/phone", { phone, consent: true, terms: true, ...agentOpts() });
    btn.disabled = false; btn.textContent = "Войти звонком";
    if (!r.ok) { loginError(r.data.detail || "Не получилось — попробуйте ещё раз или войдите по почте."); return; }
    const { tid, call_phone: to, call_pretty: pretty, phone: ph, ttl } = r.data;
    let left = ttl || 300;
    loginStep(2);
    $("loginLead").innerHTML = `Позвоните с номера <b>${esc(ph)}</b> — и вы внутри.`;
    $("phoneCall").innerHTML = `<div class="pv-card lg-call">
        <span class="pv-step">Позвоните на номер</span>
        <a class="pv-num" href="tel:${esc(to)}">${esc(pretty)}</a>
        <div class="pv-acts"><a class="pill" href="tel:${esc(to)}">${ic("phone")}Позвонить</a>
          <button type="button" class="chip" data-copy-call="${esc(to)}">Скопировать номер</button></div>
        <p class="pv-wait"><span class="pv-dot"></span><span>Ждём звонок · <b id="lgLeft"></b></span></p>
        <small class="note">Звонок бесплатный и сбросится сам, говорить ничего не нужно. С компьютера — позвоните с телефона на этот номер.</small></div>
      <button type="button" class="lg-link" id="lgPhoneBack">← Другой номер</button>`;
    const show = () => { const el = $("lgLeft"); if (el) el.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`; };
    show();
    stopPhone();
    phoneTick = setInterval(() => { left = Math.max(0, left - 1); show(); }, 1000);
    phonePoll = setInterval(async () => {
      const ao = agentOpts();
      const s = await call(`/api/auth/phone?tid=${encodeURIComponent(tid)}${ao.agent ? "&agent=1" : ""}`);
      if (!s.ok) return;
      if (s.data.status === "ok" || s.data.status === "used") { stopPhone(); $("phoneCall").querySelector(".pv-wait").innerHTML = `${ic("check-circle")}<b>Номер подтверждён — входим…</b>`; await afterLogin(); return; }
      if (s.data.status === "expired" || left <= 0) {
        stopPhone();
        $("phoneCall").innerHTML = `<div class="pv-card"><p class="pv-err">Время вышло — звонка не было.</p>
          <button type="button" class="pill" id="lgPhoneAgain">Начать заново</button></div>`;
        $("lgPhoneAgain").addEventListener("click", () => phoneStart(ph));
      }
    }, 3000);
  }
  function openLogin(lead) {
    lgMode = meta.phone_login ? "phone" : "email";
    stopPhone();
    $("loginLead").innerHTML = lead || `Номера агентов открываются после входа. Новым — <b>${meta.trial_days || 14} дней бесплатно</b>.`;
    document.querySelectorAll("#loginDlg [data-lic]").forEach((el) => { el.outerHTML = ic(el.dataset.lic); });
    loginStats();
    $("tgLogin").hidden = !meta.tg_login;
    loginStep(1);
    document.querySelector("#loginDlg .or").hidden = !(meta.tg_login && (meta.email_login || meta.phone_login));
    $("promoBox").hidden = !meta.promo_login;
    $("tgWait").hidden = true;
    $("loginErr").hidden = true;
    if (!meta.tg_login && !meta.email_login && !meta.promo_login && !meta.phone_login) {
      $("loginLead").textContent = "Вход скоро откроется.";
    }
    openDlg($("loginDlg"));
  }

  function loginError(text) {
    $("loginErr").textContent = text;
    $("loginErr").hidden = false;
  }

  // Вход/подтверждение номера через бота: открываем Telegram и ждём подтверждения
  async function startTelegram(link) {
    if (!link && !consentOk()) return;
    const w = window.open("", "_blank");  // открываем сразу, иначе браузер заблокирует окно
    const r = await call("/api/auth/tg/start", link ? { link: true } : { consent: true, terms: true, ...agentOpts() });
    if (!r.ok) {
      if (w) w.close();
      if (!$("loginDlg").open) openLogin();
      loginError(r.data.detail || "Не получилось. Попробуйте ещё раз.");
      return;
    }
    if (w) w.location = r.data.url; else window.location.href = r.data.url;
    if (!$("loginDlg").open) openLogin(link ? "Подтверждаем номер через Telegram." : undefined);
    $("tgWait").hidden = false;
    $("tgWait").innerHTML = `В Telegram нажмите <b>«Старт»</b>, затем <b>«📱 Поделиться номером»</b>. Это окно обновится само.<br>
      Telegram не открылся? <a href="${esc(r.data.url)}" target="_blank" rel="noopener">Открыть бота</a>`;
    clearInterval(tgPoll);
    const started = Date.now();
    tgPoll = setInterval(async () => {
      if (Date.now() - started > 30 * 60 * 1000) { clearInterval(tgPoll); return; }
      const st = await call(`/api/auth/tg/status?t=${encodeURIComponent(r.data.token)}${agentOpts().agent ? "&agent=1" : ""}`);
      if (st.ok && st.data.status === "ok") {
        clearInterval(tgPoll);
        await afterLogin();
      } else if (st.data.status === "expired") {
        clearInterval(tgPoll);
        loginError("Время входа вышло — нажмите «Войти через Telegram» ещё раз.");
      } else if (st.data.status === "error") {
        clearInterval(tgPoll);
        loginError("Этот Telegram уже привязан к другому аккаунту.");
      }
    }, 2000);
  }

  // 17.10 (Артём): после входа без ручного обновления не появлялись меню, кабинет, номера — страница собрана для гостя.
  // Теперь просто перезагружаем её (открытый объект и фильтры — в адресе), «Вы вошли» показываем уже после загрузки.
  async function afterLogin() {
    if ($("loginDlg").open) closeDlg($("loginDlg"));
    const next = { fav: "/work", cabinet: "/cabinet", agent: "/my", num: "/agent", support: "/contacts#feedback" }[ss("loginNext")];
    try { sessionStorage.setItem("justIn", "1"); sessionStorage.removeItem("loginNext"); } catch { /* */ }
    if (next) { location.replace(next); return; }
    const u = new URL(location.href);
    u.searchParams.delete("login");
    location.replace(u.toString());
  }
  function ss(k) { try { return sessionStorage.getItem(k); } catch { return null; } }
  if (ss("justIn")) { try { sessionStorage.removeItem("justIn"); } catch { /* */ } setTimeout(() => toast("Вы вошли"), 400); }

  // «Приведи коллегу» (25.10: без бонуса — просто ссылка коллеге)
  function refHTML(r) {
    const link = `${location.origin}/?ref=${r.code}`;
    const text = `Пользуюсь 1+1 — все объекты Краснодара из риелторских чатов в одном поиске, с картой и номерами агентов. Попробуй: ${link}`;
    return `<div class="cab-ref">
      <p class="note">Отправьте ссылку коллеге-риелтору. ${r.days > 0 ? `Когда он войдёт и подтвердит свой номер агента, вам добавится ${r.days} дней доступа.` : "Новым — 14 дней бесплатно."}
        ${r.invited ? `Пришли по ссылке: ${r.invited}, подтвердили номер: ${r.rewarded}.` : ""}</p>
      <div class="cab-ref-row"><input readonly value="${esc(link)}" aria-label="Ваша ссылка">
        <button type="button" class="pill light" data-copy-ref="${esc(link)}">Копировать</button>
        <button type="button" class="pill light" data-share-text="${esc(text)}">Поделиться</button></div></div>`;
  }

  function renderCabinet() {
    const u = me();
    if (!u) { closeDlg($("cabinetDlg")); return; }
    const name = u.name || u.email || (u.tg_username && "@" + u.tg_username) || "Коллега";
    const sub = [u.name && u.email, u.tg_username && "@" + u.tg_username].filter(Boolean).join(" · ");
    const now = Date.now() / 1000;
    const left = u.access_until ? Math.max(0, Math.ceil((u.access_until - now) / 86400)) : 0;
    let badge, bar = "";
    if (u.is_admin) badge = `<span class="cab-badge admin">Администратор</span>`;
    else if (u.access) {
      badge = `<span class="cab-badge ok">Доступ до ${esc(fmtDay(u.access_until))}</span>`;
      bar = `<div class="cab-bar" title="Осталось ${left} ${plural(left, "день", "дня", "дней")}"><i style="width:${Math.min(100, left / 7 * 100)}%"></i></div>
        <p class="cab-left">Осталось ${left} ${plural(left, "день", "дня", "дней")}</p>`;
    } else badge = `<span class="cab-badge off">Доступа к номерам нет</span>`;
    const promoUser = !u.tg_username && !u.email;
    const confirm = !u.phone_confirmed && meta.tg_login
      ? `<button type="button" class="pill wide" data-tglink>${promoUser ? "Привязать Telegram" : "Подтвердить номер через Telegram"}${u.trial_used || promoUser ? "" : ` — ${meta.trial_days} дней бесплатно`}</button>` : "";
    const tile = (icon, label, attrs, count) => `<${attrs.startsWith("href") ? "a" : "button type=\"button\""} class="cab-tile2" ${attrs}>
        <i>${icon}</i><span>${label}</span>${count ? `<b>${count}</b>` : ""}</${attrs.startsWith("href") ? "a" : "button"}>`;
    const views = u.views_limit ? `<p class="note">Открыто номеров за сутки: ${u.views_today} из ${u.views_limit}.</p>` : "";
    $("cabinetBody").innerHTML = `
      <div class="cab-head">
        <div class="cab-ava">${esc((name.trim()[0] || "1").toUpperCase())}</div>
        <div class="cab-who"><h2 id="cabTitle">${esc(name)}</h2>${sub ? `<p class="note">${esc(sub)}</p>` : ""}${badge}</div>
      </div>
      ${bar}${views}
      <div class="cab-grid">
        ${tile("♡", "Избранное", 'id="cabFav"', u.favorites.length || "")}
        ${tile("🔔", "Уведомления", 'href="/notifications"', u.unread || "")}
        ${tile("📅", "Планер", 'href="/planner"')}
        ${tile("📁", "Подборки", 'href="/picks"')}
        ${u.is_admin ? tile("🙋", "Запросы", 'href="/requests"') : ""}
        ${tile("📊", "Аналитика", 'href="/market"')}
        ${tile("🏷", "Мои объекты", 'href="/my"')}
        ${u.is_admin ? tile("⚙", "Админка", 'href="/admin"') : ""}
      </div>
      ${u.is_admin ? `<div class="cab-admin" id="cabAdmin"><div class="cab-stats">${"<div class=\"skel\"><i></i></div>".repeat(8)}</div></div>` : ""}
      ${confirm}
      ${u.is_admin ? "" : `<div class="cab-pay"><div><b>Подписка</b><span>${meta.prices || `${meta.price} ₽ за ${meta.period_days} дней`} — номера агентов и все инструменты</span></div>
        ${meta.payments ? `<button type="button" class="pill" data-pay>Оплатить</button>` : `<span class="note">скоро</span>`}</div>`}
      <div class="cab-accs">
        <details class="dv-acc"><summary><span class="dv-acc-ic">🔔</span><span class="dv-acc-t">Слежу за поисками</span><span class="dv-acc-h" id="cabSavedN"></span></summary>
          <div class="dv-acc-b"><div class="cab-saved" id="cabSaved"></div></div></details>
        ${u.ref && u.ref.days > 0 ? `<details class="dv-acc"><summary><span class="dv-acc-ic">🎁</span><span class="dv-acc-t">Приведи коллегу — +${u.ref.days} дней</span>
          <span class="dv-acc-h">${u.ref.rewarded ? `+${u.ref.rewarded * u.ref.days} дн.` : ""}</span></summary><div class="dv-acc-b">${refHTML(u.ref)}</div></details>` : ""}
        <details class="dv-acc"><summary><span class="dv-acc-ic">🎟</span><span class="dv-acc-t">Промокод</span></summary><div class="dv-acc-b">
          <form class="inline-form" id="promoForm"><input id="promoInput" autocomplete="off" placeholder="Введите промокод" aria-label="Промокод">
            <button type="submit" class="pill light">Применить</button></form><p class="note" id="promoMsg" hidden></p></div></details>
      </div>
      <div class="cab-foot"><button type="button" class="ghost" id="logoutBtn">Выйти</button>
        <button type="button" class="pill light" data-close>Закрыть</button></div>`;
    openDlg($("cabinetDlg"));
    if (u.is_admin) loadAdminStats();
    loadSaved();
  }

  // Подписки на поиск: письмо, когда появились новые объекты
  async function loadSaved() {
    const r = await call("/api/saved");
    const box = $("cabSaved");
    if (!box || !r.ok) return;
    const items = r.data.items || [];
    if ($("cabSavedN")) $("cabSavedN").textContent = items.length || "";
    box.innerHTML = (items.length
      ? `<ul class="saved-list">${items.map((x) => `<li><a href="${esc(x.url)}">${esc(x.title)}</a>
          <button type="button" class="ghost" data-unsave="${x.id}" aria-label="Не следить">✕</button></li>`).join("")}</ul>`
      : `<p class="note">Настройте фильтры и нажмите «🔔 Следить» — пришлём письмо, когда появятся новые объекты.</p>`);
  }

  // Сводка для администратора прямо в кабинете
  async function loadAdminStats() {
    const r = await call("/api/admin/overview");
    const box = $("cabAdmin");
    if (!box || !r.ok) return;
    const o = r.data;
    const tile = (n, label, warn) => `<div class="cab-tile${warn ? " warn" : ""}"><b>${esc(num(n))}</b><span>${esc(label)}</span></div>`;
    box.querySelector(".cab-stats").innerHTML = [
      tile(o.users, "пользователей"), tile(o.users_access, "с доступом"), tile(o.users_paid, "оплатили"),
      tile(o.complaints_new, "новых жалоб", o.complaints_new > 0), tile(o.listings, "объектов на сайте"),
      tile(o.queue, "ждут разбора"), tile(o.views_24h, "открытий номеров за сутки"), tile(o.optouts, "скрытых номеров"),
    ].join("");
  }

  // Статус по объекту: нажали тот же — сняли
  async function setCrm(id, status, btn) {
    const cur = myStatus(id);
    const next = cur === status ? "" : status;
    const r = await call(`/api/notes/${id}`, { status: next });
    if (!r.ok) { toast("Не получилось сохранить статус"); return; }
    if (me()) { me().statuses = me().statuses || {}; if (next) me().statuses[id] = next; else delete me().statuses[id]; }
    const o = known.get(id);
    if (o) o.status = next || null;
    btn.parentElement.querySelectorAll("[data-crm]").forEach((b) => b.classList.toggle("on", b.dataset.crm === next));
    const card = document.querySelector(`.item[data-id="${id}"]`);
    if (card && o) card.outerHTML = itemHTML(o);
    favItems = [];
    toast(next ? `Статус: ${STATUSES[next]}` : "Статус снят", 1800);
  }

  // ─── 19.10: «Следить» из карточки — за ЖК, за этим домом или за ценой этого объекта ─────────────
  let watchId = 0;
  function openWatch(id) {
    if (!me()) { openLogin("Чтобы следить за ЖК или домом, войдите."); return; }
    const o = known.get(id) || {};
    watchId = id;
    const rent = o.deal === "rent";
    const opts = [];
    if (o.complex) opts.push(["cx", `Новые объекты в ЖК ${o.complex}`]);
    if (o.street && o.house) opts.push(["house", `Новые объекты в этом доме — ул. ${o.street}, ${o.house}`]);
    else if (o.street) opts.push(["street", `Новые объекты на улице ${o.street}`]);
    opts.push(["price", "Цена этого объекта — сообщить, когда снизят"]);
    $("watchInfo").textContent = o.title || "";
    $("watchOpts").innerHTML = opts.map(([k, t], i) => `<label class="watch-opt"><input type="radio" name="scope" value="${k}"${i ? "" : " checked"}><span>${esc(t)}</span></label>`).join("");
    const f = $("watchForm");
    $("watchRoomsT").textContent = o.room_kind === "studio" || o.rooms === 0 ? "Только студии" : o.rooms ? `Только ${o.rooms}-комнатные` : "Только такие же по комнатам";
    f.same_rooms.parentElement.hidden = o.rooms == null;
    $("watchPriceT").textContent = rent ? "Цена до, тыс. ₽/мес (пусто — любая)" : "Цена до, млн ₽ (пусто — любая)";
    f.price.dataset.money = rent ? "rent" : "sale";
    f.price.value = o.price ? String(+(o.price / (rent ? 1000 : 1e6)).toFixed(rent ? 0 : 2)).replace(".", ",") : "";
    const sync = () => { $("watchMore").hidden = f.scope.value === "price"; };
    f.onchange = sync; sync();
    openDlg($("watchDlg"));
  }
  async function saveWatch() {
    const o = known.get(watchId) || {};
    const f = $("watchForm");
    const scope = f.scope.value;
    if (scope === "price") {   // за ценой конкретного объекта — это избранное: снижение цены приходит уведомлением
      closeDlg($("watchDlg"));
      if (!(me().favorites || []).includes(watchId)) await toggleFavorite(watchId);
      toast("Следим за ценой — сообщим, когда её снизят (объект в «Избранном»).", 4000);
      return;
    }
    const p = new URLSearchParams();
    p.set("deal", o.deal || "sale");
    if (o.type) p.set("type", o.type === "new" ? "flat" : o.type);
    if (f.same_rooms.checked && o.rooms != null && !f.same_rooms.parentElement.hidden) p.set("rooms", String(Math.min(o.rooms, 4)));
    const pv = window.moneyRub ? window.moneyRub(f.price.value, o.deal) : null;   // «5», «5000», «5000000» — одно и то же
    if (pv != null) p.set("price_max", pv);
    if (scope === "cx") p.set("complex", o.complex);
    if (scope === "house" || scope === "street") { p.set("street", o.street); if (scope === "house") p.set("house", o.house); }
    // адрес страницы для «Показать» в уведомлении — те же фильтры, что понимает главная
    const page = new URLSearchParams();
    if (o.deal === "rent") page.set("deal", "rent");
    if (p.get("type")) page.set("type", p.get("type"));
    if (p.get("rooms")) page.set("rooms", p.get("rooms"));
    if (pv != null) page.set("pmax", String(pv));
    if (scope === "cx") page.set("complex", o.complex);
    if (p.get("street")) { page.set("street", p.get("street")); if (p.get("house")) page.set("house", p.get("house")); }
    const r = await call("/api/saved", { query: p.toString(), page: `?${page}` });
    toast(r.data.text || r.data.detail || "Не получилось.", 4000);
    if (r.ok) { closeDlg($("watchDlg")); reloadMeta(); loadSavedSearches(); }
  }

  async function toggleFavorite(id) {
    if (!me()) { openLogin("Чтобы сохранять объекты в избранное, войдите."); return; }
    const r = await call(`/api/favorites/${id}`, {});
    if (!r.ok) { toast(r.data.detail || "Не получилось — попробуйте ещё раз."); return; }
    toast(r.data.favorite ? "♥ Добавлено в избранное" : "Убрано из избранного");
    const list = me().favorites;
    const i = list.indexOf(id);
    if (r.data.favorite && i < 0) list.push(id);
    if (!r.data.favorite && i >= 0) list.splice(i, 1);
    renderAccount();
    document.querySelectorAll(`[data-fav="${id}"]`).forEach((b) => {
      b.classList.toggle("on", r.data.favorite);
      b.classList.remove("pop"); void b.offsetWidth; b.classList.add("pop");
      b.setAttribute("aria-label", r.data.favorite ? "Убрать из избранного" : "В избранное");
      if (r.data.favorite && b.offsetParent) burst(b);
    });
    if (favMode && !r.data.favorite) loadList();
  }

  // Искры вокруг сердца, как в приложениях Apple
  function burst(el) {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || !el.animate) return;
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    const colors = ["#e2a596", "#f3e8bc", "#e3cb8f", "#e2a596"];
    for (let i = 0; i < 10; i++) {
      const p = document.createElement("i");
      p.className = "spark";
      p.style.left = `${cx}px`; p.style.top = `${cy}px`;
      p.style.background = colors[i % colors.length];
      document.body.appendChild(p);
      const a = (Math.PI * 2 * i) / 10 + Math.random() * 0.4;
      const d = 22 + Math.random() * 16;
      p.animate([
        { transform: "translate(-50%,-50%) scale(1)", opacity: 1 },
        { transform: `translate(calc(-50% + ${Math.cos(a) * d}px), calc(-50% + ${Math.sin(a) * d}px)) scale(.2)`, opacity: 0 },
      ], { duration: 560 + Math.random() * 200, easing: "cubic-bezier(.2,.9,.25,1)" }).onfinish = () => p.remove();
    }
  }

  function setFavMode(on) {
    if (on && !me()) { openLogin("Чтобы сохранять объекты в избранное, войдите."); return; }
    favMode = on;
    document.body.classList.toggle("fav-mode", on);   // в избранном кнопки поиска (сортировка, «Горячее», «Следить») не нужны
    setTab(on ? "fav" : (state.view === "map" ? "map" : "list"));
    if (on && state.view === "map") { state.view = "list"; syncControls(); applyView(); }
    document.querySelector(".filters").hidden = on;
    $("searchForm").hidden = on;
    loadList();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function pay() {
    const r = await call("/api/pay", {});
    if (r.ok && r.data.url) { window.location.href = r.data.url; return; }
    alert(r.data.detail || "Оплата скоро появится.");
  }

  // ─── события ────────────────────────────────────────────────────────────
  function toggle(list, value) {
    const i = list.indexOf(value);
    if (i >= 0) list.splice(i, 1); else list.push(value);
  }


  function bind() {
    $("searchForm").addEventListener("submit", (e) => { e.preventDefault(); state.q = $("q").value; refresh(); });
    $("q").addEventListener("input", () => { state.q = $("q").value; refresh(350); });

    document.addEventListener("click", (e) => {
      const more = document.querySelector(".nav-more[open]");
      if (more && !more.contains(e.target)) more.open = false;   // «Ещё ▾» — закрыть при клике мимо
      const t = e.target.closest("button");
      if (!t) return;
      if (t.hasAttribute("data-view-toggle")) { switchView(state.view === "map" ? "list" : "map"); return; }
      if (t.dataset.fav) { e.stopPropagation(); toggleFavorite(Number(t.dataset.fav)); return; }
      if (t.dataset.crm) { setCrm(Number(t.dataset.id), t.dataset.crm, t); return; }
      if (t.dataset.cmp) { e.stopPropagation(); toggleCompare(Number(t.dataset.cmp)); return; }
      if (t.id === "savedToggle") {
        savedHidden = !savedHidden;
        try { localStorage.setItem("savedHidden", savedHidden ? "1" : "0"); } catch { /* */ }
        renderSaved(); return;
      }
      if (t.dataset.clientOpen) { openClientMenu(Number(t.dataset.clientOpen)); return; }
      if (t.dataset.clientAdd) { cmAdd(Number(t.dataset.clientAdd)); return; }
      if (t.dataset.fitAdd) {   // «Подходит вашим клиентам» → объект в подборку клиента
        t.disabled = true;
        call(`/api/clients/${t.dataset.fitAdd}/add`, { listing_id: Number(t.dataset.fitFor) }).then((r) => {
          if (!r.ok) { t.disabled = false; toast(r.data.detail || "Не получилось", 3500); return; }
          const row = t.closest(".pr-it");
          const section = t.closest(".dv-clients");
          row.classList.add("sent", "just");
          row.querySelector("[data-fit-state]").textContent = "Объект в подборке";
          const b = document.createElement("span");
          b.className = "sent-badge"; b.innerHTML = `${ic("check")}В подборке`;
          t.replaceWith(b);
          const remaining = section.querySelectorAll("[data-fit-add]").length;
          section.querySelector("[data-fit-count]").textContent = remaining ? `Подходит ${remaining}` : "В подборке";
          toast("Объект в подборке клиента", 2200);
        });
        return;
      }
      if (t.dataset.copyUrl !== undefined) {
        navigator.clipboard.writeText(t.dataset.copyUrl).then(() => toast("Ссылка на подборку скопирована"), () => prompt("Скопируйте ссылку:", t.dataset.copyUrl));
        window.pickSent && window.pickSent(t.dataset.copyUrl);
        return;
      }

      if (t.hasAttribute("data-close-dlg")) { t.closest("dialog").close(); return; }
      if (t.dataset.galStep) {
        const g = t.parentElement.querySelector(".dv-gal");
        g.scrollBy({ left: Number(t.dataset.galStep) * g.clientWidth * .8, behavior: "smooth" });
        return;
      }
      if (t.dataset.watchOpen) { openWatch(Number(t.dataset.watchOpen)); return; }
      if (t.hasAttribute("data-house-clear")) { state.street = state.house = ""; houseChip(); refresh(); return; }
    if (t.hasAttribute("data-desc-more")) { const box = t.closest(".dv-desc"); box.classList.toggle("clamp");
        t.textContent = box.classList.contains("clamp") ? "Читать полностью" : "Свернуть"; return; }
      if (t.dataset.adminAct) { adminAction(Number(t.dataset.id), t.dataset.adminAct, t.dataset.deal); return; }
      if (t.dataset.cardSeparate) { separateCard(t); return; }
      if (t.dataset.banPhone) { banPhone(t.dataset.banPhone); return; }
      if (t.dataset.pickOpen) { openPicks(Number(t.dataset.pickOpen)); return; }
      if (t.dataset.copyRef) { share(t.dataset.copyRef, "1+1 — поиск объектов Краснодара"); return; }
      if (t.dataset.cmpDel) { toggleCompare(Number(t.dataset.cmpDel)); if (cmp.length >= 2) openCompare(); else closeDlg($("cmpDlg")); return; }
      if (t.id === "cmpOpen") { location.href = "/compare"; return; }   // 17.10: сравнение — отдельная страница
      if (t.id === "cmpClear") { const ids = cmp; cmp = []; cmpSave(); ids.forEach((id) => document.querySelectorAll(`[data-cmp="${id}"]`).forEach((b) => b.classList.remove("on"))); renderCmpBar(); return; }
      if (t.dataset.crmFilter !== undefined) { favStatus = t.dataset.crmFilter; loadList(false, true); return; }
      if (t.hasAttribute("data-login")) { openLogin(); return; }
      if (t.dataset.hideOpen) { openHide(Number(t.dataset.hideOpen)); return; }
      if (t.dataset.hideReason) { hideListing(Number(t.dataset.id), t.dataset.hideReason); return; }
      if (t.dataset.share) {
        const o = known.get(Number(t.dataset.share));
        share(`${location.origin}/?open=${t.dataset.share}`, o ? `${o.title} — ${fmtPrice(o.price, o.deal)}` : "Объект на 1+1");
        return;
      }
      if (t.dataset.openId) { openDetail(Number(t.dataset.openId), { push: true }); return; }
      if (t.dataset.geoEdit) { openGeoEdit(Number(t.dataset.geoEdit)); return; }
      if (t.dataset.geoOff || t.dataset.geoOn) { geoOffOn(Number(t.dataset.geoOff || t.dataset.geoOn), !!t.dataset.geoOff); return; }
      if (t.dataset.placeEdit) { openPlaceEdit(Number(t.dataset.placeEdit)); return; }
      if (t.dataset.saved) {
        const id = Number(t.dataset.saved);
        if (activeSaved === id) { activeSaved = 0; setHits(0); renderSaved(); $("resetBtn").click(); return; }
        applySaved(id);
        return;
      }
      if (t.id === "hitOff") { setHits(0); reloadList(); return; }
      if (t.dataset.unsaveChip) {
        const id = Number(t.dataset.unsaveChip);
        const s = savedList.find((x) => x.id === id);
        if (!confirm(`Больше не следить за поиском «${s ? s.title : ""}»?`)) return;
        call("/api/saved", { id }, "DELETE").then((r) => {
          if (!r.ok) { toast("Не получилось удалить"); return; }
          savedList = savedList.filter((x) => x.id !== id);
          if (activeSaved === id) { activeSaved = 0; setHits(0); }
          renderSaved();
          toast("Поиск удалён — уведомления по нему больше не придут");
        });
        return;
      }
      if (t.dataset.unsave) { call("/api/saved", { id: Number(t.dataset.unsave) }, "DELETE").then(loadSaved); return; }
      if (t.dataset.retry) { openDetail(Number(t.dataset.retry)); return; }
      if (t.hasAttribute("data-refresh-list")) { closeDlg($("detail")); reloadList(); return; }
      if (t.hasAttribute("data-sheet-close")) { closeSheet(); return; }
      if (t.dataset.tab) {
        const tab = t.dataset.tab;
        if (tab === "account") { if (me()) location.href = "/cabinet"; else openLogin(); return; }
        if (tab === "fav") { location.href = "/work"; return; }   // одно «Избранное» на весь сайт
        const go = () => {
          if (favMode) setFavMode(false);
          if (state.view !== tab) { state.view = tab; syncControls(); writeUrl(); applyView(); if (tab === "map") loadMap(); else loadList(); }
          else window.scrollTo({ top: 0, behavior: "smooth" });
          setTab(tab);
        };
        if (document.startViewTransition && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) document.startViewTransition(go);
        else go();
        return;
      }
      if (t.hasAttribute("data-tglink")) { startTelegram(!!me()); return; }
      if (t.hasAttribute("data-pay")) { pay(); return; }
      if (t.hasAttribute("data-close")) { closeDlg(t.closest("dialog")); return; }
      if (t.id === "favExit") { setFavMode(false); return; }
      if (t.id === "cabFav") { closeDlg($("cabinetDlg")); setFavMode(true); return; }
      if (t.id === "logoutBtn") {
        call("/api/auth/logout", {}).then(async () => {
          closeDlg($("cabinetDlg")); favMode = false; await reloadMeta(); setFavMode(false); toast("Вы вышли");
        });
        return;
      }
      if (t.dataset.deal) {
        if (state.deal === t.dataset.deal) return;
        state.deal = t.dataset.deal;
        state.priceMin = state.priceMax = "";  // млн ↔ тыс./мес — старые значения не подходят
      } else if (t.dataset.type) toggle(state.types, t.dataset.type);
      else if (t.dataset.room) toggle(state.rooms, Number(t.dataset.room));
      else if (t.dataset.district) toggle(state.districts, t.dataset.district);
      else if (t.dataset.complex) toggle(state.complexes, t.dataset.complex);
      else if (t.dataset.view) { switchView(t.dataset.view); return; }
      else return;
      syncControls();
      refresh();
    });

    // админ: история правок объекта и откат одной правки
    const ED_F = { district: "район", extra_districts: "второй район", complex: "ЖК", street: "улица", house: "дом", price: "цена",
      description: "описание", deal: "сделка", rooms: "комнаты", area: "площадь", floor: "этаж", point: "точка на карте" };
    const PT_SRC = { approx: "примерно", learned: "выучена", ok: "точно", pending: "ищется", manual: "ваша", feed: "из фида" };
    const edVal = (v) => (v == null || v === "" ? "—"
      : Array.isArray(v) && v.length === 4 && typeof v[0] !== "string" ? (v[0] == null ? "без точки" : `${(+v[0]).toFixed(5)}, ${(+v[1]).toFixed(5)} (${PT_SRC[v[2]] || v[2]})`)
      : Array.isArray(v) ? (v.join(", ") || "—") : String(v).slice(0, 80));
    async function loadEdits(id) {
      const box = document.getElementById(`dvEd${id}`);
      if (!box) return;
      const r = await call(`/api/admin/edits?listing=${id}`);
      const items = (r.ok && r.data.items) || [];
      box.innerHTML = items.length ? items.map((e) => `<div class="dv-ed${e.reverted ? " off" : ""}">
          <span><b>${esc(ED_F[e.field] || e.field)}</b>: ${esc(edVal(e.old))} → ${esc(edVal(e.new))}</span>
          <small>${esc(e.who)} · ${esc(new Date(e.ts * 1000).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }))}</small>
          ${e.reverted ? `<em>откачено</em>` : `<button type="button" class="chip" data-edit-revert="${e.id}" data-id="${id}">Откатить</button>`}</div>`).join("")
        : `<p class="note">Правок пока не было.</p>`;
    }
    // 02.11: открыли блок «Админ» — история правок подгружается сама (без лишней кнопки)
    document.addEventListener("toggle", (e) => {
      const d = e.target;
      if (!d.open || !d.classList || !d.classList.contains("admin")) return;
      const box = d.querySelector("[data-hist-auto]");
      if (box && !box.dataset.loaded) { box.dataset.loaded = "1"; loadEdits(Number(box.dataset.histAuto)); }
    }, true);
    // 02.11: решение по жалобе прямо из окна объекта
    document.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-cm-act]");
      if (!b) return;
      const a = b.dataset.cmAct;
      if (a === "hide" && !confirm("Снять объект с сайта? Повтор этого поста его не вернёт. Вернуть можно в админке → «Жалобы».")) return;
      b.disabled = true;
      const r = await call("/api/admin/complaints", { id: Number(b.dataset.c), action: a });
      if (!r.ok) { b.disabled = false; toast(r.data.detail || "Не получилось"); return; }
      toast({ keep: "Жалоба отклонена — объект остаётся", done: "Отмечено: исправлено", hide: "Объект снят с сайта", restore: "Объект снова на сайте" }[a] || "Готово", 2600);
      await openDetail(Number(b.dataset.id));
      const acc2 = document.querySelector("#detail details.dv-acc.admin");
      if (acc2) acc2.open = true;
      if (a === "hide" || a === "restore") refresh();
    });
    document.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-hist-load], [data-edit-revert]");
      if (!b) return;
      if (b.dataset.histLoad) { loadEdits(Number(b.dataset.histLoad)); return; }
      if (!confirm("Откатить эту правку? Вернётся прежнее значение.")) return;
      const r = await call("/api/admin/edits", { id: Number(b.dataset.editRevert) });
      toast(r.ok && r.data.ok ? "Откатили" : "Эту правку откатить нельзя");
      if (r.ok && r.data.ok) { await openDetail(Number(b.dataset.id)); loadEdits(Number(b.dataset.id)); }
    });

    // админ: удалить фото у объекта
    document.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-photo-del]");
      if (!b) return;
      if (!confirm("Удалить это фото у объекта? Из фида и чатов оно больше не вернётся.")) return;
      const id = Number(b.dataset.id);
      const r = await call(`/api/admin/listings/${id}/action`, { action: "photo", url: b.dataset.photoDel });
      if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
      b.parentElement.remove();
      const o = known.get(id);
      if (o) o.photos = r.data.photos;
      toast("Фото удалено");
    });

    // журнал работы: вид записи, записать, удалить
    document.addEventListener("click", async (e) => {
      const op = e.target.closest("[data-wk-open]");
      if (op) {
        const f = op.closest("[data-wk]").querySelector("[data-wk-add]");
        f.hidden = false; op.hidden = true;
        if (window.Pick) { const sel = f.querySelector("select[name=to]"); if (sel) Pick.select(sel, { searchPlaceholder: "Клиент или подборка" }); }
        f.text.focus();
        return;
      }
      const cn = e.target.closest("[data-wk-cancel]");
      if (cn) {
        const f = cn.closest("[data-wk-add]");
        const opener = f.closest("[data-wk]").querySelector("[data-wk-open]");
        f.hidden = true; f.reset(); opener.hidden = false; opener.focus();
        return;
      }
      const k = e.target.closest("[data-wk-kind]");
      if (k) {
        k.parentElement.querySelectorAll("[data-wk-kind]").forEach((b) => { b.classList.toggle("on", b === k); b.setAttribute("aria-checked", String(b === k)); });
        return;
      }
      const del = e.target.closest("[data-wk-del]");
      if (!del) return;
      if (!confirm("Удалить запись из журнала?")) return;
      const id = Number(del.dataset.id);
      await call("/api/worklog", { id: Number(del.dataset.wkDel) }, "DELETE");
      const r = await call(`/api/worklog?listing=${id}`);
      if (r.ok) refreshJournal(id, r.data);
    });
    document.addEventListener("submit", async (e) => {
      const f = e.target.closest("[data-wk-add]");
      if (!f) return;
      e.preventDefault();
      const id = Number(f.dataset.wkAdd);
      const kind = (f.querySelector("[data-wk-kind].on") || {}).dataset?.wkKind || "note";
      const to = f.to.value, text = f.text.value.trim();
      if (!text && kind === "note") { f.text.focus(); return; }
      const btn = f.querySelector("[type=submit]");
      btn.disabled = true;
      const r = await call("/api/worklog", { listing_id: id, text, kind,
        client_id: to.startsWith("c:") ? Number(to.slice(2)) : null, pick_id: to.startsWith("p:") ? Number(to.slice(2)) : null });
      btn.disabled = false;
      if (!r.ok) { toast(r.data.detail || "Не сохранилось"); return; }
      refreshJournal(id, r.data);
      toast("Записано в журнал", 1600);
    });
    function refreshJournal(id, data) {
      const o = known.get(id);
      if (o) { o.work = data.items; o.work_ctx = data.ctx; }
      document.querySelectorAll(`[data-wk="${id}"]`).forEach((box) => {
        const keep = box.querySelector("select[name=to]");
        const to = keep ? keep.value : "";
        box.innerHTML = journalHTML(o || { id, work: data.items, work_ctx: data.ctx });
        const sel = box.querySelector("select[name=to]");
        if (sel) { sel.value = to; if (window.Pick) Pick.select(sel, { searchPlaceholder: "Клиент или подборка" }); }
      });
    }

    // статус пары клиент+объект из окна объекта («Клиенты по объекту»)
    document.addEventListener("change", (e) => {
      const t = e.target;
      if (!t.dataset || !t.dataset.pairSet) return;
      const [cid, lid] = t.dataset.pairSet.split(":").map(Number);
      call(`/api/clients/${cid}/items`, { listing_id: lid, status: t.value }).then((r) => toast(r.ok ? "Статус сохранён" : (r.data.detail || "Не получилось"), 1500));
    });

    let noteTimer = 0;
    document.addEventListener("input", (e) => {
      const t = e.target;
      if (!t.dataset || !t.dataset.note) return;
      clearTimeout(noteTimer);
      noteTimer = setTimeout(async () => {
        const r = await call(`/api/notes/${t.dataset.note}`, { text: t.value });
        const s = t.parentElement.querySelector(".d-note-saved");
        if (s && r.ok) { s.hidden = false; setTimeout(() => { s.hidden = true; }, 1500); }
      }, 700);
    });
    $("newTodayBtn").addEventListener("click", () => {
      state.fresh = state.fresh === "new1" ? "" : "new1";
      syncControls();
      refresh();
    });
    $("hotBtn").addEventListener("click", () => {
      state.hot = !state.hot;
      syncControls();
      refresh();
      if (state.hot) toast("Горячие предложения: цена снизилась на 10 %+ за неделю или объект на 15–45 % дешевле средней", 3200);
    });
    $("watchBtn").addEventListener("click", watchSearch);
    // 17.10 (Артём): «Поделиться» — ссылка ровно с выбранными фильтрами (сделка, тип, комнаты, цена, районы, ЖК, фраза…),
    // без открытого объекта и отметок уведомлений; собирается из фильтров в момент нажатия
    $("shareSearchBtn").addEventListener("click", () => {
      writeUrl();
      const sp = new URLSearchParams(location.search);
      ["open", "saved", "since", "hl", "embed"].forEach((k) => sp.delete(k));
      const url = `${location.origin}/${sp.toString() ? `?${sp}` : ""}`;
      const bits = [state.deal === "rent" ? "аренда" : "продажа", state.rooms.length ? `${state.rooms.map((r) => (r ? `${r}к` : "студия")).join(", ")}` : "",
        state.districts.slice(0, 3).join(", "), state.complexes.slice(0, 2).map((c) => `ЖК ${c}`).join(", ")].filter(Boolean).join(" · ");
      share(url, `Объекты Краснодара: ${bits}`);
    });

    $("psMin").addEventListener("input", () => onSlider("min"));
    $("psMax").addEventListener("input", () => onSlider("max"));
    for (const k of ["areaMin", "areaMax", "landMin", "landMax"]) {
      $(k).addEventListener("input", () => { state[k] = $(k).value; refresh(500); });
    }
    $("notFirst").addEventListener("change", () => { state.notFirst = $("notFirst").checked; refresh(); });
    $("fresh").addEventListener("change", () => { state.fresh = $("fresh").value; refresh(); });
    $("repair").addEventListener("change", () => { state.repair = $("repair").value; refresh(); });
    $("photoF").addEventListener("change", () => { state.photo = $("photoF").value; refresh(); });
    $("sort").addEventListener("change", () => { state.sort = $("sort").value; refresh(); });

    // районы и ЖК в фильтре — широкий список с поиском, галочками и числом объектов
    if (window.Pick) {
      Pick.multi($("fDistricts"), { placeholder: "Все районы", width: 460, searchPlaceholder: "Найти район: ФМР, Юбилейный…" });
      Pick.multi($("fComplexes"), { placeholder: "Все ЖК", width: 460, searchPlaceholder: "Найти ЖК по названию" });
    }
    $("fDistricts").addEventListener("change", () => {
      state.districts = [...$("fDistricts").selectedOptions].map((o) => o.value);
      renderDistrictChosen(); refresh(400);
    });
    $("fComplexes").addEventListener("change", () => {
      state.complexes = [...$("fComplexes").selectedOptions].map((o) => o.value);
      renderComplexChosen(); refresh(400);
    });
    // Окно «ЖК и район» (админ)
    Combo($("placeDistrict"), { options: () => meta.districts || [], onPick: () => { renderPlaceLearn(); placePointChanged(); } });
    Combo($("placeComplex"), { options: () => facetComplexes.map((c) => c.name), onPick: () => { renderPlaceLearn(); renderPlaceChips(); } });

    $("moreBtn").addEventListener("click", () => {
      const open = $("more").hidden;
      $("more").hidden = !open;
      $("moreBtn").setAttribute("aria-expanded", open);
      $("moreBtn").querySelector("span").textContent = open ? "Скрыть фильтры" : "Ещё фильтры";
    });
    $("resetBtn").addEventListener("click", () => {
      Object.assign(state, {
        types: [], rooms: [], priceMin: "", priceMax: "", areaMin: "", areaMax: "", landMin: "", landMax: "",
        notFirst: false, notLast: false, fresh: "", districts: [], complexes: [], q: "", repair: "", photo: "",
      });
      $("q").value = "";
      syncControls();
      refresh();
    });

    $("loadMore").addEventListener("click", () => { page += 1; loadList(true); });
    // Подгрузка при прокрутке: дошли почти до конца — подгружаем следующую страницу
    if ("IntersectionObserver" in window) {
      let busy = false;
      new IntersectionObserver(async (entries) => {
        if (!entries[0].isIntersecting || busy || $("loadMore").hidden) return;
        busy = true; page += 1; await loadList(true); busy = false;
      }, { rootMargin: "900px 0px" }).observe(document.querySelector(".more-results"));  // контейнер виден всегда, кнопка — нет
    }
    $("filterBtn").addEventListener("click", openSheet);
    // согласие на cookie — web/cookies.js (на всех страницах)
    const onScroll = () => $("nav").classList.toggle("scrolled", window.scrollY > 8);
    window.addEventListener("scroll", onScroll, { passive: true });
    onScroll();
    $("brand").addEventListener("mouseenter", () => {
      const l = $("brand").querySelector(".logo");
      l.classList.remove("redraw"); void l.offsetWidth; l.classList.add("redraw");
    });
    $("sheetOverlay").addEventListener("click", closeSheet);
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSheet(); });
    $("refreshBtn").addEventListener("click", reloadList);
    $("newPill").addEventListener("click", reloadList);
    if (!EMBED) setInterval(checkNew, 60000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) checkNew(); });
    // Фото проявляются плавно, когда загрузились
    document.addEventListener("load", (e) => {
      if (e.target.tagName === "IMG") e.target.classList.add("loaded");
    }, true);
    ["loginDlg", "cabinetDlg", "cmpDlg", "pickDlg"].forEach((id) => swipeToClose($(id)));
    renderCmpBar();
    $("pickList").addEventListener("click", async (e) => {
      const b = e.target.closest("[data-pick-tog]");
      if (!b) return;
      const add = !b.classList.contains("on");
      b.classList.toggle("on", add);   // сразу видно, запрос — следом
      const r = await call(`/api/picks/${b.dataset.pickTog}/items`, { listing_id: pickFor, add });
      if (!r.ok) { b.classList.toggle("on", !add); toast(r.data.detail || "Не получилось"); return; }
      const sm = b.querySelector("small");
      const n = parseInt(sm.textContent, 10) + (add ? 1 : -1);
      sm.textContent = `${n} ${plural(n, "объект", "объекта", "объектов")}`;
      toast(add ? "Добавлено в подборку" : "Убрано из подборки", 1600);
    });
    $("pickNewForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const r = await call("/api/picks", { title: $("pickNewTitle").value, listing_id: pickFor });
      if (!r.ok) { toast(r.data.detail || "Не получилось"); return; }
      toast("✓ Подборка создана, объект добавлен", 2200);
      openPicks(pickFor);
    });



    $("geoSave").addEventListener("click", () => {
      const ll = geoMarker.getLatLng();
      saveGeo({ lat: ll.lat, lon: ll.lng });
    });
    $("geoHide").addEventListener("click", () => saveGeo({ hide: true }));
    $("placeForm").addEventListener("submit", (e) => { e.preventDefault(); savePlace(); });
    $("watchForm").addEventListener("submit", (e) => { e.preventDefault(); saveWatch(); });
    $("placeCoordsGo").addEventListener("click", placeCoordsGo);
    $("placeCoords").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); placeCoordsGo(); } });
    const placeFieldChanged = (e) => {
      if (e.target.name === "price") e.target.dataset.edited = "1";
      if (e.target.name !== "complex" && e.target.name !== "district") return;
      if (placeAt) placeAt.auto = false;
      renderPlaceLearn();
      if (placeMap) placePointChanged(); else renderPlaceChips();
    };
    $("placeForm").addEventListener("input", placeFieldChanged);
    $("placeForm").addEventListener("change", placeFieldChanged);
    // подсказки «по точке на карте» / «было» — одно нажатие ставит значение в поле
    $("placeForm").addEventListener("click", (e) => {
      const b = e.target.closest("[data-pset]");
      if (!b) return;
      const el = b.dataset.pset === "district" ? $("placeDistrict") : $("placeComplex");
      el.value = b.dataset.v;
      if (placeAt) placeAt.auto = false;
      renderPlaceLearn();
      if (placeMap) placePointChanged(); else renderPlaceChips();
    });
    $("placeSkip").addEventListener("click", () => { closeDlg($("placeDlg")); nextPlace(); });
    $("geoSkip").addEventListener("click", () => { closeDlg($("geoDlg")); nextInQueue(); });
    $("geoFind").addEventListener("submit", (e) => {
      e.preventDefault();
      if ($("geoCoords").disabled) return;
      const ll = parseCoords($("geoCoords").value);
      if (!ll) { toast("Не понял координаты. Пример: 45.0355, 38.9753"); return; }
      geoMarker.setLatLng(ll);
      geoMap.setView(ll, 17);
      showGeoNow();
      toast("Метка перенесена — проверьте и нажмите «Сохранить точку»");
    });
    $("geoAuto").addEventListener("click", () => saveGeo({ auto: true }));


    $("accountBtn").addEventListener("click", () => (me() ? (location.href = "/cabinet") : openLogin()));

    $("tgLogin").addEventListener("click", () => startTelegram(false));
    $("loginDlg").addEventListener("close", () => { clearInterval(tgPoll); stopPhone(); clearInterval(resendT); });
    $("lgTabs").addEventListener("click", (e) => {
      const b = e.target.closest("[data-lt]");
      if (!b) return;
      lgMode = b.dataset.lt; $("loginErr").hidden = true; loginStep(1);
      (lgMode === "phone" ? $("phoneInput") : $("emailInput")).focus();
    });
    $("phoneForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const v = $("phoneInput").value.trim();
      if (v.replace(/\D/g, "").length < 10) { loginError("Впишите номер полностью, например +7 918 123-45-67."); $("phoneInput").focus(); return; }
      phoneStart(v);
    });
    $("phoneCall").addEventListener("click", (e) => {
      const c = e.target.closest("[data-copy-call]");
      if (c) { navigator.clipboard.writeText(c.dataset.copyCall).then(() => { c.textContent = "Скопировано"; }, () => prompt("Номер:", c.dataset.copyCall)); return; }
      if (e.target.closest("#lgPhoneBack")) { stopPhone(); loginStep(1); $("loginLead").innerHTML = "Впишите номер — покажем, куда позвонить."; $("phoneInput").focus(); }
    });
    $("emailForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const email = $("emailInput").value.trim();
      if (!email) { loginError("Впишите почту."); $("emailInput").focus(); return; }
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { loginError("Проверьте почту — похоже, в адресе опечатка."); $("emailInput").focus(); return; }
      const btn = $("emailForm").querySelector("button");
      const label = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Отправляем код…";
      $("loginErr").hidden = true;
      const r = await call("/api/auth/email/start", { email, consent: consentOk(), terms: true, ...agentOpts() });
      btn.disabled = false;
      btn.textContent = label;
      if (!r.ok) { loginError(r.data.detail || `Не получилось отправить код (ошибка ${r.status}). Попробуйте ещё раз чуть позже.`); return; }
      loginStep(2);
      $("loginLead").innerHTML = `Отправили 6 цифр на <b>${esc(email)}</b> — письмо придёт за минуту.`;
      $("codeInput").value = "";
      $("codeInput").focus();
      resendTimer(60);
    });
    // код: только цифры, 6 цифр — входим сами; «изменить почту», «отправить ещё раз»
    $("codeInput").addEventListener("input", (e) => {
      const v = e.target.value.replace(/\D/g, "").slice(0, 6);
      if (e.target.value !== v) e.target.value = v;
      $("loginErr").hidden = true;
      if (v.length === 6) $("codeForm").requestSubmit();
    });
    $("lgChange").addEventListener("click", () => { clearInterval(resendT); loginStep(1); $("loginErr").hidden = true; $("emailInput").focus();
      $("loginLead").innerHTML = "Впишите другую почту — пришлём код туда."; });
    $("lgResend").addEventListener("click", () => $("emailForm").requestSubmit());
    $("codeForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("codeForm").querySelector(".lg-go");
      btn.disabled = true; btn.textContent = "Проверяем…";
      const r = await call("/api/auth/email/verify", { email: $("emailInput").value.trim(), code: $("codeInput").value.trim(), consent: consentOk(), terms: true, ...agentOpts() });
      btn.disabled = false; btn.textContent = "Войти";
      if (!r.ok) { loginError(r.data.detail || "Код не подошёл."); $("codeInput").select(); $("codeForm").classList.add("shake"); setTimeout(() => $("codeForm").classList.remove("shake"), 500); return; }
      btn.textContent = "Входим…";
      await afterLogin();
    });
    $("accessForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const code = $("accessCode").value.trim();
      if (!code) return;
      const r = await call("/api/login", { code, consent: consentOk(), terms: true, ...agentOpts() });
      if (!r.ok) { loginError(r.data.detail || "Код не подошёл. Проверьте и введите ещё раз."); return; }
      await afterLogin();
    });
    document.addEventListener("submit", async (e) => {
      const f = e.target;
      if (f.id === "promoForm") {
        e.preventDefault();
        const r = await call("/api/promo", { code: $("promoInput").value.trim() });
        $("promoMsg").hidden = false;
        $("promoMsg").textContent = r.data.text || r.data.detail || "";
        if (r.ok) { meta.me = r.data.me; meta.access = r.data.me.access; renderAccount(); setTimeout(renderCabinet, 1200); }
      } else if (f.dataset.report) {
        e.preventDefault();
        const photos = [...f.querySelectorAll("input[name=ph]:checked")].map((x) => x.value);
        if (f.reason.value === "photo" && !photos.length) { toast("Отметьте фото, которые не подходят"); return; }
        const r = await call("/api/complaints", { listing_id: Number(f.dataset.report), reason: f.reason.value, text: f.text.value, photos });
        f.innerHTML = r.ok ? `<div class="rp-ok">${ic("check-circle")}<p><b>Спасибо, отправили администратору.</b>
          Объект пока остаётся на сайте — после проверки администратор решит, что сделать.</p></div>`
          : `<p class="note">${esc(r.data.detail || "Не отправилось.")}</p>`;
      }
    });
    document.addEventListener("change", (e) => {
      if (e.target.name === "reason") {
        const hint = e.target.form.querySelector("[data-optout-hint]");
        if (hint) hint.hidden = e.target.value !== "my_phone";
        const pp = e.target.form.querySelector("[data-photo-pick]");
        if (pp) pp.hidden = e.target.value !== "photo";
      }
    });
  }

  // ─── первый экран: живые цифры базы (счётчик «докручивается»), «скрыть» запоминается ───
  function countUp(el, to) {
    const t0 = performance.now(), dur = 900;
    const step = (t) => {
      const k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      el.textContent = num(Math.round(to * e));
      if (k < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  // 30.10: «онлайн сейчас · заходили сегодня · агентов» (настоящие цифры /api/live); на телефоне панель — по нажатию
  function initLive() {
    const box = $("heroLive");
    if (!box) return;
    const fill = (v) => {
      for (const k of ["online", "today", "week", "guests", "agents"]) box.querySelectorAll(`[data-l="${k}"]`).forEach((el) => { el.textContent = num(v[k] || 0); });
      const p = v.pulse || [], top = Math.max(1, ...p);   // «пульс сайта» — как server._live_html
      box.querySelector(".live-pulse").innerHTML = p.map((n, i) => `<i style="--h:${(n / top).toFixed(2)};--i:${i}"></i>`).join("");
      box.hidden = false;
    };
    const load = () => { if (!document.hidden) getJSON("/api/live").then(fill).catch(() => {}); };
    if (box.hidden) load();
    setInterval(load, 60000);
    box.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = !box.classList.contains("open");
      box.classList.toggle("open", open);
      box.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("click", () => { box.classList.remove("open"); box.setAttribute("aria-expanded", "false"); });
  }

  async function initHero() {
    const hero = $("hero");
    if (!hero) return;
    // 26.10 (Артём): блок всегда на странице поиска, закрыть нельзя; старые отметки «скрыть» убираем
    hero.hidden = false;
    try { localStorage.removeItem("heroHidden"); } catch { /* */ }
    document.cookie = "hh=; max-age=0; path=/";
    $("heroLogin").addEventListener("click", () => openLogin());
    initLive();
    const counters = [...hero.querySelectorAll("[data-k]")];
    if (counters.every((b) => b.textContent !== "—")) return;
    try {
      const s = await getJSON("/api/stats");
      counters.forEach((b) => {
        const value = s[b.dataset.k];
        b.parentElement.hidden = !value;
        if (value && b.textContent === "—") countUp(b, value);
        else b.textContent = num(value || 0);
      });
    } catch { /* без цифр — тоже красиво */ }
  }

  function bindDetail() {
    const detail = $("detail");
    bindOfferNavigation(detail);
    swipeToClose(detail);
    $("closeDetail").addEventListener("click", () => closeDlg(detail));
    $("detailBack").addEventListener("click", () => {
      const prev = detailStack.pop();
      if (prev) openDetail(prev.id, { restore: prev });
    });
    detail.addEventListener("close", () => {
      clearDetailMap();
      clearDetailSimilar();
      $("detailBody").querySelector(".dv-videos")?.remove();
      detailRequest++;
      cancelRead("detail");
      detailGroup = matchedOffers = null;
      detailStack = []; openedId = 0; setOpenParam(null); toParent("close");
    });
  }

  function bindCatalogCards() {
    $("results").addEventListener("click", (e) => {
      const step = e.target.closest("[data-ph-step]");
      if (step) {   // листаем фото прямо в карточке
        const box = step.closest(".item-photo"), o = known.get(Number(step.closest(".item").dataset.id));
        const list = (o && o.photos) || [];
        const i = (Number(box.dataset.ph) + Number(step.dataset.phStep) + list.length) % list.length;
        box.dataset.ph = i;
        const img = box.querySelector("img");
        img.classList.remove("loaded");
        img.dataset.full = list[i];
        img.src = pic(o, i);
        box.querySelector(".ph-count").textContent = `${i + 1} / ${list.length}`;
        return;
      }
      const compare = e.target.closest("[data-cmp]");
      if (compare) { e.stopPropagation(); toggleCompare(Number(compare.dataset.cmp)); return; }
      if (e.target.closest("[data-fav], .plan-btn")) return;
      const li = e.target.closest(".item[data-id]");
      if (li) openSearchCard(Number(li.dataset.id));
    });
    $("results").addEventListener("keydown", (e) => {
      const li = e.target.closest(".item[data-id]");
      if (li && li === e.target && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openSearchCard(Number(li.dataset.id)); }
    });
  }

  function initialCatalog() {
    if (location.search) return null;
    const element = $("catalogInitial");
    if (!element) return null;
    try {
      const data = JSON.parse(element.textContent);
      return Array.isArray(data.items) && Math.abs(Date.now() / 1000 - data.now) < 30 ? data : null;
    } catch {
      return null;
    }
  }

  function initialPreview(id) {
    const payload = $("listingInitial")?.dataset.listing;
    if (!payload) return null;
    try {
      const listing = JSON.parse(payload);
      return listing.id === id ? listing : null;
    } catch {
      return null;
    }
  }

  async function init() {
    readUrl();
    state.notLast = false;
    const sp = new URLSearchParams(location.search);
    const savedId = Number(sp.get("saved"));
    const openId = Number(sp.get("open"));
    const metaReady = initialMeta = getJSON("/api/meta").then((data) => { meta = data; }).catch(() => {});
    bindDetail();
    bindCatalogCards();
    const direct = openId ? openDetail(openId, { preview: initialPreview(openId), metaReady }) : null;
    if (EMBED) {
      await metaReady;
      accountLoading = false;
      renderTypes();
      renderAccount();
      syncControls();
      bind();
      if (direct) await direct;
      toParent($("detail").open ? "ready" : "gone");
      return;
    }
    const firstList = !savedId && !openId && !sp.has("fav") && state.view === "list"
      ? loadList(false, false, initialCatalog()) : null;
    await metaReady;
    accountLoading = false;
    renderTypes();
    renderAccount();
    syncCatalogAccount();
    if (state.areaMin || state.areaMax || state.landMin || state.landMax || state.notFirst || state.notLast
        || state.fresh || state.repair || state.photo || state.districts.length || state.complexes.length) {
      $("more").hidden = false;
      $("moreBtn").setAttribute("aria-expanded", "true");
      $("moreBtn").querySelector("span").textContent = "Скрыть фильтры";
    }
    syncControls();
    bind();
    setTab(state.view === "map" ? "map" : "list");
    initHero();
    if (firstList) {
      applyView();
      const seq = reqSeq;
      firstList.then(() => { if (seq === reqSeq) loadFacets(); });
    }
    const savedReady = loadSavedSearches();
    let openedSaved = false;
    if (savedId) {
      await savedReady;
      const since = Number(sp.get("since")) || 0;
      openedSaved = savedList.some((item) => item.id === savedId);
      if (openedSaved) applySaved(savedId, since);
      else {
        sp.delete("saved"); sp.delete("since");
        history.replaceState(null, "", sp.toString() ? `?${sp}` : location.pathname);
      }
    }
    if (!firstList && !openedSaved && !(sp.has("fav") && me())) {
      if (direct) {
        const seq = reqSeq;
        direct.then(() => { if (seq === reqSeq && !favMode) refresh(); });
      } else refresh();
    } else if (sp.has("fav") && me()) loadFacets();
    // Ссылки со страницы уведомлений: открыть нужный раздел и убрать служебный параметр из адреса
    // Из админки «Карта»: /?open=ID&geo=none — сразу окно правки точки, после сохранения — следующий объект
    if (openId && $("detail").open && sp.get("place") && me() && me().is_admin) {
      placeQueue = sp.get("place");
      setTimeout(() => openPlaceEdit(openId), 700);
    }
    if (openId && $("detail").open && sp.get("geo") && me() && me().is_admin) {
      geoQueue = sp.get("geo");
      setTimeout(() => openGeoEdit(openId), 700);
    }
    const act = ["login", "fav", "cabinet", "agent", "num", "support"].find((k) => sp.has(k));
    if (act) {
      sp.delete(act);
      history.replaceState(null, "", sp.toString() ? `?${sp}` : location.pathname);
      if (act === "login") { if (!me()) openLogin(); }
      else if (!me()) { try { sessionStorage.setItem("loginNext", act); } catch { /* */ } openLogin(); }
      else if (act === "fav") setFavMode(true);
      else if (act === "cabinet") { location.replace(me() ? "/cabinet" : "/?login=1"); return; }
      else if (act === "agent") { location.replace("/my"); return; }   // «Мои объекты» — отдельная страница
      else if (act === "num") { location.replace("/agent"); return; }   // «Ваш номер на 1+1»
      else if (act === "support") { location.replace("/contacts#feedback"); return; }   // 16.11: обратная связь
    }
  }

  // Кабинет агента (web/agent.js) пользуется общими помощниками страницы
  window.OnePlus = {
    call, esc, num, toast, openDlg, closeDlg, fmtPrice, fmtDay, me, openDetail, openLogin, reloadList, LOGO,
    meta: () => meta,
  };

  init();
})();
