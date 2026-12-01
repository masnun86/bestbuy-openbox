"""Builds the deals website: one self-contained index.html plus deals.json.

The HTML is rendered here on the server, so the page works even with
JavaScript turned off. A small inline script adds filtering, sorting and
search on top.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

BOX_ICON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M21 8l-9-5-9 5 9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/><path d="M12 13v8"/></svg>'
)

FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='8' fill='%234f46e5'/%3E"
    "%3Cpath d='M9 12l7-4 7 4-7 4-7-4zm0 0v8l7 4 7-4v-8' fill='none' stroke='white' stroke-width='2' "
    "stroke-linejoin='round'/%3E%3C/svg%3E"
)


def _e(value: Any) -> str:
    return escape(str(value), quote=True)


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _num_attr(value: Any) -> str:
    return "" if value is None else f"{float(value):g}"


def _https(value: Any) -> str:
    url = str(value or "")
    return url if url.startswith("https://") else ""


def render_card(deal: dict, watch_index: dict[str, int]) -> str:
    url = _https(deal.get("url"))
    image = _https(deal.get("image"))
    price = float(deal["price"])
    new_price = deal.get("new_price")
    pct = deal.get("percent_off")
    savings = deal.get("savings")
    hit = bool(deal.get("at_your_price"))
    link = f'href="{_e(url)}" target="_blank" rel="noopener noreferrer"' if url else ""
    search_text = " ".join(str(deal.get(k) or "") for k in ("title", "watch", "condition_label", "sku")).lower()

    badges = ""
    if pct is not None and pct >= 1:
        badges += f'<span class="badge off">{pct:.0f}% off</span>'
    if deal.get("new"):
        badges += '<span class="badge new">New</span>'
    img = (
        f'<img src="{_e(image)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" '
        'onerror="this.remove()">'
        if image
        else ""
    )

    price_line = f"<strong>{_money(price)}</strong>"
    if new_price and new_price > price:
        price_line += f' <s aria-label="new price">{_money(new_price)}</s>'

    meta = []
    if savings is not None and savings >= 1:
        meta.append(f"Save ${savings:,.0f}" if savings >= 100 else f"Save {_money(savings)}")
    meta.append(_e(deal.get("condition_label") or "Open-Box"))
    rating_line = ""
    if deal.get("rating"):
        reviews = int(deal.get("reviews") or 0)
        rating_line = (
            f'<p class="meta" aria-label="Rated {deal["rating"]:.1f} out of 5 from {reviews} reviews">'
            f'<span class="star">★</span> {deal["rating"]:.1f} <span class="dim">({reviews:,})</span></p>'
        )

    target = _e(deal.get("target") or "any price")
    target_line = (
        f'<p class="target ok">✓ At your price · <span class="nw">{target}</span></p>'
        if hit
        else f'<p class="target">Your target: <span class="nw">{target}</span></p>'
    )

    return f"""<article class="card{' hit' if hit else ''}" data-watch="{watch_index.get(deal.get('watch'), -1)}" \
data-hit="{1 if hit else 0}" data-cond="{_e(deal.get('condition') or '')}" data-price="{_num_attr(price)}" \
data-pct="{_num_attr(pct)}" data-save="{_num_attr(savings)}" data-seen="{_num_attr(deal.get('first_seen'))}" \
data-text="{_e(search_text)}">
<a class="media" {link} tabindex="-1" aria-hidden="true">{img}<span class="ph">{BOX_ICON}</span>{badges}</a>
<div class="body">
<p class="watch">{_e(deal.get('watch') or '')}</p>
<h2 class="title"><a {link}>{_e(deal.get('title') or 'Untitled')}</a></h2>
<p class="price">{price_line}</p>
<p class="meta">{' · '.join(f'<span class="nw">{m}</span>' for m in meta)}</p>
{rating_line}{target_line}
<div class="cta"><a class="btn" {link}>View on Best Buy <span aria-hidden="true">↗</span></a></div>
</div>
</article>"""


def render_page(
    deals: list[dict],
    *,
    zip_code: str,
    watch_names: list[str],
    generated_at: float,
    check_every_minutes: float = 15,
    notice: str | None = None,
    empty_message: str | None = None,
) -> str:
    watch_index = {name: i for i, name in enumerate(watch_names)}
    counts = {name: 0 for name in watch_names}
    for deal in deals:
        counts[deal.get("watch")] = counts.get(deal.get("watch"), 0) + 1
    hits = sum(1 for d in deals if d.get("at_your_price"))
    conditions = sorted({(d.get("condition") or "") for d in deals} - {""})
    stamp = datetime.fromtimestamp(generated_at, timezone.utc)

    # Best deals first: at your price, then biggest % off.
    ordered = sorted(
        deals,
        key=lambda d: (not d.get("at_your_price"), -(d.get("percent_off") if d.get("percent_off") is not None else -1e9), d["price"]),
    )
    cards = "\n".join(render_card(d, watch_index) for d in ordered)

    watch_chips = "".join(
        f'<button type="button" class="chip" data-watch="{i}" aria-pressed="false">{_e(name)} <span>{counts[name]}</span></button>'
        for i, name in enumerate(watch_names)
        if counts.get(name)
    )
    cond_select = ""
    if len(conditions) > 1:
        options = "".join(f'<option value="{_e(c)}">{_e(c.replace("_", " ").title())}</option>' for c in conditions)
        cond_select = f'<select id="cond" aria-label="Condition"><option value="all">Any condition</option>{options}</select>'

    if deals:
        controls = f"""<nav class="controls" aria-label="Filter deals"><div class="wrap">
<div class="row">
<input type="search" id="q" placeholder="Search these deals" aria-label="Search these deals" autocomplete="off">
<select id="sort" aria-label="Sort by">
<option value="best">Best match</option><option value="pct">Biggest % off</option>
<option value="save">Biggest $ savings</option><option value="low">Lowest price</option>
<option value="new">Newest</option></select>
{cond_select}
</div>
<div class="chips" role="group" aria-label="Show">
<button type="button" class="chip ok" data-hit-toggle aria-pressed="false">✓ At your price <span>{hits}</span></button>
<span class="sep" aria-hidden="true"></span>
<button type="button" class="chip" data-watch="all" aria-pressed="true">All <span>{len(deals)}</span></button>
{watch_chips}
</div></div></nav>"""
        body = f"""<p id="count" class="count" aria-live="polite">Showing {len(deals)} of {len(deals)} deals</p>
<div id="grid" class="grid">
{cards}
</div>
<div id="empty" class="empty" hidden>No deals match these filters.</div>"""
    else:
        controls = ""
        body = (
            '<div class="empty big"><p><strong>Nothing on your watchlist is available open-box right now.</strong></p>'
            f"<p>The watcher checks again every {check_every_minutes:g} minutes. This page updates when it does.</p></div>"
            if empty_message is None
            else f'<div class="empty big"><p><strong>{_e(empty_message)}</strong></p></div>'
        )

    watching = ", ".join(
        f"{_e(name)} ({counts[name]})" if counts.get(name) else f"{_e(name)} (none right now)" for name in watch_names
    )
    notice_html = f'<p class="banner info">{_e(notice)}</p>' if notice else ""
    summary = f"{len(deals)} open-box offer{'s' if len(deals) != 1 else ''}"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Open-Box Deals · {_e(zip_code)}</title>
<link rel="icon" href="{FAVICON}">
<style>{CSS}</style>
</head>
<body>
<header class="top"><div class="wrap">
<p class="eyebrow">Best Buy open-box watch · {_e(zip_code)}</p>
<h1>Open-box deals near {_e(zip_code)}</h1>
<p class="sub"><time id="updated" datetime="{stamp.isoformat()}" data-ts="{int(generated_at)}" \
data-every="{check_every_minutes:g}">Updated {stamp:%b %d, %Y %H:%M} UTC</time> · {summary} · \
<strong>{hits} at your price</strong></p>
{notice_html}
<p id="stale" class="banner warn" hidden></p>
</div></header>
{controls}
<main class="wrap">
{body}
</main>
<footer class="wrap foot">
<p><strong>Watching:</strong> {watching}</p>
<p>Prices come from Best Buy's Open Box API and change fast, so confirm on bestbuy.com before you buy. \
Open-box stock is tied to specific stores; the product page shows pickup options near you. Not affiliated with Best Buy.</p>
</footer>
<script>{JS}</script>
</body>
</html>
"""


def write_site(
    directory: Path,
    deals: list[dict],
    *,
    zip_code: str,
    watch_names: list[str],
    generated_at: float,
    check_every_minutes: float = 15,
    notice: str | None = None,
    empty_message: str | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    page = render_page(
        deals,
        zip_code=zip_code,
        watch_names=watch_names,
        generated_at=generated_at,
        check_every_minutes=check_every_minutes,
        notice=notice,
        empty_message=empty_message,
    )
    data = {
        "generated_at": datetime.fromtimestamp(generated_at, timezone.utc).isoformat(),
        "zip_code": zip_code,
        "deals": deals,
    }
    for name, content in (("index.html", page), ("deals.json", json.dumps(data, indent=1))):
        tmp = directory / f".{name}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, directory / name)
    return directory / "index.html"


CSS = """
:root{color-scheme:light dark;
--bg:#f5f6f8;--surface:#fff;--text:#111418;--muted:#5d6673;--line:#e2e5ea;
--chip:#eceef2;--chip-text:#2a3038;--chip-on:#111418;--chip-on-text:#fff;
--accent:#4f46e5;--accent-hover:#4338ca;--accent-text:#fff;
--ok:#11743c;--ok-bg:#e5f5eb;--ok-line:#8fd4aa;--ok-chip:#11743c;
--off:#b42318;--off-bg:#fdecea;--new:#6d28d9;--star:#d97706;
--warn-bg:#fff4e5;--warn-text:#7a4100;--info-bg:#eef2ff;--info-text:#3730a3;
--shadow:0 1px 2px rgb(16 24 40/.05),0 2px 8px rgb(16 24 40/.06)}
@media (prefers-color-scheme:dark){:root{
--bg:#0c0f13;--surface:#151a21;--text:#e9ecf0;--muted:#9aa4b1;--line:#262d37;
--chip:#1d232c;--chip-text:#d5dbe3;--chip-on:#e9ecf0;--chip-on-text:#0c0f13;
--accent:#8b8cff;--accent-hover:#a5a6ff;--accent-text:#0c0f13;
--ok:#5ee08f;--ok-bg:#0f2a1a;--ok-line:#2f7d4f;--ok-chip:#1f9d55;
--off:#b42318;--off-bg:#fdecea;--new:#7c3aed;--star:#fbbf24;
--warn-bg:#3a2a10;--warn-text:#ffd28a;--info-bg:#1e1b4b;--info-text:#c7d2fe;--shadow:none}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:0 16px}
.top{padding:28px 0 14px}
.eyebrow{margin:0 0 4px;font-size:12px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
h1{margin:0;font-size:clamp(24px,5.5vw,34px);line-height:1.15;letter-spacing:-.015em}
.sub{margin:8px 0 0;color:var(--muted)}
.sub strong{color:var(--ok)}
.banner{margin:12px 0 0;padding:10px 12px;border-radius:10px;font-size:14px}
.warn{background:var(--warn-bg);color:var(--warn-text)}
.info{background:var(--info-bg);color:var(--info-text)}
.controls{position:sticky;top:0;z-index:5;padding:10px 0 8px;border-bottom:1px solid var(--line);
background:color-mix(in srgb,var(--bg) 90%,transparent);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px)}
.row{display:flex;gap:8px;flex-wrap:wrap}
.row input{flex:1 1 240px;min-width:0}
.row select{flex:1 1 auto}
@media (min-width:600px){.row select{flex:0 0 auto}}
input,select{font:inherit;font-size:16px;color:inherit;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:8px 12px;min-height:42px}
.chips{display:flex;gap:6px;overflow-x:auto;padding:10px 0 2px;scrollbar-width:none;-webkit-overflow-scrolling:touch}
.chips::-webkit-scrollbar{display:none}
.chip{flex:none;font:inherit;font-size:14px;border:0;border-radius:999px;padding:7px 12px;min-height:36px;background:var(--chip);color:var(--chip-text);cursor:pointer;white-space:nowrap}
.chip span{opacity:.6;margin-left:3px;font-variant-numeric:tabular-nums}
.chip[aria-pressed=true]{background:var(--chip-on);color:var(--chip-on-text)}
.chip.ok[aria-pressed=true]{background:var(--ok-chip);color:#fff}
.sep{flex:none;width:1px;background:var(--line);margin:6px 2px}
.count{margin:14px 0 10px;color:var(--muted);font-size:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
@media (max-width:540px){.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}}
.card{display:flex;flex-direction:column;min-width:0;background:var(--surface);border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:var(--shadow)}
.card.hit{border-color:var(--ok-line);box-shadow:0 0 0 1px var(--ok-line),var(--shadow)}
.card[hidden]{display:none}
.media{position:relative;display:block;aspect-ratio:4/3;background:#fff}
.media img{position:absolute;inset:0;z-index:1;width:100%;height:100%;object-fit:contain;padding:12px;background:#fff}
.ph{position:absolute;inset:0;display:grid;place-items:center;color:#c5cad1}
.ph svg{width:38%;height:38%}
.badge{position:absolute;z-index:2;top:8px;padding:3px 8px;border-radius:999px;font-size:12px;font-weight:700;line-height:1.4}
.badge.off{left:8px;background:var(--off-bg);color:var(--off)}
.badge.new{right:8px;background:var(--new);color:#fff}
.body{display:flex;flex-direction:column;gap:3px;flex:1;padding:12px}
.watch{margin:0;font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.title{margin:0;font-size:14px;font-weight:600;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.title a{color:inherit;text-decoration:none}
.title a:hover{text-decoration:underline}
.price{margin:6px 0 0;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 6px}
.price strong{font-size:21px;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.price s{color:var(--muted);font-size:13px}
.meta{margin:0;font-size:13px;color:var(--muted)}
.star{color:var(--star)}
.nw{white-space:nowrap}
.dim{opacity:.8}
.target{margin:6px 0 0;padding:5px 8px;border-radius:8px;font-size:12.5px;background:var(--chip);color:var(--muted)}
.target.ok{background:var(--ok-bg);color:var(--ok);font-weight:600}
.cta{margin-top:auto;padding-top:10px}
.btn{display:flex;align-items:center;justify-content:center;gap:6px;min-height:42px;padding:8px 10px;border-radius:10px;background:var(--accent);color:var(--accent-text);font-size:14px;font-weight:600;text-decoration:none;text-align:center}
.btn:hover{background:var(--accent-hover)}
.empty{padding:48px 16px;text-align:center;color:var(--muted)}
.empty.big{background:var(--surface);border:1px dashed var(--line);border-radius:14px;margin-top:16px}
.foot{padding-top:32px;padding-bottom:48px;color:var(--muted);font-size:13px}
.foot p{margin:0 0 8px;max-width:72ch}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media (max-width:540px){.controls{position:static;background:none;-webkit-backdrop-filter:none;backdrop-filter:none}
.body{padding:10px}.price strong{font-size:18px}.btn{font-size:13px;padding:8px 6px}.target{font-size:12px}}
"""

JS = """
(function () {
  var loadedAt = Date.now() / 1000;
  var t = document.getElementById('updated');
  var stale = document.getElementById('stale');
  function ago() {
    var ts = +t.dataset.ts, every = +t.dataset.every || 15;
    var mins = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
    var txt = mins < 1 ? 'just now' : mins < 60 ? mins + ' min ago'
      : mins < 1440 ? Math.round(mins / 60) + ' hr ago' : Math.round(mins / 1440) + ' days ago';
    t.textContent = 'Updated ' + txt;
    t.title = new Date(ts * 1000).toLocaleString();
    if (mins > Math.max(90, every * 6)) {
      stale.hidden = false;
      stale.textContent = 'These prices are from ' + txt + '. The watcher may have stopped; check the Actions tab on GitHub.';
    }
  }
  ago();
  setInterval(ago, 60000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && Date.now() / 1000 - loadedAt > 600) location.reload();
  });

  var grid = document.getElementById('grid');
  if (!grid) return;
  var cards = Array.prototype.slice.call(grid.querySelectorAll('.card'));
  var q = document.getElementById('q'), sort = document.getElementById('sort'), cond = document.getElementById('cond');
  var count = document.getElementById('count'), empty = document.getElementById('empty');
  var hitChip = document.querySelector('[data-hit-toggle]');
  var watchChips = Array.prototype.slice.call(document.querySelectorAll('.chip[data-watch]'));
  var st = { watch: 'all', hit: false };
  function n(el, k, d) { var v = parseFloat(el.dataset[k]); return isNaN(v) ? d : v; }
  var by = {
    best: function (a, b) { return (n(b, 'hit', 0) - n(a, 'hit', 0)) || (n(b, 'pct', -1e9) - n(a, 'pct', -1e9)) || (n(a, 'price', 0) - n(b, 'price', 0)); },
    pct: function (a, b) { return n(b, 'pct', -1e9) - n(a, 'pct', -1e9); },
    save: function (a, b) { return n(b, 'save', -1e9) - n(a, 'save', -1e9); },
    low: function (a, b) { return n(a, 'price', 0) - n(b, 'price', 0); },
    'new': function (a, b) { return (n(b, 'seen', 0) - n(a, 'seen', 0)) || by.best(a, b); }
  };
  function remember() {
    try { localStorage.setItem('openbox-view', JSON.stringify({ watch: st.watch, hit: st.hit, sort: sort.value, cond: cond ? cond.value : 'all' })); } catch (e) {}
  }
  function apply() {
    var words = (q.value || '').toLowerCase().split(/\\s+/).filter(Boolean);
    var c = cond ? cond.value : 'all', shown = 0;
    cards.forEach(function (card) {
      var d = card.dataset;
      var ok = (st.watch === 'all' || d.watch === st.watch) && (!st.hit || d.hit === '1') &&
        (c === 'all' || d.cond === c) && words.every(function (w) { return d.text.indexOf(w) !== -1; });
      card.hidden = !ok;
      if (ok) shown++;
    });
    cards.sort(by[sort.value] || by.best).forEach(function (card) { grid.appendChild(card); });
    count.textContent = 'Showing ' + shown + ' of ' + cards.length + (cards.length === 1 ? ' deal' : ' deals');
    empty.hidden = shown !== 0;
    hitChip.setAttribute('aria-pressed', String(st.hit));
    watchChips.forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.watch === st.watch)); });
    remember();
  }
  try {
    var saved = JSON.parse(localStorage.getItem('openbox-view') || 'null');
    if (saved) {
      if (watchChips.some(function (b) { return b.dataset.watch === saved.watch; })) st.watch = saved.watch;
      st.hit = !!saved.hit;
      if (by[saved.sort]) sort.value = saved.sort;
      if (cond && cond.querySelector('option[value="' + saved.cond + '"]')) cond.value = saved.cond;
    }
  } catch (e) {}
  watchChips.forEach(function (b) { b.addEventListener('click', function () { st.watch = b.dataset.watch; apply(); }); });
  hitChip.addEventListener('click', function () { st.hit = !st.hit; apply(); });
  q.addEventListener('input', apply);
  sort.addEventListener('change', apply);
  if (cond) cond.addEventListener('change', apply);
  apply();
})();
"""
