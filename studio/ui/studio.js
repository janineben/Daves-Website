"use strict";

const el = id => document.getElementById(id);
const icons = {
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  history: '<path d="M3.5 10A8.5 8.5 0 1 1 5 17M3 4v6h6"/><path d="M12 7v5l3.5 2"/>',
  logout: '<path d="M10 4H4v16h6M9 12h12m-5-5 5 5-5 5"/>',
  eye: '<path d="M2 12s3.7-7 10-7 10 7 10 7-3.7 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
  "arrow-up-right": '<path d="M5 19 19 5M6 5h13v13"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>',
  sliders: '<path d="M4 7h7m5 0h4M4 17h4m5 0h7"/><circle cx="13.5" cy="7" r="2.5"/><circle cx="10.5" cy="17" r="2.5"/>',
  left: '<path d="m14.5 5-7 7 7 7"/>',
  right: '<path d="m9.5 5 7 7-7 7"/>',
  first: '<path d="M4 4v16M19 12H8m5-5-5 5 5 5"/>',
  home: '<path d="m2 11 10-8 10 8M5 10v10h14V10M10 20v-6h4v6"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  desktop: '<rect x="2" y="3.5" width="20" height="14" rx="1"/><path d="M12 18v3m-4 0h8"/>',
  phone: '<rect x="6.5" y="2" width="11" height="20" rx="2"/><path d="M11 18.5h2"/>',
  check: '<path d="m4 12 5 5L20 6"/>',
  grip: '<g fill="currentColor" stroke="none"><circle cx="8" cy="5" r="1.7"/><circle cx="15" cy="5" r="1.7"/><circle cx="8" cy="12" r="1.7"/><circle cx="15" cy="12" r="1.7"/><circle cx="8" cy="19" r="1.7"/><circle cx="15" cy="19" r="1.7"/></g>'
};
function drawIcon(node, name) {
  node.setAttribute("aria-hidden", "true");
  node.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">' + icons[name] + "</svg>";
}
function addIcons(root) {
  root.querySelectorAll("i[data-icon]").forEach(node => drawIcon(node, node.dataset.icon));
}
addIcons(document);
addIcons(el("card-template").content);

let state, draft, selected, changed = false, epoch = 0, saving, timer, blocked = false, busy = false;
let editBase, copyRevision, legacyRevision, uploading = false, leaving = false;
const pages = new Map([...el("page-nav").querySelectorAll("[data-section]")].map(link => [link.dataset.section, link.textContent]));
const galleries = new Set(["paintings", "drawings", "sculptures", "multimedia", "projects"]);
const galleryWorks = (page = section, snapshot = draft) => page === "paintings" ? snapshot.works : snapshot.galleries?.[page] || [];
function sectionFromAddress() {
  const key = location.hash.slice(1);
  return pages.has(key) ? key : "index";
}
let section = sectionFromAddress();
let dragged, confirmAction, previewPage = section;
let previewVersion = null;
const fields = {title: el("work-title"), year: el("work-year"), caption: el("work-caption"), alt: el("work-alt")};
const cards = new Map();

function status(message, pending = "") {
  el("save-status").textContent = message;
  el("save-status").dataset.state = pending;
}
function notice(message, action, callback, error = false) {
  const box = el("message");
  box.hidden = !message;
  box.dataset.kind = error ? "error" : "notice";
  box.querySelector("span").textContent = message;
  const button = box.querySelector("button");
  button.hidden = !action;
  button.textContent = action || "";
  button.onclick = callback || null;
}
async function request(url, options = {}, asFile = false) {
  let response;
  try { response = await fetch(url, {cache: "no-store", ...options}); }
  catch { throw new Error("The Studio couldn’t connect. Your edits are still in this tab."); }
  if (response.ok) {
    if (asFile) return response.blob();
    return response.json();
  }
  let data = {};
  try { data = await response.json(); } catch { /* Some hosts return an HTML error page. */ }
  const error = new Error(data.error || "The Studio couldn’t complete that change.");
  error.status = response.status;
  error.operation = data.operation || (url.endsWith("/api/publish") ? "publication" : undefined);
  throw error;
}
function post(route, body, {base = editBase, csrf = state?.csrf, asFile = false} = {}) {
  return request(base + "/api/" + route, {
    method: "POST",
    headers: {"X-Studio-CSRF": csrf, "Content-Type": "application/json"},
    body: JSON.stringify(body)
  }, asFile);
}
function showError(error) {
  if (error.status === 410 || (error.status === 409 && error.operation !== "publication")) {
    blocked = true;
    el("gallery-view").inert = el("history-view").inert = true;
    status(error.status === 410 ? "Editing session ended" : "Editor out of date", "error");
    notice(error.message, "Reopen Studio", () => location.reload(), true);
  } else if (error.status === 401 || error.status === 403) {
    blocked = true;
    el("gallery-view").inert = el("history-view").inert = true;
    notice("Your session needs attention. Sign in again to continue editing.", "Sign in", () => location.assign("/studio/"), true);
    status("Session expired", "error");
  } else {
    status(changed ? "Changes unsaved" : "Check status", "error");
    if (!state) notice(error.message, "Reload Studio", load, true);
    else notice(error.message, changed ? "Retry" : "Dismiss", changed ? () => sync().catch(() => {}) : () => notice(""), true);
  }
}
function savedStatus() {
  el("publish").disabled = !state.dirty;
  el("save-copy").disabled = !state.dirty;
  el("open-copy").disabled = false;
  const message = state.revision === copyRevision ? "Copy on this device" : "Unpublished edits in this tab";
  status(state.dirty ? message : "No unpublished changes");
}
function setState(next) {
  const priorCsrf = state?.csrf;
  const priorMode = state?.mode;
  state = {...next, csrf: next.csrf || priorCsrf, mode: next.mode || priorMode};
}
function adopt(next) {
  setState(next);
  draft = structuredClone(state.draft);
  changed = false;
  el("account-mode").textContent = state.mode === "local" ? "Local Studio" : "Private Studio";
  paintSection();
  paintHistory();
  savedStatus();
}
async function load() {
  try {
    const {csrf} = await request("/studio/api/state");
    const next = await post("start-edit", {}, {base: "/studio", csrf});
    if (!/^[a-f0-9]{32}$/.test(next.editId)) throw new Error("The Studio could not open an editing session.");
    editBase = "/studio/edit/" + next.editId;
    legacyRevision = next.legacyDraftRevision;
    el("legacy-copy").hidden = !Number.isInteger(legacyRevision);
    copyRevision = undefined;
    blocked = false;
    el("gallery-view").inert = el("history-view").inert = false;
    notice("");
    adopt(next);
  } catch (error) { showError(error); }
}
function markChanged() {
  changed = true;
  epoch++;
  if (blocked) return;
  el("publish").disabled = false;
  el("save-copy").disabled = false;
  status("Unpublished edits in this tab");
  clearTimeout(timer);
  timer = setTimeout(() => sync().catch(() => {}), 700);
}
async function sync() {
  clearTimeout(timer);
  if (blocked) throw new Error("Reopen the Studio to continue.");
  if (saving) return saving;
  if (!changed) return;
  saving = (async () => {
    try {
      while (changed) {
        const edit = epoch;
        const result = await post("draft", {draft, revision: state.revision});
        setState(result);
        if (edit === epoch) changed = false;
      }
      notice("");
      savedStatus();
    } catch (error) {
      showError(error);
      throw error;
    } finally { saving = null; }
  })();
  return saving;
}
function needsCopy() {
  return uploading || changed || (state?.dirty && state.revision !== copyRevision);
}
window.addEventListener("beforeunload", event => {
  if (!leaving && needsCopy()) { event.preventDefault(); event.returnValue = ""; }
});

async function run(action) {
  if (busy || blocked || !state) return;
  busy = true;
  el("workspace").inert = true;
  try { await sync(); return await action(); }
  catch (error) { if (!blocked) showError(error); }
  finally {
    busy = false;
    el("workspace").inert = false;
    if (!blocked && sectionFromAddress() !== section) switchSection();
  }
}

const fileMenu = el("file-menu");
function closeFileMenu() {
  fileMenu.open = false;
  fileMenu.querySelector("summary").focus();
}
document.addEventListener("pointerdown", event => {
  if (fileMenu.open && !fileMenu.contains(event.target)) fileMenu.open = false;
});
fileMenu.addEventListener("keydown", event => {
  if (event.key === "Escape") closeFileMenu();
});

function downloadCopy(legacy = false) {
  closeFileMenu();
  run(async () => {
    const revision = legacy ? legacyRevision : state.revision;
    const file = await post("working-copy", {revision}, {base: legacy ? "/studio" : editBase, asFile: true});
    const url = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = url;
    const date = new Date().toISOString().slice(0, 10);
    link.download = "Dave Jaros - " + (legacy ? "earlier draft" : "Studio copy") + " " + date + ".zip";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    if (!legacy) copyRevision = revision;
    savedStatus();
    notice("Copy downloaded. Choose File → Open saved copy to continue from this file later.");
  });
}
el("save-copy").onclick = () => downloadCopy();
el("legacy-copy").onclick = () => downloadCopy(true);
el("open-copy").onclick = () => {
  closeFileMenu();
  if (!busy && !blocked && state) el("copy-file").click();
};
el("copy-file").onchange = () => {
  const [file] = el("copy-file").files;
  el("copy-file").value = "";
  if (!file) return;
  const openCopy = () => run(async () => {
    const next = await request(editBase + "/api/open-copy?" + new URLSearchParams({revision: state.revision}), {
      method: "POST", headers: {"X-Studio-CSRF": state.csrf, "Content-Type": "application/zip"}, body: file
    });
    copyRevision = next.revision;
    adopt(next);
    setView(false);
    notice("Saved copy opened. You can preview it before publishing.");
  });
  if (!needsCopy()) return openCopy();
  confirmActionWith({
    kicker: "Open saved copy", title: "Replace the edits in this tab?",
    description: "Opening this file will replace your current edits. To keep them, cancel and choose File → Save for now.",
    accept: "Open saved copy"
  }, openCopy);
};

function currentWork() { return galleryWorks().find(work => work.id === selected); }
function pad(number) { return String(number).padStart(2, "0"); }
function workName(work) { return work.title.trim() || "Untitled"; }
function mediaUrl(id) { return id.startsWith("placeholder-") ? "/placeholder.svg" : editBase + "/media/" + encodeURIComponent(id); }

function paintSection() {
  const gallery = galleries.has(section);
  const additions = el("section-extras");
  if (gallery) el("gallery-additions").append(additions);
  else el("gallery-layout").after(additions);
  el("gallery-title").textContent = pages.get(section);
  el("work-count").hidden = !gallery;
  el("gallery-layout").hidden = !gallery;
  el("section-editor").hidden = gallery;
  document.querySelectorAll("[data-section]").forEach(link => {
    if (link.dataset.section === section) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (gallery) {
    if (!galleryWorks().some(work => work.id === selected)) selected = undefined;
    paintGallery();
    paintFields();
  }
  window.StudioSections.render({section, draft, state, mediaUrl, changed: markChanged, upload: uploadSectionPhoto});
  if (gallery) setGalleryAdditions(!el("gallery-additions").hidden);
}
function switchSection() {
  if (!draft || busy || blocked) return;
  el("gallery-additions").hidden = true;
  el("artwork-options").open = false;
  section = sectionFromAddress();
  selected = undefined;
  dragged = null;
  paintSection();
  setView(false);
}
window.addEventListener("hashchange", switchSection);
document.querySelector(".skip-link").onclick = event => {
  event.preventDefault();
  el("workspace").focus();
};
function setGalleryAdditions(open) {
  el("gallery-additions").hidden = !open;
  el("jump-extras").setAttribute("aria-expanded", String(open));
  const details = el("section-extras").querySelector("details");
  if (details) details.open = open;
}
el("jump-extras").onclick = () => {
  setGalleryAdditions(el("gallery-additions").hidden);
};

function paintGallery() {
  const wall = el("works");
  const works = galleryWorks();
  const active = new Set(works.map(work => work.id));
  for (const [id, card] of cards) {
    if (!active.has(id)) { card.remove(); cards.delete(id); }
  }
  const total = works.length;
  el("work-count").textContent = total + (total === 1 ? " work" : " works");
  el("empty").hidden = total !== 0;
  works.forEach((work, index) => {
    let card = cards.get(work.id);
    if (!card) {
      card = el("card-template").content.firstElementChild.cloneNode(true);
      card.dataset.id = work.id;
      card.querySelector("img").src = mediaUrl(work.id);
      cards.set(work.id, card);
    }
    card.querySelector(".work-index").textContent = pad(index + 1);
    updateCard(card, work, index);
    if (wall.children[index] !== card) wall.insertBefore(card, wall.children[index] || null);
  });
}
function updateCard(card, work, index) {
  const label = workName(work);
  card.querySelector(".work-name").textContent = label;
  card.querySelector(".work-year").textContent = work.year === "—" ? "" : (work.year || "");
  card.querySelector(".work-caption").textContent = work.caption || "";
  card.setAttribute("aria-label", "Edit " + label + ", position " + (index + 1));
  card.setAttribute("aria-pressed", String(work.id === selected));
}
function paintFields() {
  const work = currentWork();
  document.querySelector(".editing-layout").classList.toggle("detail-open", Boolean(work));
  el("detail-body").hidden = !work;
  el("no-selection").hidden = Boolean(work);
  if (!work) return;
  const works = galleryWorks();
  const index = works.indexOf(work);
  if (matchMedia("(max-width: 750px)").matches) {
    const src = mediaUrl(work.id);
    if (el("mobile-artwork").getAttribute("src") !== src) el("mobile-artwork").src = src;
  }
  el("selection-position").textContent = "Position " + (index + 1) + " of " + works.length;
  el("move-earlier").disabled = index === 0;
  el("move-first").disabled = index === 0;
  el("move-later").disabled = index === works.length - 1;
  Object.entries(fields).forEach(([name, field]) => { field.value = work[name] || ""; });
  const featured = work.id === draft.home;
  el("home-choice").hidden = work.id.startsWith("placeholder-");
  el("home-choice").querySelector("span").textContent = featured ? "Restore original homepage photo" : "Use on homepage";
}
function selectWork(id) {
  const previous = cards.get(selected);
  if (selected !== id) el("artwork-options").open = false;
  if (previous) previous.setAttribute("aria-pressed", "false");
  selected = id;
  cards.get(id)?.setAttribute("aria-pressed", "true");
  paintFields();
}
el("works").addEventListener("click", event => {
  const card = event.target.closest(".work");
  if (!card) return;
  selectWork(card.dataset.id);
  const label = event.target.closest(".work-meta") || event.detail === 0;
  const field = event.target.closest(".work-caption") ? fields.caption
    : event.target.closest(".work-year") ? fields.year : fields.title;
  if (matchMedia("(max-width: 750px)").matches) {
    el("details").scrollIntoView({block: "start"});
  }
  (label ? field : el("close-details")).focus({preventScroll: true});
});
el("close-details").onclick = () => {
  const previous = cards.get(selected);
  selectWork(undefined);
  previous?.focus();
};
Object.entries(fields).forEach(([key, field]) => {
  field.addEventListener("input", () => {
    const work = currentWork();
    if (!work) return;
    work[key] = field.value;
    updateCard(cards.get(work.id), work, galleryWorks().indexOf(work));
    markChanged();
  });
});
function moveTo(id, destination) {
  const works = galleryWorks();
  const index = works.findIndex(work => work.id === id);
  if (index < 0 || destination < 0 || destination >= works.length || index === destination) return;
  works.splice(destination, 0, works.splice(index, 1)[0]);
  if (selected) selected = id;
  paintGallery();
  paintFields();
  markChanged();
}
el("move-earlier").onclick = () => moveTo(selected, galleryWorks().indexOf(currentWork()) - 1);
el("move-later").onclick = () => moveTo(selected, galleryWorks().indexOf(currentWork()) + 1);
el("move-first").onclick = () => moveTo(selected, 0);
const wall = el("works");
wall.addEventListener("dragstart", event => {
  const card = event.target.closest(".work");
  if (!card || blocked || busy) { event.preventDefault(); return; }
  dragged = card.dataset.id;
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", dragged);
  card.classList.add("dragging");
});
function clearDrop() { wall.querySelectorAll(".drop-before,.drop-after").forEach(card => card.classList.remove("drop-before","drop-after")); }
wall.addEventListener("dragover", event => {
  const target = event.target.closest(".work");
  if (!dragged || !target) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "move";
  clearDrop();
  if (dragged !== target.dataset.id) {
    const bounds = target.getBoundingClientRect();
    target.classList.add(event.clientX < bounds.left + bounds.width / 2 ? "drop-before" : "drop-after");
  }
});
wall.addEventListener("drop", event => {
  const target = event.target.closest(".work");
  if (!target || !dragged) return;
  event.preventDefault();
  const source = galleryWorks().findIndex(work => work.id === dragged);
  const dest = galleryWorks().findIndex(work => work.id === target.dataset.id);
  const bounds = target.getBoundingClientRect();
  if (source !== dest) moveTo(dragged, dest + Number(event.clientX >= bounds.left + bounds.width / 2) - Number(source < dest));
  cards.get(dragged)?.classList.remove("dragging");
  clearDrop();
  dragged = null;
});
wall.addEventListener("dragend", () => { cards.get(dragged)?.classList.remove("dragging"); clearDrop(); dragged = null; });
el("home-choice").onclick = () => {
  const featured = draft.home === selected;
  draft.home = featured ? state.originalHome : selected;
  draft.homeAlt = featured ? "Dave Jaros" : currentWork().alt || workName(currentWork());
  draft.homeCaption = featured ? "" : currentWork().caption || "";
  paintFields();
  markChanged();
  notice(featured ? "Original homepage photo restored in your draft." : "Homepage photo updated in your draft.");
};
function confirmActionWith({kicker, title, description, info, accept}, action) {
  el("confirm-kicker").textContent = kicker;
  el("confirm-title").textContent = title;
  el("confirm-description").textContent = description;
  el("accept-confirm").textContent = accept;
  el("confirm-info").textContent = info || "";
  el("confirm-info").className = info ? "confirm-info-row" : "";
  confirmAction = action;
  el("confirm").showModal();
  el("cancel-confirm").focus();
}
el("cancel-x").onclick = el("cancel-confirm").onclick = () => el("confirm").close();
el("accept-confirm").onclick = () => {
  const action = confirmAction;
  el("confirm").close();
  if (action) action();
};
el("remove-work").onclick = () => {
  const work = currentWork();
  if (!work) return;
  confirmActionWith({
    kicker: "Private draft", title: "Remove this work?",
    description: "“" + workName(work) + "” will be removed from this gallery when you publish.",
    info: work.id === draft.home ? "The original homepage photo will return." : "",
    accept: "Remove from draft"
  }, () => {
    const works = galleryWorks();
    const index = works.indexOf(work);
    works.splice(index, 1);
    if (work.id === draft.home) {
      draft.home = state.originalHome;
      draft.homeAlt = "Dave Jaros";
      draft.homeCaption = "";
    }
    selected = works[Math.min(index, works.length - 1)]?.id;
    if (!selected) document.querySelector(".editing-layout").classList.remove("detail-open");
    paintGallery();
    paintFields();
    markChanged();
  });
};

async function uploadFile(file, {section: page, extra = false, replace = null}) {
  if (file.size > 32 * 1024 * 1024) throw new Error(file.name + " exceeds the 32 MiB photo limit.");
  if (file.type && !["image/jpeg","image/png","image/webp"].includes(file.type)) throw new Error("Choose a JPEG, PNG, or WebP photo.");
  const query = new URLSearchParams({revision: state.revision, section: page});
  if (replace) query.set("replace", replace);
  if (extra) query.set("extra", "1");
  uploading = true;
  try {
    const next = await request(editBase + "/api/upload?" + query, {
      method: "POST", headers: {"X-Studio-CSRF": state.csrf, "Content-Type": "application/octet-stream"}, body: file
    });
    if (section === page && galleries.has(page) && !extra) {
      const oldIndex = replace ? galleryWorks().findIndex(work => work.id === replace) : -1;
      selected = galleryWorks(page, next.draft).at(oldIndex)?.id;
    }
    adopt(next);
    return next;
  } finally {
    uploading = false;
  }
}
function uploadSectionPhoto(file, {section: page = section, extra = false, replace = null} = {}) {
  return run(async () => {
    status("Uploading photo…", "pending");
    const next = await uploadFile(file, {section: page, extra, replace});
    notice(replace ? "Photo replaced in this tab." : "Photo added to this tab.");
    return next;
  });
}
el("replace-work").onclick = () => { if (currentWork() && !busy && !blocked) el("replace-file").click(); };
el("replace-file").onchange = () => {
  const [file] = el("replace-file").files;
  el("replace-file").value = "";
  if (file && selected) uploadSectionPhoto(file, {replace: selected});
};
el("upload").onclick = () => { if (!busy && !blocked) el("upload-files").click(); };
el("upload-files").onchange = () => {
  const files = [...el("upload-files").files];
  el("upload-files").value = "";
  if (!files.length) return;
  run(async () => {
    let completed = 0;
    for (const file of files) {
      status("Uploading " + (completed + 1) + " of " + files.length + "…", "pending");
      await uploadFile(file, {section});
      completed++;
    }
    notice(completed + (completed === 1 ? " photo added" : " photos added") + " to this tab.");
    cards.get(selected)?.scrollIntoView({block: "nearest"});
  });
};

function setView(history) {
  el("gallery-view").hidden = history;
  el("history-view").hidden = !history;
  el("history-tab").removeAttribute("aria-current");
  if (history) el("history-tab").setAttribute("aria-current", "page");
  window.scrollTo(0, 0);
}
function paintHistory() {
  const list = el("history-list");
  list.replaceChildren();
  [...state.versions].sort((a,b) => b.id-a.id).forEach(version => {
    const row = document.createElement("article");
    row.className = "edition-row";
    const covers = document.createElement("div");
    covers.className = "edition-art";
    (version.covers || []).forEach(id => {
      const image = document.createElement("img");
      image.src = mediaUrl(id);
      image.alt = "";
      image.loading = "lazy";
      covers.append(image);
    });
    const content = document.createElement("div");
    content.className = "edition-info";
    const heading = document.createElement("h3");
    heading.textContent = "Version " + version.id;
    if (version.id === state.live) {
      const current = document.createElement("span");
      current.className = "edition-active";
      current.textContent = "Latest";
      heading.append(current);
    }
    const detail = document.createElement("p");
    detail.className = "summary";
    detail.textContent = version.label;
    const timestamp = document.createElement("time");
    const date = new Date(version.created);
    const when = Number.isNaN(date.valueOf()) ? "" : date.toLocaleString(undefined, {month:"short", day:"numeric", year:"numeric", hour:"numeric", minute:"2-digit"});
    timestamp.dateTime = version.created;
    const count = Number.isInteger(version.count) ? version.count + (version.count === 1 ? " work" : " works") : "";
    timestamp.textContent = [when, count].filter(Boolean).join(" · ");
    content.append(heading, detail, timestamp);
    const actions = document.createElement("div");
    actions.className = "edition-actions";
    const preview = document.createElement("button");
    preview.className = "edition-action edition-preview";
    preview.textContent = "Preview";
    preview.onclick = () => openPreview(version.id);
    actions.append(preview);
    const button = document.createElement("button");
    button.className = "edition-action";
    button.textContent = "Restore to draft";
    button.onclick = () => confirmActionWith({
      kicker: "Version history", title: "Restore version " + version.id + "?",
      description: "This will replace the edits in this tab with the photos, text, and artwork arrangement from this version.",
      info: "Publish when you’re ready to update the website.", accept: "Restore to draft"
    }, () => run(async () => {
      adopt(await post("restore", {version: version.id, revision: state.revision}));
      setView(false);
      notice("Version " + version.id + " restored to your draft. Preview it before publishing.");
    }));
    if (version.id !== state.live || state.dirty) actions.append(button);
    row.append(covers, content, actions);
    list.append(row);
  });
}
el("history-tab").onclick = () => run(async () => {
  paintHistory();
  setView(true);
});
el("back-gallery").onclick = () => {
  setView(false);
  el("page-nav").querySelector("[aria-current]")?.focus();
};

// Give the page a real device viewport before fitting its frame inside the
// dialog. A narrow Studio window can then show the full laptop layout too.
const previewDevices = {laptop: [1280, 800], phone: [390, 844]};
let previewDevice = matchMedia("(max-width: 600px)").matches ? "phone" : "laptop";
const previewStage = el("preview-stage");
const deviceButtons = document.querySelectorAll("[data-size]");
function fitPreview() {
  const [width, height] = previewDevices[previewDevice];
  const availableWidth = previewStage.clientWidth;
  const availableHeight = previewStage.clientHeight;
  if (!availableWidth || !availableHeight) return;
  const scale = Math.min(1, availableWidth / width, availableHeight / height);
  const frame = el("preview-frame");
  frame.style.width = width + "px";
  frame.style.height = height + "px";
  frame.style.setProperty("--preview-scale", scale);
}
function setPreviewDevice(device) {
  previewDevice = device;
  for (const button of deviceButtons) button.setAttribute("aria-pressed", String(button.dataset.size === device));
  fitPreview();
}
for (const button of deviceButtons) button.onclick = () => setPreviewDevice(button.dataset.size);
new ResizeObserver(fitPreview).observe(previewStage);

function showPreviewPage() {
  const prefix = previewVersion === null ? editBase + "/preview/" : editBase + "/versions/" + previewVersion + "/preview/";
  el("preview-frame").src = prefix + previewPage + ".html?revision=" + state.revision;
  el("preview-page").value = previewPage;
}
function openPreview(version = null) {
  previewVersion = version;
  previewPage = section;
  el("preview-title").textContent = version === null ? "Draft preview" : "Version " + version;
  el("viewer").showModal();
  setPreviewDevice(previewDevice);
  showPreviewPage();
}
el("preview").onclick = () => run(async () => openPreview());
el("close-viewer").onclick = () => el("viewer").close();
el("viewer").addEventListener("close", () => { el("preview-frame").src = "about:blank"; });
for (const [value, label] of pages) el("preview-page").add(new Option(label, value));
el("preview-page").onchange = () => { previewPage = el("preview-page").value; showPreviewPage(); };
el("preview-frame").addEventListener("load", () => {
  if (!el("viewer").open) return;
  try {
    const file = el("preview-frame").contentWindow.location.pathname.split("/").pop();
    const page = file.replace(/\.html$/, "");
    if (pages.has(page)) { previewPage = page; el("preview-page").value = page; }
  } catch { /* External links have their own origin. */ }
});
el("publish").onclick = () => run(async () => {
  if (!state.dirty) { notice("This draft matches the latest published version."); return; }
  const local = state.mode === "local";
  confirmActionWith({
    kicker: local ? "Local Studio" : "Portfolio Studio", title: local ? "Publish locally?" : "Publish your changes?",
    description: local
      ? "Save this draft as a new version on this device. Dave’s public website will stay as it is."
      : "Publish the current draft of all nine portfolio pages. You can restore a previous version from history.",
    info: state.summary || ("Portfolio version " + (state.live + 1)), accept: local ? "Publish locally" : "Publish changes"
  }, () => run(async () => {
    status("Publishing…", "pending");
    adopt(await post("publish", {revision: state.revision}));
    const github = state.mode === "github";
    const message = local ? "Version " + state.live + " published on this device." : github ? "Version " + state.live + " submitted for publication." : "Version " + state.live + " published.";
    notice(message, local ? "View local site" : "Open website", () => window.open(github ? "https://davejaros.com/" : "/", "_blank", "noopener"));
  }));
});
async function signOut() {
  if (busy || !state) return;
  busy = true;
  clearTimeout(timer);
  try {
    await post("logout", {}, {base: "/studio"});
    leaving = true;
    location.assign("/studio/");
  } catch (error) { showError(error); }
  finally { busy = false; }
}
el("logout").onclick = () => {
  if (busy || !state) return;
  if (!needsCopy()) return signOut();
  confirmActionWith({
    kicker: "Sign out", title: "Discard the edits in this tab?",
    description: "To keep these edits, cancel and choose File → Save for now. You can open the file the next time you sign in.",
    accept: "Discard and sign out"
  }, signOut);
};
load();
