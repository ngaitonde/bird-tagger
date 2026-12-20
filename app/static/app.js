const $ = (id) => document.getElementById(id);
let current = null;          // image record from the API
const selected = new Set();  // "birdId|tag" keys of suggested tags the user ticked
let collection = null;       // folder or link being browsed: {id, name, count, items}
let index = 0;               // position in the collection
let seq = 0;                 // bumps on every navigation so late answers are ignored

const errMsg = (data, fallback) =>
  (typeof data?.detail === "string" ? data.detail : data?.detail?.message) || fallback;

// ------------------------------------------------------------ upload

const drop = $("drop");
$("file-input").addEventListener("change", (e) => {
  if (e.target.files[0]) upload(e.target.files[0]);
  e.target.value = "";
});
["dragenter", "dragover"].forEach((ev) =>
  drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((ev) =>
  drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => {
  const f = e.dataTransfer.files[0];
  if (f) upload(f);
});

async function upload(file) {
  setCollection(null);
  showWork();
  resetResults();
  $("filename").textContent = file.name;
  // Show the picture right away when the browser can display it (not HEIC/RAW/TIFF etc.)
  const localUrl = URL.createObjectURL(file);
  $("preview").onerror = () => { $("preview").removeAttribute("src"); };
  viewer.load({ id: null, preview_url: localUrl, full_url: null });
  setBusy("Uploading…");

  const form = new FormData();
  form.append("file", file);
  try {
    setTimeout(() => { if (!$("busy").hidden) setBusy("Looking for birds…"); }, 800);
    const res = await fetch("/api/images", { method: "POST", body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errMsg(data, `Upload failed (${res.status})`));
    history.replaceState(null, "", `#${data.id}`);
    render(data);
    loadRecent();
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(null);
    URL.revokeObjectURL(localUrl);
  }
}

async function reanalyze() {
  if (!current) return;
  const mine = seq;
  const id = current.id;
  $("error").hidden = true;
  setBusy("Looking for birds…");
  try {
    const res = await fetch(`/api/images/${id}/analyze`, { method: "POST" });
    const data = await res.json();
    if (mine !== seq || current?.id !== id) return;  // the user moved on
    if (!res.ok) throw new Error(errMsg(data, "Analysis failed"));
    render(data);
  } catch (err) {
    if (mine === seq) showError(err.message);
  } finally {
    if (mine === seq) setBusy(null);
  }
}

// ------------------------------------------------------------ rendering

const COLOURS = ["#ffd23f", "#4fd1ff", "#ff7aa8", "#8cff6b", "#c39bff", "#ffa14f"];
const ignored = new Set();   // ids of birds the user chose to ignore
const expanded = new Set();  // ids of birds whose medium/low suggestions are shown
const custom = new Map();    // bird id -> tags the user typed in for that bird
const colour = (id) => COLOURS[(id - 1) % COLOURS.length];

function render(img) {
  const samePicture = current?.id === img.id;
  current = img;
  selected.clear();
  ignored.clear();
  expanded.clear();
  stashed.clear();
  if (!samePicture) custom.clear();
  $("preview").onerror = null;
  if (!samePicture || !$("preview").src) viewer.load(img);
  $("filename").textContent = img.name;
  $("reanalyze").hidden = false;

  const a = img.analysis;
  const verdict = $("verdict");
  if (img.analysis_error) {
    verdict.hidden = true;
    showError(img.analysis_error, true);
  } else if (a) {
    const n = a.birds.reduce((sum, b) => sum + (b.count || 1), 0);
    verdict.hidden = false;
    verdict.className = "verdict" + (n ? "" : " none");
    verdict.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = n === 0 ? "No recognisable birds" : n === 1 ? "1 bird recognised" : `${n} birds recognised`;
    verdict.append(strong, document.createTextNode(a.summary || ""));
    if (a.outdated) {
      const note = document.createElement("div");
      note.className = "note";
      note.textContent = "This picture was analysed before bird outlines were added. Press “Analyse again” to get them.";
      verdict.append(note);
    }
  }
  renderBirds();
  renderSaved();
}

function savedSet() {
  return new Set((current?.tags || []).map((t) => t.toLowerCase()));
}

// Small "eBird" link to the species page, or null when eBird doesn't know the name.
function ebirdLink(tag) {
  const links = current?.ebird || {};
  const k = Object.keys(links).find((n) => n.toLowerCase() === tag.toLowerCase());
  if (!k) return null;
  const a = document.createElement("a");
  a.className = "ebird";
  a.href = links[k];
  a.target = "_blank";
  a.rel = "noopener";
  a.textContent = "eBird ↗";
  a.title = `Learn about the ${tag} on eBird`;
  a.addEventListener("click", (e) => e.stopPropagation());
  return a;
}

// Bird count saved with a tag (in the image caption); 1 when none was saved.
function savedCount(tag) {
  const counts = current?.counts || {};
  const k = Object.keys(counts).find((n) => n.toLowerCase() === tag.toLowerCase());
  return k ? counts[k] : 1;
}

// Saved, with this bird's (or group's) count: nothing left to save for this row.
// (When several detections list the tag, their counts were added up, so only "saved" is checked.)
function isSavedFor(b, tag) {
  const k = tag.toLowerCase();
  if (!savedSet().has(k)) return false;
  const sharing = (current?.analysis?.birds || []).filter((o) => !ignored.has(o.id)
    && (o.tags.some((s) => s.tag.toLowerCase() === k) || (custom.get(o.id) || []).some((t) => t.toLowerCase() === k)));
  return sharing.length > 1 || savedCount(tag) === (b.count || 1);
}

const selKey = (birdId, tag) => `${birdId}|${tag.toLowerCase()}`;

function setHover(id, on) {
  document.querySelectorAll(`[data-bird="${id}"]`).forEach((el) => el.classList.toggle("hover", on));
}

const stashed = new Map();  // bird id -> its ticked and saved tag keys when it was unticked

function birdTagNames(b) {
  return [...b.tags.map((s) => s.tag), ...(custom.get(b.id) || [])];
}

function toggleBird(id, include) {
  const b = (current?.analysis?.birds || []).find((o) => o.id === id);
  if (include) {
    ignored.delete(id);
    // Bring back what this bird had: its ticks, and saved tags that were removed meanwhile.
    for (const t of stashed.get(id) || []) {
      if (b && !isSavedFor(b, t)) selected.add(selKey(id, t));
    }
    stashed.delete(id);
  } else {
    const keep = b ? birdTagNames(b).filter((t) => selected.has(selKey(id, t)) || savedSet().has(t.toLowerCase())) : [];
    stashed.set(id, keep);
    ignored.add(id);
    for (const k of [...selected]) if (k.startsWith(`${id}|`)) selected.delete(k);
  }
  renderBirds();
}

// Saved tags to take off the image: named by a bird the user unticked, and by no bird still in.
function pendingRemovals() {
  const birds = current?.analysis?.birds || [];
  const inUse = new Set(birds.filter((b) => !ignored.has(b.id)).flatMap((b) => birdTagNames(b).map((t) => t.toLowerCase())));
  const dropped = new Set(birds.filter((b) => ignored.has(b.id)).flatMap((b) => birdTagNames(b).map((t) => t.toLowerCase())));
  return (current?.tags || []).filter((t) => dropped.has(t.toLowerCase()) && !inUse.has(t.toLowerCase()));
}

function renderBoxes() {
  const layer = $("boxes");
  layer.innerHTML = "";
  for (const b of current?.analysis?.birds || []) {
    if (!b.box) continue;
    const el = document.createElement("div");
    el.className = "box" + (ignored.has(b.id) ? " ignored" : "");
    el.dataset.bird = b.id;
    el.style.setProperty("--c", colour(b.id));
    Object.assign(el.style, {
      left: `${b.box.x * 100}%`, top: `${b.box.y * 100}%`,
      width: `${b.box.w * 100}%`, height: `${b.box.h * 100}%`,
    });
    el.title = `${(b.count || 1) > 1 ? `Group ${b.id} (${b.count} birds)` : `Bird ${b.id}`}: ${b.tags[0]?.tag || ""} (click to ${ignored.has(b.id) ? "include" : "ignore"})`;
    const num = document.createElement("span");
    num.className = "num";
    num.append(Object.assign(document.createElement("span"), { className: "n", textContent: b.id }));
    el.append(num);
    el.addEventListener("click", () => { if (!viewer.dragged) toggleBird(b.id, ignored.has(b.id)); });
    el.addEventListener("mouseenter", () => setHover(b.id, true));
    el.addEventListener("mouseleave", () => setHover(b.id, false));
    layer.append(el);
  }
}

function renderBirds() {
  const birds = current?.analysis?.birds || [];
  $("birds-block").hidden = birds.length === 0;
  const saved = savedSet();
  const box = $("birds");
  box.innerHTML = "";

  for (const b of birds) {
    const isIgnored = ignored.has(b.id);
    const card = document.createElement("div");
    card.className = "bird-card" + (isIgnored ? " ignored" : "");
    card.dataset.bird = b.id;
    card.style.setProperty("--c", colour(b.id));
    card.addEventListener("mouseenter", () => setHover(b.id, true));
    card.addEventListener("mouseleave", () => setHover(b.id, false));

    const head = document.createElement("div");
    head.className = "bird-head";
    const num = document.createElement("span");
    num.className = "num";
    const word = (b.count || 1) > 1 ? "Group" : "Bird";
    num.textContent = birds.length > 1 || b.box ? `${word} ${b.id}` : word;
    const label = document.createElement("span");
    label.className = "label";
    label.textContent = isIgnored ? "Ignored" : b.label;
    const toggle = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !isIgnored;
    cb.addEventListener("change", () => toggleBird(b.id, cb.checked));
    toggle.append(cb, document.createTextNode((b.count || 1) > 1 ? "Tag this group" : "Tag this bird"));
    head.append(num, label, countControl(b), toggle);
    card.append(head);

    const ul = document.createElement("ul");
    ul.className = "suggestions";
    // Only high-confidence suggestions show by default, plus any already saved or ticked.
    // With no high one, the best suggestion shows (top medium, else top low) and the rest collapse.
    const isOpen = expanded.has(b.id);
    const rank = { high: 0, medium: 1, low: 2 };
    const best = b.tags.some((s) => s.confidence === "high") ? null
      : b.tags.reduce((top, s) => (!top || (rank[s.confidence] ?? 3) < (rank[top.confidence] ?? 3) ? s : top), null);
    const pinned = (s) => s.confidence === "high" || s === best
      || saved.has(s.tag.toLowerCase()) || selected.has(selKey(b.id, s.tag));
    const collapsible = b.tags.filter((s) => !pinned(s));
    const own = (custom.get(b.id) || []).map((t) => ({ tag: t, confidence: "yours", reason: "Added by you", custom: true }));
    for (const s of [...b.tags, ...own]) {
      if (!isOpen && !s.custom && !pinned(s)) continue;
      const key = selKey(b.id, s.tag);
      const isSaved = isSavedFor(b, s.tag);
      const countChanged = !isSaved && saved.has(s.tag.toLowerCase());
      const li = document.createElement("li");
      li.className = (isSaved ? "saved" : "") + (selected.has(key) ? " checked" : "");
      const row = document.createElement("label");
      const tcb = document.createElement("input");
      tcb.type = "checkbox";
      tcb.checked = isSaved || selected.has(key);
      tcb.disabled = isSaved;
      tcb.addEventListener("change", () => {
        tcb.checked ? selected.add(key) : selected.delete(key);
        li.classList.toggle("checked", tcb.checked);
        updateSaveButton();
      });
      const name = document.createElement("span");
      name.className = "tag";
      name.textContent = s.tag;
      const learn = ebirdLink(s.tag);
      if (learn) name.append(" ", learn);
      const pill = document.createElement("span");
      pill.className = "pill " + (isSaved ? "done" : countChanged ? "changed" : s.confidence);
      pill.textContent = isSaved ? "saved" : countChanged ? `saved as ${savedCount(s.tag)}` : s.custom ? "your tag" : s.confidence;
      if (countChanged) pill.title = "Saved with a different count: tick and save to update it";
      else if (isSaved && !s.custom) pill.title = `${s.confidence} confidence`;
      const reason = document.createElement("span");
      reason.className = "reason";
      reason.textContent = s.reason;
      row.append(tcb, name, pill, reason);
      li.append(row);
      if (s.custom && !isSaved) {
        li.classList.add("custom");
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "remove-custom";
        rm.setAttribute("aria-label", `Remove your tag ${s.tag}`);
        rm.textContent = "×";
        rm.addEventListener("click", () => {
          custom.set(b.id, (custom.get(b.id) || []).filter((t) => t !== s.tag));
          selected.delete(key);
          renderBirds();
        });
        li.append(rm);
      }
      ul.append(li);
    }
    card.append(ul);
    if (best && !isOpen) {
      card.append(Object.assign(document.createElement("p"), {
        className: "no-high", textContent: `No high-confidence match: showing the best ${best.confidence} one.` }));
    }
    if (collapsible.length) {
      const levels = [...new Set(collapsible.map((s) => s.confidence))].join(" and ");
      const more = document.createElement("button");
      more.type = "button";
      more.className = "more-tags";
      more.setAttribute("aria-expanded", String(isOpen));
      more.textContent = isOpen
        ? `Hide ${levels} confidence suggestions`
        : `Show ${collapsible.length} more (${levels} confidence)`;
      more.addEventListener("click", () => {
        isOpen ? expanded.delete(b.id) : expanded.add(b.id);
        renderBirds();
      });
      card.append(more);
    }
    card.append(customForm(b));
    box.append(card);
  }
  renderBoxes();
  updateSaveButton();
}

// "Your own tag" box: a tag typed in for this bird, ticked in place of the suggestions.
function customForm(b) {
  const form = document.createElement("form");
  form.className = "custom-tag";
  const input = document.createElement("input");
  input.type = "text";
  input.maxLength = 64;
  input.placeholder = "Not right? Type your own tag";
  input.setAttribute("aria-label", `Your own tag for bird ${b.id}`);
  const add = document.createElement("button");
  add.type = "submit";
  add.className = "secondary narrow";
  add.textContent = "Add";
  form.append(input, add);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const tag = input.value.replace(/\s+/g, " ").trim();
    if (!tag) return;
    // Your tag overrides the suggestions: untick them (they can be ticked again).
    for (const s of b.tags) selected.delete(selKey(b.id, s.tag));
    const match = b.tags.find((s) => s.tag.toLowerCase() === tag.toLowerCase());
    if (!match) {
      const list = custom.get(b.id) || [];
      if (!list.some((t) => t.toLowerCase() === tag.toLowerCase())) custom.set(b.id, [...list, tag]);
    }
    if (!isSavedFor(b, tag)) selected.add(selKey(b.id, match ? match.tag : tag));
    renderBirds();
    document.querySelector(`.bird-card[data-bird="${b.id}"] .custom-tag input`)?.focus();
  });
  return form;
}

// Number box in a bird card's header: how many birds this detection covers.
function countControl(b) {
  const wrap = document.createElement("span");
  wrap.className = "count";
  const input = document.createElement("input");
  input.type = "number";
  input.min = "1";
  input.max = "9999";
  input.inputMode = "numeric";
  input.value = b.count || 1;
  input.setAttribute("aria-label", `Number of birds in detection ${b.id}`);
  input.title = "How many birds this is";
  input.addEventListener("change", () => {
    const n = Math.min(Math.max(parseInt(input.value, 10) || 1, 1), 9999);
    if (n === (b.count || 1)) { input.value = n; return; }
    b.count = n;
    // A changed count needs saving again: tick this bird's saved tags so the Save button updates them.
    for (const s of b.tags) if (savedSet().has(s.tag.toLowerCase()) && !isSavedFor(b, s.tag)) selected.add(selKey(b.id, s.tag));
    for (const t of custom.get(b.id) || []) if (savedSet().has(t.toLowerCase()) && !isSavedFor(b, t)) selected.add(selKey(b.id, t));
    renderBirds();
    renderBoxes();
    document.querySelector(`.bird-card[data-bird="${b.id}"] .count input`)?.focus();
  });
  wrap.append(document.createTextNode("×"), input);
  return wrap;
}

// Ticked tags, each with the number of birds it names (summed over the birds that ticked it).
function selectedCounts() {
  const out = new Map();
  for (const b of current?.analysis?.birds || []) {
    if (ignored.has(b.id)) continue;
    for (const t of [...b.tags.map((s) => s.tag), ...(custom.get(b.id) || [])]) {
      if (!selected.has(selKey(b.id, t))) continue;
      const prev = out.get(t.toLowerCase());
      out.set(t.toLowerCase(), { tag: prev?.tag || t, count: (prev?.count || 0) + (b.count || 1) });
    }
  }
  return [...out.values()];
}

function selectedTags() {
  return selectedCounts().map((x) => x.tag);
}

function updateSaveButton() {
  const n = selectedTags().length;
  const removing = pendingRemovals().length;
  const src = current?.source || {};
  const toNextcloud = !!src.writable;
  const what = removing ? "changes" : n ? `${n} selected tag${n > 1 ? "s" : ""}` : "selected tags";
  $("save").disabled = n === 0 && removing === 0;
  $("save").textContent = toNextcloud ? `Save ${what} to Nextcloud` : `Save ${what}`;
  // Say where the tags will go, and how to reach the original when they can't go there.
  const target = $("save-target");
  target.classList.toggle("to-original", toNextcloud);
  target.textContent =
    toNextcloud ? `Writes into the original file on ${src.host}.`
    : src.kind === "upload" ? "Tags go into this uploaded copy. Download it to keep them."
        + (ncEnabled ? " To tag the original, open it from Nextcloud." : "")
    : src.kind === "url" ? "Tags go into a copy of this web image. Download it to keep them."
    : "This Nextcloud file is read-only, so tags go into a copy. Download it to keep them."
        + (ncEnabled ? " To tag the original, open it from your own files." : "");
}

function renderSaved() {
  const box = $("saved");
  box.innerHTML = "";
  const tags = current?.tags || [];
  if (!tags.length) {
    const none = document.createElement("span");
    none.className = "muted small";
    none.style.margin = "0";
    none.textContent = "None yet.";
    box.append(none);
  }
  for (const t of tags) {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.append(document.createTextNode(t));
    const learn = ebirdLink(t);
    if (learn) chip.append(learn);
    const n = savedCount(t);
    if (n > 1) chip.append(Object.assign(document.createElement("span"), { className: "chip-count", textContent: `×${n}` }));
    const x = document.createElement("button");
    x.type = "button";
    x.setAttribute("aria-label", `Remove tag ${t}`);
    x.textContent = "×";
    x.addEventListener("click", () => saveTags(tags.filter((o) => o !== t), `Removed “${t}”`));
    chip.append(x);
    box.append(chip);
  }

  const where = current?.tags_embedded
    ? "Stored in the file’s keywords (XMP/IPTC)."
    : "Stored in an XMP sidecar file (this format can’t hold metadata).";
  const src = current?.source || {};
  const origin = src.kind === "upload" ? ""
    : src.writable ? ` Saved to your Nextcloud (${src.host}), which keeps the previous version.`
    : src.kind === "url" ? ""
    : "";
  $("saved-where").textContent = where + origin;

  const dl = $("downloads");
  dl.innerHTML = "";
  if (current) {
    dl.append(link(current.download_url, "Download tagged image", "primary"));
    if (current.sidecar_url) dl.append(link(current.sidecar_url, "Download XMP sidecar", "secondary"));
  }
}

const DOWNLOAD_ICON =
  '<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" '
  + 'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
  + '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/></svg>';

function link(href, text, style) {
  const a = document.createElement("a");
  a.href = href;
  a.className = `dl-btn ${style}`;
  a.innerHTML = DOWNLOAD_ICON;
  a.append(document.createTextNode(text));
  a.setAttribute("download", "");
  return a;
}

// ------------------------------------------------------------ saving

$("save").addEventListener("click", () => {
  const add = selectedCounts();
  const drop = new Set(pendingRemovals().map((t) => t.toLowerCase()));
  const merged = current.tags.filter((t) => !drop.has(t.toLowerCase()));
  const have = new Set(merged.map((t) => t.toLowerCase()));
  for (const { tag } of add) if (!have.has(tag.toLowerCase())) merged.push(tag);
  const counts = Object.fromEntries(add.map(({ tag, count }) => [tag, count]));
  const parts = [];
  if (add.length) parts.push(`saved ${add.length} tag${add.length > 1 ? "s" : ""}`);
  if (drop.size) parts.push(`removed ${drop.size} tag${drop.size > 1 ? "s" : ""}`);
  const msg = parts.join(" and ");
  saveTags(merged, msg.charAt(0).toUpperCase() + msg.slice(1) + (drop.size ? "" : " to the image"), counts);
});

$("select-high").addEventListener("click", () => {
  const saved = savedSet();
  for (const b of current?.analysis?.birds || []) {
    if (ignored.has(b.id)) continue;
    for (const s of b.tags) {
      if (s.confidence === "high" && !isSavedFor(b, s.tag)) selected.add(selKey(b.id, s.tag));
    }
  }
  renderBirds();
});

$("reanalyze").addEventListener("click", reanalyze);

async function saveTags(tags, message, counts) {
  $("save").disabled = true;
  try {
    const res = await fetch(`/api/images/${current.id}/tags`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(counts ? { tags, counts } : { tags }),
    });
    const data = await res.json();
    if (!res.ok) {
      if (res.status === 409 && data.detail?.reload && collection) {
        toast(errMsg(data), 7000, "error");
        goTo(index, true);  // fetch the newer version from Nextcloud
        return;
      }
      throw new Error(errMsg(data, "Saving failed"));
    }
    const analysis = current.analysis;
    current = data;
    current.analysis = analysis;
    selected.clear();
    renderBirds();
    renderSaved();
    toast(data.written?.note || (data.written?.saved_to === "nextcloud" ? `${message} in Nextcloud` : message),
          data.written?.note ? 7000 : 3500, data.written?.note ? "info" : "success");
  } catch (err) {
    toast(err.message, 5000, "error");
    updateSaveButton();
  }
}

// ------------------------------------------------------------ misc UI

function showWork() {
  $("upload-view").hidden = true;
  $("work-view").hidden = false;
}

function resetResults() {
  current = null;
  selected.clear();
  $("verdict").hidden = true;
  $("error").hidden = true;
  $("birds-block").hidden = true;
  $("boxes").innerHTML = "";
  $("reanalyze").hidden = true;
  $("saved").innerHTML = "";
  $("saved-where").textContent = "";
  $("downloads").innerHTML = "";
}

function setBusy(text) {
  $("busy").hidden = !text;
  if (text) $("busy-text").textContent = text;
}

function showError(msg, canRetry = false) {
  const box = $("error");
  box.hidden = false;
  box.textContent = msg;
  if (canRetry) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "secondary";
    b.textContent = "Try again";
    b.addEventListener("click", reanalyze);
    box.append(document.createElement("br"), b);
  }
}

let toastTimer;
// kind: "info", "success" (green, with a tick) or "error" (red).
function toast(msg, ms = 3000, kind = "info") {
  const t = $("toast");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  t.hidden = false;
  void t.offsetWidth;  // restart the entrance animation
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), ms);
}

function showUpload() {
  history.replaceState(null, "", location.pathname);
  seq++;
  setBusy(null);
  setCollection(null);
  resetResults();
  $("work-view").hidden = true;
  $("upload-view").hidden = false;
}

$("another").addEventListener("click", () => {
  showUpload();
  window.scrollTo({ top: 0, behavior: "smooth" });
});

async function loadRecent() {
  try {
    const items = await (await fetch("/api/images?limit=24")).json();
    $("recent-block").hidden = items.length === 0;
    const box = $("recent");
    box.innerHTML = "";
    for (const it of items) {
      const wrap = document.createElement("div");
      wrap.className = "thumb";
      const a = document.createElement("a");
      a.href = `#${it.id}`;
      a.title = it.name;
      if (it.id === current?.id) a.className = "current";
      const img = document.createElement("img");
      img.loading = "lazy";
      img.src = it.preview_url;
      img.alt = it.name;
      a.append(img);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "del";
      del.textContent = "×";
      del.title = `Delete ${it.name}`;
      del.setAttribute("aria-label", `Delete ${it.name}`);
      del.addEventListener("click", () => deleteImages([it.id], it.name));
      wrap.append(a, del);
      box.append(wrap);
    }
  } catch { /* the gallery is optional */ }
}

async function deleteImages(ids, name) {
  const all = ids === null;
  const question = all
    ? "Delete all uploaded pictures? This removes them and their saved tags from the server."
    : `Delete “${name}”? This removes it and its saved tags from the server.`;
  if (!confirm(question)) return;
  try {
    const res = await fetch(all ? "/api/images" : `/api/images/${ids[0]}`, { method: "DELETE" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errMsg(data, "Delete failed"));
    if (current && data.deleted.includes(current.id)) showUpload();
    toast(all ? `Deleted ${data.deleted.length} picture${data.deleted.length === 1 ? "" : "s"}` : `Deleted “${name}”`);
  } catch (err) {
    toast(err.message);
  }
  loadRecent();
}

$("clear-all").addEventListener("click", () => deleteImages(null));

async function openFromHash() {
  const hash = location.hash.slice(1);
  if (!hash) return;
  const params = new URLSearchParams(hash);
  if (params.get("c")) {
    const i = parseInt(params.get("i") || "0", 10) || 0;
    if (collection?.id === params.get("c")) {
      if (i !== index) goTo(i);
      return;
    }
    try {
      const res = await fetch(`/api/collections/${encodeURIComponent(params.get("c"))}`);
      if (!res.ok) { showUpload(); return; }
      setCollection(await res.json());
      showWork();
      goTo(Math.min(Math.max(i, 0), collection.count - 1));
    } catch { /* ignore */ }
    return;
  }
  if (hash === current?.id) return;
  try {
    const res = await fetch(`/api/images/${encodeURIComponent(hash)}`);
    if (!res.ok) return;
    setCollection(null);
    showWork();
    resetResults();
    render(await res.json());
    loadRecent();
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch { /* ignore */ }
}

// ------------------------------------------------------------ links and the carousel

$("link-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("link-input").value.trim();
  if (!url) return;
  $("link-error").hidden = true;
  $("link-open").disabled = true;
  $("link-open").textContent = "Opening…";
  try {
    const res = await fetch("/api/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errMsg(data, "Couldn't open that link"));
    setCollection(data);
    showWork();
    goTo(0);
    if (data.truncated) toast(`Showing the first ${data.count} pictures of this folder`, 5000);
  } catch (err) {
    $("link-error").textContent = err.message;
    $("link-error").hidden = false;
  } finally {
    $("link-open").disabled = false;
    $("link-open").textContent = "Open";
  }
});

function setCollection(col) {
  collection = col;
  index = 0;
  const browsing = !!col && col.count > 1;
  $("carousel-bar").hidden = !col;
  $("prev").hidden = !browsing;
  $("next").hidden = !browsing;
  if (col) $("col-name").textContent = col.type === "folder" ? col.name : col.items[0]?.name || "";
}

function updateCarousel() {
  if (!collection) return;
  $("col-counter").textContent = collection.count > 1 ? `${index + 1} / ${collection.count}` : "";
  $("prev").disabled = index <= 0;
  $("next").disabled = index >= collection.count - 1;
}

async function fetchItem(i) {
  const res = await fetch(`/api/collections/${collection.id}/items/${i}`, { method: "POST" });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(errMsg(data, "Couldn't load that picture"));
  return data;
}

async function goTo(i, force = false) {
  if (!collection || i < 0 || i >= collection.count) return;
  if (i === index && current && !force && collection.loaded === i) return;
  index = i;
  const mine = ++seq;
  history.replaceState(null, "", `#c=${collection.id}&i=${i}`);
  updateCarousel();
  resetResults();
  $("preview").removeAttribute("src");
  $("filename").textContent = collection.items[i].name;
  setBusy(`Loading ${collection.items[i].name}…`);
  try {
    const data = await fetchItem(i);
    if (mine !== seq) return;
    collection.loaded = i;
    render(data);
    setBusy(null);
    // Pictures are analysed when you look at them (once per version; results are kept).
    if (!data.analysis && !data.analysis_error) reanalyze();
    // Get the next picture ready in the background.
    if (i + 1 < collection.count) fetchItem(i + 1).catch(() => {});
  } catch (err) {
    if (mine !== seq) return;
    setBusy(null);
    showError(err.message);
  }
}

$("prev").addEventListener("click", () => goTo(index - 1));
$("next").addEventListener("click", () => goTo(index + 1));

document.addEventListener("keydown", (e) => {
  if (!collection || $("work-view").hidden || e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;
  if (e.key === "ArrowLeft") { e.preventDefault(); goTo(index - 1); }
  if (e.key === "ArrowRight") { e.preventDefault(); goTo(index + 1); }
});

// ------------------------------------------------------------ viewer: rotate, zoom, pan

const viewer = (() => {
  const wrap = $("stage-wrap");
  const stage = $("stage");
  const img = $("preview");
  const MAX_ZOOM = 8;
  const rotations = new Map();  // picture id -> degrees, remembered while the page is open
  const v = { rot: 0, zoom: 1, x: 0, y: 0, fit: 1, w: 0, h: 0, full: false, id: null, fullUrl: null };
  const api = { dragged: false };

  const sideways = () => v.rot % 180 !== 0;
  const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n));

  function layout() {
    if (!v.w) { wrap.style.height = ""; return; }
    const rw = sideways() ? v.h : v.w, rh = sideways() ? v.w : v.h;
    const availW = wrap.clientWidth || rw;
    // On phones keep the picture shorter, so the tag pane starts within reach.
    const share = window.innerWidth <= 640 ? 0.6 : 0.7;
    v.fit = Math.min(availW / rw, (window.innerHeight * share) / rh, 1);
    wrap.style.height = `${Math.max(120, Math.round(rh * v.fit))}px`;
    stage.style.width = `${v.w * v.fit}px`;
    stage.style.height = `${v.h * v.fit}px`;
    clampPan();
    apply();
  }

  function clampPan() {
    const rw = (sideways() ? v.h : v.w) * v.fit * v.zoom, rh = (sideways() ? v.w : v.h) * v.fit * v.zoom;
    const mx = Math.max(0, (rw - wrap.clientWidth) / 2), my = Math.max(0, (rh - wrap.clientHeight) / 2);
    v.x = clamp(v.x, -mx, mx);
    v.y = clamp(v.y, -my, my);
  }

  function apply() {
    stage.style.transform = `translate(-50%, -50%) translate(${v.x}px, ${v.y}px) rotate(${v.rot}deg) scale(${v.zoom})`;
    stage.style.setProperty("--z", v.zoom);
    stage.style.setProperty("--r", `${v.rot}deg`);
    wrap.classList.toggle("zoomed", v.zoom > 1);
    $("zoom-level").textContent = `${Math.round(v.zoom * 100)}%`;
    $("zoom-out").disabled = v.zoom <= 1;
    $("zoom-fit").disabled = v.zoom <= 1;
    $("zoom-in").disabled = v.zoom >= MAX_ZOOM;
    // Past the preview's own pixels, switch to the full-resolution picture for sharp detail.
    if (!v.full && v.fullUrl && v.zoom * v.fit > 1.05) {
      v.full = true;
      const hi = new Image();
      const id = v.id;
      hi.onload = () => { if (v.id === id) img.src = hi.src; };
      hi.src = v.fullUrl;
    }
  }

  // Zoom to `z`, keeping the point (cx, cy) - relative to the viewer's centre - in place.
  function zoomTo(z, cx = 0, cy = 0) {
    z = clamp(z, 1, MAX_ZOOM);
    const k = z / v.zoom;
    v.x = cx - (cx - v.x) * k;
    v.y = cy - (cy - v.y) * k;
    v.zoom = z;
    clampPan();
    apply();
  }

  function fromCentre(clientX, clientY) {
    const r = wrap.getBoundingClientRect();
    return [clientX - r.left - r.width / 2, clientY - r.top - r.height / 2];
  }

  function rotate(by) {
    v.rot = (v.rot + by + 360) % 360;
    if (v.id) rotations.set(v.id, v.rot);
    v.zoom = 1; v.x = 0; v.y = 0;
    layout();
  }

  api.load = (picture) => {
    v.id = picture.id;
    v.fullUrl = picture.full_url;
    v.full = false;
    v.rot = rotations.get(picture.id) || 0;
    v.zoom = 1; v.x = 0; v.y = 0;
    img.src = picture.preview_url;
  };
  api.reset = () => { v.zoom = 1; v.x = 0; v.y = 0; layout(); };
  api.zoomIn = () => zoomTo(v.zoom * 1.5);
  api.zoomOut = () => zoomTo(v.zoom / 1.5);
  api.rotate = rotate;
  api.zoomed = () => v.zoom > 1;

  // Size the stage from the first picture shown for an item (the full-size swap keeps it).
  img.addEventListener("load", () => {
    if (v.full && v.w) return;
    v.w = img.naturalWidth;
    v.h = img.naturalHeight;
    layout();
  });
  window.addEventListener("resize", layout);

  // Ctrl/⌘ + scroll (and trackpad pinch, which browsers report the same way) zooms.
  wrap.addEventListener("wheel", (e) => {
    if (!(e.ctrlKey || e.metaKey) || !v.w) return;
    e.preventDefault();
    zoomTo(v.zoom * Math.exp(-e.deltaY * 0.01), ...fromCentre(e.clientX, e.clientY));
  }, { passive: false });

  // Double-tap is handled in `end` below (not every phone browser sends dblclick); skip
  // the dblclick some browsers send after it, so one double-tap doesn't zoom twice.
  let lastTap = null, lastTapZoom = 0;
  const toggleZoomAt = (x, y) => {
    if (v.zoom > 1) api.reset();
    else zoomTo(2.5, ...fromCentre(x, y));
  };
  wrap.addEventListener("dblclick", (e) => {
    if (e.target.closest(".nav, .box") || Date.now() - lastTapZoom < 700) return;
    toggleZoomAt(e.clientX, e.clientY);
  });

  // Keep the browser from scrolling or zooming the page during a pinch, or a drag while zoomed.
  const holdPage = (e) => { if (e.touches.length > 1 || v.zoom > 1) e.preventDefault(); };
  wrap.addEventListener("touchstart", holdPage, { passive: false });
  wrap.addEventListener("touchmove", holdPage, { passive: false });

  // Drag to pan when zoomed; pinch with two fingers; swipe to change picture when not zoomed.
  const pointers = new Map();
  let gesture = null;
  wrap.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".nav") || (e.pointerType === "mouse" && e.button !== 0)) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    api.dragged = false;
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      gesture = { pinch: Math.hypot(a.x - b.x, a.y - b.y), zoom: v.zoom };
    } else if (pointers.size === 1) {
      gesture = { sx: e.clientX, sy: e.clientY, vx: v.x, vy: v.y, touch: e.pointerType !== "mouse" };
    }
  });
  window.addEventListener("pointermove", (e) => {
    if (!pointers.has(e.pointerId) || !gesture) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (gesture.pinch && pointers.size >= 2) {
      const [a, b] = [...pointers.values()];
      api.dragged = true;
      zoomTo(gesture.zoom * Math.hypot(a.x - b.x, a.y - b.y) / gesture.pinch,
             ...fromCentre((a.x + b.x) / 2, (a.y + b.y) / 2));
      return;
    }
    const dx = e.clientX - gesture.sx, dy = e.clientY - gesture.sy;
    if (Math.abs(dx) + Math.abs(dy) > 4) api.dragged = true;
    if (v.zoom > 1 && gesture.sx !== undefined) {
      wrap.classList.add("dragging");
      v.x = gesture.vx + dx;
      v.y = gesture.vy + dy;
      clampPan();
      apply();
    }
  });
  const end = (e) => {
    if (!pointers.has(e.pointerId)) return;
    pointers.delete(e.pointerId);
    wrap.classList.remove("dragging");
    if (gesture && !gesture.pinch && gesture.touch && v.zoom <= 1 && collection) {
      const dx = e.clientX - gesture.sx, dy = e.clientY - gesture.sy;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy)) goTo(index + (dx < 0 ? 1 : -1));
    }
    if (gesture && gesture.touch && !gesture.pinch && !api.dragged && !pointers.size
        && !e.target.closest?.(".nav, .box, .tool") && e.type === "pointerup") {
      const now = Date.now();
      if (lastTap && now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 30) {
        lastTap = null;
        lastTapZoom = now;
        toggleZoomAt(e.clientX, e.clientY);
      } else {
        lastTap = { t: now, x: e.clientX, y: e.clientY };
      }
    }
    gesture = pointers.size ? gesture : null;
    if (gesture?.pinch && pointers.size < 2) gesture = null;
    setTimeout(() => { api.dragged = false; }, 0);  // let the click handler see it first
  };
  window.addEventListener("pointerup", end);
  window.addEventListener("pointercancel", end);

  if (matchMedia("(pointer: coarse)").matches) {
    $("viewer-hint").textContent = "Pinch or double-tap to zoom · drag to move";
  }

  $("rot-left").addEventListener("click", () => rotate(-90));
  $("rot-right").addEventListener("click", () => rotate(90));
  $("zoom-in").addEventListener("click", api.zoomIn);
  $("zoom-out").addEventListener("click", api.zoomOut);
  $("zoom-fit").addEventListener("click", api.reset);
  apply();
  return api;
})();

document.addEventListener("keydown", (e) => {
  if ($("work-view").hidden || e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;
  if (e.key === "r") viewer.rotate(90);
  else if (e.key === "R") viewer.rotate(-90);
  else if (e.key === "+" || e.key === "=") viewer.zoomIn();
  else if (e.key === "-" || e.key === "_") viewer.zoomOut();
  else if (e.key === "0") viewer.reset();
  else return;
  e.preventDefault();
});

// ------------------------------------------------------------ Nextcloud connection

let ncPoll = null;
let ncEnabled = false;  // Nextcloud sign-in can be switched off on the server (NEXTCLOUD_LOGIN)

function renderNc(st) {
  ncEnabled = !!st.enabled;
  // "Open a link" and the Nextcloud box share one switch on the server (NEXTCLOUD_LOGIN).
  $("sources").hidden = !ncEnabled;
  $("nc-disconnected").hidden = st.connected || st.pending;
  $("nc-pending").hidden = !st.pending;
  $("nc-connected").hidden = !st.connected;
  if (st.server && !$("nc-server").value) $("nc-server").value = st.server.replace(/^https:\/\//, "");
  const host = st.server ? st.server.replace(/^https?:\/\//, "") : "";
  $("nc-host").textContent = host;
  $("nc-user").textContent = st.user || "";
  const badge = $("nc-badge");
  badge.hidden = !st.connected;
  badge.innerHTML = "";
  if (st.connected) badge.append("Nextcloud: ", Object.assign(document.createElement("strong"), { textContent: st.user }), ` @ ${host}`);
  clearInterval(ncPoll);
  ncPoll = st.pending ? setInterval(pollNc, 2000) : null;
}

function ncError(msg) {
  $("nc-error").textContent = msg || "";
  $("nc-error").hidden = !msg;
}

async function refreshNc() {
  try { renderNc(await (await fetch("/api/nextcloud")).json()); } catch { /* offline */ }
}

async function pollNc() {
  try {
    const res = await fetch("/api/nextcloud/poll", { method: "POST" });
    const data = await res.json();
    if (!res.ok) { ncError(errMsg(data, "Nextcloud sign-in failed")); return refreshNc(); }
    renderNc(data);
    if (data.connected) toast("Nextcloud connected");
  } catch { /* try again next tick */ }
}

$("nc-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  ncError(null);
  // Open the tab now, while we still have the click: browsers block pop-ups opened later.
  const tab = window.open("about:blank", "_blank");
  try {
    const res = await fetch("/api/nextcloud/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server: $("nc-server").value }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(errMsg(data, "Couldn't reach that Nextcloud"));
    $("nc-login-link").href = data.login_url;
    if (tab) tab.location = data.login_url;
    refreshNc();
  } catch (err) {
    if (tab) tab.close();
    ncError(err.message);
  }
});

$("nc-cancel").addEventListener("click", async () => {
  await fetch("/api/nextcloud", { method: "DELETE" });
  refreshNc();
});

$("nc-disconnect").addEventListener("click", async () => {
  if (!confirm("Disconnect from Nextcloud? This app’s access to your files is removed in Nextcloud too.")) return;
  const res = await fetch("/api/nextcloud", { method: "DELETE" });
  renderNc(await res.json());
  if (collection && !["url"].includes(current?.source?.kind)) showUpload();
  toast("Disconnected from Nextcloud");
});

window.addEventListener("focus", () => { if (ncPoll) pollNc(); });

window.addEventListener("hashchange", openFromHash);
openFromHash();
loadRecent();
refreshNc();
