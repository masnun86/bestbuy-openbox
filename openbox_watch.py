#!/usr/bin/env python3
"""Best Buy open-box deal watcher.

Checks Best Buy's official Open Box API for the products on your watchlist and
sends a push notification (ntfy and/or Discord) when an open-box offer hits
your price. Defaults to Philadelphia (ZIP 19121), but any ZIP works.

    export BBY_API_KEY=...             # free key from developer.bestbuy.com
    python openbox_watch.py --dry-run  # show what matches right now
    python openbox_watch.py            # check once and notify (cron / GitHub Actions)
    python openbox_watch.py --loop     # keep checking every N minutes

See README.md for setup, including running it for free on GitHub Actions.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import random
import re
import sys
import time
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

import requests

import deal_site

log = logging.getLogger("openbox")

DEFAULT_API_ROOT = "https://api.bestbuy.com"
SKU_BATCH = 100  # the Open Box "list of SKUs" endpoint takes at most 100 SKUs
PAGE_SIZE = 100  # max page size on Best Buy's APIs
REQUEST_GAP = 0.35  # seconds between calls; Best Buy allows a few calls per second
MAX_ATTEMPTS = 4
REALERT_AFTER = 24 * 3600  # an offer that vanished this long and came back counts as new
FORGET_AFTER = 14 * 86400  # drop alert history for offers not seen in this long
KEYWORD_CACHE_TTL = 12 * 3600  # how long keyword -> SKU lookups are reused
KEYWORD_SEARCH_PAGES = 3  # up to 300 products per keyword watch


NO_KEY_MESSAGE = (
    "No Best Buy API key. Get a free one at developer.bestbuy.com, then set the "
    "BBY_API_KEY environment variable (or api_key in config.toml)."
)


class ConfigError(Exception):
    """Problem with config.toml."""


class ApiError(Exception):
    """Best Buy API call failed."""


# --------------------------------------------------------------------------- helpers

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize(text: str) -> str:
    """Lowercase, collapse punctuation to spaces, pad with spaces for whole-word matching."""
    return " " + _NON_ALNUM.sub(" ", text.lower()).strip() + " "


def has_phrase(normalized_haystack: str, phrase: str) -> bool:
    needle = normalize(phrase)
    return needle.strip() != "" and needle in normalized_haystack


def to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # reject NaN


def https_url(value: Any) -> str:
    """Return value as an https URL ('' for anything else, e.g. javascript: links)."""
    url = str(value or "").strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url if url.startswith("https://") else ""


def product_page(sku: str) -> str:
    return f"https://www.bestbuy.com/site/{sku}.p?skuId={sku}#tab=buyingOptions"


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- offers


@dataclass(frozen=True)
class Offer:
    sku: str
    title: str
    condition: str
    price: float
    new_price: float | None
    new_regular: float | None
    open_box_regular: float | None
    url: str
    rating: float | None = None
    reviews: int | None = None
    image: str | None = None

    @property
    def key(self) -> str:
        return f"{self.sku}:{self.condition}"

    @property
    def reference_price(self) -> float | None:
        """What the product costs new today (falls back to regular prices)."""
        for price in (self.new_price, self.new_regular, self.open_box_regular):
            if price and price > 0:
                return price
        return None

    @property
    def percent_off(self) -> float | None:
        reference = self.reference_price
        if reference is None:
            return None
        return round((1 - self.price / reference) * 100, 1)

    @property
    def condition_label(self) -> str:
        return "Open-Box " + self.condition.replace("_", " ").title()


def parse_open_box(payload: Any) -> list[Offer]:
    """Flatten an Open Box API response into one Offer per (SKU, condition)."""
    offers: list[Offer] = []
    if not isinstance(payload, dict):
        return offers
    for item in payload.get("results") or []:
        sku = str(item.get("sku") or "").strip()
        if not sku:
            continue
        title = html.unescape(str((item.get("names") or {}).get("title") or f"SKU {sku}"))
        new_prices = item.get("prices") or {}
        url = https_url((item.get("links") or {}).get("web")) or product_page(sku)
        image = https_url((item.get("images") or {}).get("standard")) or None
        reviews = item.get("customerReviews") or {}
        review_count = to_float(reviews.get("count"))
        for raw in item.get("offers") or []:
            offer_prices = raw.get("prices") or {}
            price = to_float(offer_prices.get("current"))
            if price is None or price <= 0:
                continue
            offers.append(
                Offer(
                    sku=sku,
                    title=title,
                    condition=str(raw.get("condition") or "unknown").strip().lower(),
                    price=price,
                    new_price=to_float(new_prices.get("current")),
                    new_regular=to_float(new_prices.get("regular")),
                    open_box_regular=to_float(offer_prices.get("regular")),
                    url=url,
                    rating=to_float(reviews.get("averageScore")),
                    reviews=int(review_count) if review_count is not None else None,
                    image=image,
                )
            )
    return offers


# --------------------------------------------------------------------------- config


@dataclass
class Rule:
    name: str
    skus: list[str] = field(default_factory=list)
    category: str | None = None
    keywords: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    max_price: float | None = None
    min_percent_off: float | None = None
    conditions: list[str] = field(default_factory=list)

    def title_matches(self, title: str) -> bool:
        normalized = normalize(title)
        for keyword in self.keywords:
            if not any(has_phrase(normalized, alt) for alt in keyword.split("|")):
                return False
        return not any(has_phrase(normalized, word) for word in self.exclude)

    def watches(self, offer: Offer) -> bool:
        """Is this the kind of product this watch is about (ignoring price)?"""
        if self.conditions and offer.condition not in self.conditions:
            return False
        return self.title_matches(offer.title)

    def price_ok(self, offer: Offer) -> bool:
        if self.max_price is not None and offer.price > self.max_price:
            return False
        if self.min_percent_off is not None:
            pct = offer.percent_off
            if pct is None or pct < self.min_percent_off:
                return False
        return True

    def matches(self, offer: Offer) -> bool:
        return self.watches(offer) and self.price_ok(offer)

    def target_text(self) -> str:
        parts = []
        if self.max_price is not None:
            parts.append(f"≤ ${self.max_price:,.0f}" if self.max_price.is_integer() else f"≤ ${self.max_price:,.2f}")
        if self.min_percent_off is not None:
            parts.append(f"≥ {self.min_percent_off:g}% off")
        return " and ".join(parts) or "any price"

    def search_words(self) -> list[str]:
        """Words for Best Buy's keyword search. Either/or keywords ('a|b') can't be searched."""
        words: list[str] = []
        for keyword in self.keywords:
            if "|" not in keyword:
                words += normalize(keyword).split()
        return list(dict.fromkeys(words))

    def cache_key(self) -> str:
        blob = json.dumps([self.keywords, self.exclude], sort_keys=True)
        return hashlib.sha1(blob.encode()).hexdigest()[:12]


@dataclass
class Config:
    api_key: str = ""
    zip_code: str = "19121"
    radius_miles: float = 25.0
    check_every_minutes: float = 15.0
    local_stock_check: bool = True
    max_category_pages: int = 10
    ntfy_topic: str = ""
    ntfy_server: str = "https://ntfy.sh"
    discord_webhook: str = ""
    max_alerts_per_run: int = 10
    rules: list[Rule] = field(default_factory=list)


RULE_KEYS = {"name", "skus", "category", "keywords", "exclude", "max_price", "min_percent_off", "conditions"}


def _str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where} should be a list like [\"a\", \"b\"]")
    return [str(v).strip() for v in value if str(v).strip()]


def _opt_number(raw: dict, key: str, where: str, lo: float, hi: float) -> float | None:
    if raw.get(key) is None:
        return None
    number = to_float(raw[key])
    if number is None or not lo <= number <= hi:
        raise ConfigError(f"{where}: {key} should be a number between {lo:g} and {hi:g}")
    return number


def parse_rule(index: int, raw: Any) -> Rule:
    if not isinstance(raw, dict):
        raise ConfigError(f"[[watch]] #{index} is not a table")
    name = str(raw.get("name") or f"watch #{index}").strip()
    where = f"[[watch]] \"{name}\""
    unknown = sorted(set(raw) - RULE_KEYS)
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(unknown)}")

    skus = _str_list(raw.get("skus"), f"{where} skus")
    for sku in skus:
        if not sku.isdigit():
            raise ConfigError(f"{where}: SKU {sku!r} should be digits only, like 6565837")

    category = str(raw.get("category") or "").strip() or None
    if category and not re.fullmatch(r"[A-Za-z0-9]+", category):
        raise ConfigError(f"{where}: category {category!r} should look like abcat0101000")

    keywords = _str_list(raw.get("keywords"), f"{where} keywords")
    exclude = _str_list(raw.get("exclude"), f"{where} exclude")
    for word in keywords + exclude:
        if all(not normalize(alt).strip() for alt in word.split("|")):
            raise ConfigError(f"{where}: keyword {word!r} has no letters or numbers")

    rule = Rule(
        name=name,
        skus=skus,
        category=category,
        keywords=keywords,
        exclude=exclude,
        max_price=_opt_number(raw, "max_price", where, 0, 1_000_000),
        min_percent_off=_opt_number(raw, "min_percent_off", where, 0, 100),
        conditions=[c.lower() for c in _str_list(raw.get("conditions"), f"{where} conditions")],
    )
    if not skus and not category and not rule.search_words():
        raise ConfigError(
            f"{where}: needs skus, a category, or at least one plain keyword "
            "(either/or keywords like \"a|b\" can't be used to search)"
        )
    if rule.max_price is None and rule.min_percent_off is None:
        log.warning("%s has no max_price or min_percent_off, so it alerts on every open-box offer it finds", where)
    return rule


def load_config(path: Path, *, require_key: bool = True, allow_missing: bool = False) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not allow_missing:
            raise ConfigError(f"Config file not found: {path}") from None
        raw = {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None

    notify = raw.get("notify") or {}
    cfg = Config(
        api_key=(os.environ.get("BBY_API_KEY") or str(raw.get("api_key") or "")).strip(),
        zip_code=str(raw.get("zip_code", "19121")).strip(),
        radius_miles=to_float(raw.get("radius_miles", 25)) or 25.0,
        check_every_minutes=to_float(raw.get("check_every_minutes", 15)) or 15.0,
        local_stock_check=bool(raw.get("local_stock_check", True)),
        max_category_pages=int(to_float(raw.get("max_category_pages", 10)) or 10),
        ntfy_topic=(os.environ.get("NTFY_TOPIC") or str(notify.get("ntfy_topic") or "")).strip(),
        ntfy_server=str(notify.get("ntfy_server") or "https://ntfy.sh").strip().rstrip("/"),
        discord_webhook=(os.environ.get("DISCORD_WEBHOOK_URL") or str(notify.get("discord_webhook") or "")).strip(),
        max_alerts_per_run=int(to_float(notify.get("max_alerts_per_run", 10)) or 10),
        rules=[parse_rule(i, w) for i, w in enumerate(raw.get("watch") or [], 1)],
    )
    if not re.fullmatch(r"\d{5}", cfg.zip_code):
        raise ConfigError(f"zip_code should be 5 digits in quotes, like \"19121\" (got {cfg.zip_code!r})")
    if cfg.ntfy_topic and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cfg.ntfy_topic):
        raise ConfigError("ntfy_topic may only use letters, numbers, - and _")
    if require_key and not cfg.api_key:
        raise ConfigError(NO_KEY_MESSAGE)
    return cfg


# --------------------------------------------------------------------------- Best Buy API


class BestBuyAPI:
    def __init__(
        self,
        api_key: str,
        *,
        session: requests.Session | None = None,
        root: str | None = None,
        gap: float = REQUEST_GAP,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = "openbox-watch/1.0"
        self.root = (root or os.environ.get("BBY_API_ROOT") or DEFAULT_API_ROOT).rstrip("/")
        self.gap = gap
        self.sleep = sleep
        self.calls = 0
        self._last_call = 0.0

    def _scrub(self, text: str) -> str:
        """Never let the API key reach logs (GitHub Actions logs can be public)."""
        return text.replace(self.api_key, "***") if self.api_key else text

    def get(self, path: str, params: dict | None = None) -> Any:
        url = self.root + quote(path, safe="/()=&,*")
        query = {**(params or {}), "apiKey": self.api_key}
        problem = "no attempts made"
        for attempt in range(MAX_ATTEMPTS):
            if attempt:
                self.sleep(min(30, 2**attempt) + random.random())
            wait = self._last_call + self.gap - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self._last_call = time.monotonic()
            self.calls += 1
            try:
                resp = self.session.get(url, params=query, timeout=30)
            except requests.RequestException as exc:
                problem = self._scrub(f"network error: {exc}")
                continue
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    problem = "response was not JSON"
                    continue
            body = self._scrub(resp.text[:300]).strip()
            problem = f"HTTP {resp.status_code}: {body}"
            if resp.status_code == 429 or resp.status_code >= 500:
                continue
            if resp.status_code == 403 and re.search(r"quota|limit|too many", body, re.I):
                continue  # per-second limit; back off and retry
            if resp.status_code == 403:
                raise ApiError(
                    "Best Buy rejected the API key (HTTP 403). Check that BBY_API_KEY is right and "
                    f"that you activated it from the email Best Buy sent. Details: {body}"
                )
            raise ApiError(f"{self._scrub(path)} -> {problem}")
        raise ApiError(f"{self._scrub(path)} failed after {MAX_ATTEMPTS} attempts ({problem})")

    def open_box_for_skus(self, skus: Iterable[str]) -> list[Offer]:
        unique = list(dict.fromkeys(skus))
        offers: list[Offer] = []
        for i in range(0, len(unique), SKU_BATCH):
            chunk = ",".join(unique[i : i + SKU_BATCH])
            offers += parse_open_box(self.get(f"/beta/products/openBox(sku in({chunk}))"))
        return offers

    def open_box_for_category(self, category: str, max_pages: int) -> list[Offer]:
        offers: list[Offer] = []
        page = 1
        while True:
            data = self.get(f"/beta/products/openBox(categoryId={category})", {"pageSize": PAGE_SIZE, "page": page})
            offers += parse_open_box(data)
            got = len(data.get("results") or []) if isinstance(data, dict) else 0
            page_info = ((data.get("metadata") or {}).get("page") or {}) if isinstance(data, dict) else {}
            total_pages = int(to_float(page_info.get("total")) or 0)
            if got == 0 or (total_pages and page >= total_pages) or (not total_pages and got < PAGE_SIZE):
                break
            if page >= max_pages:
                log.warning(
                    "Category %s has more open-box offers than the first %d pages; raise max_category_pages to see them all",
                    category,
                    max_pages,
                )
                break
            page += 1
        return offers

    def search_products(self, words: list[str], max_pages: int = KEYWORD_SEARCH_PAGES) -> list[dict]:
        query = "&".join(f"search={w}" for w in words)
        products: list[dict] = []
        for page in range(1, max_pages + 1):
            data = self.get(
                f"/v1/products({query})",
                {"format": "json", "show": "sku,name,salePrice", "pageSize": PAGE_SIZE, "page": page},
            )
            for item in data.get("products") or []:
                products.append(
                    {
                        "sku": str(item.get("sku") or ""),
                        "name": html.unescape(str(item.get("name") or "")),
                        "price": to_float(item.get("salePrice")),
                    }
                )
            if page >= int(to_float(data.get("totalPages")) or 1):
                break
        return products

    def stores_near(self, zip_code: str, radius_miles: float) -> list[dict]:
        data = self.get(f"/v1/stores(area({zip_code},{int(round(radius_miles))}))", {"format": "json", "pageSize": PAGE_SIZE})
        return data.get("stores") or []

    def stock_near(self, sku: str, zip_code: str) -> list[dict]:
        data = self.get(f"/v1/products/{sku}/stores.json", {"postalCode": zip_code})
        return data.get("stores") or []

    def find_categories(self, term: str) -> list[dict]:
        cleaned = " ".join(re.sub(r"[^A-Za-z0-9 ]+", " ", term).split())
        if not cleaned:
            return []
        for pattern in (f"*{cleaned}*", f"{cleaned}*"):
            try:
                data = self.get(f"/v1/categories(name={pattern})", {"format": "json", "show": "id,name", "pageSize": PAGE_SIZE})
            except ApiError as exc:
                log.debug("category search %r failed: %s", pattern, exc)
                continue
            if data.get("categories"):
                return data["categories"]
        return []


# --------------------------------------------------------------------------- notifications


class Notifier:
    def __init__(self, cfg: Config, session: requests.Session | None = None):
        self.cfg = cfg
        self.session = session or requests.Session()

    @property
    def channels(self) -> list[str]:
        names = []
        if self.cfg.ntfy_topic:
            names.append("ntfy")
        if self.cfg.discord_webhook:
            names.append("discord")
        return names

    def send(self, title: str, message: str, url: str | None = None, priority: int = 4) -> list[str]:
        """Send to every configured channel; returns the channels that failed."""
        failed = []
        if self.cfg.ntfy_topic:
            body = {"topic": self.cfg.ntfy_topic, "title": title, "message": message, "priority": priority, "tags": ["shopping_cart"]}
            if url:
                body["click"] = url
            if not self._post(self.cfg.ntfy_server + "/", body, "ntfy"):
                failed.append("ntfy")
        if self.cfg.discord_webhook:
            content = shorten(f"**{title}**\n{message}" + (f"\n{url}" if url else ""), 1990)
            if not self._post(self.cfg.discord_webhook, {"content": content}, "discord"):
                failed.append("discord")
        return failed

    def _post(self, url: str, body: dict, channel: str) -> bool:
        try:
            resp = self.session.post(url, json=body, timeout=15)
        except requests.RequestException as exc:
            log.error("%s notification failed: %s", channel, exc)
            return False
        if not resp.ok:
            log.error("%s notification failed: HTTP %s %s", channel, resp.status_code, resp.text[:200])
        return resp.ok


# --------------------------------------------------------------------------- watcher


@dataclass
class Match:
    rule: Rule
    offer: Offer
    hit: bool = True  # passes the watch's price test
    is_new: bool = False  # should trigger an alert this run
    first_seen: float = 0.0
    fresh: bool = False  # appeared within the last day (shown as "New" on the site)


@dataclass
class RunResult:
    scanned: int
    matches: list[Match]  # watched offers at your price
    alerted: list[Match]
    api_calls: int
    watched: list[Match] = field(default_factory=list)  # every watched offer, any price
    generated_at: float = 0.0


def load_state(path: Path) -> dict:
    fresh: dict = {"alerts": {}, "keyword_skus": {}, "offers": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable state file %s: %s", path, exc)
        return fresh
    if not isinstance(data, dict):
        return fresh
    for key in fresh:
        data.setdefault(key, {})
    return data


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def should_alert(previous: dict | None, offer: Offer, now: float) -> bool:
    if not previous:
        return True
    if offer.price < float(previous.get("price", 0)) - 0.005:
        return True  # dropped further since the last alert
    return now - float(previous.get("last_seen", 0)) > REALERT_AFTER


def resolve_keyword_skus(api: BestBuyAPI, rule: Rule, state: dict, now: float) -> list[str]:
    cache = state.setdefault("keyword_skus", {})
    entry = cache.get(rule.cache_key())
    if entry and now - float(entry.get("at", 0)) < KEYWORD_CACHE_TTL:
        return list(entry.get("skus") or [])
    products = api.search_products(rule.search_words())
    skus = list(dict.fromkeys(p["sku"] for p in products if p["sku"].isdigit() and rule.title_matches(p["name"])))
    if not skus:
        log.warning("[%s] Best Buy's product search found nothing matching %s", rule.name, rule.keywords)
    cache[rule.cache_key()] = {"at": now, "rule": rule.name, "skus": skus}
    return skus


def find_matches(api: BestBuyAPI, cfg: Config, state: dict, now: float) -> tuple[list[Match], int]:
    rule_skus: list[list[str]] = []
    for rule in cfg.rules:
        if rule.skus or rule.category:
            rule_skus.append(list(rule.skus))
        else:
            rule_skus.append(resolve_keyword_skus(api, rule, state, now))

    by_sku: dict[str, list[Offer]] = defaultdict(list)
    for offer in api.open_box_for_skus(s for skus in rule_skus for s in skus):
        by_sku[offer.sku].append(offer)

    by_category: dict[str, list[Offer]] = {}
    for rule in cfg.rules:
        if rule.category and rule.category not in by_category:
            offers = api.open_box_for_category(rule.category, cfg.max_category_pages)
            if not offers:
                log.warning(
                    "No open-box offers in category %s right now. If that's unexpected, check the ID with --find-category",
                    rule.category,
                )
            by_category[rule.category] = offers

    every_offer = [o for offers in by_sku.values() for o in offers] + [o for offers in by_category.values() for o in offers]
    scanned = len({o.key for o in every_offer})

    # Each offer is listed once: under the first watch whose price test it passes,
    # otherwise under the first watch it belongs to.
    watched: dict[str, Match] = {}
    for rule, skus in zip(cfg.rules, rule_skus):
        pool = list(by_category.get(rule.category, [])) if rule.category else []
        for sku in skus:
            pool += by_sku.get(sku, [])
        for offer in pool:
            if not rule.watches(offer):
                continue
            hit = rule.price_ok(offer)
            current = watched.get(offer.key)
            if current is None or (hit and not current.hit):
                watched[offer.key] = Match(rule, offer, hit=hit)
    return list(watched.values()), scanned


def local_stock_line(api: BestBuyAPI, cfg: Config, sku: str) -> str | None:
    try:
        stores = api.stock_near(sku, cfg.zip_code)
    except ApiError as exc:
        log.debug("stock lookup for %s failed: %s", sku, exc)
        return None
    nearby = [s for s in stores if (to_float(s.get("distance")) or 1e9) <= cfg.radius_miles]
    if not nearby:
        return None
    names = [f"{s.get('name') or s.get('storeID')} ({to_float(s.get('distance')):.1f} mi)" for s in nearby[:3]]
    more = f" +{len(nearby) - 3} more" if len(nearby) > 3 else ""
    return f"New units in stock near {cfg.zip_code}: {', '.join(names)}{more}"


def format_alert(offer: Offer, rule: Rule, stock_line: str | None = None) -> tuple[str, str]:
    title = f"${offer.price:,.2f} open-box: {shorten(offer.title, 90)}"
    headline = f"{offer.condition_label}: ${offer.price:,.2f}"
    if offer.percent_off is not None and offer.reference_price:
        headline += f" ({offer.percent_off:.0f}% off ${offer.reference_price:,.2f} new)"
    lines = [headline, f"Matched: {rule.name}", f"SKU {offer.sku}"]
    if offer.rating:
        lines[-1] += f" · {offer.rating:.1f}★ ({offer.reviews or 0} reviews)"
    if stock_line:
        lines.append(stock_line)
    return title, "\n".join(lines)


def _deal_order(match: Match) -> tuple:
    pct = match.offer.percent_off
    return (-(pct if pct is not None else -1), match.offer.price)


def run_once(
    cfg: Config,
    api: BestBuyAPI,
    notifier: Notifier,
    state_path: Path,
    *,
    dry_run: bool = False,
    now: float | None = None,
) -> RunResult:
    now = time.time() if now is None else now
    calls_before = api.calls
    state = load_state(state_path)
    alerts: dict = state["alerts"]
    history = state["offers"]
    history_start = float(state.setdefault("history_start", now))

    watched, scanned = find_matches(api, cfg, state, now)
    for match in watched:
        entry = history.setdefault(match.offer.key, {"first_seen": now})
        if now - float(entry.get("last_seen", now)) > REALERT_AFTER:
            entry["first_seen"] = now  # it was gone a while; treat as a new listing
        entry["last_seen"] = now
        match.first_seen = float(entry["first_seen"])
        # Nothing is "new" on the very first run, since there's no history yet.
        match.fresh = match.first_seen > history_start and now - match.first_seen < 86400
    for key in [k for k, v in history.items() if now - float(v.get("last_seen", 0)) > 3 * 86400]:
        del history[key]

    matches = [m for m in watched if m.hit]
    for match in matches:
        match.is_new = should_alert(alerts.get(match.offer.key), match.offer, now)
    matches.sort(key=_deal_order)
    new = [m for m in matches if m.is_new]

    alerted: list[Match] = []
    if dry_run:
        for match in matches:
            title, body = format_alert(match.offer, match.rule)
            tag = "NEW " if match.is_new else "seen"
            print(f"[{tag}] {title}\n       {body.replace(chr(10), chr(10) + '       ')}\n       {match.offer.url}")
    else:
        for match in new[: cfg.max_alerts_per_run]:
            stock = local_stock_line(api, cfg, match.offer.sku) if cfg.local_stock_check else None
            title, body = format_alert(match.offer, match.rule, stock)
            log.info("DEAL %s | %s", title, match.offer.url)
            failed = notifier.send(title, body, url=match.offer.url)
            if notifier.channels and len(failed) == len(notifier.channels):
                continue  # nothing got through; leave it unrecorded so the next run retries
            alerts[match.offer.key] = {"price": match.offer.price, "alerted_at": now, "title": match.offer.title}
            alerted.append(match)
        leftover = len(new) - cfg.max_alerts_per_run
        if leftover > 0:
            log.info("%d more matching deals will be sent on the next run", leftover)
            notifier.send("More open-box deals", f"{leftover} more deals matched your watchlist; they'll arrive on the next check.", priority=3)

    for match in matches:
        if match.offer.key in alerts:
            alerts[match.offer.key]["last_seen"] = now
    for key in [k for k, v in alerts.items() if now - float(v.get("last_seen", v.get("alerted_at", 0))) > FORGET_AFTER]:
        del alerts[key]
    cache = state["keyword_skus"]
    for key in [k for k, v in cache.items() if now - float(v.get("at", 0)) > 4 * KEYWORD_CACHE_TTL]:
        del cache[key]

    if not dry_run:
        save_state(state_path, state)
    result = RunResult(
        scanned=scanned,
        matches=matches,
        alerted=alerted,
        api_calls=api.calls - calls_before,
        watched=watched,
        generated_at=now,
    )
    log.info(
        "Checked %d watch rule(s): %d open-box offers scanned, %d on your watchlist, %d at your price, %d new%s (%d API calls)",
        len(cfg.rules),
        result.scanned,
        len(watched),
        len(matches),
        len(new),
        "" if dry_run else f", {len(alerted)} sent",
        result.api_calls,
    )
    return result


def deal_records(matches: Iterable[Match]) -> list[dict]:
    """Plain-data view of watched offers, for the website and deals.json."""
    records = []
    for match in matches:
        offer = match.offer
        reference = offer.reference_price
        records.append(
            {
                "sku": offer.sku,
                "title": offer.title,
                "condition": offer.condition,
                "condition_label": offer.condition_label,
                "price": offer.price,
                "new_price": reference,
                "percent_off": offer.percent_off,
                "savings": round(reference - offer.price, 2) if reference else None,
                "url": offer.url,
                "image": offer.image,
                "rating": offer.rating,
                "reviews": offer.reviews,
                "watch": match.rule.name,
                "target": match.rule.target_text(),
                "at_your_price": match.hit,
                "first_seen": match.first_seen,
                "new": match.fresh,
            }
        )
    return records


def publish_site(directory: Path, cfg: Config, result: RunResult) -> None:
    deal_site.write_site(
        directory,
        deal_records(result.watched),
        zip_code=cfg.zip_code,
        watch_names=[r.name for r in cfg.rules],
        generated_at=result.generated_at,
        check_every_minutes=cfg.check_every_minutes,
    )
    log.info("Deals website updated: %s", directory / "index.html")


def write_setup_page(directory: Path, cfg: Config) -> None:
    """Publish a placeholder page explaining the missing API key, so the site isn't a 404."""
    deal_site.write_site(
        directory,
        [],
        zip_code=cfg.zip_code,
        watch_names=[r.name for r in cfg.rules],
        generated_at=time.time(),
        check_every_minutes=cfg.check_every_minutes,
        notice=(
            "Almost there: add your free Best Buy API key (from developer.bestbuy.com; it needs a work or "
            "custom-domain email, not Gmail or .edu) as a repository secret named BBY_API_KEY under "
            "Settings → Secrets and variables → Actions, then run the workflow again."
        ),
        empty_message="Deals will show up here once the Best Buy API key is added.",
    )
    log.info("Wrote a setup page to %s (no API key yet)", directory / "index.html")


# --------------------------------------------------------------------------- CLI


def cmd_stores(api: BestBuyAPI, cfg: Config) -> None:
    stores = api.stores_near(cfg.zip_code, cfg.radius_miles)
    print(f"Best Buy stores within {cfg.radius_miles:g} miles of {cfg.zip_code}:")
    for s in sorted(stores, key=lambda s: to_float(s.get("distance")) or 1e9):
        distance = to_float(s.get("distance"))
        where = ", ".join(str(s[k]) for k in ("address", "city", "region") if s.get(k))
        dist = f"{distance:5.1f} mi" if distance is not None else "   ?   "
        print(f"  {dist}  #{s.get('storeId')}  {s.get('longName') or s.get('name')}  ({where})  {s.get('storeType') or ''}")
    if not stores:
        print("  none found; try a bigger radius_miles")


def cmd_find_sku(api: BestBuyAPI, text: str) -> None:
    words = normalize(text).split()
    if not words:
        print("Give some words to search for, like --find-sku \"rog strix g16\"")
        return
    products = api.search_products(words, max_pages=1)
    print(f"Best Buy products matching {text!r} (put the SKU in a [[watch]] skus list):")
    for p in products[:40]:
        price = f"${p['price']:,.2f}" if p["price"] is not None else "?"
        print(f"  {p['sku']:>9}  {price:>10}  {p['name']}")
    if not products:
        print("  nothing found")


def cmd_find_category(api: BestBuyAPI, text: str) -> None:
    cats = api.find_categories(text)
    print(f"Best Buy categories matching {text!r} (use the id as category = \"...\"):")
    for c in cats[:50]:
        print(f"  {c.get('id'):>22}  {c.get('name')}")
    if not cats:
        print("  nothing found")


def run_loop(cfg: Config, api: BestBuyAPI, notifier: Notifier, state_path: Path, site_dir: Path | None) -> None:
    interval = max(1.0, cfg.check_every_minutes) * 60
    log.info("Checking every %g minutes. Press Ctrl+C to stop.", interval / 60)
    while True:
        try:
            result = run_once(cfg, api, notifier, state_path)
            if site_dir:
                publish_site(site_dir, cfg, result)
        except ApiError as exc:
            log.error("Best Buy API: %s", exc)
        time.sleep(interval * random.uniform(0.9, 1.1))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Get a phone notification when Best Buy open-box deals hit your price.")
    parser.add_argument("--config", type=Path, default=Path("config.toml"), help="config file (default: config.toml)")
    parser.add_argument("--state", type=Path, help="alert history file (default: state.json next to the config)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--loop", action="store_true", help="keep running, checking every check_every_minutes")
    mode.add_argument("--dry-run", action="store_true", help="show what matches right now; no notifications")
    mode.add_argument("--stores", action="store_true", help="list Best Buy stores near your ZIP")
    mode.add_argument("--find-sku", metavar="TEXT", help="search Best Buy products to get SKUs")
    mode.add_argument("--find-category", metavar="TEXT", help="search Best Buy category IDs")
    mode.add_argument("--test-notify", action="store_true", help="send a test notification to your phone")
    parser.add_argument("--site", type=Path, metavar="DIR", help="also write the deals website (index.html) to DIR")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)  # its debug lines would print the API key
    helper = bool(args.stores or args.find_sku or args.find_category)
    state_path = args.state or args.config.with_name("state.json")

    try:
        cfg = load_config(
            args.config,
            require_key=not (args.test_notify or args.site),
            allow_missing=helper or args.test_notify,
        )
        if not cfg.api_key and not args.test_notify:
            if args.site:
                write_setup_page(args.site, cfg)
            raise ConfigError(NO_KEY_MESSAGE)
        notifier = Notifier(cfg)
        if args.test_notify:
            if not notifier.channels:
                raise ConfigError("No notification channel set. Add ntfy_topic or discord_webhook under [notify].")
            failed = notifier.send(
                "Open-box watcher is connected",
                f"Test alert. You'll get pings like this when a deal near {cfg.zip_code} hits your price.",
                url="https://www.bestbuy.com/",
            )
            sent = [c for c in notifier.channels if c not in failed]
            print(f"Sent to: {', '.join(sent) or 'nothing'}" + (f"; failed: {', '.join(failed)}" if failed else ""))
            return 1 if failed else 0

        api = BestBuyAPI(cfg.api_key)
        if args.stores:
            cmd_stores(api, cfg)
            return 0
        if args.find_sku:
            cmd_find_sku(api, args.find_sku)
            return 0
        if args.find_category:
            cmd_find_category(api, args.find_category)
            return 0

        if not cfg.rules:
            raise ConfigError(f"{args.config} has no [[watch]] entries")
        if not notifier.channels and not args.dry_run:
            log.warning("No ntfy_topic or discord_webhook set; deals will only be printed here")
        if args.loop:
            run_loop(cfg, api, notifier, state_path, args.site)
            return 0
        result = run_once(cfg, api, notifier, state_path, dry_run=args.dry_run)
        if args.site:
            publish_site(args.site, cfg, result)
        return 0
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    except ApiError as exc:
        log.error("Best Buy API: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
