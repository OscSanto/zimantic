const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const boxes = () => [...$("zims").querySelectorAll("input")];

// Summary line of the collapsed picker. None ticked searches everything, like all ticked.
function updateSummary() {
  const all = boxes().length, on = boxes().filter(b => b.checked).length;
  $("summary").textContent = on === all || on === 0 ? `Collections: All (${all})` : `Collections: ${on} of ${all}`;
}

// Collection picker: one checkbox per ZIM, all ticked.
fetch("/api/zims").then(r => r.json()).then(zims => {
  if (zims.length < 2) return;  // one collection: nothing to choose
  $("zims").innerHTML = zims.map(z =>
    `<label><input type="checkbox" value="${esc(z)}" checked> ${esc(z)}</label>`).join("");
  $("picker").hidden = false;
  updateSummary();
});

$("zims").onchange = updateSummary;

/* ---------- Search box: the clear button shows only when there is text */
const hasText = () => $("f").classList.toggle("has-text", $("q").value.length > 0);
$("q").addEventListener("input", hasText);
$("clear").onclick = () => { $("q").value = ""; hasText(); $("q").focus(); };

$("f").onsubmit = async e => {
  e.preventDefault();

  const q = $("q").value.trim();
  if (!q) return;
  document.body.classList.remove("home");  // the start page becomes the results page

  $("status").textContent = "Searching…";

  const params = new URLSearchParams({q});
  const ticked = boxes().filter(b => b.checked);
  if (ticked.length < boxes().length)  // all ticked (or none): send no zim, which searches everything
    for (const box of ticked) params.append("zim", box.value);  // ?zim=a&zim=b
  const r = await fetch("/api/search?" + params);

  if (!r.ok) { $("status").textContent = "Search failed"; return; }
  const results = await r.json();

  $("status").textContent = results.length ? "" : "No results.";
  $("results").innerHTML = results.map(x =>
    `<div class="r"><a href="${esc(x.url)}">${esc(x.title)}</a> <small>${esc(x.zim)}</small><p>${esc(x.lead)}</p></div>`).join("");
};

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
