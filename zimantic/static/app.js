const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const boxes = () => [...$("zims").querySelectorAll("input")];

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

// Summary line of the collapsed picker. None ticked searches everything, like all ticked.
function updateSummary() {
  const all = boxes().length, on = boxes().filter(b => b.checked).length;
  $("summary").textContent = on === all || on === 0 ? `Libraries: All (${all})` : `Libraries: ${on} of ${all}`;
}

// Library picker: one checkbox per ZIM with its logo and title, all ticked, sorted by title.
// (The libraries panel behind the 3x3 button replaces it later.)
const pickerReady = libraryReady.then(() => {
  const libs = Object.values(library).filter(l => l.index === "ready")  // only the ones a search can use
    .sort((a, b) => a.title.localeCompare(b.title));
  if (libs.length < 2) return;  // one library: nothing to choose
  $("zims").innerHTML = libs.map(l =>
    `<label><input type="checkbox" value="${esc(l.name)}" checked>${logoHTML(l)}
      <span class="lib"><span>${esc(l.title)}</span><small>${esc(l.name)}</small></span></label>`).join("");
  $("picker").hidden = false;
  updateSummary();
});

$("zims").onchange = updateSummary;

/* ---------- Search box: the clear button shows only when there is text */
function hasText() { return $("f").classList.toggle("has-text", $("q").value.length > 0); }
$("q").addEventListener("input", hasText);
$("clear").onclick = () => { $("q").value = ""; hasText(); $("q").focus(); };

// The search lives in the address bar (/?q=asthma&zim=...), so Back, bookmarks and shared links work.
function searchParams(q) {
  const params = new URLSearchParams({q});
  const ticked = boxes().filter(b => b.checked);
  if (ticked.length < boxes().length)  // all ticked (or none): send no zim, which searches everything
    for (const box of ticked) params.append("zim", box.value);  // ?zim=a&zim=b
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
  await pickerReady;
  const zims = url.getAll("zim");
  for (const box of boxes()) box.checked = !zims.length || zims.includes(box.value);
  if (boxes().length) updateSummary();
  $("q").value = q; hasText();
  search(q, url);
}
addEventListener("popstate", fromAddress);
fromAddress();

async function search(q, params) {
  document.body.classList.remove("home");  // the start page becomes the results page
  document.title = `${q} - zimantic`;
  $("results").classList.add("loading");  // dim the old results until the new ones arrive
  const started = performance.now();

  const r = await fetch("/api/search?" + params).catch(() => ({ ok: false }));

  $("results").classList.remove("loading");
  if (!r.ok) { $("status").textContent = "Search failed. Is the server still running?"; return; }
  const results = await r.json();
  await libraryReady;

  const seconds = ((performance.now() - started) / 1000).toFixed(2);
  $("status").textContent = results.length ? `${results.length} results (${seconds} seconds)` : `No results for “${q}”.`;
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
document.addEventListener("keydown", e => { if (e.key === "Escape") closePops(); });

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
