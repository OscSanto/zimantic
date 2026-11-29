const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");

/* ---------- Libraries: title, creator, logo of each ZIM, from /api/library (read once) */
const library = {};
const libraryReady = fetch("/api/library").then(r => r.json())
  .then(list => { for (const l of list) library[l.name] = l; }).catch(() => {});  // no logos, still searchable

// The ZIM's own logo, or the first letter of its title on a colored disc when it has none (or it fails).
function logoHTML(l) {
  const letter = esc(((l && l.title) || "?").trim().charAt(0).toUpperCase());
  const img = l && l.icon_url ? `<img src="${esc(l.icon_url)}" alt="" onerror="this.parentNode.classList.add('letter')">` : "";
  return `<span class="logo${img ? "" : " letter"}" data-letter="${letter}">${img}</span>`;
}

// Query words in bold. A word counts when it starts with a query word of 3+ letters and adds at most 3 more
// ("cook" -> "cooking", but not "how" -> "however").
function highlight(text, query) {
  const words = query.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(w => w.length >= 3);
  const match = w => words.some(q => w.startsWith(q) && w.length - q.length <= 3);
  return esc(text).replace(/[\p{L}\p{N}]+/gu, w => match(w.toLowerCase()) ? `<b>${w}</b>` : w);
}

// The ⋮ popover: where a result comes from and why it is where it is.
function aboutHTML(x, k, l) {
  const edition = l ? [l.flavour, l.date].filter(Boolean).join(" · ") : "";
  return `<div class="pop" role="dialog" aria-label="About this result">
    <h3>About this result</h3>
    <dl><dt>Library</dt><dd>${esc(l ? l.title : x.zim)}</dd>
      ${edition ? `<dt>Edition</dt><dd>${esc(edition)}</dd>` : ""}
      <dt>File</dt><dd>${esc(x.zim)}.zim</dd>
      <dt>Entry</dt><dd>${esc(x.path)}</dd>
      <dt>Rank</dt><dd>${k + 1}, score ${(+x.score).toFixed(4)}</dd></dl>
  </div>`;
}

// Google-style result: logo, then the title and where it is ("Wikipedia › Asthma"), then the first paragraph.
// Titles with "/" (Wikibooks chapters) show their last part; the rest is in the location line.
function resultHTML(x, k, query) {
  const l = library[x.zim];
  const source = (l && (l.creator || l.title)) || x.zim;
  const parts = x.title.split("/");
  let path = x.path;
  try { path = decodeURIComponent(path); } catch (e) {}
  const trail = path.replace(/_/g, " ").split("/").map(esc).join(" › ");
  return `<article class="res" style="animation-delay:${Math.min(k, 8) * 30}ms">
    <div class="head">
      ${logoHTML(l)}
      <div class="head-text">
        <a class="title" href="${esc(x.url)}">${esc(parts[parts.length - 1])}</a>
        <div class="crumb"><span class="src" title="${esc(l ? l.title : x.zim)}">${esc(source)}</span><span>› ${trail}</span>
          <span class="popwrap"><button type="button" class="dots" aria-label="About this result" aria-expanded="false">
            <svg class="icon dotsicon"><use href="#i-dots"/></svg></button>${aboutHTML(x, k, l)}</span></div>
      </div>
    </div>
    <p class="snip">${highlight(x.lead, query)}</p>
  </article>`;
}

/* ---------- Which libraries are on. All are on by default; the ones turned off are remembered in this browser
   (localStorage), so a library added later starts on. A link with ?zim=... shows that choice without saving it. */
const OFF_KEY = "zimantic.librariesOff";
let off = new Set(loadOff());
function loadOff() { try { return JSON.parse(localStorage.getItem(OFF_KEY)) || []; } catch (e) { return []; } }
function saveOff() { try { localStorage.setItem(OFF_KEY, JSON.stringify([...off])); } catch (e) {} }
const names = () => Object.keys(library);
const onNames = () => names().filter(n => !off.has(n));

const LANG = (() => { try { return new Intl.DisplayNames([navigator.language, "en"], { type: "language" }); } catch (e) { return null; } })();
function languageLabel(l) {
  if (l.languages.length > 1) return `${l.languages.length} languages`;
  const code = l.languages[0];
  if (!code) return "";
  try { return (LANG && LANG.of(code)) || code; } catch (e) { return code; }
}
function sizeLabel(bytes) {
  if (bytes == null) return "";
  if (bytes >= 1e9) return (bytes / 1e9).toFixed(1) + " GB";
  if (bytes >= 1e6) return Math.round(bytes / 1e6) + " MB";
  return Math.max(1, Math.round(bytes / 1e3)) + " KB";
}

/* ---------- Libraries panel (the 3x3 button): tap a library to turn it on or off */
function libraryTile(l) {
  const on = !off.has(l.name), meta = [languageLabel(l), sizeLabel(l.size)].filter(Boolean).join(" · ");
  return `<button type="button" class="tile" role="switch" aria-checked="${on}" data-name="${esc(l.name)}" title="${esc(l.title)}">
    ${logoHTML(l)}<span class="t">${esc(l.title)}</span><span class="m">${esc(meta)}</span>
    <svg class="icon tick" aria-hidden="true"><use href="#i-check"/></svg></button>`;
}
function drawApps() {
  const libs = Object.values(library).sort((a, b) => a.title.localeCompare(b.title));
  $("apps-n").textContent = `${onNames().length} of ${libs.length} on`;
  $("apps-body").innerHTML = `<div class="grid">${libs.map(libraryTile).join("")}</div>`;
}
let openedWith = "";  // which libraries were on when the panel opened, to rerun the search if that changed
function openApps(open) {
  $("apps").classList.toggle("open", open);
  $("apps").setAttribute("aria-hidden", String(!open));
  $("scrim").classList.toggle("open", open);
  $("apps-btn").setAttribute("aria-expanded", String(open));
  if (open) { openedWith = onNames().join(); drawApps(); $("apps-done").focus(); return; }
  const searching = $("q").value.trim() && !document.body.classList.contains("home");
  if (onNames().join() !== openedWith && searching) $("f").requestSubmit();
}
$("apps-btn").onclick = () => openApps(!$("apps").classList.contains("open"));
$("scrim").onclick = $("apps-done").onclick = () => openApps(false);
$("apps-body").addEventListener("click", e => {
  const t = e.target.closest(".tile");
  if (!t) return;
  if (off.has(t.dataset.name)) off.delete(t.dataset.name); else off.add(t.dataset.name);
  saveOff(); drawApps();
});
$("all-on").onclick = () => { off.clear(); saveOff(); drawApps(); };
$("all-off").onclick = () => { off = new Set(names()); saveOff(); drawApps(); };

/* ---------- Search box: the clear button shows only when there is text */
function hasText() { return $("f").classList.toggle("has-text", $("q").value.length > 0); }
$("q").addEventListener("input", hasText);
$("clear").onclick = () => { $("q").value = ""; hasText(); $("q").focus(); };

// The search lives in the address bar (/?q=asthma&zim=...), so Back, bookmarks and shared links work.
function searchParams(q) {
  const params = new URLSearchParams({q});
  const on = onNames();
  if (on.length < names().length)  // all on: send no zim, which searches everything
    for (const name of on) params.append("zim", name);  // ?zim=a&zim=b
  return params;
}

$("f").onsubmit = e => {
  e.preventDefault();
  const q = $("q").value.trim();
  if (!q) return;
  const params = searchParams(q);
  if (location.search !== "?" + params) history.pushState(null, "", "?" + params);
  search(q, params);
};

// Show what the address bar says: the start page, or a search (on load, Back and Forward).
async function fromAddress() {
  const url = new URLSearchParams(location.search), q = (url.get("q") || "").trim();
  if (!q) {
    document.body.classList.add("home");
    $("q").value = ""; hasText();
    $("status").textContent = ""; $("results").innerHTML = "";
    return;
  }
  await libraryReady;
  const zims = url.getAll("zim");
  off = zims.length ? new Set(names().filter(n => !zims.includes(n))) : new Set(loadOff());
  $("q").value = q; hasText();
  search(q, url);
}
addEventListener("popstate", fromAddress);
fromAddress();

async function search(q, params) {
  document.body.classList.remove("home");  // the start page becomes the results page
  document.title = `${q} - zimantic`;
  await libraryReady;
  const on = onNames().length, all = names().length;
  if (all && !on) {
    $("status").textContent = "All libraries are off. Turn some on with the Libraries button (top right).";
    $("results").innerHTML = "";
    return;
  }
  $("results").classList.add("loading");  // dim the old results until the new ones arrive
  const started = performance.now();

  const r = await fetch("/api/search?" + params).catch(() => ({ ok: false }));

  $("results").classList.remove("loading");
  if (!r.ok) { $("status").textContent = "Search failed. Is the server still running?"; return; }
  const results = await r.json();

  const seconds = ((performance.now() - started) / 1000).toFixed(2);
  const from = on < all ? ` from ${on} of ${all} libraries` : "";
  $("status").textContent = results.length ? `${results.length} results${from} (${seconds} seconds)` : `No results for “${q}”${from}.`;
  $("results").innerHTML = results.map((x, k) => resultHTML(x, k, q)).join("");
  scrollTo(0, 0);
}

/* ---------- ⋮ popovers: one open at a time; a click elsewhere or Escape closes it */
function closePops(except) {
  for (const b of document.querySelectorAll(".dots[aria-expanded='true']"))
    if (b !== except) b.setAttribute("aria-expanded", "false");
}
$("results").addEventListener("click", e => {
  const b = e.target.closest(".dots");
  if (!b) return;
  closePops(b);
  b.setAttribute("aria-expanded", b.getAttribute("aria-expanded") === "true" ? "false" : "true");
});
document.addEventListener("click", e => { if (!e.target.closest(".popwrap")) closePops(); });
document.addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  closePops();
  if ($("apps").classList.contains("open")) { openApps(false); $("apps-btn").focus(); }
});

/* ---------- Sticky header: a shadow once scrolled. On phones it hides while scrolling down (more room to
   read) and comes back as soon as you scroll up, like a search engine's results page. */
let lastY = 0, ticking = false;
addEventListener("scroll", () => {
  if (ticking) return;
  ticking = true;
  requestAnimationFrame(() => {
    const y = scrollY, top = $("top"), phone = innerWidth <= 700;
    top.classList.toggle("scrolled", y > 8);
    const typing = document.activeElement === $("q");
    if (phone && y > 120 && y > lastY + 4 && !typing) top.classList.add("hide");
    else if (y < lastY - 4 || y < 120 || !phone) top.classList.remove("hide");
    lastY = y;
    ticking = false;
  });
}, { passive: true });
