"""Tests for openbox_watch. Payloads mirror the examples in Best Buy's API docs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openbox_watch as ow  # noqa: E402

KEY = "SECRETKEY123"


def ob_item(sku, title, new_price, offers, regular=None):
    """One result in the shape of Best Buy's Open Box API docs."""
    return {
        "customerReviews": {"averageScore": "4.5", "count": 471},
        "descriptions": {"short": "..."},
        "images": {"standard": f"http://img.bbystatic.com/{sku}.jpg"},
        "links": {
            "product": f"https://api.bestbuy.com/v1/products/{sku}.json?apiKey=YourAPIKey",
            "web": f"http://www.bestbuy.com/site/x/{sku}.p?skuId={sku}#tab=buyingOptions",
            "addToCart": f"https://api.bestbuy.com/click/-/{sku}/cart",
        },
        "names": {"title": title},
        "offers": [{"condition": c, "prices": {"current": p, "regular": regular or new_price}} for c, p in offers],
        "prices": {"current": new_price, "regular": regular or new_price},
        "sku": str(sku),
    }


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)
        self.ok = 200 <= status < 300

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Routes GETs by substring of the decoded URL path; records every call."""

    def __init__(self, routes=None):
        self.routes = routes or []  # list of (substring, handler(path, params) -> FakeResponse)
        self.headers = {}
        self.gets = []
        self.posts = []

    def get(self, url, params=None, timeout=None):
        path = unquote(url)
        self.gets.append((path, dict(params or {})))
        for needle, handler in self.routes:
            if needle in path:
                return handler(path, params or {})
        return FakeResponse(404, text="no route")

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return FakeResponse(200, {"ok": True})


def make_api(session):
    return ow.BestBuyAPI(KEY, session=session, root="https://api.test", gap=0, sleep=lambda s: None)


# ----------------------------------------------------------------------------- parsing


def test_parse_open_box_matches_docs_shape():
    payload = {
        "metadata": {"resultSet": {"count": 1}},
        "results": [ob_item(8610161, "Acer - 11.6&quot; Chromebook", 199, [("excellent", 175.99), ("certified", 187.99)])],
    }
    offers = ow.parse_open_box(payload)
    assert [(o.condition, o.price) for o in offers] == [("excellent", 175.99), ("certified", 187.99)]
    first = offers[0]
    assert first.title == 'Acer - 11.6" Chromebook'  # HTML entities decoded
    assert first.url.startswith("https://www.bestbuy.com/")  # upgraded from http
    assert first.rating == 4.5 and first.reviews == 471
    assert first.key == "8610161:excellent"
    assert first.percent_off == pytest.approx(11.6, abs=0.1)
    assert first.condition_label == "Open-Box Excellent"


def test_parse_skips_bad_offers_and_handles_missing_fields():
    payload = {
        "results": [
            {"sku": "1", "offers": [{"condition": "good", "prices": {"current": None}}, {"prices": {"current": "50"}}]},
            {"offers": [{"condition": "excellent", "prices": {"current": 10}}]},  # no sku
        ]
    }
    offers = ow.parse_open_box(payload)
    assert len(offers) == 1
    offer = offers[0]
    assert offer.condition == "unknown" and offer.price == 50.0
    assert offer.title == "SKU 1" and offer.percent_off is None
    assert offer.url == ow.product_page("1")
    assert ow.parse_open_box({"results": []}) == [] and ow.parse_open_box(None) == []


def test_percent_off_uses_current_new_price():
    offer = ow.Offer("1", "x", "excellent", 600, new_price=800, new_regular=1000, open_box_regular=1000, url="u")
    assert offer.percent_off == 25.0  # vs today's $800, not the $1000 "regular"


# ----------------------------------------------------------------------------- rules


def offer(title, price=100.0, new=200.0, condition="excellent", sku="1"):
    return ow.Offer(sku, title, condition, price, new, new, new, "u")


def test_keyword_matching_whole_words_alternatives_and_excludes():
    rule = ow.Rule("r", keywords=["rog strix g16", "5070 ti|5080"], exclude=["refurbished"])
    assert rule.title_matches("ASUS - ROG Strix G16 16\" Gaming Laptop - NVIDIA GeForce RTX 5070 Ti")
    assert rule.title_matches("ASUS - ROG-Strix-G16 - RTX 5080")  # punctuation ignored
    assert not rule.title_matches("ASUS - ROG Strix G16 - RTX 5060")
    assert not rule.title_matches("ASUS ROG Strix G16 RTX 5080 (Refurbished)")
    assert not ow.Rule("r", keywords=["ps5"]).title_matches("Sony PS55 thing")  # whole words only
    assert ow.Rule("r", keywords=["oled"]).title_matches("Samsung 32\" QD-OLED Monitor")


def test_price_and_condition_tests():
    rule = ow.Rule("r", keywords=["tv"], max_price=500, min_percent_off=40, conditions=["excellent"])
    assert rule.matches(offer("LG OLED TV", price=480, new=900))
    assert not rule.matches(offer("LG OLED TV", price=520, new=1200))  # over max_price
    assert not rule.matches(offer("LG OLED TV", price=480, new=700))  # only 31% off
    assert not rule.matches(offer("LG OLED TV", price=480, new=900, condition="certified"))
    no_ref = ow.Offer("1", "TV", "excellent", 100, None, None, None, "u")
    assert not ow.Rule("r", min_percent_off=10).matches(no_ref)


def test_search_words_skip_alternatives():
    rule = ow.Rule("r", keywords=["PlayStation 5", "console", "slim|pro"])
    assert rule.search_words() == ["playstation", "5", "console"]


# ----------------------------------------------------------------------------- config


def write_config(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_shipped_config_loads(monkeypatch):
    monkeypatch.setenv("BBY_API_KEY", KEY)
    cfg = ow.load_config(Path(__file__).resolve().parents[1] / "config.toml")
    assert cfg.zip_code == "19121" and cfg.api_key == KEY
    assert len(cfg.rules) == 5
    assert all(r.max_price is not None or r.min_percent_off is not None for r in cfg.rules)


def test_env_overrides_and_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("BBY_API_KEY", "envkey")
    monkeypatch.setenv("NTFY_TOPIC", "my-topic_1")
    path = write_config(tmp_path, 'api_key = "filekey"\nzip_code = 19121\n[[watch]]\nskus = [6565837]\nmax_price = 5\n')
    cfg = ow.load_config(path)
    assert cfg.api_key == "envkey" and cfg.ntfy_topic == "my-topic_1" and cfg.zip_code == "19121"
    assert cfg.rules[0].skus == ["6565837"]

    bad = {
        'zip_code = "1912"': "zip_code",
        '[[watch]]\nname="x"\nmax_price=1': "needs skus",
        '[[watch]]\nskus=["12a"]': "digits only",
        '[[watch]]\nskus=["1"]\nmax_pric=1': "unknown setting",
        '[[watch]]\ncategory="abc/../x"': "category",
        '[[watch]]\nskus=["1"]\nmin_percent_off=150': "between",
        '[[watch]]\nkeywords=["a|b"]': "needs skus",
    }
    for text, message in bad.items():
        with pytest.raises(ow.ConfigError, match=message):
            ow.load_config(write_config(tmp_path, text))


def test_missing_key_and_missing_file(tmp_path, monkeypatch):
    monkeypatch.delenv("BBY_API_KEY", raising=False)
    with pytest.raises(ow.ConfigError, match="API key"):
        ow.load_config(write_config(tmp_path, ""))
    with pytest.raises(ow.ConfigError, match="not found"):
        ow.load_config(tmp_path / "nope.toml")
    cfg = ow.load_config(tmp_path / "nope.toml", require_key=False, allow_missing=True)
    assert cfg.zip_code == "19121" and cfg.rules == []


# ----------------------------------------------------------------------------- API client


def test_sku_batches_of_100_and_url_format():
    session = FakeSession([("openBox(sku in(", lambda p, q: FakeResponse(200, {"results": []}))])
    api = make_api(session)
    api.open_box_for_skus([str(i) for i in range(1, 151)] + ["1"])  # duplicate dropped
    assert len(session.gets) == 2
    first_path, params = session.gets[0]
    assert first_path.startswith("https://api.test/beta/products/openBox(sku in(1,2,3,")
    assert first_path.count(",") == 99
    assert params["apiKey"] == KEY


def test_category_pagination_follows_page_total():
    def handler(path, params):
        page = params["page"]
        return FakeResponse(200, {"metadata": {"page": {"current": page, "size": 100, "total": 3}},
                                  "results": [ob_item(page, f"TV {page}", 1000, [("excellent", 500)])]})

    session = FakeSession([("openBox(categoryId=abcat0101000)", handler)])
    offers = make_api(session).open_box_for_category("abcat0101000", max_pages=10)
    assert [o.sku for o in offers] == ["1", "2", "3"]
    assert [q["page"] for _, q in session.gets] == [1, 2, 3]

    session = FakeSession([("openBox(categoryId=", handler)])
    assert len(make_api(session).open_box_for_category("abcat0101000", max_pages=2)) == 2


def test_category_pagination_without_metadata_stops_on_short_page():
    full = {"results": [ob_item(i, "x", 10, [("excellent", 5)]) for i in range(100)]}
    short = {"results": [ob_item(999, "x", 10, [("excellent", 5)])]}
    session = FakeSession([("openBox(categoryId=", lambda p, q: FakeResponse(200, full if q["page"] == 1 else short))])
    assert len(make_api(session).open_box_for_category("abcat0502000", 10)) == 101
    assert len(session.gets) == 2


def test_retries_on_429_and_5xx_then_succeeds():
    replies = iter([FakeResponse(429, text="slow down"), FakeResponse(503, text="busy"), FakeResponse(200, {"results": []})])
    session = FakeSession([("openBox", lambda p, q: next(replies))])
    api = make_api(session)
    assert api.get("/beta/products/openBox(sku in(1))") == {"results": []}
    assert api.calls == 3


def test_bad_key_403_raises_without_leaking_key():
    session = FakeSession([("openBox", lambda p, q: FakeResponse(403, text=f'{{"errorMessage":"Invalid key {KEY}"}}'))])
    with pytest.raises(ow.ApiError) as err:
        make_api(session).get("/beta/products/openBox(sku in(1))")
    assert "activated" in str(err.value) and KEY not in str(err.value)
    assert len(session.gets) == 1  # not retried


def test_quota_403_is_retried():
    replies = iter([FakeResponse(403, text='{"errorMessage":"Over Quota"}'), FakeResponse(200, {"ok": 1})])
    session = FakeSession([("stores", lambda p, q: next(replies))])
    assert make_api(session).get("/v1/stores(area(19121,25))") == {"ok": 1}


def test_network_errors_are_scrubbed():
    class Boom(FakeSession):
        def get(self, url, params=None, timeout=None):
            self.gets.append(url)
            raise requests.ConnectionError(f"failed {url}?apiKey={KEY}")

    session = Boom()
    with pytest.raises(ow.ApiError) as err:
        make_api(session).get("/v1/stores")
    assert KEY not in str(err.value) and len(session.gets) == ow.MAX_ATTEMPTS


def test_search_stores_stock_and_categories():
    products = {"totalPages": 1, "products": [{"sku": 6575000, "name": "ASUS ROG Strix G16 &amp; more", "salePrice": 1599.99}]}
    stores = {"stores": [{"storeId": 1, "name": "Philadelphia", "distance": 1.4}]}
    stock = {"ispuEligible": True, "stores": [{"storeID": "1", "name": "Center City", "distance": 1.2}]}
    cats = {"categories": [{"id": "abcat0101000", "name": "TVs"}]}
    session = FakeSession([
        ("/v1/products(search=rog&search=strix&search=g16)", lambda p, q: FakeResponse(200, products)),
        ("/v1/stores(area(19121,25))", lambda p, q: FakeResponse(200, stores)),
        ("/v1/products/6575000/stores.json", lambda p, q: FakeResponse(200, stock)),
        ("/v1/categories(name=*OLED TV*)", lambda p, q: FakeResponse(200, cats)),
    ])
    api = make_api(session)
    assert api.search_products(["rog", "strix", "g16"]) == [{"sku": "6575000", "name": "ASUS ROG Strix G16 & more", "price": 1599.99}]
    assert api.stores_near("19121", 25)[0]["name"] == "Philadelphia"
    assert api.stock_near("6575000", "19121")[0]["name"] == "Center City"
    assert session.gets[-1][1]["postalCode"] == "19121"
    assert api.find_categories("OLED TV!")[0]["id"] == "abcat0101000"


# ----------------------------------------------------------------------------- full runs


@pytest.fixture
def world():
    """A fake Best Buy with a PS5, a ROG laptop and an OLED TV on open box."""
    state = {
        "ps5": ob_item(6426149, "Sony - PlayStation 5 Console - Standard", 499.99, [("excellent", 289.99), ("certified", 349.99)]),
        "ps5_controller": ob_item(6430163, "Sony - DualSense Wireless Controller for PlayStation 5", 74.99, [("excellent", 40)]),
        "rog": ob_item(6575000, "ASUS - ROG Strix G16 - AMD Ryzen 9 - RTX 5070 Ti", 1999.99, [("excellent", 1049.99)]),
        "tv": ob_item(6578000, "LG - 65\" Class C5 Series OLED evo 4K", 2499.99, [("excellent", 1299.99), ("certified", 1999.99)]),
    }

    def skus_handler(path, params):
        wanted = path.split("sku in(")[1].split(")")[0].split(",")
        return FakeResponse(200, {"results": [v for v in state.values() if v["sku"] in wanted]})

    def search_handler(path, params):
        if "playstation" in path:
            items = [state["ps5"], state["ps5_controller"]]
        elif "rog" in path:
            items = [state["rog"]]
        else:
            items = []
        return FakeResponse(200, {"totalPages": 1, "products": [{"sku": int(i["sku"]), "name": i["names"]["title"]} for i in items]})

    def category_handler(path, params):
        items = [state["tv"]] if "abcat0101000" in path else []
        return FakeResponse(200, {"metadata": {"page": {"current": 1, "total": 1}}, "results": items})

    stock = {"stores": [{"storeID": "1", "name": "Philadelphia Center City", "distance": 1.2},
                        {"storeID": "2", "name": "Far Away", "distance": 80}]}
    session = FakeSession([
        ("openBox(sku in(", skus_handler),
        ("openBox(categoryId=", category_handler),
        ("/v1/products(", search_handler),
        ("/stores.json", lambda p, q: FakeResponse(200, stock)),
    ])
    return state, session


def ps5_rog_tv_config(**overrides):
    rules = [
        ow.Rule("PS5", keywords=["playstation 5", "console"], exclude=["controller"], max_price=300),
        ow.Rule("ROG", keywords=["rog strix g16"], max_price=1200),
        ow.Rule("OLED TV", category="abcat0101000", keywords=["oled"], min_percent_off=40),
    ]
    return ow.Config(api_key=KEY, ntfy_topic="philly-test", rules=rules, **overrides)


def test_full_run_alerts_once_then_on_price_drop(world, tmp_path):
    state, session = world
    cfg = ps5_rog_tv_config()
    notify_session = FakeSession()
    api, notifier = make_api(session), ow.Notifier(cfg, session=notify_session)
    state_file = tmp_path / "state.json"

    result = ow.run_once(cfg, api, notifier, state_file, now=1_000_000)
    titles = [body["title"] for _, body in notify_session.posts]
    assert len(titles) == 3
    assert any("$289.99" in t and "PlayStation 5" in t for t in titles)  # PS5 excellent; certified $349 is over budget
    assert any("$1,049.99" in t for t in titles)
    assert any("$1,299.99" in t for t in titles)  # 48% off; certified at 20% off is not
    assert not any("Controller" in t for t in titles)
    first = notify_session.posts[0][1]
    assert notify_session.posts[0][0] == "https://ntfy.sh/"
    assert first["topic"] == "philly-test" and first["click"].startswith("https://www.bestbuy.com/")
    assert "New units in stock near 19121: Philadelphia Center City (1.2 mi)" in first["message"]
    assert "Far Away" not in first["message"]
    assert len(result.alerted) == 3 and result.scanned == 5  # controller filtered before lookup

    saved = json.loads(state_file.read_text())
    assert set(saved["alerts"]) == {"6426149:excellent", "6575000:excellent", "6578000:excellent"}

    # Same prices an hour later: nothing new, and keyword searches come from cache.
    notify_session.posts.clear()
    searches_before = sum("search=" in p for p, _ in session.gets)
    ow.run_once(cfg, api, notifier, state_file, now=1_003_600)
    assert notify_session.posts == []
    assert sum("search=" in p for p, _ in session.gets) == searches_before

    # The PS5 drops further: alert again.
    state["ps5"]["offers"][0]["prices"]["current"] = 249.99
    ow.run_once(cfg, api, notifier, state_file, now=1_007_200)
    assert [b["title"][:8] for _, b in notify_session.posts] == ["$249.99 "]


def test_offer_that_disappears_and_returns_alerts_again(world, tmp_path):
    state, session = world
    cfg = ps5_rog_tv_config(local_stock_check=False)
    cfg.rules = cfg.rules[:1]
    notify_session = FakeSession()
    api, notifier = make_api(session), ow.Notifier(cfg, session=notify_session)
    path = tmp_path / "state.json"
    ow.run_once(cfg, api, notifier, path, now=0)
    saved_ps5 = state.pop("ps5")
    ow.run_once(cfg, api, notifier, path, now=3600)
    state["ps5"] = saved_ps5
    ow.run_once(cfg, api, notifier, path, now=3600 + ow.REALERT_AFTER + 60)
    assert len(notify_session.posts) == 2


def test_failed_notification_is_retried_next_run(world, tmp_path):
    _, session = world
    cfg = ps5_rog_tv_config(local_stock_check=False)

    class Down(FakeSession):
        def post(self, url, json=None, timeout=None):
            self.posts.append((url, json))
            return FakeResponse(500, text="down")

    api = make_api(session)
    path = tmp_path / "state.json"
    ow.run_once(cfg, api, ow.Notifier(cfg, session=Down()), path, now=0)
    assert json.loads(path.read_text())["alerts"] == {}
    up = FakeSession()
    ow.run_once(cfg, api, ow.Notifier(cfg, session=up), path, now=60)
    assert len(up.posts) == 3


def test_max_alerts_per_run_queues_the_rest(world, tmp_path):
    _, session = world
    cfg = ps5_rog_tv_config(local_stock_check=False, max_alerts_per_run=2)
    notify_session = FakeSession()
    api, notifier = make_api(session), ow.Notifier(cfg, session=notify_session)
    path = tmp_path / "state.json"
    ow.run_once(cfg, api, notifier, path, now=0)
    titles = [b["title"] for _, b in notify_session.posts]
    assert len(titles) == 3 and titles[-1] == "More open-box deals"
    assert "48% off" in notify_session.posts[0][1]["message"]  # biggest discount goes first
    notify_session.posts.clear()
    ow.run_once(cfg, api, notifier, path, now=60)
    assert len(notify_session.posts) == 1


def test_dry_run_sends_and_saves_nothing(world, tmp_path, capsys):
    _, session = world
    cfg = ps5_rog_tv_config()
    notify_session = FakeSession()
    path = tmp_path / "state.json"
    result = ow.run_once(cfg, make_api(session), ow.Notifier(cfg, session=notify_session), path, dry_run=True, now=0)
    assert len(result.matches) == 3 and notify_session.posts == [] and not path.exists()
    assert capsys.readouterr().out.count("[NEW ]") == 3


def test_discord_message_format():
    cfg = ow.Config(discord_webhook="https://discord.test/hook")
    session = FakeSession()
    assert ow.Notifier(cfg, session=session).send("Title", "Body", url="https://x") == []
    url, body = session.posts[0]
    assert url == "https://discord.test/hook" and body == {"content": "**Title**\nBody\nhttps://x"}


# ----------------------------------------------------------------------------- website

import deal_site  # noqa: E402


def test_site_shows_every_watched_offer_and_marks_hits(world, tmp_path):
    _, session = world
    cfg = ps5_rog_tv_config(local_stock_check=False)
    api, notifier = make_api(session), ow.Notifier(cfg, session=FakeSession())
    result = ow.run_once(cfg, api, notifier, tmp_path / "state.json", now=1_000)
    # 3 at your price + PS5 certified ($349.99 > $300) + TV certified (only 20% off)
    assert len(result.watched) == 5 and len(result.matches) == 3

    ow.publish_site(tmp_path / "site", cfg, result)
    page = (tmp_path / "site" / "index.html").read_text()
    assert page.count("<article") == 5
    assert page.count('data-hit="1"') == 3
    assert page.count("✓ At your price") == 4  # 3 cards + the filter chip
    assert 'Your target: <span class="nw">≤ $300</span>' in page
    assert 'Your target: <span class="nw">≥ 40% off</span>' in page
    assert 'href="https://www.bestbuy.com/site/x/6578000.p?skuId=6578000#tab=buyingOptions" target="_blank"' in page
    assert 'src="https://img.bbystatic.com/6578000.jpg"' in page  # image upgraded to https
    assert "48% off" in page and "Save $1,200" in page
    # Best deal (at your price, biggest % off) is the first card.
    first_card = page.split("<article", 2)[1]
    assert "LG - 65" in first_card

    data = json.loads((tmp_path / "site" / "deals.json").read_text())
    assert data["zip_code"] == "19121" and len(data["deals"]) == 5
    assert {d["watch"] for d in data["deals"]} == {"PS5", "ROG", "OLED TV"}


def test_site_escapes_text_and_drops_unsafe_links():
    deal = {
        "sku": "1", "title": '<script>alert("x")</script> TV', "condition": "excellent",
        "condition_label": "Open-Box Excellent", "price": 10.0, "new_price": 20.0, "percent_off": 50.0,
        "savings": 10.0, "url": "javascript:alert(1)", "image": "http://evil.example/x.png",
        "rating": None, "reviews": None, "watch": 'TVs "<b>"', "target": "≤ $50", "at_your_price": True,
        "first_seen": 0, "new": False,
    }
    page = deal_site.render_page([deal], zip_code="19121", watch_names=['TVs "<b>"'], generated_at=0)
    assert '<script>alert("x")' not in page and "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; TV" in page
    assert "javascript:" not in page and "evil.example" not in page
    assert "<b>" not in page


def test_new_badge_only_for_listings_that_appear_later(world, tmp_path):
    state, session = world
    cfg = ps5_rog_tv_config(local_stock_check=False)
    api, notifier = make_api(session), ow.Notifier(cfg, session=FakeSession())
    path = tmp_path / "state.json"
    first = ow.run_once(cfg, api, notifier, path, now=1_000)
    assert not any(m.fresh for m in first.watched)  # first run: no history, nothing is "new"

    state["tv"]["offers"].append({"condition": "fair", "prices": {"current": 999.99, "regular": 2499.99}})
    second = ow.run_once(cfg, api, notifier, path, now=2_000)
    assert [m.offer.key for m in second.watched if m.fresh] == ["6578000:fair"]
    ow.run_once(cfg, api, notifier, path, now=2_000 + 45_000)  # regular checks keep it "seen"
    third = ow.run_once(cfg, api, notifier, path, now=2_000 + 90_000)
    assert not any(m.fresh for m in third.watched)  # more than a day old now


def test_empty_site(tmp_path):
    path = deal_site.write_site(tmp_path, [], zip_code="19121", watch_names=["PS5"], generated_at=0)
    page = path.read_text()
    assert "Nothing on your watchlist is available open-box right now" in page
    assert "PS5 (none right now)" in page and "<article" not in page


def test_missing_key_with_site_writes_setup_page(tmp_path, monkeypatch):
    monkeypatch.delenv("BBY_API_KEY", raising=False)
    config = Path(__file__).resolve().parents[1] / "config.toml"
    code = ow.main(["--config", str(config), "--state", str(tmp_path / "s.json"), "--site", str(tmp_path / "site")])
    assert code == 2  # still fails, so the GitHub run shows a red X
    page = (tmp_path / "site" / "index.html").read_text()
    assert "BBY_API_KEY" in page and "Deals will show up here once" in page
    assert "Nothing on your watchlist" not in page
    assert ow.main(["--config", str(config), "--dry-run"]) == 2  # no site requested: plain error
