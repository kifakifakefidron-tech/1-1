/* «Мои объекты» — отдельные страницы вместо окна:
   /my       — подтверждение номера, список своих объявлений (из чатов и добавленных), снять/вернуть;
   /my/edit  — новый объект или правка (?id=): по шагам, живая карточка «как увидят», фото перетаскиванием.
   API: /api/agent, /api/agent/verify, /api/agent/listings[/{id}[/photos]], /api/meta, /api/facets. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const ic = (n) => (window.ic ? window.ic(n) : "");
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const main = $("myMain");
  const TYPES = { flat: "Квартира", room: "Комната", house: "Дом", land: "Участок", commercial: "Коммерция" };
  const ROOMS = [[0, "Студия"], [1, "1"], [2, "2"], [3, "3"], [4, "4+"]];
  const hotLabel = (hot) => hot === "drop" ? "Снижение" : hot === "market" ? "Горячее" : "";
  let data = null, meta = {}, complexes = [], tab = "all", waitTimer = 0, q = "";
  let pendingVideo, saving = false;  // undefined — без изменений, null — удалить, File — загрузить
  let preparingPhotos = false;
  const plural = (n, a, b, c) => { const m = Math.abs(n) % 100, d = m % 10; return m > 10 && m < 20 ? c : d === 1 ? a : d > 1 && d < 5 ? b : c; };

  async function call(url, body, method) {
    const opts = { credentials: "same-origin", method: method || (body !== undefined ? "POST" : "GET") };
    if (body !== undefined) { opts.headers = { "Content-Type": "application/json" }; opts.body = JSON.stringify(body); }
    let r = await fetch(url, opts);
    for (let i = 0; i < 2 && r.status === 503; i++) { await new Promise((res) => setTimeout(res, 1200)); r = await fetch(url, opts); }
    let d = {};
    try { d = await r.json(); } catch { /* */ }
    return { ok: r.ok, status: r.status, data: d };
  }
  function toast(text, ms = 2400) {
    const t = $("toast");
    t.textContent = text;
    try { t.showPopover(); } catch { t.hidden = false; }
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { try { t.hidePopover(); } catch { t.hidden = true; } }, ms);
  }
  const money = (p, deal) => (!p ? "цена не указана" : deal === "rent" ? `${Math.round(p).toLocaleString("ru-RU")} ₽/мес`
    : `${(p / 1e6).toLocaleString("ru-RU", { maximumFractionDigits: 2 })} млн ₽`);
  const fmtDay = (ts) => new Date(ts * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long", timeZone: "Europe/Moscow" });
  const head = (o) => (o.complex ? `ЖК ${o.complex}` : o.district || (o.street ? `ул. ${o.street}` : o.title));
  const place = (o) => [o.district, o.street && `ул. ${o.street}${o.house ? ", " + o.house : ""}`].filter(Boolean).join(" · ");

  // ════════════ /my — список ════════════
  function verifyBlock() {
    const phones = data.phones;
    const form = `<div class="pv" id="verifyMount"></div>`;   // 17.10: звонок — основной способ, код в MAX — запасной (verify.js)
    if (phones.length) {   // 24.10b (образец Артёма): карточка подтверждённого номера, «+ Добавить ещё номер» справа
      return `<section class="my-card my-phones my3-phones"><div class="my-card-h"><span class="my-ic ok">${ic("check-circle")}</span>
        <div><h2>${phones.length > 1 ? "Номера подтверждены" : "Номер подтверждён"}</h2>
          <p>Объявления с ${phones.length > 1 ? "этими номерами" : "этим номером"} — ваши: менять их можете только вы.</p>
          <div class="my-chips">${phones.map((p) => `<span class="my-chip">${ic("phone")}${esc(p)}</span>`).join("")}</div></div>
        <button type="button" class="pill light my3-addph" id="myAddPhone">${ic("plus")}Добавить ещё номер</button></div>
        <div class="my3-more" id="myMorePh" hidden>${form}</div></section>`;
    }
    return `<section class="my-card my-step"><div class="my-card-h"><span class="my-ic">${ic("shield")}</span>
      <div><h2>Шаг 1 · подтвердите свой номер</h2><p>Так мы поймём, какие объявления из чатов — ваши. Никто другой не сможет их изменить.
        ${(data.verify_methods || []).includes("call") ? "Проще всего — позвонить с этого номера: звонок бесплатный и сбросится сам." : "Подтверждение — сообщением с кодом в MAX."}</p></div></div>${form}</section>`;
  }
  // 19.10: статистика объекта за 30 дней — просмотры, номер, избранное, подборки
  function statsHTML(o) {
    const s = o.stats;
    if (!s || o.is_active === 0) return "";
    // 10.11 (Артём: «данные вылазят за рамки»): значок · число · слово, на телефоне — значок и число (слово — в подсказке)
    const it = (icon, n, t) => `<span title="${t} за 30 дней">${ic(icon)}<b>${n}</b><i>${t}</i></span>`;
    return `<div class="my4-stats">${it("eye", s.views, "просмотры")}${it("phone", s.phone, "номер")}${it("heart", s.fav, "избранное")}${it("stack", s.picks, "подборки")}</div>`;
  }
  function lifetime(o) {
    if (!o.is_active) return o.delete_at ? `В архиве · удаление с ${fmtDay(o.delete_at)}` : "Снято с сайта";
    if (!o.live_until) return "На сайте";
    const days = Math.max(0, Math.ceil((o.live_until * 1000 - Date.now()) / 86400000));
    return days ? `На сайте до ${fmtDay(o.live_until)} · ${days} ${plural(days, "день", "дня", "дней")}` : "Срок размещения заканчивается";
  }
  // 24.10c: карточка — та же, что в ленте главной (lcard.js), плюс источник, статистика и кнопки
  function itemCard(o) {
    const sold = !o.is_active, own = o.source === "own", site = o.source === "feed";
    return LCard.html(o, {
      href: o.can_edit || (!data.access && !site) ? `/my/edit?id=${o.id}` : `/?open=${o.id}`,
      noPhoto: o.can_edit ? "Добавить фото" : "Фото у агента",
      cls: `my4${o.hot ? " hot" : ""}`,
      top: `<span class="lc-tag${site ? " gold" : ""}">${own ? "Добавлен вами" : site ? "С сайта" : "Из чатов"}</span>
        ${o.hot ? `<span class="lc-tag gold">${hotLabel(o.hot)}</span>` : ""}`,
      extra: statsHTML(o) + `<p class="lc-line">${ic("clock")}${esc(lifetime(o))}</p>`,
      meta: "",
      foot: `<div class="lc-acts">${o.can_edit ? `<a class="lc-btn main" href="/my/edit?id=${o.id}">${ic("edit")}Изменить</a>
          <button type="button" class="lc-btn" data-status="${sold ? "active" : "sold"}" data-id="${o.id}" title="${sold ? "Снова показывать на сайте" : "Продано — снять с сайта"}">${sold ? "Вернуть" : "Продано"}</button>`
        : site ? `<span class="my-note">Цена, фото и описание меняются на сайте агентства</span>`
        : !data.access ? `<a class="lc-btn main" href="/my/edit?id=${o.id}">${ic("lock")}О редактировании</a>`
        : `<span class="my-note">${esc(o.edit_reason || "Редактирование недоступно")}</span>`}
        <a class="lc-btn eye" href="/?open=${o.id}" title="Как видят коллеги" aria-label="Как видят коллеги">${ic("eye")}</a></div>`,
    });
  }
  // 14.11 (Артём: «поиск во вкладке свои объекты»): по ЖК, району, улице, дому, посёлку, тексту, цене («5,5» или «5500000»)
  // и номеру карточки; несколько слов — все должны найтись; без перезагрузки, вкладки считают найденное
  const norm = (s) => String(s || "").toLowerCase().replace(/ё/g, "е");
  function hay(o) {
    if (o.__hay) return o.__hay;
    const p = Number(o.price) || 0;
    const mln = p >= 100000 ? String(Math.round(p / 1e4) / 100).replace(".", ",") : "";
    return (o.__hay = norm([o.title, o.complex, o.district, o.street, o.street && o.house ? `${o.street} ${o.house}` : "", o.house,
      o.settlement, o.description, p || "", mln, mln && mln.replace(",", "."), `#${o.id}`, o.id].join(" ")));
  }
  function matches(o) {
    const words = norm(q).split(/\s+/).filter(Boolean);
    return !words.length || words.every((w) => hay(o).includes(w.replace(/^ул\.?$/, "")));
  }
  const TABS = [["all", "Все"], ["on", "Активные"], ["site", "С сайта"], ["chat", "Из чатов"], ["own", "Добавлены вами"], ["off", "Снятые"]];
  const F = { all: () => true, on: (o) => o.is_active, off: (o) => !o.is_active, site: (o) => o.source === "feed",
    chat: (o) => o.source === "chat", own: (o) => o.source === "own" };
  function renderGrid() {
    const all = data.items || [];
    const items = all.filter(matches);
    const n = Object.fromEntries(Object.keys(F).map((k) => [k, items.filter(F[k]).length]));
    const shown = items.filter(F[tab] || F.all);
    const tabs = $("myTabs"), grid = $("myGrid");
    if (!tabs || !grid) return;
    tabs.innerHTML = TABS.filter(([k]) => k === "all" || k === tab || n[k]).map(([k, t]) =>
      `<button type="button" class="${k === tab ? "on" : ""}" data-tab="${k}">${t}<b>${n[k]}</b></button>`).join("");
    grid.innerHTML = shown.length ? LCard.grid(shown.map((x) => itemCard(x)).join(""))
      : q ? `<div class="wk-empty">${ic("search")}<b>Ничего не нашлось</b>По «${esc(q)}» среди ваших объектов ничего нет.
          <button type="button" class="pill light" data-q-clear>Сбросить поиск</button></div>`
      : `<div class="wk-empty">${ic("home")}<b>${all.length ? "Здесь пусто" : "Пока нет объявлений"}</b>
          ${all.length ? "" : "Как только вы разместите объект в чатах с подтверждённым номером — он появится здесь. Или добавьте объект сами."}</div>`;
    const c = $("myQClear");
    if (c) c.hidden = !q;
  }
  function renderList() {
    clearInterval(waitTimer);
    const items = data.items || [];
    const n = Object.fromEntries(Object.keys(F).map((k) => [k, items.filter(F[k]).length]));
    const nums = [[n.on, plural(n.on, "активный", "активных", "активных")], [n.site, "с сайта"], [n.chat, "из чатов"], [n.own, "добавлены вами"]]
      .filter(([k], j) => k || !j);
    main.innerHTML = `
      <header class="my-head my3-head"><div><p class="my3-eyebrow">Всё с вашим номером — без повторов</p><h1>Мои объекты</h1>
          ${items.length ? `<p class="my3-nums">${nums.map(([k, t]) => `<span><b>${k}</b>${t}</span>`).join("")}</p>`
            : `<p>Объекты с вашего сайта, объявления из чатов и добавленные вами — в одном месте.</p>`}</div>
        ${data.phones.length ? (data.access ? `<a class="pill my-add" href="/my/edit">${ic("plus")}Добавить объект</a>`
          : `<a class="pill light" href="/pay">Оформить подписку</a>`) : ""}</header>
      ${!data.access && items.length ? `<p class="my-rules">Объявления остаются привязаны к вашему номеру. Для редактирования оформите подписку.</p>` : ""}
      ${verifyBlock()}
      ${data.phones.length || items.length ? `
        <div class="my5-bar">
          <nav class="nt2-tabs my3-tabs" id="myTabs"></nav>
          ${items.length > 1 ? `<label class="my5-q">${ic("search")}<input id="myQ" type="search" autocomplete="off" enterkeyhint="search"
            placeholder="Поиск: ЖК, улица, район, цена…" data-ph-short="Поиск по объектам" value="${esc(q)}" aria-label="Поиск по моим объектам">
            <button type="button" id="myQClear" data-q-clear aria-label="Очистить" ${q ? "" : "hidden"}>${ic("x")}</button></label>` : ""}
        </div>
        <div id="myGrid"></div>` : ""}
      <p class="my-rules">${ic("help")}Менять можно только объявления с вашим подтверждённым номером. Свой объект висит ${data.own_days} дней — за 10, 5, 2 и 1 день
        до конца спросим «ещё актуален?» (уведомление на сайте и письмо): «да» — продлим, «нет» — снимем сразу, без ответа — снимем по сроку.
        После снятия объект хранится в архиве ${data.archive_days} дней. Все правки сохраняются в журнале.</p>`;
    renderGrid();
    const qi = $("myQ");
    if (qi) qi.addEventListener("input", () => { q = qi.value.trim(); renderGrid(); });
    if (window.PhoneVerify && $("verifyMount")) PhoneVerify.mount($("verifyMount"), { methods: data.verify_methods, again: data.phones.length > 0,
      onDone: () => { toast("Номер подтверждён"); load(); } });
  }

  // ════════════ /my/edit — новый объект или правка ════════════
  let o = null, own = false, isNew = false, hotCheck = null;
  let pt = null, pointMode = "saved", coordsEdited = false, addressCheck = null;
  let geoMap = null, geoMarker = null, leafletP = null;
  function priceValue(x) {
    if (!x.price) return "";
    return x.deal !== "rent" ? String(+(x.price / 1e6).toFixed(3)).replace(".", ",") : String(x.price);
  }
  const fieldHTML = (name, label, value, attrs = "", hint = "") =>
    `<label class="my-f"><span>${esc(label)}</span><input name="${name}" value="${esc(value ?? "")}" ${attrs}>${hint ? `<small>${hint}</small>` : ""}</label>`;
  const driveField = (name, label) => fieldHTML(name, label, o[name],
    'type="url" maxlength="500" placeholder="https://…" aria-describedby="myDriveHint"');
  function renderEdit() {
    const t = o.type || "flat", deal = o.deal || "sale";
    main.innerHTML = `
      <header class="my-head"><div><a class="my-back" href="/my">${ic("chevron-left")}Мои объекты</a>
        <h1>${isNew ? "Новый объект" : "Изменить объявление"}</h1>
        <p>${isNew ? "Заполните по шагам — справа видно, как объект увидят коллеги в поиске." : own ? esc(o.title) : "Объявление из чатов: можно поменять цену, описание, фото, видео, адрес и район — остальное берётся из сообщения."}</p></div></header>
      <div class="my-edit">
        <form id="myForm" class="my-form" autocomplete="off">
          ${own ? `
          <section class="my-sec"><h3><b>1</b>Что за объект</h3>
            <div class="my-seg" data-group="type">${Object.entries(TYPES).map(([k, v]) => `<button type="button" class="${k === t ? "on" : ""}" data-v="${k}">${v}</button>`).join("")}</div>
            <div class="my-seg sm" data-group="deal"><button type="button" class="${deal === "sale" ? "on" : ""}" data-v="sale">Продажа</button><button type="button" class="${deal === "rent" ? "on" : ""}" data-v="rent">Аренда</button></div>
            <input type="hidden" name="type" value="${t}"><input type="hidden" name="deal" value="${deal}">
          </section>
          <section class="my-sec"><h3><b>2</b>Параметры</h3>
            <div class="my-f" data-show="flat room house commercial"><span>Комнат</span><div class="my-seg sm" data-group="rooms">${ROOMS.map(([k, v]) =>
              `<button type="button" class="${Number(o.rooms ?? -1) === k || (k === 4 && o.rooms > 4) ? "on" : ""}" data-v="${k}">${v}</button>`).join("")}</div>
              <input type="hidden" name="rooms" value="${o.rooms ?? ""}"></div>
            <div class="my-grid2">
              ${fieldHTML("area", "Площадь, м²", o.area, 'inputmode="decimal" placeholder="например 54,5"')}
              <div data-show="house land">${fieldHTML("land", "Участок, соток", o.land, 'inputmode="decimal" placeholder="например 6"')}</div>
              <div data-show="flat room commercial">${fieldHTML("floor", "Этаж", o.floor, 'inputmode="numeric"')}</div>
              <div data-show="flat room commercial house">${fieldHTML("floors", "Этажей в доме", o.floors, 'inputmode="numeric"')}</div>
              <label class="my-f" data-show="flat room house commercial"><span>Ремонт</span>
                <select name="own_repair" aria-describedby="myRepairHint">
                  <option value="">Не указано</option>
                  <option value="yes" ${o.own_repair === "yes" ? "selected" : ""}>С ремонтом</option>
                  <option value="no" ${o.own_repair === "no" ? "selected" : ""}>Без ремонта</option>
                </select>
                <small class="my-hint" id="myRepairHint">Если оставить поле пустым, сервис определит состояние по описанию.</small>
              </label>
            </div>
          </section>
          <section class="my-sec"><h3><b>3</b>Где</h3>
            <p class="my-hint">Нужно хотя бы одно: район, ЖК или улица — иначе объект не найдут в поиске и на карте.</p>
            <div class="my-grid2">
              ${fieldHTML("district", "Район", o.district, 'placeholder="начните вводить: ФМР, Юбилейный…"')}
              ${fieldHTML("complex", "ЖК", o.complex, 'placeholder="если есть"')}
              ${fieldHTML("street", "Улица", o.street, 'placeholder="например Красная"')}
              ${fieldHTML("house", "Дом", o.house, 'placeholder="например 176/2"')}
            </div>
            ${geoHTML()}
          </section>` : ""}
          <section class="my-sec"><h3><b>${own ? 4 : 1}</b>Цена</h3>
            <div class="my-price"><input name="price" value="${esc(priceValue(o))}" inputmode="decimal" required placeholder="${deal === "rent" ? "35000" : "6,5"}" aria-label="Цена">
              <span id="myUnit">${deal === "rent" ? "₽ в месяц" : "млн ₽"}</span></div>
            <p class="my-hint" id="myPriceHint"></p>
            ${own ? `<label class="my-hot-option"><input type="checkbox" name="hot_enabled" aria-describedby="myHotHint" ${o.hot_enabled !== false ? "checked" : ""}>
              <span>Показывать рамку «Горячее», когда объект подходит</span></label>
              <p class="my-hint" id="myHotHint" role="status"></p>` : ""}
          </section>
          <section class="my-sec"><h3><b>${own ? 5 : 2}</b>Описание</h3>
            <textarea name="description" rows="7" maxlength="3000" placeholder="Что важно: ремонт, мебель, документы, ипотека, обременения… Номер телефона писать не нужно — коллеги увидят ваш подтверждённый номер.">${esc(o.description_text ?? o.description ?? "")}</textarea>
            ${own ? `<div class="my-hint" data-drive-preview aria-live="polite" hidden></div>
              <p class="my-hint" id="myDriveHint">${ListingDrive.help} Ссылки добавятся к описанию.</p>` : ""}
            <div class="my-ai-row"><p class="my-hint"><span id="myLen">0</span> из 3000</p>
              <button type="button" class="my-ai" id="myAi">${ic("sparkle")}Написать красиво</button></div>
            <div class="my-ai-box" id="myAiBox" hidden></div>
          </section>
          <section class="my-sec"><h3><b>${own ? 6 : 3}</b>Фото</h3>${photosHTML()}
            ${own ? driveField("photo_drive_url", "Ссылка на фото") : ""}
          </section>
          ${own ? "" : `<section class="my-sec"><h3><b>4</b>Где</h3>
            <p class="my-hint">Сервис неверно понял адрес или район? Поправьте — объект сразу будет искаться по-новому,
              а повторы этого поста в чатах вашу правку не перебьют. Правку проверит администратор.</p>
            <div class="my-grid2">
              ${fieldHTML("district", "Район", o.district, 'placeholder="начните вводить: ФМР, Юбилейный…"')}
              ${fieldHTML("complex", "ЖК", o.complex, 'placeholder="если есть"')}
              ${fieldHTML("street", "Улица", o.street, 'placeholder="например Красная"')}
              ${fieldHTML("house", "Дом", o.house, 'placeholder="например 176/2"')}
            </div>
            ${geoHTML()}</section>`}
          <section class="my-sec"><h3><b>${own ? 7 : 5}</b>Видео</h3>
            <div class="my-video-controls" id="myVideoControls">${videoControlsHTML()}</div>
            ${own ? driveField("video_drive_url", "Ссылка на видео")
              : fieldHTML("kinescope_url", "Ссылка Kinescope", o.kinescope_url, 'type="url" maxlength="500" placeholder="https://kinescope.io/…"')}
            ${own && o.kinescope_url ? `<label class="my-hot-option" data-legacy-kinescope>
              <input type="checkbox" name="kinescope_url" value="">Удалить видео Kinescope</label>` : ""}
          </section>
          <p class="err" id="myErr" hidden></p>
        </form>
        <aside class="my-side">
          <div class="my-prev" id="myPrev"></div>
          <ul class="my-check" id="myCheck"></ul>
          <button type="submit" form="myForm" class="pill my-save">${isNew ? "Опубликовать" : "Сохранить"}</button>
          ${!isNew ? `<button type="button" class="chip my-status" data-status="${o.is_active ? "sold" : "active"}" data-id="${o.id}">${o.is_active ? "Продано · снять с сайта" : "Вернуть на сайт"}</button>` : ""}
        </aside>
      </div>`;
    initGeo();
    bindEdit();
  }
  // ── точка на карте: нажать на карту — поставить, метку можно перетащить; карта чистая (без флажка и надписей Leaflet) ──
  function geoHTML() {
    return `<div class="my-geo">
      <a class="my-ya" id="myYandex" href="https://yandex.ru/maps/35/krasnodar/" target="_blank" rel="noopener">${ic("search")}Проверить адрес в Яндекс Картах ↗</a>
      <p class="my-hint">В Яндекс Картах найдите дом и скопируйте координаты. Обе можно вставить сразу в поле «Широта».</p>
      <p class="my-geo-l">${ic("pin")}<span id="myGeoHint" role="status"></span></p>
      <div class="my-map" id="myMap" role="application" aria-label="Карта: нажмите, чтобы поставить точку"></div>
      <div class="my-grid2">
        <label class="my-f"><span>Широта</span><input id="myLatitude" inputmode="decimal" placeholder="45.035500" aria-describedby="myCoordError"></label>
        <label class="my-f"><span>Долгота</span><input id="myLongitude" inputmode="decimal" placeholder="38.975300" aria-describedby="myCoordError"></label>
      </div>
      <p class="my-hint my-coord-error" id="myCoordError" role="status"></p>
      <div class="my-geo-acts" id="myGeoActs"></div></div>`;
  }
  function loadLeaflet() {
    if (window.L) return Promise.resolve();
    if (!leafletP) leafletP = new Promise((res, rej) => {
      const css = document.createElement("link");
      css.rel = "stylesheet"; css.href = "/static/vendor/leaflet/leaflet.min.css";
      document.head.appendChild(css);
      const js = document.createElement("script");
      js.src = "/static/vendor/leaflet/leaflet.min.js"; js.onload = res; js.onerror = rej;
      document.head.appendChild(js);
    });
    return leafletP;
  }
  function geoState() {
    const hint = $("myGeoHint"), acts = $("myGeoActs");
    if (!hint) return;
    const messages = {
      manual: "Точка указана вручную. Метку можно перетащить.",
      clear: "Ручная точка будет удалена при сохранении.",
      address: "Метка поставлена по улице и номеру дома. При необходимости уточните её.",
    };
    const message = coordsEdited ? "Поставьте метку по введённым координатам."
      : messages[pointMode] || addressCheck?.message || (pt
        ? (o.geo_level === "house" ? "Точка на карте. Нажмите на карту или перетащите метку, чтобы уточнить."
          : "Примерная точка. Нажмите на нужный дом или введите координаты.")
        : "Укажите улицу и дом для поиска. Точку также можно поставить на карте.");
    if (hint.textContent !== message) hint.textContent = message;
    const undo = coordsEdited || ["manual", "clear"].includes(pointMode);
    acts.innerHTML = `<button type="button" class="chip" data-geo="coords">Поставить по координатам</button>`
      + (undo ? `<button type="button" class="chip" data-geo="undo">${ic("x")}Отменить правку точки</button>` : "")
      + (!undo && o.geo_mine ? `<button type="button" class="chip" data-geo="clear">${ic("trash")}Убрать мою точку</button>` : "");
  }
  function placeMarker(lat, lon) {
    if (!geoMarker) {
      geoMarker = L.marker([lat, lon], { draggable: true, keyboard: false,
        icon: L.divIcon({ className: "my-pin-wrap", html: '<span class="my-pin"></span>', iconSize: [30, 30], iconAnchor: [15, 30] }) }).addTo(geoMap);
      geoMarker.on("dragend", () => { const p = geoMarker.getLatLng(); manualPoint(p.lat, p.lng); });
    } else geoMarker.setLatLng([lat, lon]);
  }
  function cancelAddressCheck() {
    clearTimeout(addressCheck?.timer);
    addressCheck = null;
  }
  const savedPoint = () => o.lat != null && o.lon != null ? { lat: o.lat, lon: o.lon } : null;
  function syncPoint(zoom = false) {
    if (!coordsEdited) {
      $("myLatitude").value = pt ? pt.lat.toFixed(6) : "";
      $("myLongitude").value = pt ? pt.lon.toFixed(6) : "";
    }
    if (geoMap && pt) {
      placeMarker(pt.lat, pt.lon);
      if (zoom) geoMap.setView([pt.lat, pt.lon], Math.max(geoMap.getZoom(), 17));
    } else if (geoMarker) {
      geoMarker.remove();
      geoMarker = null;
    }
    geoState();
  }
  function restorePoint() {
    cancelAddressCheck();
    pointMode = "saved";
    coordsEdited = false;
    pt = savedPoint();
    $("myCoordError").textContent = "";
    syncPoint(true);
  }
  function manualPoint(lat, lon, zoom = false) {
    const [south, west, north, east] = data.point_box;
    if (!(south <= lat && lat <= north && west <= lon && lon <= east)) {
      $("myCoordError").textContent = "Проверьте широту и долготу. Точка должна быть в пределах региона работы сервиса.";
      syncPoint();
      return false;
    }
    cancelAddressCheck();
    pointMode = "manual";
    coordsEdited = false;
    pt = { lat: Number(lat.toFixed(6)), lon: Number(lon.toFixed(6)) };
    $("myCoordError").textContent = "";
    syncPoint(zoom);
    updatePreview();
    return true;
  }
  function applyCoordinates() {
    const read = (id) => {
      const value = $(id).value.trim().replace(",", ".");
      return /^[+-]?\d+(?:\.\d+)?$/.test(value) ? Number(value) : NaN;
    };
    return manualPoint(read("myLatitude"), read("myLongitude"), true);
  }
  function coordinateInput() {
    cancelAddressCheck();
    coordsEdited = true;
    $("myCoordError").textContent = "";
    geoState();
  }
  function pasteCoordinates(e) {
    if (!["myLatitude", "myLongitude"].includes(e.target.id)) return;
    const value = e.clipboardData.getData("text").trim();
    const pair = value.match(/^([+-]?\d+(?:[.,]\d+)?)(?:\s*;\s*|,\s+|\s+)([+-]?\d+(?:[.,]\d+)?)$/)
      || value.match(/^([+-]?\d+\.\d+),([+-]?\d+\.\d+)$/);
    if (!pair) return;
    e.preventDefault();
    $("myLatitude").value = pair[1];
    $("myLongitude").value = pair[2];
    coordinateInput();
    applyCoordinates();
  }
  function addressChanged(street, house) {
    return street !== (o.street || "").trim() || house !== (o.house || "").trim();
  }
  function updateAddressPoint() {
    const f = $("myForm");
    const [street, house, complex, district] = ["street", "house", "complex", "district"].map((k) => f.elements[k].value.trim());
    const city = o.settlement || "Краснодар";
    const q = street ? `${city}, ${street} ${house}` : complex ? `${city}, ЖК ${complex}` : [city, district].filter(Boolean).join(", ");
    $("myYandex").href = `https://yandex.ru/maps/35/krasnodar/?text=${encodeURIComponent(q.trim())}`;
    if (coordsEdited || o.geo_locked || ["manual", "clear"].includes(pointMode)) return;
    const key = JSON.stringify([o.id, street, house]);
    if (addressCheck?.key === key) return;
    cancelAddressCheck();
    const check = addressCheck = { key, message: "" };
    const changed = addressChanged(street, house);
    pt = changed ? null : savedPoint();
    pointMode = "saved";
    if (street && /^\d/.test(house) && (changed || o.geo_level !== "house")) {
      check.message = "Ищем дом по адресу…";
      check.timer = setTimeout(async () => {
        const query = new URLSearchParams({ street, house });
        if (o.id) query.set("id", o.id);
        try {
          const r = await call(`/api/listings/address-point?${query}`);
          if (addressCheck !== check || !f.isConnected) return;
          if (r.ok && r.data.point) {
            pt = r.data.point;
            pointMode = "address";
          }
          check.message = !r.ok ? "Не удалось проверить адрес. Можно указать точку вручную."
            : pt && pointMode === "address" ? "" : "Точный дом не найден. Проверьте адрес в Яндекс Картах или укажите точку вручную.";
        } catch {
          if (addressCheck !== check || !f.isConnected) return;
          check.message = "Не удалось проверить адрес. Можно указать точку вручную.";
        }
        syncPoint(pointMode === "address");
        updatePreview();
      }, 450);
    }
    syncPoint();
  }
  async function initGeo() {
    geoMap?.remove();
    geoMap = null;
    geoMarker = null;
    restorePoint();
    const box = $("myMap");
    if (!box) return;
    try { await loadLeaflet(); } catch { box.innerHTML = `<p class="my-hint">Карта не загрузилась — проверьте интернет и обновите страницу.</p>`; return; }
    if (!box.isConnected) return;
    geoMap = L.map(box, { zoomControl: true, scrollWheelZoom: false, attributionControl: false })
      .setView(pt ? [pt.lat, pt.lon] : [45.035, 38.975], pt ? 17 : 12);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }).addTo(geoMap);
    L.control.attribution({ prefix: false }).addAttribution("© OpenStreetMap").addTo(geoMap);   // подпись OSM обязательна по их правилам
    if (pt) placeMarker(pt.lat, pt.lon);
    geoMap.on("click", (e) => manualPoint(e.latlng.lat, e.latlng.lng));
    setTimeout(() => geoMap && geoMap.invalidateSize(), 60);
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-geo]");
    if (!b) return;
    if (b.dataset.geo === "coords") { applyCoordinates(); return; }
    if (b.dataset.geo === "undo") {
      restorePoint();
      updateAddressPoint();
    } else if (b.dataset.geo === "clear") {
      cancelAddressCheck();
      pt = null;
      pointMode = "clear";
      syncPoint();
    }
    updatePreview();
  });
  function photosHTML() {
    const photos = o.photos || [], busy = saving || preparingPhotos;
    const full = photos.length >= data.max_photos;
    const list = photos.map((u, i) => `<div class="my-ph"${isNew ? ` data-photo-index="${i}" draggable="${!busy}"` : ""}>
      <img src="${esc(u)}" alt="Фото ${i + 1}" draggable="false">
      ${i === 0 ? `<em>Обложка</em>` : isNew ? `<button type="button" class="my-ph-cover" data-photo-cover="${i}"
        aria-label="Сделать фото ${i + 1} обложкой" ${busy ? "disabled" : ""}>На обложку</button>` : ""}
      <button type="button" data-photo-del="${i}" aria-label="Удалить фото ${i + 1}" ${busy ? "disabled" : ""}>${ic("x")}</button></div>`).join("");
    return `<div class="my-drop" id="myDrop">
      <input type="file" accept="image/*" multiple hidden id="myFiles" ${busy || full ? "disabled" : ""}>
      <button type="button" class="my-photo-pick" data-photo-pick aria-label="Добавить фото" ${busy || full ? "disabled" : ""}>
        ${ic("plus")}<span><strong>${full ? "Достигнут лимит фото" : "Добавить фото"}</strong>
          <small>${full ? "Удалите снимок, чтобы добавить новый." : "Перетащите фото сюда или выберите файлы"}</small></span>
      </button>
      ${photos.length ? `<div class="my-phs">${list}</div>` : ""}
      <p class="my-hint">${photos.length} из ${data.max_photos} · ${isNew && photos.length > 1
        ? "Перетаскивайте снимки, чтобы менять порядок. Первое фото станет обложкой." : "Первое фото станет обложкой."}</p></div>`;
  }
  function videoControlsHTML() {
    const current = o.video_url && pendingVideo !== null;
    const maxMb = data.max_video_bytes / 1e6;
    return `${current ? `<video controls playsinline preload="none" src="${esc(o.video_url)}" aria-label="Загруженное видео"></video>` : ""}
      <div class="my-video-actions">
        <input type="file" id="myVideoFile" accept=".mp4,.webm,video/mp4,video/webm" hidden>
        <button type="button" class="pill light" data-video-pick>${current || pendingVideo ? "Выбрать другой файл" : "Выбрать видеофайл"}</button>
        ${pendingVideo !== undefined ? `<button type="button" class="pill light" data-video-reset>Отменить</button>`
          : current ? `<button type="button" class="pill light" data-video-remove>Удалить видео</button>` : ""}
      </div>
      <p class="my-hint" aria-live="polite">${pendingVideo === null ? "Файл будет удалён при сохранении."
        : pendingVideo ? `Выбран файл: ${esc(pendingVideo.name)}` : `MP4 или WebM, до ${maxMb} МБ.`}</p>`;
  }
  function refreshVideoControls() {
    $("myVideoControls").innerHTML = videoControlsHTML();
  }
  function formVals() {
    const f = $("myForm");
    const values = Object.fromEntries(new FormData(f).entries());
    if (f.elements.hot_enabled) values.hot_enabled = f.elements.hot_enabled.checked;
    if (values.type === "land") values.own_repair = "";
    return values;
  }
  function paintHot(check) {
    const { result, message, form } = check;
    const label = hotLabel(result?.hot);
    const shown = label && form.elements.hot_enabled.checked;
    const badge = $("myHotBadge");
    badge.hidden = !shown;
    badge.textContent = shown ? label : "";
    badge.classList.toggle("drop", result?.hot === "drop");
    badge.closest(".my-prev-card").classList.toggle("hot", Boolean(shown));
    const hint = $("myHotHint");
    let text = message;
    if (label) {
      const reason = result.hot === "drop" ? "Подходит по снижению опубликованной цены за неделю."
        : `Цена за м² на ${Math.abs(result.market_diff)}% ниже медианы по ${result.market_n} похожим объектам.`;
      text = shown ? `${reason} В поиске будет рамка «${label}».` : `${reason} Включите рамку, чтобы показать её в поиске.`;
    } else if (result?.market_diff != null) {
      const diff = result.market_diff;
      text = diff === 0 ? "Цена за м² совпадает с медианой. В поиске будет обычная рамка."
        : `Цена за м² на ${Math.abs(diff)}% ${diff < 0 ? "ниже" : "выше"} медианы. В поиске будет обычная рамка.`;
    }
    if (hint.textContent !== text) hint.textContent = text;
  }
  function checkHot(v, price) {
    const form = $("myForm");
    const input = { id: o.id || null, type: v.type, deal: v.deal, price: v.price, rooms: v.rooms,
      area: v.area, district: v.district, complex: v.complex, own_repair: v.own_repair,
      description: v.own_repair ? "" : v.description };
    const key = JSON.stringify(input);
    if (hotCheck?.form !== form || hotCheck.key !== key) {
      clearTimeout(hotCheck?.timer);
      const check = hotCheck = { form, key, message: "Укажите цену, площадь, комнаты и район или ЖК для сравнения." };
      const comparable = v.type === "flat" && Number(String(v.area).replace(",", ".")) > 5 && v.rooms !== "" &&
        (v.district.trim() || v.complex.trim());
      if (price && (o.id || comparable)) {
        check.message = "Сравниваем цену…";
        check.timer = setTimeout(async () => {
          try {
            const response = await call("/api/listings/hot-preview", input);
            if (response.ok) {
              check.result = response.data;
              check.message = "Рамка появится, когда цена подойдёт по сравнению с рынком или по недавнему снижению.";
            } else {
              check.message = response.data.detail || "Сервис проверит цену при сохранении.";
            }
          } catch {
            check.message = "Сервис проверит цену при сохранении.";
          }
          if (hotCheck === check && form.isConnected) paintHot(check);
        }, 350);
      } else if (price && v.type !== "flat") {
        check.message = "Для этого типа объекта рамка доступна после снижения опубликованной цены.";
      }
    }
    paintHot(hotCheck);
  }
  function updatePreview() {
    const v = formVals();
    const deal = v.deal || o.deal || "sale";
    // 24.10: общее правило цены (pickers.js moneyRub, на сервере app/money.py): «6,5», «6500», «6500000» — одно и то же
    const price = (window.moneyRub && window.moneyRub(v.price, deal)) || 0;
    $("myPriceHint").textContent = price ? `= ${Math.round(price).toLocaleString("ru-RU")} ₽${deal === "rent" ? " в месяц" : ""}` : (deal === "rent" ? "Например: 40 (тыс.) или 40000" : "Например: 6,5 — это миллионы ₽");
    $("myUnit").textContent = deal === "rent" ? "₽ в месяц" : "млн ₽";
    const desc = $("myForm").description.value;
    $("myLen").textContent = desc.length;
    const x = { ...o, ...(own ? v : { district: v.district, complex: v.complex, street: v.street, house: v.house }), price, deal, rooms: v.rooms === "" ? null : Number(v.rooms ?? o.rooms) };
    const rooms = x.rooms === 0 ? "Студия" : x.rooms ? `${x.rooms}-комн.` : "";
    const what = own ? [TYPES[x.type] || "", rooms, v.area && `${v.area} м²`, v.land && `${v.land} сот.`, v.floor && `${v.floor}${v.floors ? "/" + v.floors : ""} эт.`].filter(Boolean).join(", ") : o.title;
    const photo = (o.photos || [])[0];
    $("myPrev").innerHTML = `<p class="my-prev-l">Так увидят коллеги в поиске</p>
      <div class="my-prev-card"><div class="my-prev-ph"><small class="hot-ribbon" id="myHotBadge" hidden></small>${photo ? `<img src="${esc(photo)}" alt="">` : `<span class="ph-none"><img src="/static/favicon.svg" alt=""><small>Фото у агента</small></span>`}</div>
        <div class="my-prev-b"><small>${esc(head(x) || "Район / ЖК / улица")}</small><b>${price ? esc(money(price, deal)) : "Цена"}</b>
          <span>${esc(what || "Параметры")}</span><em>${esc(place(x) || "")}</em></div></div>`;
    const has = (k) => String(v[k] || "").trim();
    const checks = own ? [
      [!!price, "Цена"], [has("district") || has("complex") || has("street"), "Район, ЖК или улица"],
      [has("area"), "Площадь"], [!!pt, "Точка на карте"], [desc.trim().length > 40, "Описание (хотя бы пара предложений)"],
      [(o.photos || []).length > 0 || Boolean(ListingDrive.normalize(v.photo_drive_url)), "Фото"],
    ] : [[!!price, "Цена"], [desc.trim().length > 40, "Описание"], [(o.photos || []).length > 0, "Фото"]];
    $("myCheck").innerHTML = checks.map(([ok, t]) => `<li class="${ok ? "ok" : ""}">${ic(ok ? "check-circle" : "x-circle")}${t}</li>`).join("");
    if (own) checkHot(v, price);
  }
  function showFor(t) {
    document.querySelectorAll("[data-show]").forEach((el) => { el.hidden = !el.dataset.show.split(" ").includes(t); });
  }
  function bindEdit() {
    const f = $("myForm");
    if (own) {
      showFor(f.type.value);
      ListingDrive.bind(f);
    }
    if (window.Combo && f.district) {   // 16.11: и у объявлений из чатов — район и ЖК из подсказок
      const onPick = () => { updateAddressPoint(); updatePreview(); };
      Combo(f.district, { options: () => (meta.districts || []).map((d) => ({ value: d })), onPick });
      Combo(f.complex, { options: () => complexes.map((c) => ({ value: c.name, meta: `${c.n}` })), onPick });
    }
    const isCoordinate = (el) => el.id === "myLatitude" || el.id === "myLongitude";
    f.addEventListener("input", (e) => {
      if (isCoordinate(e.target)) { coordinateInput(); return; }
      if (["street", "house", "district", "complex"].includes(e.target.name)) updateAddressPoint();
      updatePreview();
    });
    f.addEventListener("paste", pasteCoordinates);
    f.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && isCoordinate(e.target)) { e.preventDefault(); applyCoordinates(); }
    });
    f.addEventListener("submit", (e) => { e.preventDefault(); save(); });
    f.addEventListener("change", (e) => {
      if (e.target.id !== "myVideoFile") return;
      const file = e.target.files[0];
      if (!file) return;
      if (!/\.(mp4|webm)$/i.test(file.name) || !file.size || file.size > data.max_video_bytes) {
        toast(`Выберите MP4 или WebM до ${data.max_video_bytes / 1e6} МБ.`, 4500);
        e.target.value = "";
        return;
      }
      pendingVideo = file;
      refreshVideoControls();
    });
    bindPhotos();
    updateAddressPoint();
    updatePreview();
  }
  const isFileDrag = (event) => event.dataTransfer?.types.includes("Files") || !!event.dataTransfer?.files.length;
  function moveDraftPhoto(from, to) {
    if (!isNew || saving || preparingPhotos || from === to || !o.photos[from] || !o.photos[to]) return;
    const [photo] = o.photos.splice(from, 1);
    o.photos.splice(to, 0, photo);
    refreshPhotos();
  }
  function bindPhotos() {
    const drop = $("myDrop");
    if (!drop) return;
    let dragged = null, over = null;
    const highlight = (target) => {
      if (over === target) return;
      over?.classList.remove("photo-over");
      over = target;
      over?.classList.add("photo-over");
    };
    const finish = () => {
      highlight(null);
      dragged?.classList.remove("photo-moving");
      dragged = null;
      drop.classList.remove("over");
    };
    drop.addEventListener("dragstart", (e) => {
      const card = e.target.closest("[data-photo-index]");
      if (!card || saving || preparingPhotos) { e.preventDefault(); return; }
      dragged = card;
      dragged.classList.add("photo-moving");
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("application/x-1plus1-photo", card.dataset.photoIndex);
    });
    drop.addEventListener("dragover", (e) => {
      if (isFileDrag(e)) {
        e.preventDefault();
        const ready = !$("myFiles").disabled;
        e.dataTransfer.dropEffect = ready ? "copy" : "none";
        drop.classList.toggle("over", ready);
      } else if (dragged) {
        const target = e.target.closest("[data-photo-index]");
        e.preventDefault();
        highlight(target === dragged ? null : target);
        e.dataTransfer.dropEffect = over ? "move" : "none";
      }
    });
    drop.addEventListener("dragleave", (e) => {
      if (!drop.contains(e.relatedTarget)) {
        drop.classList.remove("over");
        highlight(null);
      }
    });
    drop.addEventListener("drop", (e) => {
      if (isFileDrag(e)) {
        e.preventDefault();
        finish();
        addPhotos([...e.dataTransfer.files]);
      } else if (dragged) {
        e.preventDefault();
        const target = e.target.closest("[data-photo-index]");
        if (target) moveDraftPhoto(Number(dragged.dataset.photoIndex), Number(target.dataset.photoIndex));
        finish();
      }
    });
    drop.addEventListener("dragend", finish);
    $("myFiles").addEventListener("change", (e) => { addPhotos([...e.target.files]); e.target.value = ""; });
  }
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, (e) => {
      if (!$("myDrop") || e.defaultPrevented || !isFileDrag(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "none";
    });
  }
  async function writeNice() {   // «Написать красиво»: нейросеть пишет продающий текст по параметрам
    const btn = $("myAi"), box = $("myAiBox");
    btn.disabled = true; btn.classList.add("busy");
    box.hidden = false;
    box.innerHTML = `<div class="my-ai-wait"><i></i><i></i><i></i><span>Пишем текст по вашим параметрам…</span></div>`;
    const v = formVals();
    const r = await call("/api/agent/describe", { ...(own ? v : { type: o.type, deal: o.deal, rooms: o.rooms, area: o.area, land: o.land,
      floor: o.floor, floors: o.floors, district: o.district, complex: o.complex, street: o.street, house: o.house }),
      price: v.price, description: $("myForm").description.value, photos: (o.photos || []).length });
    btn.disabled = false; btn.classList.remove("busy");
    if (!r.ok) { box.innerHTML = `<p class="err">${esc(r.data.detail || "Не получилось.")}</p>`; return; }
    box.innerHTML = `<p class="my-ai-l">${ic("sparkle")}Вариант от нейросети — проверьте факты перед публикацией</p>
      <div class="my-ai-text">${esc(r.data.text)}</div>
      <div class="my-ai-acts"><button type="button" class="pill" data-ai-use>Вставить в описание</button>
        <button type="button" class="pill light" data-ai-again>Другой вариант</button>
        <button type="button" class="chip" data-ai-close>Закрыть</button></div>`;
    box.dataset.text = r.data.text;
  }
  function saveError(text) {
    const err = $("myErr");
    err.textContent = text;
    err.hidden = false;
    err.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  function savingState(text = "") {
    const btn = document.querySelector(".my-save");
    btn.disabled = !!text;
    btn.textContent = text || (isNew ? "Опубликовать" : "Сохранить");
    document.querySelectorAll("#myVideoControls input, #myVideoControls button, [name=kinescope_url], .my-status, [data-photo-del], [data-photo-cover]")
      .forEach((el) => { el.disabled = !!text; });
    document.querySelectorAll("#myFiles, [data-photo-pick]").forEach((el) => {
      el.disabled = !!text || (o.photos || []).length >= data.max_photos;
    });
  }
  async function save() {
    if (saving || preparingPhotos) return;
    $("myErr").hidden = true;
    if (coordsEdited && !applyCoordinates()) return;
    const fd = formVals();
    const street = fd.street.trim(), house = fd.house.trim();
    // Для объявления из чатов отправляем только редактируемые поля.
    if (!own) for (const k of Object.keys(fd)) {
      const place = ["district", "complex", "street", "house"].includes(k);
      if (!["price", "description", "kinescope_url"].includes(k) && !(place && String(fd[k] ?? "").trim() !== String(o[k] ?? "").trim())) delete fd[k];
    }
    if (["manual", "clear"].includes(pointMode)) {
      fd.lat = pt ? pt.lat : "";
      fd.lon = pt ? pt.lon : "";
    } else if (!o.geo_locked && street && house && (isNew || addressChanged(street, house) || o.geo_level !== "house")) {
      fd.locate_address = true;
    }
    const creating = isNew;
    if (creating && o.photos.length) fd.photos = o.photos.slice();
    let saved = false;
    saving = true;
    savingState("Сохраняем…");
    try {
      const r = await call(creating ? "/api/agent/listings" : `/api/agent/listings/${o.id}`, fd);
      if (!r.ok) { saveError(r.data.detail || "Не получилось сохранить."); return; }
      saved = true;
      data.items = r.data.items;
      if (creating) {
        history.replaceState(null, "", `/my/edit?id=${r.data.id}`);
        openEdit(r.data.id, pendingVideo);
      } else {
        o = data.items.find((x) => x.id === o.id) || o;
        const form = $("myForm");
        if (own) {
          form.elements.description.value = o.description_text ?? o.description ?? "";
          form.elements.photo_drive_url.value = o.photo_drive_url || "";
          form.elements.video_drive_url.value = o.video_drive_url || "";
          if (!o.kinescope_url) form.querySelector("[data-legacy-kinescope]")?.remove();
          ListingDrive.refresh(form);
        } else form.elements.kinescope_url.value = o.kinescope_url || "";
        restorePoint();
        updateAddressPoint();
        updatePreview();
      }
      if (pendingVideo !== undefined) {
        savingState(pendingVideo ? "Загружаем видео…" : "Удаляем видео…");
        const url = `/api/agent/listings/${o.id}/video`;
        const video = pendingVideo ? await fetch(url, { method: "POST", credentials: "same-origin", body: pendingVideo })
          : await fetch(url, { method: "DELETE", credentials: "same-origin" });
        const result = await video.json().catch(() => ({}));
        if (!video.ok) {
          const message = video.status === 413 ? "Видео превышает допустимый размер."
            : result.detail || "Не удалось сохранить изменение видео. Попробуйте ещё раз.";
          saveError(`Объявление сохранено. ${message}`);
          return;
        }
        o.video_url = result.video_url;
        pendingVideo = undefined;
        refreshVideoControls();
      }
      toast(creating ? "Объект опубликован" : "Сохранено");
    } catch {
      saveError(saved ? "Объявление сохранено. Изменение видео не подтверждено. Попробуйте ещё раз."
        : "Не получилось сохранить. Проверьте соединение и попробуйте ещё раз.");
    } finally {
      saving = false;
      savingState();
    }
  }
  function shrink(file, limit = 4000000) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const original = URL.createObjectURL(file);
      img.onload = () => {
        try {
          const c = document.createElement("canvas");
          const ctx = c.getContext("2d");
          for (let side = 1600; side >= 320; side *= 0.8) {
            const scale = Math.min(1, side / Math.max(img.naturalWidth, img.naturalHeight));
            c.width = Math.max(1, Math.round(img.naturalWidth * scale));
            c.height = Math.max(1, Math.round(img.naturalHeight * scale));
            ctx.drawImage(img, 0, 0, c.width, c.height);
            const photo = c.toDataURL("image/jpeg", 0.85);
            if (photo.length <= limit) {
              if (photo.length < 1359) throw new Error("Выберите фото большего размера.");
              resolve(photo);
              return;
            }
          }
          throw new Error("Фото слишком большое. Выберите файл меньшего размера.");
        } catch (error) {
          reject(error);
        } finally {
          URL.revokeObjectURL(original);
        }
      };
      img.onerror = () => {
        URL.revokeObjectURL(original);
        reject(new Error("Не получилось открыть фото. Попробуйте JPEG или PNG."));
      };
      img.src = original;
    });
  }
  async function addPhotos(files) {
    if (saving || preparingPhotos || !files.length) return;
    const target = o, draft = isNew;
    const remaining = Math.max(0, data.max_photos - (target.photos || []).length);
    const selected = files.slice(0, remaining);
    if (!selected.length) { toast(`Не больше ${data.max_photos} фото.`); return; }
    let problem = selected.length < files.length ? `Выбрали первые ${remaining} фото. Лимит по карточке — ${data.max_photos}.` : "";
    const budget = draft ? Math.min(4000000, Math.floor(data.max_draft_photo_data / data.max_photos)) : undefined;
    preparingPhotos = true;
    savingState(draft ? "Подготавливаем фото…" : "Загружаем фото…");
    try {
      for (const file of selected) {
        let photo;
        try { photo = await shrink(file, budget); } catch (error) { problem = error.message; continue; }
        if (o !== target || !$("myDrop")) return;
        if (draft) {
          if (!target.photos.includes(photo)) target.photos.push(photo);
        } else {
          const r = await call(`/api/agent/listings/${target.id}/photos`, { data: photo });
          if (o !== target || !$("myDrop")) return;
          if (!r.ok) { problem = r.data.detail || "Фото не загрузилось."; break; }
          target.photos = r.data.photos;
        }
        refreshPhotos();
      }
    } catch {
      problem = "Не получилось загрузить фото. Проверьте соединение.";
    } finally {
      preparingPhotos = false;
      if (o === target && $("myDrop")) {
        savingState();
        refreshPhotos();
        if (problem) toast(problem, 5000);
      }
    }
  }
  function refreshPhotos() {
    const sec = $("myDrop").parentElement;
    sec.innerHTML = `<h3><b>${own ? 6 : 3}</b>Фото</h3>${photosHTML()}`;
    bindPhotos();
    updatePreview();
  }

  async function setStatus(id, status) {
    if (status === "sold" && !confirm("Снять объект с сайта? Его можно будет вернуть.")) return;
    const r = await call(`/api/agent/listings/${id}`, { status });
    if (!r.ok) { toast(r.data.detail || "Не получилось."); return; }
    data.items = r.data.items;
    toast(status === "sold" ? "Объект снят с сайта" : "Объект снова на сайте");
    if (location.pathname === "/my") renderList(); else openEdit(id);
  }
  function openEdit(id, videoFile) {
    isNew = !id;
    pendingVideo = videoFile;
    o = isNew ? { type: "flat", deal: "sale", photos: [] } : data.items.find((x) => x.id === id);
    if (!o) { main.innerHTML = `<div class="wk-empty">${ic("alert")}<b>Объект не найден</b>Возможно, это не ваше объявление. <a class="pill" href="/my">К моим объектам</a></div>`; return; }
    if (!isNew && !o.can_edit) {
      if (!data.access && o.source !== "feed") {
        const expiry = o.is_active && o.live_until ? (o.source === "own"
          ? `Подтвердите актуальность в уведомлении или письме, чтобы продлить размещение. Без подтверждения объявление уйдёт в архив на ${data.archive_days} дней, затем будет удалено.`
          : `Если объявление не появится в чате снова, оно уйдёт в архив на ${data.archive_days} дней, затем будет удалено.`) : "";
        main.innerHTML = `<section class="my-card my-access-card">
          <div class="my-card-h"><span class="my-ic">${ic("shield")}</span><div>
            <h2>Редактирование доступно с подпиской</h2><p>${esc(o.title)}</p></div></div>
          <strong>${esc(lifetime(o))}</strong><p>Объявление остаётся привязано к вашему номеру.</p>
          ${expiry ? `<p>${esc(expiry)}</p>` : ""}
          <div class="my-access-actions"><a class="pill" href="/pay">Оформить подписку</a>
            <a class="pill light" href="/my">К моим объектам</a></div></section>`;
      } else {
        main.innerHTML = `<div class="wk-empty">${ic("ban")}<b>Редактирование недоступно</b>${esc(o.edit_reason || "Проверьте доступ к объявлению.")}
          <a class="pill" href="/my">К моим объектам</a></div>`;
      }
      return;
    }
    own = isNew || o.source === "own";
    renderEdit();
  }

  // ─── нажатия ───
  document.addEventListener("click", async (e) => {
    const t = e.target.closest("button");
    if (!t) return;
    if (t.id === "myAi" || t.hasAttribute("data-ai-again")) { writeNice(); return; }
    if (t.hasAttribute("data-ai-use")) {
      const ta = $("myForm").description;
      ta.value = $("myAiBox").dataset.text || ta.value;
      ta.dispatchEvent(new Event("input", { bubbles: true }));
      $("myAiBox").hidden = true;
      toast("Текст вставлен — не забудьте сохранить");
      return;
    }
    if (t.hasAttribute("data-ai-close")) { $("myAiBox").hidden = true; return; }
    if (t.id === "myAddPhone") { const m = $("myMorePh"); m.hidden = !m.hidden; t.classList.toggle("on", !m.hidden); return; }
    if (t.hasAttribute("data-video-pick")) { $("myVideoFile").click(); return; }
    if (t.hasAttribute("data-video-reset") || t.hasAttribute("data-video-remove")) {
      pendingVideo = t.hasAttribute("data-video-remove") ? null : undefined;
      refreshVideoControls();
      return;
    }
    if (t.dataset.tab) { tab = t.dataset.tab; renderGrid(); return; }
    if (t.hasAttribute("data-q-clear")) { q = ""; const qi = $("myQ"); if (qi) { qi.value = ""; qi.focus(); } renderGrid(); return; }
    if (t.dataset.status) { setStatus(Number(t.dataset.id), t.dataset.status); return; }
    if (t.dataset.copy) {
      try { await navigator.clipboard.writeText(t.dataset.copy); toast("Скопировано"); } catch { toast(t.dataset.copy, 5000); }
      return;
    }
    if (t.hasAttribute("data-photo-pick")) {
      $("myFiles").click();
      return;
    }
    if (t.hasAttribute("data-photo-cover")) {
      moveDraftPhoto(Number(t.dataset.photoCover), 0);
      return;
    }
    if (t.hasAttribute("data-photo-del")) {
      if (saving || preparingPhotos) return;
      const index = Number(t.dataset.photoDel);
      if (isNew) {
        o.photos.splice(index, 1);
        refreshPhotos();
        return;
      }
      if (!confirm("Удалить это фото?")) return;
      const r = await call(`/api/agent/listings/${o.id}/photos`, { url: o.photos[index] }, "DELETE");
      if (!r.ok) { toast(r.data.detail || "Не получилось."); return; }
      o.photos = r.data.photos; refreshPhotos(); return;
    }
    const seg = t.closest(".my-seg");
    if (seg && t.dataset.v !== undefined) {   // выбор кнопками: тип, сделка, комнаты
      const f = $("myForm"), g = seg.dataset.group;
      const again = g === "rooms" && t.classList.contains("on");
      seg.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === t && !again));
      f[g].value = again ? "" : t.dataset.v;
      if (g === "type") showFor(t.dataset.v);
      updatePreview();
    }
  });

  async function load() {
    const [r, m] = await Promise.all([call("/api/agent"), call("/api/meta")]);
    if (r.status === 401) {
      main.innerHTML = `<div class="wk-empty">${ic("user")}<b>Войдите, чтобы управлять своими объектами</b><a class="pill" href="/?login=1">Войти</a></div>`;
      return;
    }
    if (!r.ok) { main.innerHTML = `<div class="wk-empty">${ic("alert")}<b>Не получилось загрузить</b>${esc(r.data.detail || "Обновите страницу.")}</div>`; return; }
    data = r.data;
    meta = m.data || {};
    if (location.pathname === "/my/edit") {
      const id = Number(new URLSearchParams(location.search).get("id")) || 0;
      if (!id && !(data.phones.length && data.access)) { location.replace("/my"); return; }
      openEdit(id);
      call("/api/facets?deal=sale").then((f) => { complexes = (f.ok && f.data.complexes) || []; });
    } else renderList();
  }
  load();
})();
