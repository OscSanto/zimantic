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

// Google-style result: logo, then the title and where it is ("Wikipedia › Asthma"), then the first paragraph,
// with the article's picture to its right when the index has one.
// Titles with "/" (Wikibooks chapters) show their last part; the rest is in the location line.
function resultHTML(x, k, query) {
  const l = library[x.zim];
  const creator = l && /[\p{L}\p{N}]/u.test(l.creator) ? l.creator : "";  // some ZIMs say "-"
  const source = creator || (l && l.title) || x.zim;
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
    <div class="body"><p class="snip">${highlight(x.lead, query)}</p>${pictureHTML(x)}</div>
  </article>`;
}
// The result's picture. A video's (its poster) is wider, with a play mark and the video's length, and links
// to the video page.
function pictureHTML(x) {
  const img = x.image ? `<img src="${esc(x.image)}" alt="" loading="lazy" decoding="async">` : "";
  if (x.duration == null) return img && img.replace("<img", '<img class="pic"');
  return `<a class="pic vid" href="${esc(x.url)}" tabindex="-1" aria-hidden="true">${img}${videoMarks(x)}</a>`;
}
function videoMarks(x) {
  return `<svg class="icon play"><use href="#i-play"/></svg><span class="len">${clock(x.duration)}</span>`;
}
/* A row of 3 videos, after the 4th result, when 3 of the first 10 results are videos (not on the Videos tab,
   which lists only videos anyway). They're taken out of the list, so no result shows twice. */
const VIDEO_ROW = 3, ROW_AFTER = 4;
function withVideoRow(results, query) {
  const videos = tab === "video" ? [] : results.slice(0, 10).filter(x => x.duration != null).slice(0, VIDEO_ROW);
  if (videos.length < VIDEO_ROW) return results.map((x, k) => resultHTML(x, k, query)).join("");
  const rest = results.filter(x => !videos.includes(x)).map((x, k) => resultHTML(x, k, query));
  rest.splice(Math.min(ROW_AFTER, rest.length), 0, videoRowHTML(videos));
  return rest.join("");
}
function videoRowHTML(videos) {
  return `<section class="vrow" aria-label="Videos"><h2>Videos</h2><div class="cards">${videos.map(x => {
    const l = library[x.zim];
    return `<a class="card" href="${esc(x.url)}"><span class="thumb">${x.image ?
      `<img src="${esc(x.image)}" alt="" loading="lazy" decoding="async">` : ""}${videoMarks(x)}</span>
      <span class="ct">${esc(x.title)}</span><span class="cs">${esc(l ? l.title : x.zim)}</span></a>`;
  }).join("")}</div></section>`;
}
const clock = s => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;  // 272 -> "4:32"
// A picture that fails to load is removed, not shown as a broken image. A video keeps its grey box,
// play mark and length.
document.addEventListener("error", e => {
  if (e.target.tagName === "IMG" && e.target.closest(".pic, .thumb")) e.target.remove();
}, true);

/* ---------- Which libraries are on. All are on by default; the ones turned off are remembered in this browser
   (localStorage), so a library added later starts on. A link with ?zim=... shows that choice without saving it. */
const OFF_KEY = "zimantic.librariesOff";
let off = new Set(loadOff());
function loadOff() { try { return JSON.parse(localStorage.getItem(OFF_KEY)) || []; } catch (e) { return []; } }
function saveOff() { try { localStorage.setItem(OFF_KEY, JSON.stringify([...off])); } catch (e) {} }
const names = () => Object.keys(library).filter(n => library[n].index === "ready");  // the searchable ones
const STATUS = { building: "Index being built", none: "Not indexed yet" };  // for the others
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

/* ---------- Library types, from the ZIM's _category tag, or its plain tags when it has none (6 of the 37 ZIMs
   inspected). The panel filters by them; the tabs above the results will too. */
const KINDS = [
  // [id, label, _category values, plain tags]
  ["encyclopedia", "Encyclopedias", ["wikipedia", "vikidia"], ["mdwiki", "medical"]],
  ["qa", "Q&A", ["stack_exchange"], []],
  ["video", "Videos", ["ted"], ["youtube"]],
  ["book", "Books", ["wikibooks", "wikisource", "gutenberg", "books", "education"], ["opentextbooks"]],
  ["course", "Courses", ["mooc", "phet", "wikiversity"], ["openedx", "freeCodeCamp", "FCC"]],
  ["reference", "Reference", ["wiktionary", "wikiquote", "wikivoyage", "iFixit"], ["devdocs"]],
  ["map", "Maps", [], ["maps", "osm"]],
];
const OTHER = ["other", "Other"];
function kindOf(l) {
  const k = KINDS.find(([, , cats, tags]) => cats.includes(l.category) || tags.some(t => l.tags.includes(t)));
  return k ? [k[0], k[1]] : OTHER;
}
let libKind = "all";  // the type chip picked in the panel: shows only those libraries (doesn't turn any on or off)

// How the panel sorts and shows libraries, remembered in this browser.
const VIEW_KEY = "zimantic.librariesView";
let libView = (() => { try { return JSON.parse(localStorage.getItem(VIEW_KEY)) || {}; } catch (e) { return {}; } })();
libView = { sort: libView.sort || "title", list: !!libView.list };
function saveView() { try { localStorage.setItem(VIEW_KEY, JSON.stringify(libView)); } catch (e) {} }
const kindRank = l => { const i = KINDS.findIndex(k => k[0] === kindOf(l)[0]); return i < 0 ? KINDS.length : i; };  // Other last
const SORTS = {  // each sorts by its own key, then by title
  title: () => 0,
  kind: (a, b) => kindRank(a) - kindRank(b),
  language: (a, b) => languageLabel(a).localeCompare(languageLabel(b)),
  size: (a, b) => (b.size || 0) - (a.size || 0),  // biggest first
  date: (a, b) => (b.date || "").localeCompare(a.date || ""),  // newest first
};
function sortLibraries(libs) {
  const by = SORTS[libView.sort] || SORTS.title;
  return libs.sort((a, b) => by(a, b) || a.title.localeCompare(b.title));
}

/* ---------- Libraries panel (the 3x3 button): tap a library to turn it on or off */
// A library that can't be searched yet (no finished index) is shown greyed out and can't be turned on.
function libraryTile(l) {
  const ready = l.index === "ready", on = ready && !off.has(l.name);
  const meta = ready ? [languageLabel(l), sizeLabel(l.size)].filter(Boolean).join(" · ") : STATUS[l.index];
  return `<button type="button" class="tile${ready ? "" : " unready"}" role="switch" aria-checked="${on}"
      ${ready ? "" : 'aria-disabled="true"'} data-name="${esc(l.name)}" title="${esc(l.title)}">
    ${logoHTML(l)}<span class="t">${esc(l.title)}</span><span class="m">${esc(meta)}</span>
    <svg class="icon tick" aria-hidden="true"><use href="#i-check"/></svg></button>${infoButton(l)}`;
}
// The (i) button beside each library: opens its details in the panel.
const infoButton = l => `<button type="button" class="info" data-info="${esc(l.name)}" aria-label="About ${esc(l.title)}">
  <svg class="icon"><use href="#i-info"/></svg></button>`;

// A library's details: everything /api/library knows about it, and whether it can be searched.
function infoHTML(l) {
  const ready = l.index === "ready", on = ready && !off.has(l.name);
  const n = x => (x == null ? "" : Number(x).toLocaleString());
  const media = l.media ? [["pages", "pages"], ["images", "images"], ["videos", "videos"], ["audio", "audio files"],
    ["pdfs", "PDFs"], ["epubs", "EPUBs"]].filter(([k]) => l.media[k]).map(([k, label]) => `${n(l.media[k])} ${label}`).join(" · ") : "";
  const languages = l.languages.map(code => languageLabel({ languages: [code] })).join(", ");
  const kind = kindOf(l)[1] + (l.category ? ` (${l.category})` : "");
  const rows = [
    ["Type", kind], ["Creator", l.creator], ["Publisher", l.publisher], ["Date", l.date], ["Edition", l.flavour],
    ["Languages", languages], ["Tags", l.tags.join(", ")], ["Articles", n(l.articles)], ["Contains", media],
    ["Size", l.size == null ? "" : `${sizeLabel(l.size)} (${n(l.size)} bytes)`],
    ["Full-text index", l.fulltext ? "Yes" : "No"], ["File", l.name + ".zim"],
  ].filter(([, v]) => v);
  const status = ready
    ? `<button type="button" class="tile row state" role="switch" aria-checked="${on}" data-name="${esc(l.name)}">
         <span class="rt"><span class="t">Searchable</span><span class="m">Use this library in searches</span></span>
         <span class="switch" aria-hidden="true"></span></button>`
    : `<p class="state ${l.index}">${l.index === "building"
        ? "<b>Index being built.</b> It can be searched once the build finishes; restart the server then."
        : `<b>Not indexed yet</b>, so searches can't use it. To index it:<code>python -m zimantic build ${esc(l.name)}</code>`}</p>`;
  return `<div class="detail">
    <button type="button" class="txt back" data-back><svg class="icon"><use href="#i-back"/></svg>All libraries</button>
    <div class="d-head">${logoHTML(l)}<div><h3>${esc(l.title)}</h3>${l.description ? `<p>${esc(l.description)}</p>` : ""}</div></div>
    ${status}
    <dl>${rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
  </div>`;
}
let shownInfo = "";  // the library whose details are open, "" for the list
function showInfo(name) {
  shownInfo = name;
  $("apps").classList.toggle("detail", !!name);
  if (!name) { drawApps(); return; }
  drawCount();
  $("apps-body").innerHTML = infoHTML(library[name]);
  $("apps-body").scrollTop = 0;
  $("apps-body").querySelector("[data-back]").focus();
}

// List view: one row per library with its type, language, size and date, and a switch.
function libraryRow(l) {
  const ready = l.index === "ready", on = ready && !off.has(l.name);
  const meta = [ready ? kindOf(l)[1] : STATUS[l.index], languageLabel(l), sizeLabel(l.size), l.date].filter(Boolean).join(" · ");
  return `<button type="button" class="tile row${ready ? "" : " unready"}" role="switch" aria-checked="${on}"
      ${ready ? "" : 'aria-disabled="true"'} data-name="${esc(l.name)}">
    ${logoHTML(l)}<span class="rt"><span class="t">${esc(l.title)}</span><span class="m">${esc(meta)}</span></span>
    <span class="switch" aria-hidden="true"></span></button>${infoButton(l)}`;
}
function drawCount() {
  const unready = Object.keys(library).length - names().length;
  $("apps-n").textContent = `${onNames().length} of ${names().length} on` + (unready ? ` · ${unready} not searchable yet` : "");
}
function drawApps() {
  $("apps").classList.remove("detail");
  shownInfo = "";
  const all = sortLibraries(Object.values(library));
  drawCount();

  const counts = {};
  for (const l of all) counts[kindOf(l)[0]] = (counts[kindOf(l)[0]] || 0) + 1;
  const kinds = [...KINDS, OTHER].filter(([id]) => counts[id]);
  if (!counts[libKind]) libKind = "all";
  $("kind-chips").hidden = kinds.length < 2;
  $("kind-chips").innerHTML = [["all", "All", all.length], ...kinds.map(([id, label]) => [id, label, counts[id]])]
    .map(([id, label, n]) => `<button type="button" class="chip" data-kind="${id}" aria-pressed="${id === libKind}">${esc(label)} <span>${n}</span></button>`).join("");

  const libs = libKind === "all" ? all : all.filter(l => kindOf(l)[0] === libKind);
  $("lib-sort").value = libView.sort;
  $("v-grid").setAttribute("aria-pressed", String(!libView.list));
  $("v-list").setAttribute("aria-pressed", String(libView.list));
  const cell = html => `<div class="cell">${html}</div>`;  // a library and its (i) button
  $("apps-body").innerHTML = libView.list ? `<div class="rows">${libs.map(l => cell(libraryRow(l))).join("")}</div>`
                                          : `<div class="grid">${libs.map(l => cell(libraryTile(l))).join("")}</div>`;
}
$("lib-sort").onchange = () => { libView.sort = $("lib-sort").value; saveView(); drawApps(); };
$("v-grid").onclick = () => { libView.list = false; saveView(); drawApps(); };
$("v-list").onclick = () => { libView.list = true; saveView(); drawApps(); };
$("kind-chips").addEventListener("click", e => {
  const c = e.target.closest(".chip");
  if (c) { libKind = c.dataset.kind; drawApps(); }
});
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
  if (e.target.closest("[data-back]")) { showInfo(""); return; }
  const info = e.target.closest("[data-info]");
  if (info) { showInfo(info.dataset.info); return; }
  const t = e.target.closest(".tile");
  if (!t) return;
  if (t.classList.contains("unready")) { showInfo(t.dataset.name); return; }  // can't be turned on: say why
  if (off.has(t.dataset.name)) off.delete(t.dataset.name); else off.add(t.dataset.name);
  saveOff();
  if (shownInfo) showInfo(shownInfo); else drawApps();
});
$("all-on").onclick = () => { off.clear(); saveOff(); drawApps(); };
$("all-off").onclick = () => { off = new Set(names()); saveOff(); drawApps(); };

/* ---------- Search box: the clear button shows only when there is text */
function hasText() { return $("f").classList.toggle("has-text", $("q").value.length > 0); }
$("q").addEventListener("input", hasText);
$("clear").onclick = () => { $("q").value = ""; hasText(); $("q").focus(); };

/* ---------- Tabs: All, then one per type among the libraries that are on (the first 5; the rest under More).
   A tab narrows the search to that type; it doesn't change which libraries are on. */
let tab = "all", lang = "";  // lang: an ISO 639-3 code from Tools, "" for any language
const MAX_TABS = 5;
function inLanguage() {  // the libraries that are on and, if a language is picked in Tools, have it
  return onNames().filter(n => !lang || library[n].languages.includes(lang));
}
function kindsOn() {  // [id, label, how many libraries] for each type among them
  const count = {};
  for (const n of inLanguage()) { const id = kindOf(library[n])[0]; count[id] = (count[id] || 0) + 1; }
  return [...KINDS, OTHER].filter(([id]) => count[id]).map(([id, label]) => [id, label, count[id]]);
}
function searchedNames() {  // the libraries a search goes to: on, in the language, and of the chosen tab's type
  return inLanguage().filter(n => tab === "all" || kindOf(library[n])[0] === tab);
}

// Language list in Tools: the languages of the libraries that are on, with how many libraries have each.
function drawLanguages() {
  const count = {};
  for (const n of onNames()) for (const code of library[n].languages) count[code] = (count[code] || 0) + 1;
  if (lang && !count[lang]) lang = "";
  const label = code => languageLabel({ languages: [code] });
  const codes = Object.keys(count).sort((a, b) => label(a).localeCompare(label(b)));
  $("lang").innerHTML = `<option value="">Any language</option>` +
    codes.map(c => `<option value="${esc(c)}"${c === lang ? " selected" : ""}>${esc(label(c))} (${count[c]})</option>`).join("");
}
$("lang").onchange = () => { lang = $("lang").value; $("f").requestSubmit(); };
function drawTabs() {
  const kinds = kindsOn();
  if (tab !== "all" && !kinds.some(([id]) => id === tab)) tab = "all";
  $("tabs").hidden = kinds.length < 2;  // one type: its tab would only repeat All (Tools stays)
  const n = c => ` <span class="n" aria-label="${c} ${c === 1 ? "library" : "libraries"}">${c}</span>`;  // libraries the tab searches
  const tabHTML = ([id, label, c]) =>
    `<button type="button" role="tab" class="tab" data-tab="${id}" aria-selected="${id === tab}">${esc(label)}${n(c)}</button>`;
  const shown = kinds.slice(0, MAX_TABS), more = kinds.slice(MAX_TABS);
  const moreOn = more.find(([id]) => id === tab);
  $("tabs").innerHTML = tabHTML(["all", "All", inLanguage().length]) + shown.map(tabHTML).join("") +
    (more.length ? `<span class="drop"><button type="button" class="tab more" aria-haspopup="menu" aria-expanded="false"
        aria-selected="${!!moreOn}">${moreOn ? esc(moreOn[1]) + n(moreOn[2]) : "More"}<svg class="icon"><use href="#i-down"/></svg></button>
        <span class="menu" role="menu">${more.map(([id, label, c]) =>
          `<button type="button" role="menuitemradio" data-tab="${id}" aria-checked="${id === tab}">${esc(label)}${n(c)}</button>`).join("")}</span></span>` : "") +
    `<span class="ink" aria-hidden="true"></span>`;
  moveInk();
}
// The underline slides to the chosen tab.
function moveInk() {
  const ink = $("tabs").querySelector(".ink"), sel = $("tabs").querySelector('.tab[aria-selected="true"]');
  if (!ink || !sel) return;
  ink.style.left = sel.offsetLeft + 8 + "px";
  ink.style.width = sel.offsetWidth - 16 + "px";
}
addEventListener("resize", moveInk);
// When the tabs don't fit (narrow window), the mouse wheel scrolls them sideways; touch and trackpads already can.
$("tabs").addEventListener("wheel", e => {
  const t = $("tabs");
  if (t.scrollWidth <= t.clientWidth || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
  t.scrollLeft += e.deltaY;
  e.preventDefault();
}, { passive: false });
$("tabs").addEventListener("click", e => {
  const more = e.target.closest(".tab.more");
  if (more) { more.setAttribute("aria-expanded", String(more.getAttribute("aria-expanded") !== "true")); return; }
  const t = e.target.closest("[data-tab]");
  if (!t || t.dataset.tab === tab) return;
  tab = t.dataset.tab;
  drawTabs();
  $("f").requestSubmit();
});
document.addEventListener("click", e => {
  if (!e.target.closest(".drop")) for (const b of document.querySelectorAll(".tab.more")) b.setAttribute("aria-expanded", "false");
});

/* ---------- Tools: a row that slides open under the tabs */
$("tools-btn").onclick = () => {
  const open = $("tools-btn").getAttribute("aria-expanded") !== "true";
  $("tools-btn").setAttribute("aria-expanded", String(open));
  $("toolrow").classList.toggle("open", open);
};

// Theme: System follows the device's light or dark setting; Light and Dark stay, remembered in this browser.
const THEME_KEY = "zimantic.theme";
function setTheme(t) {
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  else delete document.documentElement.dataset.theme;
  try { if (t === "system") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, t); } catch (e) {}
  for (const b of document.querySelectorAll("[data-theme-set]")) b.setAttribute("aria-pressed", String(b.dataset.themeSet === t));
}
setTheme(document.documentElement.dataset.theme || "system");
$("toolinner").addEventListener("click", e => { const b = e.target.closest("[data-theme-set]"); if (b) setTheme(b.dataset.themeSet); });

// The search lives in the address bar (/?q=asthma&zim=...&kind=...), so Back, bookmarks and shared links work.
function searchParams(q) {
  const params = new URLSearchParams({q});
  const on = onNames();
  if (on.length < names().length)  // all on: send no zim, which searches everything
    for (const name of on) params.append("zim", name);  // ?zim=a&zim=b
  if (tab !== "all") params.set("kind", tab);
  if (lang) params.set("lang", lang);
  return params;
}

$("f").onsubmit = e => {
  e.preventDefault();
  const q = $("q").value.trim();
  if (!q) return;
  const params = searchParams(q);
  if (location.search !== "?" + params) history.pushState(null, "", "?" + params);
  search(q);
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
  tab = url.get("kind") || "all";
  lang = url.get("lang") || "";
  $("q").value = q; hasText();
  search(q);
}
addEventListener("popstate", fromAddress);
fromAddress();

/* ---------- Results come 20 at a time; "More results" adds 20 more, up to 100 (the most the server gives).
   The button goes away when fewer come back than asked for: nothing more matched. */
const PAGE = 20, MAX_RESULTS = 100;
let shown = null;  // the search on screen: {q, params, keys of the results shown, results asked for so far}
const resultKey = x => x.zim + "\n" + x.path;
function drawMore(full) {
  $("more").hidden = !(shown && full && shown.asked < MAX_RESULTS);
  $("more").disabled = false;
  $("more").textContent = "More results";
}
$("more").onclick = async () => {
  // Asks for the top 40 (then 60...) again rather than results 21-40: a deeper ranking can move a result up
  // into the first 20, and asking only for 21-40 would skip it. Results already on screen are left out.
  const s = shown, limit = Math.min(s.asked + PAGE, MAX_RESULTS);
  const params = new URLSearchParams(s.params);
  params.set("limit", limit);
  $("more").disabled = true; $("more").textContent = "Loading…";
  const r = await fetch("/api/search?" + params).catch(() => ({ ok: false }));
  if (s !== shown) return;  // a new search started meanwhile
  if (!r.ok) { $("more").disabled = false; $("more").textContent = "More results (failed, try again)"; return; }
  const results = await r.json();
  const fresh = results.filter(x => !s.keys.has(resultKey(x)));
  for (const x of fresh) s.keys.add(resultKey(x));
  $("results").insertAdjacentHTML("beforeend", fresh.map((x, k) => resultHTML(x, k, s.q)).join(""));
  s.asked = limit;
  $("status").textContent = $("status").textContent.replace(/^\d+ results/, `${s.keys.size} results`);
  drawMore(results.length === limit);
};

async function search(q) {
  document.body.classList.remove("home");  // the start page becomes the results page
  document.title = `${q} - zimantic`;
  await libraryReady;
  drawLanguages();
  drawTabs();
  const searched = searchedNames(), on = searched.length, all = names().length;
  if (all && !onNames().length) {
    $("status").textContent = "All libraries are off. Turn some on with the Libraries button (top right).";
    $("results").innerHTML = "";
    return;
  }
  const params = new URLSearchParams({q});
  if (on < all) for (const name of searched) params.append("zim", name);
  shown = null; drawMore(false);
  const first = new URLSearchParams(params); first.set("limit", PAGE);
  $("results").classList.add("loading");  // dim the old results until the new ones arrive
  const started = performance.now();

  const r = await fetch("/api/search?" + first).catch(() => ({ ok: false }));

  $("results").classList.remove("loading");
  if (!r.ok) { $("status").textContent = "Search failed. Is the server still running?"; return; }
  const results = await r.json();

  const seconds = ((performance.now() - started) / 1000).toFixed(2);
  const from = on < all ? ` from ${on} of ${all} libraries` : "";
  $("status").textContent = results.length ? `${results.length} results${from} (${seconds} seconds)` : `No results for “${q}”${from}.`;
  $("results").innerHTML = withVideoRow(results, q);
  shown = { q, params, keys: new Set(results.map(resultKey)), asked: PAGE };
  drawMore(results.length === PAGE);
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
