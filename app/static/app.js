const $ = (id) => document.getElementById(id);
let current = null;          // image record from the API
const selected = new Set();  // lower-cased suggested tags the user ticked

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
  showWork();
  resetResults();
  $("filename").textContent = file.name;
  // Show the picture right away when the browser can display it (not HEIC/RAW/TIFF etc.)
  const localUrl = URL.createObjectURL(file);
  $("preview").onerror = () => { $("preview").removeAttribute("src"); };
  $("preview").src = localUrl;
  setBusy("Uploading…");

  const form = new FormData();
  form.append("file", file);
  try {
    setTimeout(() => { if (!$("busy").hidden) setBusy("Looking for birds…"); }, 800);
    const res = await fetch("/api/images", { method: "POST", body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Upload failed (${res.status})`);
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
  $("error").hidden = true;
  setBusy("Looking for birds…");
  try {
    const res = await fetch(`/api/images/${current.id}/analyze`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Analysis failed");
    render(data);
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(null);
  }
}

// ------------------------------------------------------------ rendering

function render(img) {
  current = img;
  selected.clear();
  $("preview").onerror = null;
  $("preview").src = img.preview_url;
  $("filename").textContent = img.name;

  const a = img.analysis;
  const verdict = $("verdict");
  if (img.analysis_error) {
    verdict.hidden = true;
    showError(img.analysis_error, true);
  } else if (a) {
    verdict.hidden = false;
    verdict.className = "verdict" + (a.birds_detected ? "" : " none");
    const headline = a.birds_detected
      ? (a.bird_count === 1 ? "1 bird detected" : a.bird_count > 1 ? `${a.bird_count} birds detected` : "Birds detected")
      : "No birds found";
    verdict.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = headline;
    verdict.append(strong, document.createTextNode(a.summary || ""));
  }
  renderSuggestions();
  renderSaved();
}

function savedSet() {
  return new Set((current?.tags || []).map((t) => t.toLowerCase()));
}

function renderSuggestions() {
  const tags = current?.analysis?.tags || [];
  $("suggest-block").hidden = tags.length === 0;
  const saved = savedSet();
  const ul = $("suggestions");
  ul.innerHTML = "";
  for (const s of tags) {
    const key = s.tag.toLowerCase();
    const isSaved = saved.has(key);
    const li = document.createElement("li");
    li.className = (isSaved ? "saved" : "") + (selected.has(key) ? " checked" : "");
    const label = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = isSaved || selected.has(key);
    cb.disabled = isSaved;
    cb.addEventListener("change", () => {
      cb.checked ? selected.add(key) : selected.delete(key);
      li.classList.toggle("checked", cb.checked);
      updateSaveButton();
    });
    const name = document.createElement("span");
    name.className = "tag";
    name.textContent = s.tag;
    const pill = document.createElement("span");
    pill.className = "pill " + (isSaved ? "done" : s.confidence);
    pill.textContent = isSaved ? "saved" : s.confidence;
    if (isSaved) pill.title = `${s.confidence} confidence`;
    const reason = document.createElement("span");
    reason.className = "reason";
    reason.textContent = s.reason;
    label.append(cb, name, pill, reason);
    li.append(label);
    ul.append(li);
  }
  updateSaveButton();
}

function updateSaveButton() {
  const n = selected.size;
  $("save").disabled = n === 0;
  $("save").textContent = n ? `Save ${n} selected tag${n > 1 ? "s" : ""}` : "Save selected tags";
}

function renderSaved() {
  const box = $("saved");
  box.innerHTML = "";
  const tags = current?.tags || [];
  if (!tags.length) {
    const none = document.createElement("span");
    none.className = "muted small";
    none.style.margin = "0";
    none.textContent = "No tags yet.";
    box.append(none);
  }
  for (const t of tags) {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.append(document.createTextNode(t));
    const x = document.createElement("button");
    x.type = "button";
    x.setAttribute("aria-label", `Remove tag ${t}`);
    x.textContent = "×";
    x.addEventListener("click", () => saveTags(tags.filter((o) => o !== t), `Removed “${t}”`));
    chip.append(x);
    box.append(chip);
  }

  $("saved-where").textContent = current?.tags_embedded
    ? "Stored in the file’s standard keyword fields (XMP dc:subject, plus IPTC Keywords where the format has them)."
    : "This format can’t hold metadata, so tags go in a standard XMP sidecar file (dc:subject) next to it.";

  const dl = $("downloads");
  dl.innerHTML = "";
  if (current) {
    dl.append(link(current.download_url, "Download tagged image"));
    if (current.sidecar_url) dl.append(link(current.sidecar_url, "Download XMP sidecar"));
  }
}

function link(href, text) {
  const a = document.createElement("a");
  a.href = href;
  a.textContent = text;
  a.setAttribute("download", "");
  return a;
}

// ------------------------------------------------------------ saving

$("save").addEventListener("click", () => {
  const byKey = new Map((current.analysis?.tags || []).map((s) => [s.tag.toLowerCase(), s.tag]));
  const add = [...selected].map((k) => byKey.get(k)).filter(Boolean);
  const merged = [...current.tags];
  const have = savedSet();
  for (const t of add) if (!have.has(t.toLowerCase())) merged.push(t);
  saveTags(merged, `Saved ${add.length} tag${add.length > 1 ? "s" : ""} to the image`);
});

$("select-high").addEventListener("click", () => {
  const saved = savedSet();
  for (const s of current?.analysis?.tags || []) {
    if (s.confidence === "high" && !saved.has(s.tag.toLowerCase())) selected.add(s.tag.toLowerCase());
  }
  renderSuggestions();
});

async function saveTags(tags, message) {
  $("save").disabled = true;
  try {
    const res = await fetch(`/api/images/${current.id}/tags`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tags }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Saving failed");
    const analysis = current.analysis;
    current = data;
    current.analysis = analysis;
    selected.clear();
    renderSuggestions();
    renderSaved();
    toast(message);
  } catch (err) {
    toast(err.message);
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
  $("suggest-block").hidden = true;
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
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3000);
}

$("another").addEventListener("click", () => {
  history.replaceState(null, "", location.pathname);
  resetResults();
  $("work-view").hidden = true;
  $("upload-view").hidden = false;
  $("file-input").click();
});

async function loadRecent() {
  try {
    const items = await (await fetch("/api/images?limit=24")).json();
    $("recent-block").hidden = items.length === 0;
    const box = $("recent");
    box.innerHTML = "";
    for (const it of items) {
      const a = document.createElement("a");
      a.href = `#${it.id}`;
      a.title = it.name;
      const img = document.createElement("img");
      img.loading = "lazy";
      img.src = it.preview_url;
      img.alt = it.name;
      a.append(img);
      box.append(a);
    }
  } catch { /* the gallery is optional */ }
}

async function openFromHash() {
  const id = location.hash.slice(1);
  if (!id || id === current?.id) return;
  try {
    const res = await fetch(`/api/images/${encodeURIComponent(id)}`);
    if (!res.ok) return;
    showWork();
    resetResults();
    render(await res.json());
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch { /* ignore */ }
}

window.addEventListener("hashchange", openFromHash);
openFromHash();
loadRecent();
