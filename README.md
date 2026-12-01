# Best Buy open-box deal watcher (Philadelphia, 19121)

Watches Best Buy's open-box listings for the things you want and pings your
phone the moment one drops to your price. For example: a PS5 under $300, an
ROG Strix G16 under $1,200, or any OLED TV 40% off. It also builds a **deals
website**, a page of cards for every open-box offer on your watchlist with
links straight to Best Buy.

It uses Best Buy's **official Developer API** (free), not page scraping.
bestbuy.com blocks scrapers, and that breaks BeautifulSoup scripts without
warning. The API returns the same open-box offers as the "Buying Options" tab
on the website.

## What a notification looks like

```
$1,099.99 open-box: ASUS - ROG Strix G16 16" Gaming Laptop - RTX 5070 Ti
Open-Box Excellent: $1,099.99 (45% off $1,999.99 new)
Matched: ASUS ROG Strix G16
SKU 6575000 · 4.7★ (120 reviews)
New units in stock near 19121: Philadelphia Center City (0.9 mi), ...
```

Tapping it opens the product's Buying Options page on bestbuy.com.

## The deals website

Each run also writes a web page (`site/index.html`) listing **every** open-box
offer on your watchlist, not only the ones at your price:

- Each card shows the product photo, open-box price, new price (crossed out),
  % off, savings, condition and rating, plus a **View on Best Buy** button.
- Cards that hit your target are outlined in green and labeled
  "✓ At your price". The rest show your target so you can see how close they are.
- A **New** badge marks listings that showed up in the last 24 hours.
- You can filter by watch, "At your price" and condition; search; and sort by
  best match, % off, $ savings, lowest price or newest.
- It works on phones and follows your light/dark setting. It shows when the
  data was last updated and warns you if the watcher seems to have stopped.

With GitHub Actions, the page is published to your own free GitHub Pages site,
`https://<your-username>.github.io/<repo-name>/`, and refreshes every 15
minutes. A copy of the data is also saved at `deals.json` next to it.

## Setup (all doable from a phone)

### 1. Get a free Best Buy API key
Sign up at <https://developer.bestbuy.com> and activate the key from the email
they send you.

Best Buy **rejects free email addresses** (Gmail, Yahoo, Outlook and so on) and
.edu addresses. It says "Free email and .edu addresses are not allowed at this
time." Sign up with an address at a domain you own (a custom domain is about
$10/year), or with a work email if your employer allows that.

### 2. Get phone alerts with ntfy (free, no account)
Install **ntfy** from the App Store or Play Store. Tap **+** and subscribe to a
topic name nobody would guess, like `philly-openbox-7k2q9x`. Anyone who knows
the name can read your alerts, so keep it random.

(Or use a Discord channel webhook instead of ntfy, or as well.)

### 3. Pick what to watch
Edit the `[[watch]]` entries in `config.toml`. The starter list has a PS5, the
ROG Strix G16, RTX 5070 Ti+ laptops, OLED TVs and OLED monitors. Each entry
says which products to look at (`skus`, `category` or `keywords`) and when to
alert (`max_price` and/or `min_percent_off`). The comments in the file explain
every setting.

### 4. Run it in the cloud for free with GitHub Actions
1. Create a new **public** GitHub repository. Public repos get unlimited free
   Actions minutes and a free Pages site, and your keys stay hidden in secrets
   either way. Your watchlist and the deals page are visible to anyone who
   finds the repo, though. Upload these files and
   keep the folder layout, including `.github/workflows/openbox-watch.yml`.
2. In the repo, go to **Settings → Secrets and variables → Actions → New
   repository secret** and add:
   - `BBY_API_KEY`: your Best Buy key
   - `NTFY_TOPIC`: your ntfy topic name
   - `DISCORD_WEBHOOK_URL`: optional
3. Turn on the website: **Settings → Pages → Build and deployment → Source:
   GitHub Actions**. Free GitHub Pages sites need a public repo.
4. Go to **Actions → Best Buy open-box watch → Run workflow** to test it. When
   it finishes, the run page links to your deals website. After that it runs
   every 15 minutes on its own.

Notes on Actions: GitHub's scheduled runs are often a few minutes late. GitHub
also pauses scheduled workflows in a repo that has had no commits for 60 days.
If you get an email about that, click to re-enable it.

### Or run it on any computer (Python 3.11+)
```bash
pip install -r requirements.txt
export BBY_API_KEY=your_key_here
export NTFY_TOPIC=philly-openbox-7k2q9x
python openbox_watch.py --test-notify   # check that your phone gets a ping
python openbox_watch.py --dry-run       # what matches right now (sends nothing)
python openbox_watch.py --loop --site site  # check every 15 min, keep site/index.html updated
```

## Commands

| Command | What it does |
|---|---|
| `python openbox_watch.py` | Check once, notify about new deals, then exit (for cron or Actions) |
| `--loop` | Keep checking every `check_every_minutes` |
| `--site site` | Also write the deals website to the `site` folder (works with any of the above) |
| `--dry-run` | Print every current match without notifying or saving |
| `--stores` | List Best Buy stores within `radius_miles` of 19121 |
| `--find-sku "rog strix g16"` | Search products to get SKUs for a watch |
| `--find-category "oled"` | Look up category IDs (e.g. TVs = `abcat0101000`) |
| `--test-notify` | Send a test push to your phone |

## How it works
- **Keyword watches** search Best Buy's catalog once every 12 hours to find
  matching SKUs, then check those SKUs for open-box offers on every run.
- **Category watches** read every open-box offer in that category, 100 per API
  call, and filter by your keywords.
- **No repeat alerts**: you're told once per offer. You get another alert if
  the price drops further, or if the offer disappears for a day and then comes
  back. That history lives in `state.json`.
- **Within API limits**: calls are spaced out. A typical run makes 5–25 calls,
  far under the free daily limit.

## Limits to know about
- Best Buy says the Open Box API covers **ship-from-store-eligible** open-box
  items. Online orders ship from the store closest to you, or you can pick a
  nearby store on the product page.
- The API doesn't say **which store holds a given open-box unit**. The "new
  units in stock near 19121" line refers to new stock of that model at local
  stores. To find the actual open-box unit, tap the alert and check Buying
  Options with your store set.
- Some items sold only in stores, and certain conditions, may appear on the
  website but not in the API.
- Best Buy's docs list the conditions as `excellent` and `certified`. The script
  accepts any condition the API returns, so `conditions = ["excellent"]` works
  as a filter.

## Tests
```bash
pip install pytest
python -m pytest -q
```
