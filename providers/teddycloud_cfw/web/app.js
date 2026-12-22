// The page "Tonies" of the TeddyCloud CFW provider: the library on the left, the draft of a
// tonie on the right. It runs sandboxed and only talks to its own address: api/... and img/<token>.
//
// In the app it is shown in a frame that loads nothing by itself: requests go through fetch,
// which the app relays, images come as blob: addresses, and window.musicAssistant is there.
// In a window of its own (older apps) it works the same, without window.musicAssistant.
//
// Every change goes to the server one at a time and the page shows the draft the server sends
// back; while a change is on its way the draft can not be edited. The server refuses a change
// made on an outdated draft, and the page then shows the current one.
"use strict";

const $ = (selector) => document.querySelector(selector);
const SECONDS_PER_MINUTE = 60;
const SEARCH_DELAY_MS = 300;
const TOAST_MS = 4000;
const RETRY_MS = 5000;
// the tempo steps offered, and the precision of a suggested tempo
const TEMPO_STEPS = [1, 1.03, 1.05, 1.08, 1.1, 1.15];
const TEMPO_PRECISION = 100;
const KINDS = ["album", "playlist", "artist", "track", "audiobook", "podcast"];
// items added as they are, and items only opened (their content is too much to add at once)
const LEAVES = ["track", "audiobook", "podcast_episode"];
const FOLDERS_ONLY = ["artist", "podcast"];
// the app relays no headers of the browser, so the page tells its language itself
const LANGUAGE = encodeURIComponent(navigator.language || "");
// the app, when the page is shown inside it
const app = window.musicAssistant;
// the tonie a menu action of the app opened the page at
const OPENED_AT = new URL(document.baseURI).searchParams.get("tonie");

const state = {
  texts: {},
  tonies: [],
  // the words a tonie's name must hold to be shown in the strip
  tonieFilter: "",
  activeKey: null,
  draft: null,
  // a change, a save or a discard is on its way to the server
  busy: false,
  // the change number the page is up to date with
  seen: 0,
  expired: false,
  selected: new Set(),
  anchor: null,
  // catalog: what the catalogs of the sources found beyond the library, for podcasts and audiobooks
  library: { kind: "album", search: "", parent: null, items: [], catalog: [], more: false, request: 0 },
};

// ---------- texts ----------

function t(key, args = []) {
  const text = state.texts[key] ?? key;
  return text.replace(/\{(\d+)\}/g, (match, index) => (index < args.length ? String(args[index]) : match));
}

function applyTexts() {
  document.querySelectorAll("[data-t]").forEach((el) => { el.textContent = t(el.dataset.t); });
  document.querySelectorAll("[data-t-label]").forEach((el) => {
    el.setAttribute("aria-label", t(el.dataset.tLabel));
    el.title = t(el.dataset.tLabel);
  });
  document.querySelectorAll("[data-t-placeholder]").forEach((el) => {
    el.placeholder = t(el.dataset.tPlaceholder);
  });
  document.title = t("title");
}

// ---------- requests ----------

class RequestError extends Error {
  constructor(message, status, conflict) {
    super(message);
    this.status = status;
    this.conflict = conflict;
  }
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    // text/plain: a simple request, no CORS preflight from the sandboxed page
    headers: { "Content-Type": "text/plain" },
    body: JSON.stringify(body),
  };
  const separator = path.includes("?") ? "&" : "?";
  const response = await fetch(`api/${path}${separator}lang=${LANGUAGE}`, options);
  if (response.status === 410) {
    showExpired();
    throw new RequestError(t("expired"), 410, false);
  }
  let data = null;
  try { data = await response.json(); } catch { /* no JSON */ }
  if (!response.ok) {
    throw new RequestError((data && data.error) || `HTTP ${response.status}`, response.status,
      !!(data && data.conflict));
  }
  return data;
}

function showExpired() {
  state.expired = true;
  $("#app").hidden = true;
  $("#message").textContent = t("expired");
  $("#message").hidden = false;
}

// ---------- toasts ----------

function toast(text, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = text;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), kind === "error" ? TOAST_MS * 2 : TOAST_MS);
}

// ---------- helpers ----------

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function formatDuration(seconds) {
  const total = Math.round(seconds || 0);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = String(total % 60).padStart(2, "0");
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${rest}` : `${minutes}:${rest}`;
}

const minutes = (seconds) => Math.round(seconds / SECONDS_PER_MINUTE);
const isSaving = (tonie) => !!tonie && ["queued", "running"].includes(tonie.job?.state);
const activeTonie = () => state.tonies.find((tonie) => tonie.key === state.activeKey);

// the blob: address of each image, by its token; an image is fetched when it comes into view
const images = new Map();
const imageObserver = new IntersectionObserver((seen) => {
  for (const entry of seen) {
    if (!entry.isIntersecting) continue;
    imageObserver.unobserve(entry.target);
    loadImage(entry.target);
  }
}, { rootMargin: "200px" });

function loadImage(img) {
  const token = img.dataset.token;
  if (!images.has(token)) {
    images.set(token, fetch("img/" + token)
      .then((response) => (response.ok ? response.blob() : Promise.reject(new Error())))
      .then((blob) => URL.createObjectURL(blob))
      .catch(() => { images.delete(token); return null; }));
  }
  images.get(token).then((address) => { if (address) img.src = address; });
}

function image(token, className) {
  if (!token) return el("div", `${className} placeholder`, "♪");
  const img = el("img", className);
  img.alt = "";
  img.dataset.token = token;
  imageObserver.observe(img);
  return img;
}

function draftSeconds(entries, tempo = 1) {
  return entries.reduce((total, e) => total + (e.type === "new" ? e.seconds / tempo : e.seconds), 0);
}

// the smallest tempo, in steps of 1 %, at which the new tracks fit: 1 when they fit as they
// are, null when not even the highest tempo is enough (or the tonie has no limit)
function fittingTempo(entries, tonie, maxTempo) {
  if (!limited(tonie)) return null;
  if (draftSeconds(entries) <= tonie.seconds_max) return 1;
  const kept = draftSeconds(entries.filter((e) => e.type !== "new"));
  const added = draftSeconds(entries.filter((e) => e.type === "new"));
  const room = tonie.seconds_max - kept;
  if (room <= 0 || added <= 0) return null;
  const tempo = Math.ceil((added / room) * TEMPO_PRECISION) / TEMPO_PRECISION;
  return tempo <= maxTempo ? tempo : null;
}

// whether a tonie holds only so much: TeddyCloud sets no limit on the length
const limited = (tonie) => tonie?.seconds_max != null;
// the title of an entry; a chapter without one is shown by its number on the tonie
const entryTitle = (entry) => entry.title || t("draft.chapter", [(entry.index ?? 0) + 1]);

const tempoPercent = (tempo) => Math.round((tempo - 1) * TEMPO_PRECISION);

// the entries with the selected ones moved one place up (-1) or down (1); a selection at the
// edge stays where it is and the rest closes up
function moveKeys(entries, keys, delta) {
  const result = [...entries];
  const indexes = result.map((_, index) => index);
  if (delta === 1) indexes.reverse();
  for (const index of indexes) {
    const other = index + delta;
    if (other < 0 || other >= result.length) continue;
    if (keys.has(result[index].key) && !keys.has(result[other].key)) {
      [result[index], result[other]] = [result[other], result[index]];
    }
  }
  return result;
}

function capacityBar(container, done, converting, max, over) {
  container.replaceChildren();
  const percent = (seconds) => (max > 0 ? Math.max(0, Math.min(100, (seconds / max) * 100)) : 0);
  const doneBar = el("div", over ? "done over" : "done");
  doneBar.style.width = `${percent(done)}%`;
  container.append(doneBar);
  const convertingPercent = Math.min(100 - percent(done), percent(converting));
  if (convertingPercent > 0) {
    const bar = el("div", "converting");
    bar.style.width = `${convertingPercent}%`;
    bar.title = t("card.converting");
    container.append(bar);
  }
}

// ---------- tonies ----------

async function loadTonies(refresh = false) {
  const result = await request("tonies" + (refresh ? "?refresh=1" : ""));
  // the first load tells from which change on the page is up to date
  if (!state.tonies.length && !state.seen) state.seen = result.changes;
  state.tonies = result.tonies;
  if (!state.tonies.some((tonie) => tonie.key === state.activeKey)) {
    const opened = state.tonies.some((tonie) => tonie.key === OPENED_AT);
    state.activeKey = opened && !state.draft ? OPENED_AT : result.active;
    state.draft = null;
    clearSelection();
  }
  renderTonies();
}

// the search only shows when the strip holds more tonies than fit at a glance
const SEARCH_FROM = 6;

const fold = (text) => text.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase();

function shownTonies() {
  const words = fold(state.tonieFilter).split(/\s+/).filter(Boolean);
  if (!words.length) return state.tonies;
  return state.tonies.filter((tonie) => {
    const name = fold(tonie.name ?? "");
    return words.every((word) => name.includes(word));
  });
}

function renderTonies() {
  const box = $("#tonies");
  box.replaceChildren();
  const search = $("#tonie-search");
  search.hidden = state.tonies.length < SEARCH_FROM && !state.tonieFilter;
  if (!state.tonies.length) box.append(el("p", "muted", t("no_tonies")));
  const shown = shownTonies();
  if (state.tonies.length && !shown.length) box.append(el("p", "muted", t("no_match")));
  for (const tonie of shown) {
    const card = el("button", "tonie" + (tonie.key === state.activeKey ? " selected" : ""));
    card.type = "button";
    card.dataset.tonie = tonie.key;
    card.setAttribute("aria-pressed", String(tonie.key === state.activeKey));
    card.append(image(tonie.image, "tonie-image"));
    const meta = el("div", "tonie-meta");
    meta.append(el("div", "tonie-name", tonie.name));
    const line = el("div", "tonie-line");
    line.append(el("span", null, limited(tonie)
      ? t("card.usage", [minutes(tonie.seconds_present), minutes(tonie.seconds_max)])
      : t("card.length", [minutes(tonie.seconds_present)])));
    if (isSaving(tonie)) line.append(el("span", "badge info", t("card.saving")));
    else if (tonie.job?.state === "failed") line.append(el("span", "badge danger", t("card.failed")));
    else if (tonie.dirty) line.append(el("span", "badge warning", t("card.changed")));
    meta.append(line);
    if (limited(tonie)) {
      const bar = el("div", "bar");
      capacityBar(bar, tonie.seconds_present - tonie.seconds_converting, tonie.seconds_converting,
        tonie.seconds_max, false);
      meta.append(bar);
    }
    card.append(meta);
    card.addEventListener("click", () => selectTonie(tonie.key));
    box.append(card);
  }
  updateStripArrows();
  app?.setTitle(activeTonie()?.name ?? "");
  box.querySelector(".tonie.selected")?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

async function selectTonie(key) {
  if (state.busy) return;
  if (key !== state.activeKey) {
    state.activeKey = key;
    state.draft = null;
    clearSelection();
    renderTonies();
    renderDraft();
  }
  await loadDraft();
}

function updateStripArrows() {
  const track = $("#tonies");
  $("#strip-left").hidden = track.scrollLeft <= 2;
  $("#strip-right").hidden = track.scrollLeft + track.clientWidth >= track.scrollWidth - 2;
}

// ---------- the draft ----------

async function loadDraft() {
  const key = state.activeKey;
  if (!key) return renderDraft();
  const result = await request("draft?tonie=" + encodeURIComponent(key));
  // an answer for a tonie the user has left since is dropped
  if (state.activeKey === key) showDraft(result);
}

function showDraft(draft) {
  const before = state.draft?.job;
  const wasSaving = before && ["queued", "running"].includes(before.state);
  if (wasSaving && draft.job?.state === "done") toast(t("toast.saved"));
  state.draft = draft;
  const present = new Set(draft.entries.map((e) => e.key));
  state.selected = new Set([...state.selected].filter((key) => present.has(key)));
  if (state.anchor && !present.has(state.anchor)) state.anchor = null;
  renderDraft();
}

function locked() {
  return state.busy || isSaving(activeTonie()) || ["queued", "running"].includes(state.draft?.job?.state);
}

function renderDraft() {
  const tonie = activeTonie();
  const draft = state.draft;
  const entries = draft?.entries ?? [];
  const tempo = draft?.tempo ?? 1;
  const seconds = draftSeconds(entries, tempo);
  const fits = !tonie
    || ((!limited(tonie) || seconds <= tonie.seconds_max) && entries.length <= tonie.chapters_max);
  const isLocked = locked();

  $("#draft").setAttribute("aria-label", tonie?.name ?? "");
  $("#tonie-name").textContent = tonie?.name ?? "";
  const capacity = $("#capacity");
  capacity.textContent = !tonie ? "" : limited(tonie)
    ? t("draft.capacity", [minutes(seconds), minutes(tonie.seconds_max), entries.length, tonie.chapters_max])
    : t("draft.length", [formatDuration(seconds), entries.length, tonie.chapters_max]);
  capacity.classList.toggle("danger", !fits);
  const converting = entries.filter((e) => e.type === "chapter" && e.transcoding)
    .reduce((total, e) => total + e.seconds, 0);
  $("#draft-bar").hidden = !limited(tonie);
  capacityBar($("#draft-bar"), seconds - converting, converting, tonie?.seconds_max ?? 0, !fits);
  renderTempo(tonie, draft, isLocked);

  const count = state.selected.size;
  $("#select-all").checked = count > 0 && count === entries.length;
  $("#select-all").disabled = isLocked || !entries.length;
  $("#selection-text").textContent = count ? t("selection.count", [count]) : t("selection.hint");
  const disabled = { up: !count, down: !count, rename: count !== 1, remove: !count };
  document.querySelectorAll(".selection [data-action]").forEach((button) => {
    button.disabled = isLocked || disabled[button.dataset.action];
  });

  const list = $("#draft-list");
  list.setAttribute("aria-label", tonie?.name ?? "");
  list.replaceChildren();
  if (!entries.length) list.append(el("li", "empty", draft ? t("draft.empty") : ""));
  entries.forEach((entry, index) => list.append(draftRow(entry, index)));

  $("#status").textContent = statusText(tonie, draft, entries);
  $("#status").classList.toggle("primary", !!draft?.dirty);
  $("#discard").disabled = isLocked || !draft?.dirty;
  $("#save").disabled = isLocked || !draft?.dirty || !fits;
  $("#save").classList.toggle("loading", isLocked && !!draft);
  renderLibraryButtons();
}

function draftRow(entry, index) {
  const row = el("li", "row" + (state.selected.has(entry.key) ? " selected" : ""));
  row.setAttribute("role", "option");
  row.setAttribute("aria-selected", String(state.selected.has(entry.key)));
  const box = el("input");
  box.type = "checkbox";
  box.checked = state.selected.has(entry.key);
  box.setAttribute("aria-label", t("draft.select", [entryTitle(entry)]));
  box.addEventListener("click", (event) => {
    event.stopPropagation();
    event.preventDefault();
    toggle(entry.key, event.shiftKey);
  });
  row.append(box, el("span", "number", String(index + 1)), image(entry.image, "thumb"));
  const text = el("div", "text");
  text.append(el("span", "name", entryTitle(entry)));
  if (entry.sub) text.append(el("span", "sub", entry.sub));
  row.append(text);
  if (entry.type === "new") row.append(el("span", "badge info", t("draft.new")));
  else if (entry.transcoding) row.append(el("span", "badge", t("draft.transcoding")));
  row.append(el("span", "duration", formatDuration(entry.seconds)));
  row.addEventListener("click", (event) => {
    click(entry.key, event);
    $("#draft-list").focus({ preventScroll: true });
  });
  row.addEventListener("dblclick", () => startRename(entry));
  return row;
}

function renderTempo(tonie, draft, isLocked) {
  const box = $("#tempo");
  box.hidden = !draft;
  if (!draft || !tonie) return;
  const hasNew = draft.entries.some((e) => e.type === "new");
  const disabled = isLocked || !hasNew;
  const select = $("#tempo-select");
  const options = [...new Set([...TEMPO_STEPS, draft.tempo])]
    .filter((step) => step <= draft.max_tempo).sort((a, b) => a - b);
  select.replaceChildren(...options.map((option) => {
    const node = el("option", null, option === 1 ? t("tempo.normal") : t("tempo.faster", [tempoPercent(option)]));
    node.value = String(option);
    node.selected = option === draft.tempo;
    return node;
  }));
  select.disabled = disabled;
  const suggestion = fittingTempo(draft.entries, tonie, draft.max_tempo);
  const fit = $("#tempo-fit");
  fit.hidden = suggestion === null || suggestion === draft.tempo || disabled;
  if (suggestion !== null) {
    fit.textContent = t("tempo.fit", [tempoPercent(suggestion)]);
    fit.onclick = () => change(draft.entries, suggestion);
  }
  const tooLong = $("#tempo-too-long");
  tooLong.hidden = !limited(tonie) || suggestion !== null || disabled;
  tooLong.textContent = t("tempo.too_long", [tempoPercent(draft.max_tempo)]);
}

function statusText(tonie, draft, entries) {
  const job = tonie?.job;
  if (job?.state === "queued") return t("status.queued");
  if (job?.state === "running") {
    if (job.step === "measure") return t("status.measuring", [job.done + 1, job.total, job.title]);
    if (job.step === "upload") return t("status.uploading", [job.done + 1, job.total, job.title]);
    return t("status.assigning");
  }
  if (!draft) return "";
  if (job?.state === "failed" && !draft.dirty) return t("status.failed", [job.error ?? ""]);
  if (!draft.dirty) return t("status.saved");
  return t("status.changed", [entries.filter((e) => e.type === "new").length]);
}

/** Send one change of the draft and show the draft the server answers with. */
async function send(path, body) {
  if (state.busy) return null;
  state.busy = true;
  renderDraft();
  try {
    const result = await request(path, body);
    if (result.tonie === state.activeKey) showDraft(result);
    return result;
  } catch (error) {
    if (error.status !== 410) toast(error.conflict ? t("toast.conflict") : error.message, "error");
    // show what the server has
    if (error.status !== 410) await loadDraft().catch(() => undefined);
    return null;
  } finally {
    state.busy = false;
    renderDraft();
    // the cards show whether a tonie changed or is being saved
    loadTonies().catch(() => undefined);
  }
}

function change(entries, tempo) {
  const draft = state.draft;
  if (!draft || locked()) return;
  return send("draft/update", {
    tonie: draft.tonie,
    version: draft.version,
    entries: entries.map(({ key, title }) => ({ key, title })),
    tempo,
  });
}

async function addToDraft(uris) {
  if (!state.activeKey || locked()) return;
  const result = await send("draft/add", { tonie: state.activeKey, uris });
  if (!result) return;
  const name = state.tonies.find((tonie) => tonie.key === result.tonie)?.name ?? "";
  toast(t("toast.added", [result.added, name]));
  if (result.skipped) toast(t("toast.skipped", [result.skipped]), "warning");
}

async function save() {
  if (!state.draft || locked()) return;
  if (await send("save", { tonie: state.draft.tonie })) toast(t("toast.saving"));
}

async function discard() {
  if (!state.draft || locked()) return;
  if (await send("draft/discard", { tonie: state.draft.tonie })) toast(t("toast.discarded"));
}

// ---------- selection ----------

function clearSelection() {
  state.selected = new Set();
  state.anchor = null;
}

function keyRange(fromKey, toKey) {
  const keys = (state.draft?.entries ?? []).map((e) => e.key);
  const from = keys.indexOf(fromKey);
  const to = keys.indexOf(toKey);
  if (to < 0) return [];
  if (from < 0) return [toKey];
  return keys.slice(Math.min(from, to), Math.max(from, to) + 1);
}

function click(key, event) {
  const add = event.ctrlKey || event.metaKey;
  if (event.shiftKey && state.anchor) {
    state.selected = new Set([...(add ? state.selected : []), ...keyRange(state.anchor, key)]);
  } else if (add) {
    return toggle(key);
  } else {
    state.selected = new Set([key]);
    state.anchor = key;
  }
  renderDraft();
}

function toggle(key, shiftKey = false) {
  if (shiftKey && state.anchor) {
    state.selected = new Set([...state.selected, ...keyRange(state.anchor, key)]);
  } else {
    if (state.selected.has(key)) state.selected.delete(key);
    else state.selected.add(key);
    state.anchor = key;
  }
  renderDraft();
}

function selectAll() {
  state.selected = new Set((state.draft?.entries ?? []).map((e) => e.key));
  renderDraft();
}

function moveSelection(delta) {
  if (!state.selected.size || !state.draft) return;
  change(moveKeys(state.draft.entries, state.selected, delta));
}

function removeSelection() {
  if (!state.selected.size || !state.draft) return;
  change(state.draft.entries.filter((e) => !state.selected.has(e.key)));
}

function renameSelection() {
  const entry = state.draft?.entries.find((e) => state.selected.has(e.key));
  if (entry && state.selected.size === 1) startRename(entry);
}

function startRename(entry) {
  if (locked()) return;
  const dialog = $("#rename-dialog");
  const input = $("#rename-input");
  input.value = entry.title;
  dialog.dataset.key = entry.key;
  dialog.showModal();
  input.select();
}

function finishRename() {
  const dialog = $("#rename-dialog");
  const title = $("#rename-input").value.trim();
  dialog.close();
  const entry = state.draft?.entries.find((e) => e.key === dialog.dataset.key);
  if (!entry || !title || title === entry.title) return;
  change(state.draft.entries.map((e) => (e.key === entry.key ? { ...e, title } : e)));
}

function onDraftKey(event) {
  if (event.target.closest("input, textarea, select")) return;
  if (event.key === "Delete" || event.key === "Backspace") removeSelection();
  else if (event.key === "a" && (event.ctrlKey || event.metaKey)) selectAll();
  else if (event.key === "Escape") { clearSelection(); renderDraft(); }
  else if (event.altKey && event.key === "ArrowUp") moveSelection(-1);
  else if (event.altKey && event.key === "ArrowDown") moveSelection(1);
  else if (event.key === "F2") renameSelection();
  else return;
  event.preventDefault();
}

// ---------- library ----------

async function loadLibrary(append = false) {
  const library = state.library;
  const current = ++library.request;
  let items;
  let more = false;
  let catalog = append ? library.catalog : [];
  if (library.parent) {
    items = (await request("children?uri=" + encodeURIComponent(library.parent.uri))).items;
  } else {
    const offset = append ? library.items.length : 0;
    const query = new URLSearchParams({ kind: library.kind, offset: String(offset), q: library.search });
    const result = await request("library?" + query);
    items = append ? [...library.items, ...result.items] : result.items;
    more = result.more;
    if (!append) catalog = result.catalog ?? [];
  }
  if (current !== library.request) return;
  library.items = items;
  library.catalog = library.parent ? [] : catalog;
  library.more = more;
  renderLibrary();
}

function renderLibrary() {
  const library = state.library;
  document.querySelectorAll(".tabs [data-kind]").forEach((tab) => {
    tab.classList.toggle("on", tab.dataset.kind === library.kind);
    tab.setAttribute("aria-selected", String(tab.dataset.kind === library.kind));
  });
  $("#back").hidden = !library.parent;
  $("#path-label").textContent = library.parent ? library.parent.name : t(`library.${library.kind}`);
  const list = $("#library-list");
  list.replaceChildren();
  if (!library.items.length && !library.catalog.length) list.append(el("li", "empty", t("library.empty")));
  for (const item of library.items) list.append(libraryRow(item));
  if (library.more) {
    const row = el("li", "more");
    const button = el("button", "btn ghost", t("library.more"));
    button.type = "button";
    button.addEventListener("click", () => guarded(() => loadLibrary(true)));
    row.append(button);
    list.append(row);
  }
  if (library.catalog.length) {
    list.append(el("li", "list-head", t("library.catalog")));
    for (const item of library.catalog) list.append(libraryRow(item));
  }
  renderLibraryButtons();
}

function libraryRow(item) {
  const row = el("li", "row");
  row.append(image(item.image, "thumb"));
  const open = el("button", "text");
  open.type = "button";
  open.append(el("span", "name", item.name));
  if (item.sub) open.append(el("span", "sub", item.sub));
  open.addEventListener("click", () => openItem(item));
  row.append(open);
  if (LEAVES.includes(item.kind)) row.append(el("span", "duration", formatDuration(item.seconds)));
  if (FOLDERS_ONLY.includes(item.kind)) {
    row.append(el("span", "chevron", "›"));
  } else {
    const add = el("button", "small-btn add", "+");
    add.type = "button";
    add.setAttribute("aria-label", t("library.add", [item.name]));
    add.title = t("library.add", [item.name]);
    add.addEventListener("click", () => addToDraft([item.uri]));
    row.append(add);
  }
  row.addEventListener("dblclick", () => openItem(item));
  return row;
}

function renderLibraryButtons() {
  const canAdd = !!state.activeKey && !!state.draft && !locked();
  const parent = state.library.parent;
  $("#add-all").hidden = !parent || FOLDERS_ONLY.includes(parent.kind);
  $("#add-all").disabled = !canAdd;
  document.querySelectorAll("#library-list .add").forEach((button) => { button.disabled = !canAdd; });
}

function openItem(item) {
  if (LEAVES.includes(item.kind)) return;
  state.library.parent = item;
  state.library.items = [];
  guarded(() => loadLibrary());
}

function backToList() {
  state.library.parent = null;
  guarded(() => loadLibrary());
}

// ---------- changes made elsewhere ----------

// waits for the next change of a draft or a save (also one made through the menu of the app)
async function followChanges() {
  while (!state.expired) {
    try {
      const { seen } = await request("wait?seen=" + state.seen);
      if (seen !== state.seen) {
        state.seen = seen;
        await loadTonies();
        if (!state.busy) await loadDraft();
      }
    } catch {
      if (state.expired) return;
      await new Promise((resolve) => setTimeout(resolve, RETRY_MS));
    }
  }
}

// ---------- start ----------

async function guarded(action) {
  try {
    await action();
  } catch (error) {
    if (error.status !== 410) toast(error.message, "error");
  }
}

function wire() {
  $("#refresh").addEventListener("click", () => guarded(async () => {
    $("#refresh").classList.add("spin");
    try {
      await loadTonies(true);
      await loadDraft();
      toast(t("toast.refreshed"));
    } finally {
      $("#refresh").classList.remove("spin");
    }
  }));
  const tonieSearch = $("#tonie-search");
  tonieSearch.addEventListener("input", () => {
    state.tonieFilter = tonieSearch.value;
    renderTonies();
  });
  tonieSearch.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !tonieSearch.value) return;
    event.preventDefault();
    tonieSearch.value = "";
    state.tonieFilter = "";
    renderTonies();
  });
  const track = $("#tonies");
  track.addEventListener("scroll", updateStripArrows);
  // also when the page is shown after loading: the strip only gets its width then
  new ResizeObserver(updateStripArrows).observe(track);
  $("#strip-left").addEventListener("click", () => track.scrollBy({ left: -track.clientWidth * 0.8, behavior: "smooth" }));
  $("#strip-right").addEventListener("click", () => track.scrollBy({ left: track.clientWidth * 0.8, behavior: "smooth" }));

  document.querySelectorAll(".tabs [data-kind]").forEach((tab) => {
    tab.addEventListener("click", () => {
      if (!KINDS.includes(tab.dataset.kind)) return;
      state.library.kind = tab.dataset.kind;
      backToList();
    });
  });
  let searchTimer;
  $("#search").addEventListener("input", (event) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.library.search = event.target.value.trim();
      backToList();
    }, SEARCH_DELAY_MS);
  });
  $("#back").addEventListener("click", backToList);
  $("#add-all").addEventListener("click", () => {
    if (state.library.parent) addToDraft([state.library.parent.uri]);
  });

  $("#select-all").addEventListener("click", (event) => {
    event.preventDefault();
    if ($("#select-all").checked && state.selected.size !== state.draft?.entries.length) selectAll();
    else { clearSelection(); renderDraft(); }
  });
  const actions = { up: () => moveSelection(-1), down: () => moveSelection(1), rename: renameSelection, remove: removeSelection };
  document.querySelectorAll(".selection [data-action]").forEach((button) => {
    button.addEventListener("click", actions[button.dataset.action]);
  });
  $("#draft").addEventListener("keydown", onDraftKey);
  $("#tempo-select").addEventListener("change", (event) => {
    if (state.draft) change(state.draft.entries, Number(event.target.value));
  });
  $("#save").addEventListener("click", save);
  $("#discard").addEventListener("click", discard);
  $("#rename-form").addEventListener("submit", (event) => {
    event.preventDefault();
    finishRename();
  });
  $("#rename-cancel").addEventListener("click", () => $("#rename-dialog").close());
}

async function start() {
  try {
    state.texts = await request("texts");
  } catch {
    // the page still works, with the keys as texts
  }
  applyTexts();
  // the app shows the name and the icon of the page above it
  if (app) document.documentElement.classList.add("in-app");
  if (state.expired) return;
  $("#message").textContent = t("connecting");
  wire();
  try {
    await loadTonies();
    $("#message").hidden = true;
    $("#app").hidden = false;
    await Promise.all([loadDraft(), loadLibrary()]);
  } catch (error) {
    if (error.status !== 410) $("#message").textContent = error.message;
    return;
  }
  followChanges();
}

start();
