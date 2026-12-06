/* Ссылки на материалы объекта в форме и описании. */
(() => {
  "use strict";
  const labels = { photo_drive_url: "Фото на диске", video_drive_url: "Видео на диске" };
  const error = "Разрешены только публичные ссылки Google Диска и Яндекс Диска.";
  const help = error + " Ссылки на Telegram и другие сайты отклоняются. Откройте просмотр по ссылке.";
  const token = /^[A-Za-z0-9_-]{1,200}$/;

  function normalize(value) {
    const raw = (value || "").trim();
    const share = /^https:\/\/([^/?#]+)(\/[^?#]*)?/i.exec(raw);
    if (!share || raw.length > 500 || /[\s\\\x00-\x1f]/.test(raw)) return "";
    const host = share[1].toLowerCase();
    const path = share[2] || "";
    if (["disk.yandex.ru", "disk.yandex.com", "yadi.sk"].includes(host) && /^\/[adi]\/[A-Za-z0-9_-]{1,200}\/?$/.test(path)) {
      return "https://" + host + path.replace(/\/$/, "");
    }
    if (host !== "drive.google.com") return "";

    const file = /^\/file\/(?:u\/[0-9]+\/)?d\/([A-Za-z0-9_-]{1,200})(?:\/(?:view|preview|edit))?\/?$/.exec(path);
    const folder = /^\/drive\/(?:u\/[0-9]+\/)?folders\/([A-Za-z0-9_-]{1,200})\/?$/.exec(path);
    const query = new URL(raw).searchParams;
    const params = new URLSearchParams();
    let sharePath;
    if (file) sharePath = "/file/d/" + file[1] + "/view";
    else if (folder) sharePath = "/drive/folders/" + folder[1];
    else if (path === "/open" || path === "/open/" || path === "/uc" || path === "/uc/") {
      const ids = query.getAll("id");
      if (ids.length !== 1 || !token.test(ids[0])) return "";
      if (path.startsWith("/open")) {
        sharePath = "/open";
        params.set("id", ids[0]);
      } else sharePath = "/file/d/" + ids[0] + "/view";
    } else return "";

    if (query.has("resourcekey")) {
      const keys = query.getAll("resourcekey");
      if (keys.length !== 1 || !token.test(keys[0])) return "";
      params.set("resourcekey", keys[0]);
    }
    const search = params.toString();
    return "https://" + host + sharePath + (search ? "?" + search : "");
  }

  function refresh(form) {
    const preview = form.querySelector("[data-drive-preview]");
    const rows = [];
    for (const [field, label] of Object.entries(labels)) {
      const input = form.elements[field];
      const href = normalize(input.value);
      input.setCustomValidity(input.value.trim() && !href ? error : "");
      if (!href) continue;
      const link = document.createElement("a");
      link.href = href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = label + " ↗";
      link.className = "ya-link";
      const row = document.createElement("div");
      row.append(link);
      rows.push(row);
    }
    preview.replaceChildren(...rows);
    preview.hidden = !rows.length;
  }

  function bind(form) {
    for (const field of Object.keys(labels)) form.elements[field].addEventListener("input", () => refresh(form));
    refresh(form);
  }

  function descriptionHTML(item, esc) {
    const text = item.description_text ?? item.description;
    const links = Object.entries(labels).flatMap(([field, label]) => {
      const href = normalize(item[field]);
      return href ? ['<p><a class="ya-link" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' +
        label + ' ↗</a></p>'] : [];
    });
    return (text ? "<p>" + esc(text) + "</p>" : "") + links.join("");
  }

  window.ListingDrive = { normalize, help, bind, refresh, descriptionHTML };
})();
