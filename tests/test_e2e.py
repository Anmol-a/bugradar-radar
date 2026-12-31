"""End-to-end: the real framework, a real Chromium, a local fake Shopify store.
Each mode proves one promise. Takes ~1 minute. Skip with: pytest -m "not e2e"
"""
import json
import re
from dataclasses import replace

import pytest

from radar.core.config import Settings
from radar.healing.llm import LLMClient
from radar.runner.executor import scan
from tests.mockstore.server import serve

pytestmark = pytest.mark.e2e


def _settings(tmp_path, **kw):
    kw.setdefault("net_probe_urls", ())      # connectivity check off unless a test exercises it
    return replace(Settings(), data_dir=tmp_path, sites_dir=tmp_path / "sites", delay_seconds=0,
                   llm_provider="none", **kw)


def _scan(mode, tmp_path, llm=None, **kw):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), llm=llm)
    finally:
        srv.shutdown()


def _case(run, prefix):
    return next(c for c in run.cases if c.case_id.startswith(prefix))


def test_healthy_store_all_pass_and_artifacts(tmp_path):
    run, d = _scan("healthy", tmp_path)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    assert {c.suite for c in run.cases} == {"journey", "smoke", "catalog", "product", "cart", "search", "health", "info"}
    j = {s.name: s for s in _case(run, "journey.").attempts[-1].steps}
    assert all(s.status in ("pass", "info") for s in j.values()), [(s.name, s.error) for s in j.values()]
    checks = {c["what"]: c for s in j.values() for c in s.checks}
    assert checks["opened the product that was clicked"]["ok"]
    assert checks["product added to cart"]["actual"].startswith("Ceramic Flower Vase")
    assert checks["variant the page sent to /cart/add"]["actual"] == "201 (Ceramic Flower Vase)"  # main form, NOT the quick-add card (301)
    assert checks["cart item count"]["actual"] == "0 → 1" and checks["quantity added"]["actual"] == "1"
    assert checks["unit price in cart"]["actual"] == "₹1,299.00"
    assert checks["an in-stock variant exists"]["actual"] == "2 of 2 available"
    # no green tick next to an actual that reads like a failure (the 'none available' label bug, 5 Oct)
    lying = [(c.case_id, ch) for c in run.cases for a in c.attempts for st in a.steps for ch in st.checks
             if ch["ok"] and ch["actual"] != ch["expected"] and re.match(r"(none|not on page|missing|\(missing\)|NOT )", str(ch["actual"]))]
    assert not lying, lying
    assert "drawer" in j["cart_shows_product"].detail and "NOT clicked" in j["checkout_button_ready"].detail
    assert run.sitemap_summary["products"] == 4 and run.sitemap_summary["in_stock"] == 3
    assert run.sitemap_summary["nav"] == 4                       # hidden drawer link found too
    assert not any("sampler" in c.case_id for c in run.cases)   # Rs 0 sampler never tested
    assert any("priced 0" in n for n in run.notes)
    assert not any("gift-pouch" in str(c.__dict__) for c in run.cases)   # Rs 1 hidden freebie never tested
    assert any("priced like a free gift" in n and "gift-pouch" in n for n in run.notes)
    # sold-out product is never chosen for the cart test
    assert _case(run, "cart.").title.find("Lamp") == -1
    for f in ("run.json", "report.html"):
        assert (d / f).exists()
    assert (d.parents[1] / "index.html").exists() and (d.parents[1] / "sitemap.json").exists()
    assert json.loads((d / "run.json").read_text())["verdict"] == "healthy"


def test_renamed_button_without_a_form_is_found_by_what_names_this_product(tmp_path):
    """The buy button lost name="add", sits outside any form and says "Add to Bag", but carries data-vid = this
    product's variant. Until v0.16 only heuristic healing found it; since v0.17 (held-out run, shop107.example) a control
    that NAMES this product is taken directly, so no guess and no healing is needed. Healing itself is still proven by
    the obscure-button tests. The cart check proves the right product was added."""
    run, _ = _scan("renamed_button", tmp_path)
    assert run.verdict == "healthy", [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    st = _steps(_case(run, "product.pdp."))
    assert "data-vid names this product" in st["buy_button_ready"].detail, st["buy_button_ready"].detail
    cart = _steps(_case(run, "cart."))
    added = [c for s in cart.values() for c in s.checks if c["what"] == "product added to cart"]
    assert added and all(c["ok"] for c in added), added


def test_broken_structured_price_is_an_seo_note_not_a_failure(tmp_path):
    """Structured price 0 while the page shows the right price (shop002.example JSON-LD price null, 9 Oct):
    a Google Shopping / SEO finding, shown as a warning on the product test; the store stays healthy."""
    run, d = _scan("broken_price", tmp_path)
    case = _case(run, "product.pdp.ceramic")
    assert case.verdict == "pass" and len(case.attempts) == 1
    st = _steps(case)
    assert st["structured_data_valid"].status == "warn" and "structured data: price" in (st["structured_data_valid"].error or "")
    assert not case.incident_signature and run.verdict == "healthy"


def test_broken_cart_means_down_and_incident(tmp_path):
    run, d = _scan("cart_broken", tmp_path)
    assert _case(run, "cart.").verdict == "confirmed_fail"
    assert _case(run, "journey.").verdict == "confirmed_fail"
    assert _case(run, "journey.").attempts[-1].failed_step == "cart_received_this_product"
    assert run.verdict == "down"
    from radar.core.storage import Storage
    inc = Storage(tmp_path).incidents(run.site_id)
    assert len(inc) == 2 and all(i["status"] == "open" for i in inc)   # journey + cart test


def test_llm_rung_heals_when_heuristic_cannot(tmp_path):
    def fake(url, headers, body):
        listing = body["messages"][0]["content"]
        m = re.search(r"\[(\d+)\] <span> text='Grab it'", listing)
        idx = int(m.group(1)) if m else None
        return {"content": [{"type": "text", "text": json.dumps({"index": idx, "confidence": 0.9, "reason": "buy CTA"})}],
                "usage": {"input_tokens": 400, "output_tokens": 20}}
    llm = LLMClient("anthropic", "claude-haiku-4-5-20251001", 5, api_key="test", transport=fake)
    run, _ = _scan("obscure_button", tmp_path, llm=llm)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    assert run.healing_events and run.healing_events[0]["method"] == "llm"
    assert run.llm_usage["calls"] == 1                          # healed once, then cached


def test_obscure_button_without_llm_is_not_judged_and_says_why(tmp_path):
    """Verdict rule (13 Oct): a buy button Radar cannot find is not proof there is none. Before: confirmed_fail."""
    run, _ = _scan("obscure_button", tmp_path)
    c = _case(run, "cart.")
    assert c.verdict == "blocked" and c.attempts[-1].error.startswith("not judged: add-to-cart control") \
        and "LLM healing disabled" in c.attempts[-1].error, (c.verdict, c.attempts[-1].error)


def test_store_refusing_radar_mid_run_is_blocked_not_down(tmp_path):
    """shop036.example phone (new30l, 13 Oct): discovery saw the store, then its bot wall answered HTTP 403 to the
    homepage and every page after it -> 8 failed checks, DOWN. A refusal of Radar's browser is 'blocked' (could not
    check) with a note, never an outage."""
    run, _ = _scan("refused_mid_run", tmp_path, allow_cart_flow=False)
    assert run.verdict == "blocked", (run.verdict, [(c.case_id, c.verdict) for c in run.cases])
    assert any("refused Radar's browser during this run" in n and "HTTP 403" in n for n in run.notes), run.notes


def test_non_shopify_is_unsupported(tmp_path):
    run, _ = _scan("not_shopify", tmp_path)
    assert run.verdict == "unsupported" and run.cases == []


def test_blank_non_shopify_homepage_is_unsupported_not_a_radar_crash(tmp_path):
    """shop130.example (cycle 34): no robots.txt, homepage 200 with an empty title and no Shopify marker. v0.19 called it
    'error' (the bench shows 'Radar crashed'); nothing crashed: Radar looked at the site and it is not Shopify."""
    run, _ = _scan("blank_not_shopify", tmp_path)
    assert run.verdict == "unsupported" and run.cases == [], (run.verdict, run.notes)
    note = next(n for n in run.notes if "not Shopify" in n)
    assert "HTTP 200" in note and "no Shopify marker" in note and "no robots.txt" in note, note


def test_js_redirecting_page_does_not_crash(tmp_path):
    from radar.core.models import Suite, TestCase
    import radar.runner.executor as ex
    orig = ex.build_suites
    ex.build_suites = lambda sm, s: [Suite("product", "P", "", [TestCase(
        "product.pdp.sampler", "product", "Sampler", "product_page",
        {"url": sm.base_url + "/products/free-sampler", "expect_buyable": True})])]
    try:
        run, _ = _scan("healthy", tmp_path)
    finally:
        ex.build_suites = orig
    c = run.cases[0]
    steps = {s.name: s for s in c.attempts[-1].steps}
    assert c.verdict == "pass", c.attempts[-1].error
    assert steps["url_stable"].status == "warn" and "ceramic-vase" in steps["url_stable"].error


def test_no_cart_flag(tmp_path):
    run, _ = _scan("healthy", tmp_path, allow_cart_flow=False)
    assert "cart" not in {c.suite for c in run.cases}
    j = _case(run, "journey.")
    assert j.verdict == "pass" and not any(s.name == "click_add_to_cart" for s in j.attempts[-1].steps)


def test_blank_page_fails(tmp_path):
    from radar.core.models import Suite, TestCase
    import radar.runner.executor as ex
    orig = ex.build_suites
    ex.build_suites = lambda sm, s: [Suite("smoke", "S", "", [TestCase(
        "smoke.blank", "smoke", "Blank page", "page_health", {"url": sm.base_url + "/pages/blank"}, "critical")])]
    try:
        run, _ = _scan("healthy", tmp_path)
    finally:
        ex.build_suites = orig
    c = run.cases[0]
    assert c.verdict == "confirmed_fail" and "blank" in c.attempts[-1].error


def test_region_priced_store_is_a_warning_in_its_own_currency(tmp_path):
    """an Australian store, 15 Dec (the first organic install), whose cart holds the region price
    (A$10.83, page A$10.51, 'Prices and availability vary by region'). Radar said 'Adding a product to the cart didn't
    work: unit price in cart was ₹10.83 (expected ₹10.51)' (down). Now: the product was added, the price difference is a
    warning that says why, and every price reads A$."""
    run, _ = _scan("region_price", tmp_path)
    for prefix in ("cart.", "journey."):
        c = _case(run, prefix)
        assert c.verdict != "confirmed_fail", (prefix, c.attempts[-1].error)
        steps = {s.name: s for s in c.attempts[-1].steps}
        assert steps["cart_received_this_product"].status == "pass", steps["cart_received_this_product"].error
        price = steps["cart_price_matches_page"]
        assert price.status == "warn", (price.status, price.error)
        assert "A$1,299.00 (the product page)" in price.error and "A$1,337.97 (+3.0%)" in price.error, price.error
        assert "vary by region or location" in price.error and "₹" not in price.error
    assert run.verdict != "down", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not [c.case_id for c in run.cases if c.verdict == "confirmed_fail"]


def test_cart_charging_more_than_the_page_still_fails_on_its_own_step(tmp_path):
    """The same 3% more in the cart, with nothing on the store saying prices vary: the shopper pays more than the page
    said, so 'unit price in cart' FAILS, on its own step; the product itself was added (that step passes)."""
    run, _ = _scan("cart_price_higher", tmp_path)
    c = _case(run, "cart.")
    assert c.verdict == "confirmed_fail", c.attempts[-1].error
    assert c.attempts[-1].failed_step == "cart_price_matches_page"
    assert "unit price in cart: expected ₹1,299.00 (the product page), got ₹1,337.97 (+3.0%)" in c.attempts[-1].error, \
        c.attempts[-1].error
    steps = {s.name: s for s in c.attempts[-1].steps}
    assert steps["cart_received_this_product"].status == "pass"


def test_store_sending_wrong_product_is_caught_with_names(tmp_path):
    """The store's own buy button sends another product's id: must fail, naming both products."""
    run, _ = _scan("wrong_variant", tmp_path)
    for prefix in ("cart.", "journey."):
        c = _case(run, prefix)
        assert c.verdict == "confirmed_fail", (prefix, c.attempts[-1].error)
        assert c.attempts[-1].failed_step == "cart_received_this_product"
        assert "expected 201 (Ceramic Flower Vase), got 301" in c.attempts[-1].error
    assert run.verdict == "down"


def test_free_gift_added_by_store_passes_with_warning(tmp_path):
    """Shop063 adds a free Travel Pouch in a second request: correct store behaviour, not a failure."""
    run, _ = _scan("free_gift", tmp_path, )
    for prefix in ("cart.", "journey."):
        c = _case(run, prefix)
        assert c.verdict == "pass", (prefix, c.attempts[-1].error)
        steps = {s.name: s for s in c.attempts[-1].steps}
        assert steps["cart_received_this_product"].status == "pass"
        assert steps["free_gift_added"].status == "warn" and "Vase Sampler" in steps["free_gift_added"].error
        assert steps["cart_total_increase"].status == "pass"


def _checks(case):
    return [k for s in case.attempts[-1].steps for k in s.checks]


def test_newsletter_popup_is_closed_never_subscribed(tmp_path):
    run, _ = _scan("newsletter_popup", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "pass", j.attempts[-1].error
    closed = [k for k in _checks(j) if k["what"] == "popup popup closed"]
    assert closed and all("'×'" in k["actual"] for k in closed)       # the close button, not Subscribe


def test_cookie_banner_declined_not_accepted(tmp_path):
    run, _ = _scan("cookie_banner", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "pass", j.attempts[-1].error
    closed = [k for k in _checks(j) if k["what"] == "cookie popup closed"]
    assert closed and all("'Decline'" in k["actual"] for k in closed)


def test_size_must_be_chosen_like_a_shopper(tmp_path):
    run, _ = _scan("variant_required", tmp_path)
    for prefix in ("journey.", "cart."):
        c = _case(run, prefix)
        assert c.verdict == "pass", (prefix, c.attempts[-1].error)
        k = next(k for k in _checks(c) if k["what"] == "variant selected like a shopper")
        assert k["ok"] and "radio Small" in k["actual"]


def test_password_store_is_blocked_not_failed(tmp_path):
    run, _ = _scan("password", tmp_path)
    assert run.verdict == "blocked" and run.cases == []
    assert run.sitemap_summary["access"] == "password"


def test_age_gate_is_never_confirmed(tmp_path):
    run, _ = _scan("age_gate", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "blocked" and "does not confirm age" in j.attempts[-1].error
    assert run.verdict in ("blocked", "degraded")


def _age_scan(mode, tmp_path, **kw):
    srv, url = serve(mode)
    try:
        run, _ = scan(url, _settings(tmp_path, **kw))
    finally:
        srv.shutdown()
    return run, srv


def test_age_gate_said_as_18_or_older_is_an_age_gate_not_a_broken_cart(tmp_path):
    """App Review Test Store, 11-14 Dec: an age app's 'Are you 18 or older?' was not known as an age gate (Radar knew
    '18+', 'over 18', 'verify your age'), nothing closed it, and every check said 'buy button could not be clicked'
    (down, 🔴). A free check (confirm_age_gate off) must call it an age gate: BLOCKED, never a broken cart."""
    run, srv = _age_scan("age_gate_older", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "blocked" and "does not confirm age" in j.attempts[-1].error, \
        (j.verdict, j.attempts[-1].error)
    assert run.verdict in ("blocked", "degraded")
    assert not [c.case_id for c in run.cases if c.verdict == "failed"], \
        [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict == "failed"]
    assert not getattr(srv, "age_refused", 0)                  # never pressed "No"


def test_daily_check_presses_yes_on_an_age_gate_and_tests_the_store(tmp_path):
    """A daily check the store's owner set up (confirm_age_gate on): Radar is the owner's own tester, presses the
    gate's Yes (never No), and the store behind it is tested like any other: healthy, with the answer recorded."""
    run, srv = _age_scan("age_gate_older", tmp_path, confirm_age_gate=True)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases
                                      if c.verdict != "passed"]
    j = _case(run, "journey.")
    checks = {c["what"]: c for s in j.attempts[-1].steps for c in s.checks}
    assert checks["age check popup answered"]["ok"]
    assert "Yes, I am 18 or older" in checks["age check popup answered"]["actual"]
    assert checks["product added to cart"]["actual"].startswith("Ceramic Flower Vase")
    assert not getattr(srv, "age_refused", 0)                  # never pressed "No"


def test_daily_check_presses_yes_even_when_the_popup_is_drawn_again(tmp_path):
    """App Review Test Store, 14 Dec (desktop, 1 check of 27): the age app drew its popup again right after Radar
    marked "Yes", so the press found nothing and the check was BLOCKED ('pressing ... did not work'). Radar looks
    again, presses the new "Yes", and nothing is blocked."""
    run, srv = _age_scan("age_gate_redrawn", tmp_path, confirm_age_gate=True)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases
                                      if c.verdict != "passed"]
    assert not [c.case_id for c in run.cases if c.verdict == "blocked"], \
        [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict == "blocked"]
    assert not getattr(srv, "age_refused", 0)                  # never pressed "No"


def test_daily_check_age_gate_whose_yes_does_nothing_is_blocked(tmp_path):
    """The gate's Yes is pressed but the gate stays (the 'age_gate' mock's buttons do nothing): BLOCKED, not broken."""
    run, _ = _age_scan("age_gate", tmp_path, confirm_age_gate=True)
    j = _case(run, "journey.")
    assert j.verdict == "blocked" and "stayed" in j.attempts[-1].error, (j.verdict, j.attempts[-1].error)
    assert not [c.case_id for c in run.cases if c.verdict == "failed"]


def test_age_gate_asking_a_date_of_birth_is_never_filled(tmp_path):
    """Even on a daily check, Radar never types a date of birth: BLOCKED."""
    run, _ = _age_scan("age_gate_dob", tmp_path, confirm_age_gate=True)
    j = _case(run, "journey.")
    assert j.verdict == "blocked" and "date of birth" in j.attempts[-1].error, (j.verdict, j.attempts[-1].error)
    assert not [c.case_id for c in run.cases if c.verdict == "failed"]


def test_theme_and_checkout_detected(tmp_path):
    run, _ = _scan("healthy", tmp_path, allow_cart_flow=False)
    assert run.sitemap_summary["theme"] == "Dawn" and run.sitemap_summary["checkout_app"] == "Shopify checkout"


def test_bench_runs_many_stores_into_one_table(tmp_path):
    from radar.bench import run_bench
    a, url_a = serve("healthy")
    b, url_b = serve("password")
    c, url_c = serve("wrong_variant")
    try:
        out = run_bench([(url_a, True), (url_b, False), (url_c, True)],
                        _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2), workers=3,
                        progress=lambda *_: None)
    finally:
        for s in (a, b, c):
            s.shutdown()
    data = json.loads((out / "bench.json").read_text())
    rows = {r["input"]: r for r in data["rows"]}
    assert [r["input"] for r in data["rows"]] == [url_a, url_b, url_c]      # input order kept
    assert rows[url_a]["verdict"] == "healthy" and rows[url_a]["suites"]["journey"] == "pass"
    assert rows[url_b]["verdict"] == "blocked"
    assert rows[url_c]["verdict"] == "down" and rows[url_c]["suites"]["cart"] == "confirmed_fail"
    assert any("Wooden Spoon Set" in f["error"] for f in rows[url_c]["failures"])
    assert (out / "bench.html").exists() and rows[url_a]["report_rel"].endswith("report.html")


def test_bench_stops_a_store_whose_page_freezes_and_keeps_the_others(tmp_path):
    """new30f (10 Oct): one GitHub shard ran 60+ min on 5 stores (normal ~11 min): a page that never answers held the
    whole shard (and every later run, queued behind it) for 2.5 h. Each store now has a time budget per device; over
    it Radar stops that store (Python + browser), says so, and the other stores' rows are there."""
    import time as _t
    from radar.bench import run_bench
    a, url_a = serve("healthy")
    b, url_b = serve("frozen_product_page")
    t0 = _t.time()
    try:
        out = run_bench([(url_a, False), (url_b, False)],
                        _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2, device_budget_s=90),
                        workers=2, progress=lambda *_: None)
    finally:
        for s in (a, b):
            s.shutdown()
    assert _t.time() - t0 < 300
    rows = {r["input"]: r for r in json.loads((out / "bench.json").read_text())["rows"]}
    assert rows[url_a]["verdict"] == "healthy"
    assert rows[url_b]["verdict"] == "stopped"
    assert rows[url_b]["devices"]["desktop"]["verdict"] == "stopped"
    assert "mobile" not in rows[url_b]["devices"]                     # desktop could not test: mobile not asked
    assert any("time limit" in n for n in rows[url_b]["notes"])


def _steps(case):
    return {s.name: s for s in case.attempts[-1].steps}


def test_hostile_theme_everything_that_broke_on_the_bench(tmp_path):
    """Hidden mega menu, dropdown-only collections, disabled menu parent, off-screen card, chat bubble,
    iframe popup, short display title, /search disallowed: Radar must still pass, for the right reasons."""
    run, _ = _scan("hostile", tmp_path)
    assert run.verdict == "healthy", [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    j = _case(run, "journey.")
    st = _steps(j)
    assert "opened a menu, then link" in st["click_into_collection"].detail      # dropdown, not the disabled link
    assert "/collections/kitchen" in st["click_into_collection"].detail
    assert any(k["what"].startswith("popup (iframe)") and "'×'" in k["actual"] for k in _checks(j))
    assert all("hidden-" not in n for n in [c.case_id for c in run.cases])
    pdp = _steps(_case(run, "product.pdp.ceramic-vase"))
    assert pdp["shows_title_price_image"].status == "pass"                      # a title IS shown
    assert pdp["title_matches_catalog"].status == "warn" and "Handmade Pot" in pdp["title_matches_catalog"].error
    s = _steps(_case(run, "search."))
    assert "typed into the store's search box" in s["returns_relevant_products"].detail


def test_store_without_collection_links_goes_home_to_product(tmp_path):
    run, _ = _scan("no_collection_links", tmp_path)
    j = _case(run, "journey.")
    st = _steps(j)
    assert j.verdict == "pass", j.attempts[-1].error
    assert st["click_into_collection"].status == "warn" and st["click_into_product"].status == "pass"
    assert st["cart_received_this_product"].status == "pass"


def test_product_name_found_wherever_the_theme_puts_it(tmp_path):
    """Bench 2 false failures (Publisher h2 title, title in the theme's own <header>, body class 'card...')."""
    run, _ = _scan("title_layouts", tmp_path, allow_cart_flow=False)
    for c in run.cases:
        if c.suite in ("product", "journey"):
            assert c.verdict == "pass", (c.case_id, c.attempts[-1].error)
    pdp = {c.case_id: c for c in run.cases if c.suite == "product"}
    vase = next(c for k, c in pdp.items() if "ceramic" in k)
    got = next(ch for s in vase.attempts[-1].steps for ch in s.checks if ch["what"] == "product name shown on the page")
    assert "h2" in got["actual"] and "exact name" in got["actual"], got     # not the visually-hidden button label
    spoons = next(c for k, c in pdp.items() if "spoon" in k)
    got = next(ch for s in spoons.attempts[-1].steps for ch in s.checks if ch["what"] == "product name shown on the page")
    assert got["ok"] and "Wooden Spoon Set" in got["actual"], got


def test_product_page_without_a_name_fails(tmp_path):
    run, _ = _scan("no_title", tmp_path, allow_cart_flow=False)
    bad = [c for c in run.cases if c.suite == "product" and c.verdict == "confirmed_fail"]
    assert bad, [(c.case_id, c.verdict) for c in run.cases]
    assert all(c.attempts[-1].failed_step == "shows_title_price_image" for c in bad)
    assert "none" in bad[0].attempts[-1].error


def _on_page(mode, tmp_path, path, fn):
    """Open one page of the mock store in Radar's real browser session and run fn(ctx)."""
    from radar.core.browser import Browser
    from radar.checks.library import Ctx, Steps, _load
    srv, url = serve(mode)
    try:
        s = _settings(tmp_path)
        with Browser(s, "desktop") as b:
            with b.attempt(tmp_path, "probe") as sess:
                ctx = Ctx(sess, None, Steps())
                _load(ctx, url + path)
                return fn(ctx)
    finally:
        srv.shutdown()


def test_card_link_covered_in_the_middle_is_clicked_where_it_is_free(tmp_path):
    """theme-spotlight (bench 2): a layer covers the card link's centre. Playwright's own click hits the
    centre and is intercepted; Radar must click at the point it hit-tested and open the product."""
    from radar.checks.library import _pick, _click_picked, PRODUCT_HREF, _handle
    def go(ctx):
        got = _pick(ctx, "a[href]", PRODUCT_HREF, ["/products/ceramic-vase"])
        assert not got.get("none") and got["via"] == "link", got
        _click_picked(ctx, got)
        return _handle(ctx.sess.page.url)
    assert _on_page("card_layouts", tmp_path, "/collections/home-decor", go) == "ceramic-vase"


def test_card_link_under_an_image_slider_is_clicked_through_its_card(tmp_path):
    """An image slider sits over the whole card link and opens the product itself (shop129.example pattern)."""
    from radar.checks.library import _pick, _click_picked, PRODUCT_HREF, _handle
    def go(ctx):
        got = _pick(ctx, "a[href]", PRODUCT_HREF, ["/products/wooden-spoon-set"])
        assert not got.get("none") and got["via"] == "card", got
        _click_picked(ctx, got)
        return _handle(ctx.sess.page.url)
    assert _on_page("card_layouts", tmp_path, "/", go) == "wooden-spoon-set"


def test_journey_passes_on_real_card_layouts(tmp_path):
    run, _ = _scan("card_layouts", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "pass", j.attempts[-1].error


def test_no_card_found_says_why(tmp_path):
    from radar.checks.library import _pick, _why_none, PRODUCT_HREF
    def go(ctx):
        ctx.sess.evaluate("() => document.querySelectorAll('a.card').forEach(a => a.setAttribute('aria-hidden', 'true'))")
        return _why_none(_pick(ctx, "a[href]", PRODUCT_HREF, [], second_pass=False), "/")
    msg = _on_page("healthy", tmp_path, "/", go)
    assert msg.startswith("none on / (") and "hidden from shoppers" in msg, msg


class FakeLLM:
    """Stands in for gpt-4o-mini: answers by which prompt it gets, records what it was sent."""
    def __init__(self, triage_verdict="radar_problem", category="locator"):
        self.triage_verdict, self.category, self.seen = triage_verdict, category, []

    def __call__(self, url, headers, body):
        system = body["messages"][0]["content"]
        user = body["messages"][1]["content"]
        text = user if isinstance(user, str) else " ".join(p.get("text", "") for p in user if p.get("type") == "text")
        self.seen.append({"system": system, "text": text, "images": 0 if isinstance(user, str) else
                          sum(p.get("type") == "image_url" for p in user)})
        if "review FAILED" in system:
            ans = {"verdict": self.triage_verdict, "category": self.category, "reason": "fake triage", "evidence": "fake"}
        elif "read a product page" in system:
            m = re.search(r"\[(\d+)\] <\w+> \d+px 'Handmade Vase in Clay'", text)
            ans = {"index": int(m.group(1)) if m else None}
        elif "popup or overlay" in system:
            m = re.search(r"\[(\d+)\] <button> \"I'll pass\"", text)
            ans = {"index": int(m.group(1)) if m else None}
        else:
            ans = {"index": None, "confidence": 0}
        return {"choices": [{"message": {"content": json.dumps(ans)}}], "usage": {"prompt_tokens": 900, "completion_tokens": 30}}


def _fake_llm(**kw):
    f = FakeLLM(**kw)
    return f, LLMClient("openai", "gpt-4o-mini", 12, base_url="https://api.openai.com/v1", api_key="test", transport=f)


def test_triage_blames_radar_then_llm_finds_renamed_title_and_code_verifies(tmp_path):
    fake, llm = _fake_llm()
    run, d = _scan("renamed_title", tmp_path, llm=llm, allow_cart_flow=False)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass" and vase.healed_after_triage, (vase.verdict, vase.attempts[-1].error)
    assert vase.triage["verdict"] == "radar_problem"
    assert [a.ok for a in vase.attempts] == [False, False, True] and vase.attempts[-1].note.startswith("re-check")
    got = next(c for s in vase.attempts[-1].steps for c in s.checks if c["what"] == "product name shown on the page")
    assert "Handmade Vase in Clay" in got["actual"] and "LLM help, verified" in got["actual"]
    tri = next(x for x in fake.seen if "review FAILED" in x["system"])
    assert tri["images"] == 1 and "product name shown on the page" in tri["text"]    # saw the screenshot + assertions
    assert run.llm_usage["calls"] == len(fake.seen) and run.llm_usage["est_usd"] > 0


def test_without_llm_the_renamed_title_stays_a_failure(tmp_path):
    run, _ = _scan("renamed_title", tmp_path, allow_cart_flow=False)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "confirmed_fail" and vase.triage is None


def test_triage_confirms_real_store_problem_and_no_recheck(tmp_path):
    fake, llm = _fake_llm(triage_verdict="real_store_problem", category="store_bug")
    run, _ = _scan("cart_broken", tmp_path, llm=llm)
    cart = _case(run, "cart.")
    assert cart.verdict == "confirmed_fail" and cart.triage["verdict"] == "real_store_problem"
    assert len(cart.attempts) == 2 and not cart.healed_after_triage          # no re-check for real problems
    assert run.verdict == "down"


def test_unknown_overlay_closed_by_llm_pick_never_by_the_tempting_button(tmp_path):
    fake, llm = _fake_llm(category="popup_or_overlay")
    srv, url = serve("unknown_overlay")
    try:
        run, _ = scan(url, _settings(tmp_path), llm=llm, only_suites=["journey"])
    finally:
        srv.shutdown()
    j = _case(run, "journey.")
    # verdict rule (13 Oct): the model's overlay pick is the LAST rung inside the first attempt (a not-judged case
    # ends after one attempt, so there is no triage re-check to run it in); before: 2 failed attempts + triage + re-check
    assert j.verdict == "pass" and len(j.attempts) == 1 and not j.healed_after_triage, [(a.ok, a.error) for a in j.attempts]
    assert any("popup or overlay" in x["system"] for x in fake.seen)
    shots = [s.shot for s in j.attempts[-1].steps if s.shot]
    assert len(shots) >= 5                                      # a picture after every journey step


# ---------- bench 3 (5 Oct): each real-store cause as a mock mode ----------
def _journey_only(mode, tmp_path, **kw):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["journey"])[0]
    finally:
        srv.shutdown()


def test_hover_mega_menu_is_opened_by_hovering(tmp_path):
    j = _case(_journey_only("hover_menu", tmp_path), "journey.")
    assert j.verdict == "pass", j.attempts[-1].error
    assert "hovered the 'Shop' menu" in _steps(j)["click_into_collection"].detail


def test_brand_landing_homepage_is_crossed_in_one_hop(tmp_path):
    j = _case(_journey_only("brand_landing", tmp_path), "journey.")
    assert j.verdict == "pass", j.attempts[-1].error
    assert "went via 'Shop' (/pages/shop)" in _steps(j)["click_into_collection"].detail


def test_grid_rerendered_under_the_click_is_clicked_again(tmp_path):
    j = _case(_journey_only("rerender_grid", tmp_path), "journey.")
    assert j.verdict == "pass", [(a.ok, a.error) for a in j.attempts]
    assert "clicked again" in _steps(j)["click_into_product"].detail


def test_product_link_opening_a_new_tab_is_followed(tmp_path):
    """shop115.example (new30f) + shop146.example (new30c), 10 Oct: clicking the product card left the collection page as it was,
    on every attempt. A link that opens the product in a new tab works for a shopper: the journey follows it."""
    j = _case(_journey_only("new_tab_cards", tmp_path), "journey.")
    assert j.verdict == "pass", [(a.ok, a.error) for a in j.attempts]
    st = _steps(j)
    assert "/products/" in st["click_into_product"].detail and "new tab" in st["click_into_product"].detail


def test_one_shopify_marker_is_checked_again_before_not_shopify(tmp_path):
    """shop120.example (new30f, 10 Oct): one homepage load showed a single Shopify marker and Radar called the store 'not
    Shopify' while the other device found a healthy Shopify store. A store is one platform: Radar loads it once more."""
    run, _ = _scan("stripped_first_home", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, run.notes)
    assert any("loaded it again" in n for n in run.notes), run.notes


def _product_only(mode, tmp_path, **kw):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, allow_cart_flow=False, **kw), only_suites=["product"])[0]
    finally:
        srv.shutdown()


def test_icon_only_popup_is_closed_never_the_promo_button(tmp_path):
    run = _product_only("icon_popup", tmp_path)
    assert all(c.verdict == "pass" for c in run.cases), [(c.case_id, c.attempts[-1].error) for c in run.cases]


def test_price_only_in_a_sticky_bar_is_found_after_scrolling(tmp_path):
    run = _product_only("sticky_price", tmp_path)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", vase.attempts[-1].error


def test_catalog_product_hidden_from_shoppers_is_a_warning_and_the_next_product_is_tested(tmp_path):
    for mode, words in (("hidden_product", "redirects to / (in the store's catalog but hidden from shoppers)"),
                        ("notfound_product", "but the page does not exist"),
                        ("unavailable_product", "currently unavailable"),           # shop040.example, bench 4
                        ("home_at_product_url", "page shows other content"),       # shop116.example (headless), bench 4
                        ("late_redirect_product", "redirects to / shortly after loading")):   # shop116.example, 14 Oct
        run = _product_only(mode, tmp_path / mode, max_products=1)
        vase = _case(run, "product.pdp.ceramic")
        assert vase.verdict == "pass", (mode, vase.attempts[-1].error)
        st = _steps(vase)
        assert st["loads"].status == "warn" and words in st["loads"].error, (mode, st["loads"].error)
        assert st["loads_next_catalog_product_1"].status == "pass"
        assert "wooden-spoon-set" in st["product_identified"].detail.lower() or "Wooden Spoon" in st["product_identified"].detail


def test_product_meta_tags_are_judged_on_the_next_product_when_the_first_page_is_gone(tmp_path):
    """shop143.example (full 36 verification run 38379683273, desktop): the first catalog product's page answered 404. The
    product test warned and tested the next product (right), but health.meta.pdp opened the same URL and hard-failed:
    the same store fact counted twice and the store went 'degraded'. The meta check judges the product-page
    template, so it moves on to the next catalog product the same way."""
    run = _info("notfound_product", tmp_path, suites=("health",))
    meta = _case(run, "health.meta.pdp")
    st = _steps(meta)
    assert meta.verdict == "pass", (meta.attempts[-1].error, [(s.name, s.status, s.error) for s in meta.attempts[-1].steps])
    assert st["loads"].status == "warn" and "page does not exist" in st["loads"].error, st["loads"].error
    assert st["loads_next_catalog_product_1"].status == "pass"
    assert st["title"].status == "pass" and "Spoon" in st["title"].detail, st["title"].detail


def test_product_sold_out_since_the_catalog_listed_it_is_skipped_for_the_next_one(tmp_path):
    """shop024.example (cycle 34, both devices): products.json listed the hoppers in stock; their .js and page said
    SOLD OUT ('an in-stock variant exists: got none available' -> confirmed_fail). The product test now tests the next
    in-stock catalog product and says why (info). The last candidate is never skipped."""
    run = _product_only("stale_catalog", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)
    assert vase.verdict == "pass", (vase.attempts[-1].error, [(s.name, s.status, s.error) for s in vase.attempts[-1].steps])
    assert st["sold_out_since_listed_0"].status == "info" and "0 of 2 variant(s) available" in st["sold_out_since_listed_0"].detail
    assert "Wooden Spoon" in st["product_identified"].detail


def test_a_sold_out_product_with_no_in_stock_one_to_test_instead_is_tagged_not_failed(tmp_path):
    """shop024.example (13 Oct, on the dashboard: '3 things are broken' per device, all three sold-out product pages).
    Anmol: a sold-out product is not broken and not a warning; tag it. Before: the last candidate was never skipped, so
    'an in-stock variant exists: got none available' -> confirmed_fail."""
    run = _product_only("stale_catalog_all", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)
    assert vase.verdict == "pass", (vase.attempts[-1].error, [(s.name, s.status, s.error) for s in vase.attempts[-1].steps])
    assert st["sold_out_product"].status == "info" and "sold out" in st["sold_out_product"].detail
    assert st["shows_title_price_image"].status == "pass" and st["shows_sold_out"].status == "pass"
    assert "variant_ready" not in st and "buy_button_ready" not in st


def test_pack_of_two_picks_each_item_size_in_its_own_picker(tmp_path):
    """shop042.example (cycle 34, both devices): a 'pack of 2' product with ONE option whose values join both shirts'
    sizes ('S / 38 / S / 38'); the page shows two size pickers labelled 'S', 'M', ... v0.19: 'variant selected like a
    shopper: expected ... (S / 38 / S / 38), got  after choosing nothing (no matching picker)'. Radar now picks the
    value's parts like a shopper, one control per picker (the second 'S' is the second picker's)."""
    run = _product_only("pack_of_two", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", (vase.attempts[-1].error, [(s.name, s.status, s.error) for s in vase.attempts[-1].steps])
    k = next(k for k in _checks(vase) if k["what"] == "variant selected like a shopper")
    assert k["ok"] and k["actual"].startswith("210 after choosing button S, button S"), k


def test_product_page_without_its_own_buy_form_says_so(tmp_path):
    """Verdict rule (13 Oct): NOT JUDGED (case 'blocked'), with the same facts as before: no add-to-cart form for
    this product, and whose the forms on the page are. Before: confirmed_fail."""
    run = _product_only("no_buy_form", tmp_path)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked", (vase.verdict, vase.attempts[-1].error)
    assert vase.attempts[-1].error.startswith("not judged: add-to-cart control for THIS product")
    assert "no add-to-cart form for this product" in vase.attempts[-1].error
    assert "belong to other products' cards" in vase.attempts[-1].error


def test_main_buy_button_in_a_quick_add_named_container_behind_a_popup(tmp_path):
    """shop083.example (bench 3): the product's OWN button lives in a 'quick-add-container' with no /cart/add form,
    and an icon-only popup covers the page. Old rule excluded it by class name."""
    srv, url = serve("quick_named_main")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["product", "cart"])[0]
    finally:
        srv.shutdown()
    assert all(c.verdict == "pass" for c in run.cases), [(c.case_id, c.attempts[-1].error) for c in run.cases]
    buy = next(s for c in run.cases if c.suite == "product" for s in c.attempts[-1].steps if s.name == "buy_button_ready")
    assert "form.cart-form" in str(buy.detail), buy.detail
    cart = _case(run, "cart.")
    got = next(ch for s in cart.attempts[-1].steps for ch in s.checks if ch["what"] == "product added to cart")
    assert got["ok"], got


def test_search_word_from_a_hidden_product_falls_back_to_a_second_word(tmp_path):
    srv, url = serve("search_misses")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["search"])[0]
    finally:
        srv.shutdown()
    c = _case(run, "search.")
    assert c.verdict == "pass", c.attempts[-1].error
    st = _steps(c)
    assert st["returns_relevant_products"].status == "warn" and "ceramic" in st["returns_relevant_products"].error
    assert st["returns_relevant_products_other_word"].status == "pass"


@pytest.mark.parametrize("mode", ["search_app", "search_app_popular"])
def test_search_app_that_renders_results_late_is_waited_for(tmp_path, mode):
    """shop025.example + shop059.example (empty search page at 0.8 s) and shop007.example (placeholder 'popular'
    products) in the new30b held-out run, 9 Oct: the store's search app renders the real results seconds later."""
    srv, url = serve(mode)
    try:
        run = scan(url, _settings(tmp_path), only_suites=["search"])[0]
    finally:
        srv.shutdown()
    c = _case(run, "search.")
    assert c.verdict == "pass", c.attempts[-1].error
    st = _steps(c)
    assert st["returns_relevant_products"].status == "pass", st["returns_relevant_products"].error
    assert "search app" in st["returns_relevant_products"].detail


def test_search_app_that_renders_only_after_a_scroll_is_scrolled(tmp_path):
    """shop141.example desktop (new30c held-out run, 10 Oct): title 'Search: 513 results found for "sonor"', the search app's
    results area stayed a grey block for 10 s. A shopper scrolls; Radar now scrolls the results area and waits again."""
    srv, url = serve("search_app_scroll")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["search"])[0]
    finally:
        srv.shutdown()
    c = _case(run, "search.")
    assert c.verdict == "pass", c.attempts[-1].error
    st = _steps(c)
    assert st["returns_relevant_products"].status == "pass", st["returns_relevant_products"].error
    assert "scroll" in st["returns_relevant_products"].detail


def test_search_app_that_never_renders_is_a_warning_when_shopify_search_finds_the_word(tmp_path):
    """shop141.example (both devices) + shop105.example mobile (new30c held-out run, 10 Oct): Shopify's own count in the title
    ('1000 results found for "zircon"'), but the search app never filled the results area for Radar's browser. Shopify's
    own search (/search/suggest.json) finds the word, so search works on the store; what Radar cannot prove is the
    app's rendering: a WARNING with that evidence, not a failure."""
    srv, url = serve("search_app_never")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["search"])[0]
    finally:
        srv.shutdown()
    c = _case(run, "search.")
    assert c.verdict != "confirmed_fail" and c.verdict != "fail", c.attempts[-1].error
    steps = [s for a in c.attempts for s in a.steps]
    warn = [s for s in steps if s.status == "warn" and "did not render" in (s.error or "")]
    assert warn, [(s.name, s.status, s.error) for s in steps]
    assert "suggest.json" in warn[0].error or "Shopify's own search" in warn[0].error
    assert not [s for s in steps if s.status == "fail"], [(s.name, s.error) for s in steps]


def test_theme_scripts_delayed_until_the_first_interaction_run(tmp_path):
    """shop059.example + shop007.example (new30b and the 9 Oct re-run): a speed app holds every script until the
    shopper first moves / touches / scrolls; Radar never did, so html stayed 'no-js', the price stayed hidden and the
    search app never rendered. A shopper moves the mouse; so does Radar, then the page is read."""
    from radar.runner.executor import scan_devices
    srv, url = serve("delayed_scripts")
    try:
        runs = [r for r, _ in scan_devices(url, _settings(tmp_path), only_suites=["product", "search"])]
    finally:
        srv.shutdown()
    assert [r.device for r in runs] == ["desktop", "mobile"]
    bad = [(r.device, c.case_id, c.attempts[-1].error) for r in runs for c in r.cases if c.verdict != "pass"]
    assert not bad, bad
    assert all({c.suite for c in r.cases} == {"product", "search"} for r in runs)


def test_store_that_holds_scripts_for_linux_pagespeed_bots_shows_the_emulated_shopper_the_full_page(tmp_path):
    """shop025.example, shop007.example, shop059.example (new30b + re-runs, 9 Oct): a speed snippet treats any
    browser reporting navigator.platform 'Linux x86_64' as Google PageSpeed and never runs the theme's scripts: no
    price, no search results. GitHub's machines are Linux, and Playwright's device emulation left the platform at
    'Linux x86_64' even for the Pixel 7. Radar now reports the platform of the device it emulates (desktop: Windows
    Chrome, mobile: Pixel 7 Android), the same as the User-Agent it sends (which still names BugRadar)."""
    from radar.runner.executor import scan_devices
    srv, url = serve("pagespeed_gate")
    try:
        runs = [r for r, _ in scan_devices(url, _settings(tmp_path), only_suites=["product", "search"])]
    finally:
        srv.shutdown()
    assert [r.device for r in runs] == ["desktop", "mobile"]
    bad = [(r.device, c.case_id, c.attempts[-1].error) for r in runs for c in r.cases if c.verdict != "pass"]
    assert not bad, bad
    assert all({c.suite for c in r.cases} == {"product", "search"} for r in runs)


@pytest.mark.parametrize("mode", ["drawer_form_first", "upsell_forms_first"])
def test_hidden_drawer_and_upsell_forms_never_taken_for_the_product_form(tmp_path, mode):
    """shop100.example + shop129.example (bench 4): hidden cart-drawer / upsell forms named product_form / shopify-product-form
    come first in the DOM, one with ANOTHER product's variant (shop100), others with an empty id (shop129). v0.8 read
    them as the product's form: 'expected 201, got 301' / 'got  after choosing radio Small'. The own form decides."""
    run = _product_only(mode, tmp_path)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", vase.attempts[-1].error
    checks = {c["what"]: c for s in vase.attempts[-1].steps for c in s.checks}
    assert checks["variant selected like a shopper"]["ok"] and "radio Small" in checks["variant selected like a shopper"]["actual"]
    run, _ = _scan(mode, tmp_path / "cart")
    cart = _case(run, "cart.")
    assert cart.verdict == "pass", cart.attempts[-1].error


def test_price_only_in_an_element_hidden_on_this_screen_fails_and_says_where(tmp_path):
    """shop084.example (bench 4): on desktop the only price is in a mobile-only sticky bar. A shopper sees no
    price, so the test fails; the message says the price is only in a hidden element (not 'Radar looked wrong')."""
    run = _product_only("price_desktop_hidden", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "confirmed_fail"
    err = vase.attempts[-1].error
    assert "selected variant price shown" in err and "only inside a hidden element" in err and "hidden-lap-and-up" in err, err


def test_store_refusing_radar_is_blocked_with_the_reason_not_unsupported(tmp_path):
    """shop040.example (bench 5): HTTP 423 'This store is unavailable' to Radar. v0.9 said 'unsupported' (not Shopify)."""
    run, _ = _scan("store_refuses", tmp_path)
    assert run.verdict == "blocked", run.verdict
    assert any("HTTP 423" in n and "This store is unavailable" in n for n in run.notes), run.notes


def test_card_clicked_where_it_is_after_the_page_relays_out(tmp_path):
    """shop017.example (bench 5): the page re-lays out ~20 ms after Radar scrolls a card into view; v0.9 clicked
    the old point and opened the card above/below. Every attempt must open the product that was picked."""
    run = scan_journey = None
    srv, url = serve("shift_after_scroll")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["journey"])[0]
    finally:
        srv.shutdown()
    j = _case(run, "journey.")
    assert j.verdict == "pass", [(a.n, a.error) for a in j.attempts]
    assert len(j.attempts) == 1, [(a.n, a.error) for a in j.attempts]


def test_every_request_says_bugradar_with_a_normal_chrome_name(tmp_path):
    """6 Oct: pages AND Radar's own data requests (/products/x.js, /cart.js) carry the Chrome name + BugRadar;
    never 'HeadlessChrome', never without BugRadar. --plain-ua sends BugRadar only."""
    from tests.mockstore.server import Handler
    Handler.SEEN_UA.clear()
    _product_only("healthy", tmp_path / "browser", max_products=1)
    seen = {u for u in Handler.SEEN_UA if u}
    assert seen and all(u.endswith("BugRadar/0.1 (+bugradar.in)") and "Chrome/" in u and "HeadlessChrome" not in u
                        for u in seen), seen
    Handler.SEEN_UA.clear()
    _product_only("healthy", tmp_path / "plain", max_products=1, ua_style="plain")
    assert {u for u in Handler.SEEN_UA if u} == {"BugRadar/0.1 (+bugradar.in)"}, Handler.SEEN_UA


# ---------- bench 8 (6 Oct): Radar's OWN network dropped mid-bench ----------
DEAD = ("http://127.0.0.1:9/",)          # nothing listens: the probe fails = Radar offline


def _scan_net_drop(tmp_path, probes):
    """The store answers the journey, then goes silent (connection refused), like every store did when the Mac's
    Wi-Fi dropped at 14:51 IST in bench 8."""
    from radar.core.network import reset_cache
    reset_cache()
    srv, url = serve("healthy")
    n = {"a": 0}

    def hook(evt, d):
        if evt == "attempt":
            n["a"] += 1
            if n["a"] == 1:
                srv.shutdown()
                srv.server_close()
    try:
        return scan(url, _settings(tmp_path, net_probe_urls=probes), progress=hook)
    finally:
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass


def test_radar_losing_its_own_network_never_blames_the_store(tmp_path):
    """v0.12 called the store DOWN with 10 confirmed failures (reproduced on the v0.12 copy before the fix)."""
    from radar.core.storage import Storage
    run, d = _scan_net_drop(tmp_path, DEAD)
    assert run.verdict == "no_network", (run.verdict, [(c.case_id, c.verdict) for c in run.cases])
    assert not any(c.verdict == "confirmed_fail" for c in run.cases)
    assert _case(run, "journey.").verdict == "pass"                     # what ran before the drop still counts
    assert run.cases[-1].verdict == "no_network"                         # the run stopped at the first lost test
    assert any("Radar lost its OWN internet connection" in n and "tests not run" in n for n in run.notes), run.notes
    assert Storage(tmp_path).incidents(run.site_id) == []               # no incident opened against the store
    assert json.loads((d / "run.json").read_text())["verdict"] == "no_network"


def test_store_dying_while_radar_is_online_is_still_down(tmp_path):
    """The other half of the rule: if Radar IS online, a store that stops answering is a real outage."""
    probe, purl = serve("healthy")
    try:
        run, _ = _scan_net_drop(tmp_path, (purl + "/",))
    finally:
        probe.shutdown()
    assert run.verdict == "down", run.verdict
    assert any(c.verdict == "confirmed_fail" for c in run.cases)


def test_homepage_unreachable_says_radar_offline_or_store_unreachable(tmp_path):
    from radar.core.network import reset_cache
    reset_cache()
    dead_store = "http://127.0.0.1:9"
    run, _ = scan(dead_store, _settings(tmp_path / "off", net_probe_urls=DEAD))
    assert run.verdict == "no_network", (run.verdict, run.notes)
    assert not any("robots.txt not readable" in n for n in run.notes)
    probe, purl = serve("healthy")
    try:
        run2, _ = scan(dead_store, _settings(tmp_path / "on", net_probe_urls=(purl + "/",)))
    finally:
        probe.shutdown()
    # Radar online, store silent: robots.txt has no answer -> RFC 9309 'do not crawl' -> BLOCKED with the reason
    assert run2.verdict == "blocked", (run2.verdict, run2.notes)
    assert any("RFC 9309" in n for n in run2.notes), run2.notes


def test_robots_txt_server_error_means_do_not_crawl(tmp_path):
    """RFC 9309: robots.txt 5xx / no answer = complete disallow. v0.12 treated it as allow-all."""
    run, _ = _scan("robots_500", tmp_path)
    assert run.verdict == "blocked" and run.sitemap_summary["access"] == "robots_unreachable", run.verdict
    assert run.cases == []
    assert any("HTTP 500" in n and "RFC 9309" in n for n in run.notes), run.notes


def _down_scan(mode, tmp_path, monkeypatch, **kw):
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    srv, url = serve(mode)
    try:
        run, _ = scan(url, _settings(tmp_path, **kw))
    finally:
        srv.shutdown()
    return run, getattr(srv, "down_hits", [])


def test_a_whole_store_down_is_unreachable_on_a_daily_check(tmp_path, monkeypatch):
    """22 Oct: every request 503, robots.txt included. Before: robots.txt silent -> 'blocked' (RFC 9309) -> the dashboard
    filed 'not tested': no problem, no 🔴, for the biggest outage there is."""
    run, hits = _down_scan("all_down", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "unreachable" and run.sitemap_summary["access"] == "unreachable", (run.verdict, run.notes)
    assert run.cases == []
    assert run.notes[0].startswith("The store didn't answer at all: its homepage didn't load, tried 4 times"), run.notes
    assert "homepage: HTTP 503 x3, browser: HTTP 503" in run.notes[0], run.notes
    assert "robots.txt: HTTP 503, tried 3 times" in run.notes[0] and len(run.notes[0]) < 300, run.notes
    # robots.txt 3x, the homepage 3x by the HTTP client and once by Chromium; nothing else (no scripts, no images)
    assert hits == ["/robots.txt"] * 3 + ["/"] * 3 + ["/ (browser)"], hits
    from tools import upload_dashboard as up
    site = up.to_payload(run.to_dict(), tmp_path, "", None)["results"][0]
    assert (site["key"], site["status"]) == (up.SITE_KEY, "failed"), site
    assert "(" not in site["reason"] and site["error"] == run.notes[0], site


def test_a_whole_store_down_stays_not_tested_on_a_free_check(tmp_path, monkeypatch):
    """Free checks and benches don't ask for the homepage once robots.txt is silent: unchanged, 'blocked'."""
    run, hits = _down_scan("all_down", tmp_path, monkeypatch)
    assert run.verdict == "blocked" and run.sitemap_summary["access"] == "robots_unreachable", (run.verdict, run.notes)
    assert set(hits) == {"/robots.txt"}, hits
    assert run.sitemap_summary["store_up_robots_down"] is None          # free checks: still plain "not tested"


def test_robots_txt_down_but_homepage_up_is_not_an_outage(tmp_path, monkeypatch):
    """Only robots.txt fails: the store is open to shoppers. Still 'do not crawl' (blocked, no alert), and the note
    says the homepage answers."""
    run, _ = _down_scan("robots_500", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "blocked" and run.sitemap_summary["access"] == "robots_unreachable", (run.verdict, run.notes)
    assert run.cases == []
    assert "The homepage answers (HTTP 200), so the store is open to shoppers" in run.notes[0], run.notes
    assert "RFC 9309" in run.notes[0] and len(run.notes[0]) < 300, run.notes
    # the dashboard shows it as a warning the owner can act on (22 Oct), never a problem / alert
    from tools import upload_dashboard as up
    assert run.sitemap_summary["store_up_robots_down"] == 200
    site = up.to_payload(run.to_dict(), tmp_path, "", None)["results"][0]
    assert site["status"] == "warning" and "robots.txt file isn't loading" in site["reason"], site


def test_robots_and_homepage_down_is_unreachable_even_if_other_pages_work(tmp_path, monkeypatch):
    run, hits = _down_scan("robots_500_home_down", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "unreachable", (run.verdict, run.notes)
    assert hits.count("/") == 3 and hits.count("/ (browser)") == 1, hits


def test_a_firewall_that_drops_radars_http_client_is_not_an_outage(tmp_path, monkeypatch):
    """Review, 22 Oct: robots.txt and the homepage fail for Playwright's own HTTP client while Chromium gets the page:
    Chromium has the last word, the store is up (never a false 🔴)."""
    run, hits = _down_scan("robots_500_client_dropped", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "blocked" and run.sitemap_summary["access"] == "robots_unreachable", (run.verdict, run.notes)
    assert "The homepage answers (HTTP 200)" in run.notes[0], run.notes
    assert hits.count("/ (browser)") == 1, hits
    assert not any(h.startswith(("/cdn", "/products", "/collections")) for h in hits), hits   # only the page itself


def test_a_homepage_that_redirects_forever_is_an_answer_not_an_outage(tmp_path, monkeypatch):
    run, hits = _down_scan("robots_500_home_loop", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "blocked", (run.verdict, run.notes)
    assert "The store's server answers (HTTP 302)" in run.notes[0], run.notes
    assert hits.count("/") == 1, hits                    # the redirect is not followed


def test_a_bot_protection_page_sent_with_503_is_not_an_outage(tmp_path, monkeypatch):
    run, _ = _down_scan("robots_500_home_challenge", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "blocked", (run.verdict, run.notes)
    assert "a bot-protection page" in run.notes[0], run.notes


def test_a_store_that_refuses_every_connection_is_unreachable_on_a_daily_check(tmp_path, monkeypatch):
    from radar.core.browser import Session
    from radar.core.network import reset_cache
    reset_cache()
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    probe, purl = serve("healthy")
    try:
        run, _ = scan("http://127.0.0.1:9", _settings(tmp_path, net_probe_urls=(purl + "/",), check_store_down=True))
    finally:
        probe.shutdown()
    assert run.verdict == "unreachable", (run.verdict, run.notes)
    assert "ECONNREFUSED" in run.notes[0] and run.notes[0].startswith("The store didn't answer at all"), run.notes


def test_radar_going_offline_during_the_homepage_check_is_not_blamed_on_the_store(tmp_path, monkeypatch):
    import radar.discovery.discover as disc
    answers = iter([True, False])                       # online when robots.txt failed, offline after the homepage tries
    monkeypatch.setattr(disc, "online", lambda *a, **k: next(answers, False))
    resets = []
    monkeypatch.setattr(disc, "reset_cache", lambda: resets.append(1))
    run, _ = _down_scan("all_down", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "no_network", (run.verdict, run.notes)
    assert resets == [1]                                # asked fresh, not from the 30 s 'online' cache


def test_an_error_that_says_radars_own_network_dropped_is_never_blamed_on_the_store(tmp_path, monkeypatch):
    """The tries said ENETUNREACH / ERR_INTERNET_DISCONNECTED: no_network even if the connection is back by the end."""
    import radar.discovery.discover as disc
    monkeypatch.setattr(disc, "online", lambda *a, **k: True)
    monkeypatch.setattr(disc, "store_answers", lambda *a, **k: disc.StoreAnswer(
        up=False, status=None, tries=["connect ENETUNREACH 1.2.3.4:443"] * 3 + ["browser: net::ERR_INTERNET_DISCONNECTED"],
        secs=200.0, offline=True))
    run, _ = _down_scan("all_down", tmp_path, monkeypatch, check_store_down=True)
    assert run.verdict == "no_network", (run.verdict, run.notes)


def test_missing_robots_txt_allows_everything(tmp_path):
    run, _ = _scan("robots_404", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    assert any("no robots.txt" in n for n in run.notes), run.notes


def test_bench_does_not_start_stores_while_radar_is_offline(tmp_path):
    from radar.bench import run_bench
    a, url_a = serve("healthy")
    said = []
    try:
        out = run_bench([(url_a, True)], _settings(tmp_path, net_probe_urls=DEAD), workers=1, progress=said.append)
    finally:
        a.shutdown()
    data = json.loads((out / "bench.json").read_text())
    assert data["rows"][0]["verdict"] == "no_network" and data["totals"]["tested"] == 0
    assert data["totals"]["no_network"] == 1
    assert any("no internet connection" in s for s in said), said
    assert "Radar offline" in (out / "bench.html").read_text()


def test_popup_inside_shadow_dom_is_closed_by_its_x_and_the_journey_passes_first_try(tmp_path):
    """shop083.example (bench 9): the YourLio promo popup renders inside #chat-widget's shadow root and appears after the
    collection page loads; v0.13 could not see it, the click on the product card was intercepted -> FLAKY journey."""
    srv, url = serve("shadow_popup")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["journey"])[0]
    finally:
        srv.shutdown()
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(a.n, a.error) for a in j.attempts]
    closed = [c for s in j.attempts[0].steps for c in s.checks if c["what"] == "popup popup closed"]
    assert closed and closed[0]["actual"].startswith("clicked 'close' on:") and "bomb size" in closed[0]["actual"], closed


def test_card_name_that_opens_another_product_goes_on_via_its_other_link_with_a_warning(tmp_path):
    """shop102.example phone (new30x, 4 runs DOWN) + shop090.example phone (new30z3, flaky): tapping a card's name opened the
    neighbouring product. A shopper goes back and taps the product again (its picture): the journey goes on, and the
    miswired link is a store WARNING with the evidence."""
    j = _case(_scan_small("title_opens_neighbour", tmp_path, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    w = _steps(j)["every_product_link_opens_the_product"]
    assert w.status == "warn" and "opened another product" in w.error, (w.status, w.error)


@pytest.mark.parametrize("mode", ["body_drawer_class", "grid_quick_add_class"])
def test_cart_drawer_words_in_the_body_class_do_not_hide_every_card(tmp_path, mode):
    """shop048.example (new31b, both devices NOT JUDGED, '44 links: 44 inside cart drawer / quick-add') + shop091.example
    (new31a): the theme puts 'quick-add-enabled cart-drawer-active' on <body>, so every card matched the drawer rule."""
    # + the grid's own container carrying a 'quick-add' class (re-test: 'div.product-grid-container', 'ul.grid')
    j = _case(_scan_small(mode, tmp_path, suites=["journey"]), "journey.")
    assert j.verdict == "pass", _fails(j)


def test_product_card_in_a_marquee_that_never_stops_moving_is_clicked(tmp_path):
    """shop117.example desktop (new30z1, 3 attempts DOWN): the cards ride a marquee that never stops, and the click waited for
    a still card until it timed out. A shopper taps the card where it is."""
    j = _case(_scan_small("marquee_cards", tmp_path, suites=["journey"]), "journey.")
    assert j.verdict == "pass", _fails(j)


def test_dead_product_image_link_the_name_opens_it_journey_passes_with_a_store_warning(tmp_path):
    """shop068.example (bench 10): on the homepage slider the product IMAGE link does nothing when clicked (the theme's
    script cancels mousedown/click); the product NAME opens it. v0.14 clicked the image twice and failed the journey
    (FLAKY: the retry happened to go via a collection grid). A shopper clicks the name: journey passes, the dead link
    is a store warning with the evidence."""
    srv, url = serve("dead_image_link")
    try:
        run = scan(url, _settings(tmp_path), only_suites=["journey"])[0]
    finally:
        srv.shutdown()
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(a.n, a.error) for a in j.attempts]
    st = _steps(j)
    assert "product name opened it" in st["click_into_product"].detail, st["click_into_product"].detail
    w = st["every_product_link_opens_the_product"]
    assert w.status == "warn" and "IMAGE link" in w.error and "did nothing when clicked" in w.error, (w.status, w.error)


# ---------- bench 11 (7 Oct): transient misses on two stores each ----------
def test_store_data_answering_empty_once_is_retried_not_a_failure(tmp_path):
    """shop095.example: /products/x.js answered an empty body once (JSON error); shop002.example: a timeout once.
    Both made the journey FLAKY in v0.15. Radar now retries the data request: every case passes on its first attempt."""
    run, _ = _scan("flaky_data", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, [a.error for a in c.attempts]) for c in run.cases]
    assert all(len(c.attempts) == 1 for c in run.cases), [(c.case_id, len(c.attempts)) for c in run.cases]


def test_robots_txt_failing_twice_then_answering_is_read_on_the_third_try(tmp_path):
    """shop083.example / shop129.example: robots.txt gave no answer on two quick tries, so v0.15 blocked the whole store."""
    run, _ = _scan("robots_500_twice", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, run.notes)
    assert run.sitemap_summary["robots_loaded"] is True


# ---------- held-out run (7 Oct, 30 never-seen stores): buy controls a shopper uses but Radar missed ----------
def test_buy_button_shown_only_in_a_sticky_bar_after_scrolling_is_found(tmp_path):
    """shop034.example: the product form's own button is hidden on desktop; 'ADD TO CART' appears in a sticky bar
    once the shopper scrolls. v0.16 failed all 3 products ('could not find add_to_cart')."""
    run = _product_only("sticky_buy_only", tmp_path, max_products=2)
    assert all(c.verdict == "pass" for c in run.cases), [(c.case_id, c.attempts[-1].error) for c in run.cases]
    st = _steps(_case(run, "product.pdp."))
    assert "sticky bar" in st["buy_button_ready"].detail, st["buy_button_ready"].detail


def test_div_buy_control_named_for_this_product_is_found_and_adds_the_right_product(tmp_path):
    """shop107.example: the buy control is a <div data-product-handle=...> 'ADD TO BAG', no Shopify cart form, and other
    products' 'Add to Bag' buttons come first on the page. v0.16 failed all 3 products. The cart test proves that
    clicking it adds THIS product, not a recommended one."""
    run, _ = _scan("div_buy_control", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not bad, bad
    st = _steps(_case(run, "product.pdp."))
    assert "pdp-addtobag-btn" in st["buy_button_ready"].detail and "data-product-handle" in st["buy_button_ready"].detail, \
        st["buy_button_ready"].detail


def test_hidden_buttonless_form_falls_back_to_the_pages_own_buy_control(tmp_path):
    """shop066.example (new30p) + shop031.example (new30t): NOT JUDGED 'a form for this product but no buy button Radar
    could use (the form holds: no button in the form (form hidden))'. The page's own buy control rule ran only when the
    page had no form at all; a hidden, buttonless form now counts as none."""
    run, _ = _scan("hidden_form_app_button", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not bad, bad
    assert "pdp-addtobag-btn" in _steps(_case(run, "product.pdp."))["buy_button_ready"].detail


def test_per_unit_price_of_a_multi_unit_variant_counts_as_shown(tmp_path):
    """shop088.example (new30w, both devices DOWN): '₹1,649 / Bottle' for the 2-bottle variant at ₹3,298."""
    run = _product_only("per_unit_price", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", (vase.verdict, vase.attempts[-1].error)
    assert "per-unit price" in str(_steps(vase)["shows_title_price_image"].checks)


def test_product_without_any_image_in_its_data_is_a_warning(tmp_path):
    """shop051.example (new30v) + shop003.example (new30u): NOT JUDGED 'no image ≥150px' on book pages that have
    no picture at all; the store's own product data lists no image either = a WARNING with that evidence."""
    run = _product_only("no_product_images", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)["shows_title_price_image"]
    assert vase.verdict != "blocked" and st.status == "warn" and "no image in the store's own data" in st.error, \
        (vase.verdict, st.status, st.error)


def test_theme_span_add_to_cart_is_used_when_the_form_is_hidden(tmp_path):
    """shop012.example (new30v): 'not judged ... buy-like controls on the page: <span.custom-add-to-cart-btn> "Add to
    Cart"'. The page's only enabled exact 'Add to cart' is used; the cart check proves what it adds."""
    run, _ = _scan("span_add_to_cart", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not bad, bad


@pytest.mark.parametrize("mode", ["disabled_form_enabled_bar", "disabled_form_icon_bar"])
def test_disabled_form_button_with_an_enabled_add_to_cart_elsewhere_passes(tmp_path, mode):
    """shop044.example (new30v, 3 products, both devices): 'variant selected ... but the buy button is still disabled'
    while the page shows an enabled Add to cart. The enabled one is what a shopper uses."""
    # shop122.example phone (new30z5): the sticky bar's add-to-cart is an icon with no words (disabled_form_icon_bar)
    run, _ = _scan(mode, tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not bad, bad


def test_product_name_hidden_on_phones_is_a_warning_not_a_failure(tmp_path):
    """shop054.example phone (new31c, DOWN 3 attempts): the name is in a desktop-only heading, phones see a tagline;
    price, picture and data are right. On a phone that is a WARNING with the reason, never a failure."""
    srv, url = serve("name_hidden_on_phone")
    try:
        run = scan(url, _settings(tmp_path, allow_cart_flow=False, max_products=1), device="mobile", only_suites=["product"])[0]
    finally:
        srv.shutdown()
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)["shows_title_price_image"]
    assert vase.verdict != "confirmed_fail" and st.status == "warn" and "hidden on this screen size" in st.error, \
        (vase.verdict, st.status, st.error)


def test_buy_button_waiting_for_the_shoppers_photo_is_not_tested(tmp_path):
    """shop101.example (new31d, both devices DEGRADED): a personalised mouse pad whose 'Add to cart' stays disabled until the
    shopper uploads a photo. Radar never uploads: 'not tested' with the reason."""
    run = _product_only("needs_photo_upload", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "not tested" in vase.attempts[-1].error and "photo" in vase.attempts[-1].error.lower(), \
        (vase.verdict, vase.attempts[-1].error)


def test_buy_button_waiting_for_the_shoppers_own_measurements_is_not_tested(tmp_path):
    """shop075.example (new30z5, both devices DEGRADED): a wallpaper mural whose 'Add to cart' stays disabled until the
    shopper types the wall's width and height. Radar never fills forms: 'not tested' with the fields named."""
    run = _product_only("needs_dimensions", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "not tested" in vase.attempts[-1].error and "width" in vase.attempts[-1].error.lower(), \
        (vase.verdict, vase.attempts[-1].error)


@pytest.mark.parametrize("mode,why", [("marketplace_hidden_cart", "amazon"), ("customiser_product", "customi")])
def test_products_sold_elsewhere_or_through_a_builder_are_not_tested(tmp_path, mode, why):
    """shop032.example (new31a, NOT JUDGED): the price shows but the cart buttons are hidden and the only buy control is
    'View On Amazon'. shop086.example (new31a, DOWN): the product page is a custom-art builder with no price and a disabled
    'Continue to Customize'. Both are 'not tested' with the reason."""
    run = _product_only(mode, tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "not tested" in vase.attempts[-1].error \
        and why in vase.attempts[-1].error.lower(), (vase.verdict, vase.attempts[-1].error)


def test_buy_button_waiting_for_the_shoppers_picks_is_not_tested(tmp_path):
    """shop140.example (new30z2, both devices DEGRADED): a 'build your crew' product whose only button, 'Pick 6 buddies', stays
    disabled until the shopper picks six figures. Not a broken buy button: 'not tested' with the reason."""
    run = _product_only("bundle_builder", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "not tested" in vase.attempts[-1].error and "Pick 6" in vase.attempts[-1].error, \
        (vase.verdict, vase.attempts[-1].error)


def test_disabled_form_button_with_an_add_to_cart_bar_shown_after_scrolling_passes(tmp_path):
    """shop070.example phone (new30z1, 3 products): the form's 'BUY IT NOW' was disabled and Radar failed the buy button,
    while an enabled 'ADD TO CART' bar appears once the shopper scrolls. A shopper scrolls and uses it."""
    run = _product_only("disabled_form_bar_on_scroll", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", (vase.verdict, vase.attempts[-1].error)


@pytest.mark.parametrize("mode", ["gift_only_product", "hidden_buttons_product"])
def test_gift_only_product_page_without_any_buy_control_is_not_tested(tmp_path, mode):
    """shop031.example (new30t): Radar picked the 'Performance Kit', a gift auto-added to orders; its page has a hidden,
    empty cart form and no buy control at all. Not tested with the reason, never 'not judged'."""
    # + shop082.example (new31c): a freebie whose form keeps its buttons, all hidden (hidden_buttons_product)
    run = _product_only(mode, tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "offers no way to buy it" in vase.attempts[-1].error, \
        (vase.verdict, vase.attempts[-1].error)


def test_product_sold_only_through_a_cod_order_form_is_not_tested(tmp_path):
    """shop066.example (new30p + new30t): no cart button, only 'Order Now - Cash on Delivery' (an order-form app popup).
    Radar never fills forms: 'not tested' with the reason, not 'not judged'."""
    run = _product_only("cod_form_only", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "sold only through an order-form app" in vase.attempts[-1].error, \
        (vase.verdict, vase.attempts[-1].error)


# ---------- desktop + mobile in every run (7 Oct) ----------
def _both(mode, tmp_path, **kw):
    from radar.runner.executor import scan_devices
    srv, url = serve(mode)
    try:
        return scan_devices(url, _settings(tmp_path, **kw))
    finally:
        srv.shutdown()


def test_every_scan_tests_desktop_and_mobile_and_mobile_is_a_real_phone(tmp_path):
    results = _both("healthy", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert [r.device for r, _ in results] == ["desktop", "mobile"]
    assert all(r.verdict == "healthy" for r, _ in results), [(r.device, r.verdict) for r, _ in results]
    assert len({d for _, d in results}) == 2 and all((d / "report.html").exists() for _, d in results)
    assert [json.loads((d / "run.json").read_text())["device"] for _, d in results] == ["desktop", "mobile"]
    # the mobile run really was a phone: touch, small viewport, mobile User-Agent with Radar's name still in it
    from radar.core.browser import Browser
    with Browser(_settings(tmp_path), "mobile") as b:
        ctx = b.new_context()
        page = ctx.new_page()
        w, touch = page.evaluate("[screen.width, 'ontouchstart' in window || navigator.maxTouchPoints > 0]")
        assert w == 412 and touch                  # (innerWidth on a blank page is 980: no viewport meta tag yet)
        assert "Mobile" in page.evaluate("navigator.userAgent") and "BugRadar/0.1" in page.evaluate("navigator.userAgent")
        ctx.close()


def test_price_shown_only_on_phones_fails_on_desktop_and_passes_on_mobile(tmp_path):
    """shop084.example (bench 4): the trial page's only price sits in a bar the theme shows on phones only."""
    results = _both("price_desktop_hidden", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1,
                    max_nav_links=2)
    by = {r.device: r for r, _ in results}
    assert [r.device for r, _ in results] == ["desktop", "mobile"]            # a failing desktop does not stop mobile
    assert _case(by["desktop"], "product.pdp.ceramic").verdict == "confirmed_fail"
    assert _case(by["mobile"], "product.pdp.ceramic").verdict == "pass", _case(by["mobile"], "product.pdp.ceramic").attempts[-1].error
    # and the incident is the desktop one only: a passing mobile run does not close it
    from radar.core.storage import Storage
    inc = Storage(tmp_path).incidents("127.0.0.1_" + results[0][0].base_url.rsplit(":", 1)[1])
    assert inc and {i["device"] for i in inc} == {"desktop"} and all(i["status"] == "open" for i in inc)


def test_mobile_is_not_asked_when_desktop_could_not_test_the_store(tmp_path):
    from radar.runner.executor import scan_devices
    events = []
    srv, url = serve("password")
    try:
        results = scan_devices(url, _settings(tmp_path), progress=lambda e, d: events.append((e, d)))
    finally:
        srv.shutdown()
    assert [r.device for r, _ in results] == ["desktop"] and results[0][0].verdict == "blocked"
    skipped = [d for e, d in events if e == "device_skipped"]
    assert skipped and skipped[0]["device"] == "mobile" and "not asked again" in skipped[0]["why"]


def test_console_errors_failed_requests_and_load_times_are_captured_but_never_fail_a_test(tmp_path):
    run, d = _scan("noisy_console", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]   # noise is evidence only
    health = _case(run, "health.").attempts[-1]
    texts = [c["text"] for c in health.console]
    assert any("chat widget failed" in t for t in texts) and any(c["type"] == "warning" for c in health.console)
    assert any("127.0.0.1:1/never-answers" in r for r in health.failed_requests)
    assert health.loads and all(l["load"] is not None and l["url"].startswith("/") for l in health.loads)
    j = _case(run, "journey.").attempts[-1]
    assert len(j.loads) >= 3, j.loads                    # home, collection, product (and cart): every page the shopper landed on
    assert len({l["url"] for l in j.loads}) == len(j.loads)           # one entry per page document
    p = run.perf
    assert p["pages"] >= 3 and p["console_errors"] >= 1 and p["console_warnings"] >= 1 and p["failed_requests"] >= 1
    saved = json.loads((d / "run.json").read_text())
    assert saved["perf"]["pages"] == p["pages"] and saved["cases"][0]["attempts"][-1]["loads"]
    html = (d / "report.html").read_text()
    assert "Page timing" in html and "evidencePanel" in html


def test_radars_own_not_found_probe_is_never_shown_as_store_console_noise(tmp_path):
    run, _ = _scan("healthy", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    nf = _case(run, "health.not_found").attempts[-1]
    assert nf.ok and not any("bugradar-check" in e["url"] or "bugradar-check" in e["text"] for e in nf.console)
    assert run.perf["pages"] >= 3 and run.perf["median_load_secs"] is not None


def test_bench_runs_both_devices_per_store_and_one_row_says_where_it_fails(tmp_path):
    from radar.bench import run_bench
    a, url_a = serve("healthy")
    b, url_b = serve("price_desktop_hidden")
    c, url_c = serve("password")
    try:
        out = run_bench([(url_a, False), (url_b, False), (url_c, False)],
                        _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2), workers=3,
                        progress=lambda *_: None)
    finally:
        for s in (a, b, c):
            s.shutdown()
    data = json.loads((out / "bench.json").read_text())
    rows = {r["input"]: r for r in data["rows"]}
    assert data["devices"] == ["desktop", "mobile"]
    ra, rb, rc = rows[url_a], rows[url_b], rows[url_c]
    assert ra["verdict"] == "healthy" and set(ra["devices"]) == {"desktop", "mobile"}
    assert ra["devices"]["mobile"]["report_rel"].endswith("report.html") and ra["devices"]["mobile"]["perf"]["pages"] >= 3
    assert rb["devices"]["desktop"]["verdict"] == "down" and rb["devices"]["mobile"]["verdict"] in ("healthy", "degraded")
    assert rb["verdict"] == "down" and "product.pdp.ceramic-vase" in rb["device_only"]["desktop"] and rb["device_only"]["mobile"] == []
    assert {f["device"] for f in rb["failures"]} == {"desktop"}
    assert rc["verdict"] == "blocked" and list(rc["devices"]) == ["desktop"]        # password store: mobile not asked
    assert data["totals"]["down"] == 1 and data["totals"]["healthy"] == 1
    html = (out / "bench.html").read_text()
    assert "Mobile" in html and "suites_by_device" in html


def test_preselected_size_without_a_cart_form_is_read_from_the_page(tmp_path):
    """shop116.example (9 Oct bench, both devices, 3 runs): a headless-style page with no cart form pre-selects its
    200g 'Best Value' size; v0.18 fell back to the first size (75g, ₹349), found that price nowhere and failed a
    working page. Radar must read the size the page marks as selected."""
    run = _product_only("preselected_variant", tmp_path, max_products=2)
    vase = _case(run, "product.pdp.ceramic-vase")
    st = _steps(vase)
    assert vase.verdict == "pass", [(s.name, s.error) for s in vase.attempts[-1].steps if s.status == "fail"]
    assert "202" in st["product_identified"].detail and "1,399" in st["product_identified"].detail, st["product_identified"].detail


def test_closed_drawer_is_never_taken_for_the_popup_and_the_real_popup_is_closed(tmp_path):
    """shop145.example (wishlist drawer, 8 Oct) and shop083.example (cart drawer, 7 Oct), mobile: v0.18's popup finder kept
    picking a closed, off-screen side drawer, its close click timed out, and the real promo popup over the product
    grid was never closed ('26 covered by div'). On both devices the journey must pass, the real popup closed."""
    results = _both("drawer_decoy_popup", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1,
                    max_nav_links=2)
    for run, _ in results:
        j = _case(run, "journey.")
        assert j.verdict == "pass", (run.device, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"])
        assert len(j.attempts) == 1, (run.device, "needed a retry")


def test_rate_limited_store_is_blocked_never_down(tmp_path, monkeypatch):
    """Own Contabo server, 9 Oct: Shopify answered HTTP 429 to every product-data request and all 3 demo stores were
    reported DOWN. A 429 is the platform throttling Radar: tests are BLOCKED with the reason, no incident, never down."""
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    run, _ = _scan("rate_limited", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict != "down", run.verdict
    # every case that needs the store's product data is blocked; product.pincode reads the page only (14 Oct) and
    # just reports "no checker" on this store
    # 17 Nov: a check whose product page vouches for the facts reads them there (radar.checks.library
    # product_from_this_page); every other one is BLOCKED with the 429 reason. None is ever a failure.
    hit = [c for c in run.cases if c.suite in ("product", "journey") and c.case_id != "product.pincode"]
    assert hit and all(c.verdict in ("blocked", "pass") for c in hit), [(c.case_id, c.verdict) for c in hit]
    blocked = [c for c in hit if c.verdict == "blocked"]
    assert blocked and all("429" in (c.attempts[-1].error or "") and "rate-limiting" in c.attempts[-1].error for c in blocked)
    assert not any(c.incident_signature for c in run.cases)


def test_short_rate_limit_is_waited_out(tmp_path, monkeypatch):
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.05, raising=False)
    run = _product_only("rate_limited_once", tmp_path, max_products=1)
    assert all(c.verdict == "pass" and len(c.attempts) == 1 for c in run.cases), \
        [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]


def test_rate_limited_discovery_reads_the_pages_and_still_tests(tmp_path, monkeypatch):
    """16 Nov: in the week before, EVERY blocked mobile run (theme-dawn-demo 23 of 50, the App Review store 16 of 35) died
    in discovery on a 429 to /collections.json, seconds after the desktop run, with 'nothing could be tested'. A throttled
    data endpoint is not a reason to test nothing: the catalog is read from the pages (nav links, the product page's
    ld+json / ShopifyAnalytics.meta), the run goes on, and only the checks that need the data endpoint are blocked."""
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    results = _both("rate_limited_all", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    first = results[0][0]
    assert first.verdict != "unsupported" and first.verdict != "error", (first.verdict, first.notes)
    assert first.sitemap_summary["products"] >= 1 and first.sitemap_summary["collections"] >= 1, first.sitemap_summary
    assert any("rate-limited" in n and "pages" in n for n in first.notes), first.notes
    assert len(first.cases) > 3, [c.case_id for c in first.cases]                 # not "1 check not run"
    assert any(c.verdict == "pass" for c in first.cases), [(c.case_id, c.verdict) for c in first.cases]
    assert not any(c.verdict == "confirmed_fail" for c in first.cases), [(c.case_id, c.verdict, c.attempts[-1].error) for c in first.cases]
    assert not any(c.incident_signature for c in first.cases)
    # the mobile run reused the desktop catalog: it never asked the data endpoints at all
    assert len(results) == 2, [r.verdict for r, _ in results]
    second = results[1][0]
    assert any("catalog reused" in n for n in second.notes), second.notes
    assert second.sitemap_summary["products"] == first.sitemap_summary["products"]


def test_mobile_run_reuses_the_desktop_catalog_and_pauses(tmp_path, monkeypatch):
    """A healthy store: the mobile run copies the desktop run's collections / products / search path and waits a moment
    before starting (16 Nov), and its own homepage, nav and access are still read fresh."""
    from radar.core.browser import Session
    from radar.runner import executor
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    seen = []
    srv, url = serve("healthy")
    try:
        results = executor.scan_devices(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2),
                                        progress=lambda e, d: seen.append((e, d)))
    finally:
        srv.shutdown()
    assert [r.device for r, _ in results] == ["desktop", "mobile"]
    assert all(r.verdict == "healthy" for r, _ in results), [(r.device, r.verdict) for r, _ in results]
    d, m = results[0][0], results[1][0]
    assert any("catalog reused" in n for n in m.notes) and not any("catalog reused" in n for n in d.notes), (d.notes, m.notes)
    assert m.sitemap_summary["products"] == d.sitemap_summary["products"] and m.sitemap_summary["nav"] >= 1
    pauses = [x for e, x in seen if e == "device_pause"]
    assert len(pauses) == 1 and pauses[0]["device"] == "mobile" and pauses[0]["seconds"] == executor.DEVICE_PAUSE
    assert "sitemap" not in json.loads((results[1][1] / "run.json").read_text())


def test_pause_is_longer_after_a_throttled_device_run(tmp_path, monkeypatch):
    from radar.core.browser import Session
    from radar.runner import executor
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    seen = []
    srv, url = serve("rate_limited")
    try:
        executor.scan_devices(url, _settings(tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2),
                              progress=lambda e, d: seen.append((e, d)))
    finally:
        srv.shutdown()
    pauses = [x for e, x in seen if e == "device_pause"]
    assert pauses and pauses[0]["throttled"] > 0 and pauses[0]["seconds"] == executor.DEVICE_PAUSE_AFTER_429, pauses


def test_a_throttle_between_steps_blocks_the_check_never_fails_it(tmp_path, monkeypatch):
    """bugradar-shopper-test desktop, 15-16 Nov: 'Add to cart' was FAILED ('One thing is broken') on a RateLimited raised
    between named steps, which the executor filed as radar_internal. A 429 anywhere in a check = BLOCKED."""
    from radar.core.browser import RateLimited
    from radar.runner.executor import _run_case
    from radar.checks import library
    from radar.core.models import TestCase
    srv, url = serve("healthy")
    try:
        from radar.core.browser import Browser
        from radar.healing.locator import Healer
        from radar.core.storage import Storage
        from radar.healing.llm import make_client
        s = _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2).for_site("x")
        library.REGISTRY["_throttled_outside_a_step"] = lambda ctx: (_ for _ in ()).throw(RateLimited("x.myshopify.com kept answering HTTP 429 to Radar's data request"))
        case = TestCase(id="t.throttle", suite="product", title="t", check="_throttled_outside_a_step", params={}, severity="critical")
        with Browser(s, "desktop", url) as b:
            cr = _run_case(b, case, tmp_path, None, Healer("x", "r", Storage(s.data_dir), make_client(s), s.selectors, "desktop"),
                           s.retries, lambda *_: None)
    finally:
        library.REGISTRY.pop("_throttled_outside_a_step", None)
        srv.shutdown()
    assert cr.verdict == "blocked" and "429" in (cr.attempts[-1].error or ""), (cr.verdict, cr.attempts[-1].error)
    assert len(cr.attempts) == 1 and not cr.incident_signature


def test_image_link_under_a_slider_layer_falls_back_to_the_product_name(tmp_path):
    """shop129.example (9 Oct cloud run, desktop, 3/3 attempts): a slider layer over the product image swallowed the click and
    Playwright's fallback click was intercepted, so Radar raised 'could not click' before trying the product's name
    link, which a shopper would click. The journey must pass and the dead image link be a store WARNING."""
    run, _ = _scan("slider_over_image", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"]


def test_short_server_error_is_waited_out_not_confirmed(tmp_path, monkeypatch):
    """9 Oct cloud run: Shopify demo stores answered 503 for ~2 minutes; retries seconds apart confirmed it (2 stores
    'down', 1 'unreachable'). Radar must wait before re-checking a 5xx, so a short hiccup is not a store failure."""
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.25, raising=False)
    run, _ = _scan("server_blip", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, [(c.case_id, c.verdict) for c in run.cases if c.verdict != "pass"])
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict == "confirmed_fail"]
    assert not bad, bad


def test_a_real_outage_is_still_confirmed(tmp_path, monkeypatch):
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    run = _product_only("products_down", tmp_path, max_products=1)
    assert run.cases and all(c.verdict == "confirmed_fail" for c in run.cases), [(c.case_id, c.verdict) for c in run.cases]
    assert "503" in (run.cases[0].attempts[-1].error or "")


def test_popup_closed_by_a_bare_x_in_a_div(tmp_path):
    run, _ = _scan("div_x_popup", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"]


def test_popup_closed_by_an_icon_only_x_in_the_dialogs_corner(tmp_path):
    """shop069.example (new30z6, both devices NOT JUDGED): 'no stay/close control in [div | SUBMIT | Powered by zoko.io]':
    the popup's close is an icon with no words in the dialog's top-right corner. Radar closes it with that icon and
    never presses SUBMIT."""
    run, _ = _scan("icon_x_popup", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"]


def test_login_popup_in_a_cross_origin_iframe_is_closed_inside_the_frame(tmp_path):
    """GoKwik KwikPass (shop025.example, shop100.example, shop008.example, 7-9 Oct): a full-screen iframe from
    another origin with no popup-like name (id 'iframe-kp' in div#d2c-pass) and its × inside the frame blocked every
    click: 'could not click: <iframe id="iframe-kp" ...>'. Radar closes it with the frame's own ×, never logs in."""
    run, _ = _scan("kwikpass_popup", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"]
    assert any(k["what"].startswith("popup (iframe)") and "inside the popup frame" in k["actual"]
               and "still open" not in k["actual"] for k in _checks(j))


def test_cards_hidden_until_the_shopper_scrolls_are_found(tmp_path):
    run, _ = _scan("scroll_reveal", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    j = _case(run, "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, [(s.name, s.error) for s in j.attempts[-1].steps if s.status == "fail"]


def _signing_key(monkeypatch):
    import secrets as _s
    from radar.core.webbotauth import Signer, b64u
    from tests.mockstore.server import Handler
    seed = b64u(_s.token_bytes(32))
    monkeypatch.setenv("RADAR_SIGNING_KEY", seed)
    monkeypatch.setattr(Handler, "SIGNER_X", Signer(seed).x)


def test_signed_radar_passes_a_store_edge_that_refuses_unsigned_bots(tmp_path, monkeypatch):
    """9 Oct: Shopify's edge (Cloudflare) answered 429 to every unsigned request from Oracle Cloud and Contabo. With
    Web Bot Auth signing (RADAR_SIGNING_KEY), every page, data request, robots.txt and add-to-cart call to the store
    carries a verifiable BugRadar signature: the store is tested normally."""
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    _signing_key(monkeypatch)
    run, _ = _scan("signed_only", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, run.notes, [(c.case_id, c.verdict, c.attempts[-1].error)
                                                               for c in run.cases if c.verdict != "pass"])


def test_unsigned_radar_is_blocked_rate_limited_by_that_edge(tmp_path, monkeypatch):
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    monkeypatch.delenv("RADAR_SIGNING_KEY", raising=False)
    run, _ = _scan("signed_only", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict in ("blocked", "unreachable"), (run.verdict, run.notes)


def test_pincode_gate_is_a_warning_and_the_cart_is_blocked_not_failed(tmp_path):
    """shop011.example (new30d held-out run, 10 Oct, both devices): the right variant WAS selected, but the buy button
    stays disabled and says 'PLEASE ENTER YOUR PINCODE TO CHECK AVAILABILITY'. Radar never types a pincode (it submits
    no form but add-to-cart), so: product test PASSES with a pincode WARNING, cart + journey cart steps are BLOCKED
    with the reason, nothing is a failure."""
    run, _ = _scan("pincode_gate", tmp_path)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict in ("confirmed_fail", "flaky")]
    assert not bad, bad
    pdp = [c for c in run.cases if c.case_id.startswith("product.pdp.")]
    assert pdp and all(c.verdict == "pass" for c in pdp), [(c.case_id, c.verdict) for c in pdp]
    steps = [s for c in pdp for s in c.attempts[-1].steps]
    k = [ch for s in steps if s.name == "variant_ready" for ch in s.checks if ch["what"] == "variant selected like a shopper"]
    assert k and all(ch["ok"] and "pincode" in ch["actual"] for ch in k), k
    assert any(s.name == "buy_button_ready" and s.status == "warn" and "pincode" in (s.error or "") for s in steps), \
        [(s.name, s.status, s.error) for s in steps]
    for prefix in ("cart.", "journey."):
        c = _case(run, prefix)
        assert c.verdict == "blocked" and "pincode" in c.attempts[-1].error, (prefix, c.verdict, c.attempts[-1].error)


def test_disabled_buy_button_with_an_enabled_duplicate_uses_the_enabled_one(tmp_path):
    """shop062.example mobile (new30e, loop cycle 7 evidence): the main form's visible <button.cf-checkout> was disabled
    while another ADD TO CART for the same product was enabled; 2 stores (with shop018) = fix: a shopper uses
    the enabled one, so Radar clicks it and the cart check proves it added the right product."""
    run, _ = _scan("disabled_dup_button", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict in ("confirmed_fail", "flaky")]
    assert not bad, bad
    clicks = [s.detail or "" for c in run.cases if c.case_id.startswith("product.pdp.")
              for s in c.attempts[-1].steps if s.name == "buy_button_ready"]
    assert clicks and all("skipped disabled" in d and "btn-mobile-atc" in d for d in clicks), clicks


def test_disabled_add_to_cart_with_only_buy_it_now_enabled_fails_and_names_it(tmp_path):
    """Never click 'buy it now' (it goes to checkout). shop062.example mobile, loop cycle 8: the enabled button's name was
    clipped off the end of the evidence, so the enabled one now comes FIRST in the failure."""
    run, _ = _scan("disabled_buy_now_only", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    errs = [s.error or "" for c in run.cases if c.case_id.startswith("product.pdp.")
            for s in c.attempts[-1].steps if s.name == "buy_button_ready" and s.status == "fail"]
    assert errs and all("enabled for this product" in e and "Buy it now" in e for e in errs), errs


def test_buy_it_now_before_add_to_cart_is_never_clicked(tmp_path):
    """'Buy it now' goes to checkout (Radar never checks out): when it comes first in the product form, Radar
    still clicks the add-to-cart button."""
    run, _ = _scan("buy_now_first", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict in ("confirmed_fail", "flaky")]
    assert not bad, bad


def test_healer_found_disabled_button_but_an_enabled_sticky_add_to_cart_is_used(tmp_path):
    """shop018.example mobile (new30c/d/e): no visible button in the product's form, the healer found a DISABLED
    'Add to cart', an enabled sticky ADD TO CART bar was on screen -> Radar uses the enabled one, PASSES."""
    run, _ = _scan("healer_disabled_sticky", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict in ("confirmed_fail", "flaky")]
    assert not bad, bad
    c = _case(run, "cart.")
    assert c.verdict == "pass", (c.verdict, c.attempts[-1].error)


def test_empty_document_title_on_a_rendered_page_is_an_seo_warning_not_down(tmp_path):
    """shop027.example (new30e held-out run, 10 Oct, both devices): every page rendered in full (screenshot), but
    document.title was empty, so every load step failed and the store was 'down'. Shoppers never see the tab title:
    the page loads, and the SEO test 'title' reports the empty title as a warning."""
    run, _ = _scan("empty_doc_title", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    bad = [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict in ("confirmed_fail", "flaky")]
    assert not bad, bad
    meta = _case(run, "health.meta.home")
    t = [s for s in meta.attempts[-1].steps if s.name == "title"]
    assert t and t[0].status == "warn" and "missing" in (t[0].error or ""), [(s.name, s.status, s.error) for s in t]


# ---------------- journeys 28-30: footer info pages, account page, layout (10 Oct 2026) ----------------

def _info(mode, tmp_path, device="desktop", suites=("info",), **kw):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2, **kw), device=device,
                    only_suites=list(suites))[0]
    finally:
        srv.shutdown()


def _steps(case):
    return {s.name: s for s in case.attempts[-1].steps}


def test_footer_info_pages_open_with_real_content_and_robots_disallowed_ones_are_skipped(tmp_path):
    run = _info("healthy", tmp_path)
    c = _case(run, "info.policy_pages")
    assert c.verdict == "pass", (c.attempts[-1].error, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
    st = _steps(c)
    assert {k for k in st if k.endswith("has real content")} == {f"{k}: has real content" for k in ("shipping", "privacy", "terms", "contact")}
    assert st["contact: has real content"].detail == "contact form shown"
    assert st["all_info_pages_open"].detail == "4 pages open"
    # Shopify's default robots.txt disallows /policies/ and /account: never opened, said so in the notes
    assert not any("refund" in k for k in st)
    assert any("refund /policies/refund-policy" in n and "robots.txt" in n for n in run.notes), run.notes
    assert not any(x.case_id == "info.account_page" for x in run.cases)
    assert any("/account/login not opened: robots.txt" in n for n in run.notes), run.notes
    assert run.verdict == "healthy"


def test_broken_footer_page_fails_and_empty_policy_or_contact_pages_warn(tmp_path):
    run = _info("broken_policies", tmp_path)
    c = _case(run, "info.policy_pages")
    assert c.verdict == "confirmed_fail" and "shipping (/pages/shipping-policy)" in c.attempts[-1].error, c.attempts[-1].error
    st = _steps(c)
    assert st["shipping: opens /pages/shipping-policy"].status == "warn" and "404" in st["shipping: opens /pages/shipping-policy"].error
    assert st["privacy: has real content"].status == "warn" and "≥ 200 chars" in st["privacy: has real content"].error
    assert st["contact: has real content"].status == "warn" and "no form" in st["contact: has real content"].error
    assert st["terms: has real content"].status == "pass"
    assert run.verdict == "degraded"          # minor severity: a broken footer page never makes the store 'down'


def test_account_login_page_opens_when_robots_txt_allows_it_and_nothing_is_typed(tmp_path):
    run = _info("account_open", tmp_path)
    c = _case(run, "info.account_page")
    assert c.verdict == "pass" and _steps(c)["shows_sign_in"].detail == "sign-in form shown (nothing typed)"
    run = _info("account_broken", tmp_path)
    c = _case(run, "info.account_page")
    assert c.verdict == "confirmed_fail" and "404" in c.attempts[-1].error, c.attempts[-1].error


def test_page_that_scrolls_sideways_warns_on_every_page_type_never_fails(tmp_path):
    run = _info("sideways_scroll", tmp_path, suites=("smoke", "catalog", "product"))
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    for prefix in ("smoke.home_health", "catalog.collection", "product.pdp"):
        s = _steps(_case(run, prefix))["layout_fits_screen"]
        assert s.status == "warn" and "div.promo-marquee" in s.error and "scrolls sideways" in s.error, (prefix, s.error)


def test_fixed_bar_covering_much_of_a_phone_screen_warns(tmp_path):
    run = _info("tall_sticky_bar", tmp_path, device="mobile", suites=("smoke", "product"))
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    pdp = _steps(_case(run, "product.pdp"))["layout_not_covered"]
    assert pdp.status == "warn" and "div.sticky-info 42%" in pdp.error, pdp.error
    home = _steps(_case(run, "smoke.home_health"))
    assert home["layout_not_covered"].status == "pass" and home["layout_fits_screen"].status == "pass"


def test_search_for_a_word_no_store_sells_shows_no_results_and_a_crashing_one_fails(tmp_path):
    run = _info("healthy", tmp_path, suites=("search",))
    c = _case(run, "search.no_results")
    assert c.verdict == "pass" and _steps(c)["says_no_results"].detail == "says 'No results'", _steps(c)
    s = _steps(_case(run, "search.suggestions"))["suggestions_while_typing"]
    assert s.status == "pass" and s.detail.startswith("not judged: this store's search box has no search-as-you-type")
    run = _info("search_error_empty", tmp_path, suites=("search",))
    c = _case(run, "search.no_results")
    assert c.verdict == "confirmed_fail" and "500" in c.attempts[-1].error, c.attempts[-1].error
    assert _case(run, "search.ceramic").verdict == "pass"     # the normal search still works


def test_search_as_you_type_suggestions_pass_and_a_silent_dropdown_warns(tmp_path):
    run = _info("predictive_search", tmp_path, suites=("search",))
    s = _steps(_case(run, "search.suggestions"))["suggestions_while_typing"]
    assert s.status == "pass" and "e.g. 'Ceramic Flower Vase'" in s.detail, (s.status, s.error, s.detail)
    run = _info("predictive_broken", tmp_path, suites=("search",))
    c = _case(run, "search.suggestions")
    s = _steps(c)["suggestions_while_typing"]
    assert c.verdict == "pass" and s.status == "warn" and "Shopify's own search finds 1" in s.error, (s.status, s.error)


@pytest.mark.parametrize("mode,step,detail", [
    ("paginated", "page_2_shows_more", "page 2 shows 3 more products"),
    ("load_more", "shows_more_products", "clicked 'Load more': 10 more products"),
    ("infinite_scroll", "shows_more_products", "scrolled down the page: 10 more products"),
])
def test_products_past_the_first_page_are_reached_the_stores_own_way(tmp_path, mode, step, detail):
    run = _info(mode, tmp_path, suites=("catalog",))
    c = _case(run, "catalog.more.home-decor")
    s = _steps(c)[step]
    assert c.verdict == "pass" and s.status == "pass" and s.detail == detail, (s.status, s.error, s.detail)


def test_collection_pagination_broken_fails_hidden_products_warn_and_one_page_is_not_judged(tmp_path):
    run = _info("pagination_broken", tmp_path, suites=("catalog",))
    c = _case(run, "catalog.more.home-decor")
    assert c.verdict == "confirmed_fail" and "500" in c.attempts[-1].error, c.attempts[-1].error
    run = _info("more_hidden", tmp_path, suites=("catalog",))
    c = _case(run, "catalog.more.home-decor")
    s = _steps(c)["shows_more_products"]
    assert c.verdict == "pass" and s.status == "warn" and "the store's data has 10 more in stock" in s.error, s.error
    run = _info("healthy", tmp_path, suites=("catalog",))
    st = _case(run, "catalog.more.home-decor").attempts[-1].steps
    assert [s.name for s in st if s.status == "info"] == ["lists_products", "more_products_not_judged"], [(s.name, s.status) for s in st]


def test_uncaught_js_error_on_a_collection_page_warns_never_fails(tmp_path):
    run = _info("collection_js_error", tmp_path, suites=("catalog",))
    s = _steps(_case(run, "catalog.collection"))["no_js_errors"]
    assert run.verdict == "healthy" and s.status == "warn" and "reading 'map'" in s.error, (run.verdict, s.status, s.error)


def test_layout_shift_shows_as_a_poor_core_web_vitals_warning(tmp_path):
    run = _info("layout_shift", tmp_path, suites=("smoke", "catalog", "product"))
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    for prefix in ("smoke.home_health", "catalog.collection"):
        s = _steps(_case(run, prefix))["web_vitals"]
        assert s.status == "warn" and "CLS" in s.error and "poor > 0.25" in s.error, (prefix, s.error)
    pdp = _steps(_case(run, "product.pdp"))["web_vitals"]
    assert pdp.status == "pass" and pdp.detail.startswith("LCP "), pdp.detail
def _cart_edit_only(mode, tmp_path, strict=False, **kw):
    """Only the cart suite's cart.edit_and_checkout case. strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "cart":
                x.cases = [c for c in x.cases if c.check == "cart_edit"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["cart"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_cart_page_quantity_checkout_and_remove_work_on_a_healthy_store(tmp_path):
    """Journeys #19-#21: on the cart PAGE, + raises the quantity (cart.js 1 → 2, page shows 2 × price), the checkout page
    renders (fields shown, none filled; robots.txt's /checkout opened only inside the cart flow), remove empties it."""
    run = _cart_edit_only("healthy", tmp_path)
    c = _case(run, "cart.edit_and_checkout")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert "pressed +" in st["change_quantity"].detail and "1 → 2" in st["change_quantity"].detail
    assert "₹2,598.00" in st["change_quantity"].detail                         # 2 × ₹1,299 vase
    assert "none filled" in st["checkout_page_shows_order"].detail and "/checkout" in st["checkout_opens"].detail
    # the summary renders 2.5 s after the checkout page (like Shopify's checkout app); the remove link sits beside
    # <quantity-input>, whose box carries the variant id (Dawn): both missed on the 12 theme demos, run 38083178824
    assert all(c["ok"] for c in st["checkout_page_shows_order"].checks), st["checkout_page_shows_order"].checks
    assert "no longer lists it" in st["remove_item"].detail
    assert run.verdict == "healthy"


@pytest.mark.parametrize("mode,step,words", [
    ("cart_qty_broken", "change_quantity", "cart quantity after pressing +: expected 2"),
    ("cart_remove_broken", "remove_item", "cart quantity of this product after remove: expected 0"),
])
def test_broken_cart_page_or_checkout_warns_now_and_fails_when_strict(tmp_path, mode, step, words):
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    st = _steps(c)[step]
    assert c.verdict == "pass" and st.status == "warn" and words in st.error, (c.verdict, st.status, st.error)
    strict = _case(_cart_edit_only(mode, tmp_path / "strict", strict=True), "cart.edit_and_checkout")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == step, (strict.verdict, strict.attempts[-1].error)
    assert words in strict.attempts[-1].error


def test_checkout_page_is_not_opened_without_the_cart_flow(tmp_path):
    """--no-cart: no cart suite at all, so neither /cart nor /checkout is ever requested."""
    run, _ = _scan("healthy", tmp_path, allow_cart_flow=False)
    assert not any(c.case_id.startswith("cart.") for c in run.cases)


def test_footer_annual_return_pdf_is_not_read_as_the_refund_page(tmp_path):
    """shop143.example (run 38077075618, both devices): the footer's 'Annual Return FY 2024-25' PDF under /cdn/ was opened as
    the refund page and failed info.policy_pages = a Radar false failure. Files and company-law filings are skipped."""
    run = _info("annual_return_pdf", tmp_path)
    c = _case(run, "info.policy_pages")
    assert c.verdict == "pass", c.attempts[-1].error
    assert "annual-return" not in json.dumps([s.detail for s in c.attempts[-1].steps], default=str)


def test_marketplace_only_store_is_blocked_with_the_reason_never_down(tmp_path):
    """shop057.example (new30g) + shop060.example (new30e): product pages show no price and no cart, only 'Buy on Amazon /
    Flipkart'. Until loop cycle 25 that was DOWN ('selected variant price shown: not on page') = a Radar false failure."""
    run, _ = _scan("marketplace_only", tmp_path)
    assert run.verdict != "down", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    for prefix in ("journey.", "product.pdp.ceramic", "cart.add_to_cart"):
        c = _case(run, prefix)
        assert c.verdict == "blocked" and "only links to marketplaces (Buy on Amazon, Buy on Flipkart)" in c.attempts[-1].error, \
            (prefix, c.verdict, c.attempts[-1].error)
    spoons = _case(run, "product.pdp.wooden")         # shop060 'Diwali Box': only a 'Shop Now On:' heading, no links
    assert spoons.verdict == "blocked" and "'Shop Now On:'" in spoons.attempts[-1].error, (spoons.verdict, spoons.attempts[-1].error)


def test_card_href_with_trailing_space_opens_the_clicked_product(tmp_path):
    """shop020.example (new30n, 14 Oct): card hrefs end in a space ('/products/x '); the browser opens /products/x and
    Radar compared the raw handle: DOWN 'expected /products/x , got /products/x' = a Radar false failure."""
    srv, url = serve("href_space")
    try:
        run, _ = scan(url, _settings(tmp_path), only_suites=["journey"])
    finally:
        srv.shutdown()
    c = _case(run, "journey.")
    assert c.verdict == "pass", (c.verdict, c.attempts[-1].error)


def test_price_on_request_store_is_blocked_with_the_reason_never_down(tmp_path):
    """shop029.example + shop016.example (new30n, 14 Oct): luxury pages show 'Price on Request' + 'Enquire', no cart;
    shop023.example shows no price and 'We are no longer accepting online orders'. Was DOWN ('selected variant price
    shown: not on page') = a Radar false failure: the price is hidden on purpose."""
    run, _ = _scan("price_on_request", tmp_path)
    assert run.verdict != "down", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    for prefix in ("journey.", "product.pdp.ceramic"):
        c = _case(run, prefix)
        assert c.verdict == "blocked" and "only 'Price on Request'" in c.attempts[-1].error, (prefix, c.verdict, c.attempts[-1].error)
    spoons = _case(run, "product.pdp.wooden")
    assert spoons.verdict == "blocked" and "no longer accepting online orders" in spoons.attempts[-1].error, \
        (spoons.verdict, spoons.attempts[-1].error)


def test_links_beyond_the_menu_open_and_a_dead_banner_or_ended_offer_fails(tmp_path):
    run = _info("healthy", tmp_path, suites=("smoke",))
    c = _case(run, "smoke.more_links")
    st = _steps(c)
    assert c.verdict == "pass" and set(st) == {"announcement bar: opens /pages/offers", "homepage section: opens /pages/our-story",
                                               "all_links_ok"}, [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    run = _info("broken_section_link", tmp_path, suites=("smoke",))
    c = _case(run, "smoke.more_links")
    err = c.attempts[-1].error
    assert c.verdict == "confirmed_fail" and "homepage section /pages/our-story" in err and "announcement bar /pages/offers" in err, err
    assert "sent to the homepage" in _steps(c)["announcement bar: opens /pages/offers"].error
    assert "homepage section malformed link 'Sale'" in err, err
    assert "starts with '/http'" in _steps(c)["homepage section: malformed link"].detail


@pytest.mark.parametrize("mode", ["devanagari_title", "emoji_cookie"])
def test_non_latin_names_and_non_ascii_cookies_do_not_break_product_checks(tmp_path, mode):
    """shop001.example (new30z4): Marathi titles were 'not shown' (name matching kept only a-z0-9).
    shop019.example (new30z4): a cookie holding an emoji made every product-data request fail ('Invalid character in
    header content [cookie]'). Both product pages pass."""
    run = _product_only(mode, tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass", (vase.verdict, vase.attempts[-1].error)


def test_discount_link_that_applies_its_code_and_goes_home_is_not_a_broken_link(tmp_path):
    """shop073.example (new30z2, both devices DEGRADED): a homepage banner links /discount/WOWDEAL; Shopify applies the code
    and sends the shopper to the homepage, which is how discount links work, not a deleted page."""
    run = _info("discount_link", tmp_path, suites=("smoke",))
    c = _case(run, "smoke.more_links")
    assert c.verdict == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert any("/discount/WOWDEAL" in s.name for s in c.attempts[-1].steps), [s.name for s in c.attempts[-1].steps]


def test_app_proxy_page_drawn_in_a_shadow_root_is_not_blank(tmp_path):
    """shop058.example (cycle 34, both devices): a homepage section links to an app-proxy quiz page (/tools/...). It
    answered 200 with a title and the browser painted it (largest contentful paint 1.6 s), but body.innerText was empty
    and there was no <img>: 'page not blank: 0 chars, 0 images' -> broken link. v0.20 reads open shadow roots and what
    the browser painted, waiting up to ~4 s for app pages."""
    run = _info("app_proxy_page", tmp_path, suites=("smoke",))
    c = _case(run, "smoke.more_links")
    st = _steps(c)
    step = st["homepage section: opens /tools/product-finder/match-me"]
    assert c.verdict == "pass" and step.status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    blank = next(k for k in step.checks if k["what"] == "page not blank")
    assert blank["ok"] and "painted" in blank["actual"], blank


def test_blank_page_is_still_blank(tmp_path):
    """The other side of the app-page fix: a page that answers 200 and draws nothing still fails 'page not blank'."""
    with pytest.raises(AssertionError, match="page not blank"):
        _on_page("healthy", tmp_path, "/pages/blank", lambda ctx: None)


def test_slow_menu_page_is_retried_and_warned_not_called_broken(tmp_path):
    """shop035.example (cycle 34, desktop only): collection pages took 9-33 s; two hit the 30 s navigation timeout on
    every attempt and became 'broken navigation pages' (phone run, same hour: all fine). A page that times out is opened
    once more with twice the wait: it loads -> WARNING 'slow page' with the time, never a broken link."""
    srv, url = serve("slow_page")
    try:
        run = scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=4, nav_timeout_ms=3000),
                   only_suites=["smoke"])[0]
    finally:
        srv.shutdown()
    c = _case(run, "smoke.nav_links")
    steps = c.attempts[-1].steps
    assert c.verdict == "pass", (c.attempts[-1].error, [(s.name, s.status, s.error) for s in steps])
    slow = [s for s in steps if s.name.startswith("slow page /pages/about")]
    assert slow and slow[0].status == "warn" and "did not load within 3 s" in slow[0].error, [(s.name, s.status, s.error) for s in steps]
    assert any(s.name == "open /pages/about" and s.status == "pass" for s in steps)


def test_store_link_redirecting_to_another_site_that_never_loads_is_not_a_broken_link(tmp_path):
    """shop094.example phone (new30k, run 38297412579): footer /map and /panjim redirect to Google Maps; on desktop they
    opened (title '... - Google Maps'), on the phone the maps page never finished: 'page did not load ... nor within
    60 s' -> 'links beyond the menu that fail to open: 2' (degraded). The store's own link works; the other site is
    not judged."""
    run = _info("offsite_hang", tmp_path, suites=("smoke",), nav_timeout_ms=2000)
    c = _case(run, "smoke.more_links")
    st = _steps(c)
    assert c.verdict == "pass", (c.attempts[-1].error, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
    d = st["footer: opens /map"].detail
    assert "another site (localhost, HTTP 302)" in d and "not judged" in d, d


def test_too_many_third_party_scripts_warn_with_the_hosts_named(tmp_path):
    run = _info("script_heavy", tmp_path, suites=("smoke", "catalog", "product"))
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    for prefix in ("smoke.home_health", "catalog.collection", "product.pdp"):
        s = _steps(_case(run, prefix))["scripts_weight"]
        assert s.status == "warn" and "26 third-party script hosts" in s.error and "app1.localhost" in s.error, (prefix, s.error)


def test_search_box_behind_a_bare_icon_link_is_opened_and_typed_into(tmp_path):
    run = _info("search_icon_only", tmp_path, suites=("search",))
    s = _steps(_case(run, "search.ceramic"))["returns_relevant_products"]
    assert s.status == "pass" and s.detail.startswith("typed into the store's search box"), s.detail
    sug = _steps(_case(run, "search.suggestions"))["suggestions_while_typing"]
    assert sug.detail == "not judged: this store's search box has no search-as-you-type", sug.detail


def test_phone_menu_behind_a_button_opens_and_a_dead_button_warns(tmp_path):
    run = _info("hamburger_menu", tmp_path, device="mobile", suites=("smoke",))
    s = _steps(_case(run, "smoke.mobile_menu"))["menu_opens"]
    assert s.status == "pass" and s.detail.startswith("tapped the menu button ('Menu'): 3 links shown"), s.detail
    run = _info("hamburger_broken", tmp_path, device="mobile", suites=("smoke",))
    c = _case(run, "smoke.mobile_menu")
    s = _steps(c)["menu_opens"]
    assert c.verdict == "pass" and s.status == "warn" and "none after tapping 'Menu'" in s.error, (s.status, s.error)
    run = _info("hamburger_menu", tmp_path, device="desktop", suites=("smoke",))
    assert _steps(_case(run, "smoke.mobile_menu"))["menu_opens"].detail.startswith("not judged: desktop-sized screen")


def test_collection_grid_rendered_after_load_is_waited_for(tmp_path):
    run = _info("late_cards", tmp_path, suites=("catalog",))
    c = _case(run, "catalog.collection.home-decor")
    assert c.verdict == "pass" and "rendered" in _steps(c)["lists_products"].detail, (c.verdict, c.attempts[-1].error)
    assert _case(run, "catalog.more").verdict == "pass"


def test_store_address_pointing_at_no_server_is_unreachable_not_blocked(tmp_path, monkeypatch):
    # new30g (11 Oct): shop128.example / shop052.example (DNS -> 127.0.0.1), shop142.example (no such host), shop089.example (another
    # site's certificate) were 'blocked … usually a temporary server problem'. The robots.txt request's network error is
    # replayed here (DNS cannot be faked locally, and a proxy may answer for unknown hosts).
    import radar.discovery.discover as disc
    from radar.core.robots import Robots

    def dead(sess, base, s):
        rb = Robots(None, s.user_agent, unreachable=True)
        rb.status, rb.error = None, "APIRequestContext.get: connect ECONNREFUSED 127.0.0.1:443"
        return rb
    monkeypatch.setattr(disc, "load_robots", dead)
    run, _ = scan("https://shop128.example", _settings(tmp_path))
    assert run.verdict == "unreachable", (run.verdict, run.notes)
    assert any("shop128.example: the domain points to 127.0.0.1" in n and "check the store's address" in n
               for n in run.notes), run.notes


def _slow_home(mode, delay, scale, tmp_path, monkeypatch, **kw):
    """Scan the mock store whose homepage answers after `delay` s (only the first load, or every load for home_hangs)
    with a 3 s homepage limit; Session.backoff_scale scales the 10 s pause after a timeout. Returns (run, n): for
    slow_first_home n = homepage requests made while the slow first answer was still on its way (Radar started over);
    for home_hangs n = all homepage requests."""
    from radar.core.browser import Session
    monkeypatch.setattr(Session, "backoff_scale", scale, raising=False)
    srv, url = serve(mode)
    srv.home_delay = delay
    try:
        run, _ = scan(url, _settings(tmp_path, home_timeout_ms=3000, **kw))
    finally:
        srv.shutdown()
    return run, getattr(srv, "home_hits" if mode == "home_hangs" else "home_asked_again", 0)


def test_a_slow_homepage_that_finishes_during_the_pause_is_used_not_reloaded(tmp_path, monkeypatch):
    # 21 Oct: from the Contabo box the Dawn demo's HTML took 16-21 s on a bad minute and twice over 30 s -> 'unreachable'
    # and a problem on a working store. Review: a page that arrives just after the limit must not be thrown away.
    run, hits = _slow_home("slow_first_home", 5.0, 0.6, tmp_path, monkeypatch, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, run.notes, [(c.case_id, c.verdict) for c in run.cases if c.verdict != "pass"])
    assert any("homepage took over 3 s" in n and "finished loading" in n for n in run.notes), run.notes
    assert run.sitemap_summary["home_slow"] is True
    assert hits == 0, hits                                # the store was not asked again while its answer was coming


def test_a_slow_homepage_is_loaded_again_when_nothing_arrived(tmp_path, monkeypatch):
    run, hits = _slow_home("slow_first_home", 12.0, 0.1, tmp_path, monkeypatch, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", (run.verdict, run.notes, [(c.case_id, c.verdict) for c in run.cases if c.verdict != "pass"])
    assert any("homepage took over 3 s on the first try" in n and "loaded on the second" in n for n in run.notes), run.notes
    assert run.sitemap_summary["home_slow"] is True and hits >= 1, hits   # started over (later visits can land too)


def test_a_homepage_that_never_loads_is_still_unreachable(tmp_path, monkeypatch):
    # the other side: a store whose homepage times out twice is reported, as before (and only after both tries)
    run, hits = _slow_home("home_hangs", 8.0, 0.1, tmp_path, monkeypatch, max_products=1)
    assert run.verdict == "unreachable", (run.verdict, run.notes)
    assert any(n.startswith("homepage unreachable:") and "Timeout 3000ms" in n for n in run.notes), run.notes
    assert not any("loaded on the second" in n or "finished loading" in n for n in run.notes), run.notes
    assert run.sitemap_summary["home_slow"] is True and hits == 2, hits


def test_a_normal_homepage_is_not_marked_slow(tmp_path):
    run, _ = _scan("healthy", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy" and run.sitemap_summary["home_slow"] is False

# ---------------- journey 22: variant switch (11 Oct 2026) ----------------

def _variant_only(mode, tmp_path, strict=False, device="desktop"):
    """Only the product suite's product.variant_switch case. strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "product":
                x.cases = [c for c in x.cases if c.check == "variant_switch"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path), device=device, only_suites=["product"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_variant_switch_selects_the_picked_size_and_shows_its_price(tmp_path):
    """Journey 22 on a healthy store: clicking the vase's 'Large' pill like a shopper puts Large's id in the buy form,
    shows ₹1,399 (Small was ₹1,299) and sets ?variant=. The vase has no sold-out size here: that step is not run."""
    run = _variant_only("healthy", tmp_path)
    c = _case(run, "product.variant_switch")
    st = _steps(c)
    assert c.verdict == "pass" and st["variant_switch"].status == "pass", [(s.name, s.status, s.error) for s in st.values()]
    d = st["variant_switch"].detail
    assert 'option "Large"' in d and "202 (Large, ₹1,399.00)" in d and "address now ?variant=202" in d, d
    assert "₹1,299.00 → ₹1,399.00" in d, d
    assert "sold_out_blocks_buy" not in st and "sold-out variant: none" in st["variant_options"].detail
    assert run.verdict == "healthy"


def test_variant_switch_clicks_a_pill_under_the_pickers_own_layer_like_a_shopper(tmp_path):
    """shop074.example (12 Oct): a transparent swatch layer inside the picker receives the click and forwards it; the
    locator click times out ('intercepts pointer events'). Radar clicks the point -> Large picked, PASS."""
    c = _case(_variant_only("variant_pill_covered", tmp_path), "product.variant_switch")
    s = _steps(c)["variant_switch"]
    assert c.verdict == "pass" and s.status == "pass", (s.status, s.error)
    assert "202 (Large, ₹1,399.00)" in s.detail, s.detail


def test_variant_switch_that_changes_nothing_warns_and_fails_when_strict(tmp_path):
    """Theme script missing: the Large pill gets checked but the form keeps Small's id and price -> warning (strict: fail)."""
    c = _case(_variant_only("variant_switch_broken", tmp_path), "product.variant_switch")
    s = _steps(c)["variant_switch"]
    assert c.verdict == "pass" and s.status == "warn", (c.verdict, s.status, s.error)
    assert "page selects the picked variant: expected 202 (Large, ₹1,399.00), got 201" in s.error, s.error
    strict = _case(_variant_only("variant_switch_broken", tmp_path / "strict", strict=True), "product.variant_switch")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "variant_switch", \
        (strict.verdict, strict.attempts[-1].error)


def test_sold_out_size_blocks_buy_and_a_buyable_sold_out_size_warns(tmp_path):
    """The vase gains a sold-out 'Extra Large'. Picking it must leave no enabled add-to-cart (the button is never
    clicked): disabled 'Sold out' passes; an enabled 'Add to cart' warns (strict: fails)."""
    c = _case(_variant_only("variant_sold_out", tmp_path), "product.variant_switch")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert "203 (Extra Large, ₹1,499.00) selected, buy blocked ('Sold out' (disabled))" in st["sold_out_blocks_buy"].detail
    assert "buy never clicked" in st["sold_out_blocks_buy"].detail
    c = _case(_variant_only("variant_sold_out_buyable", tmp_path / "b"), "product.variant_switch")
    s = _steps(c)["sold_out_blocks_buy"]
    assert c.verdict == "pass" and s.status == "warn" and "sold-out variant cannot be bought" in s.error \
        and "'Add to cart'" in s.error, (s.status, s.error)
    assert _steps(c)["variant_switch"].status == "pass"
    strict = _case(_variant_only("variant_sold_out_buyable", tmp_path / "s", strict=True), "product.variant_switch")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "sold_out_blocks_buy"


def test_variant_switch_is_not_judged_without_a_clickable_option(tmp_path):
    """A page with no visible option control for the other size (here: the plain vase page of another mode) is
    'not judged' (info), never a warning or a failure."""
    c = _case(_variant_only("robots_404", tmp_path), "product.variant_switch")
    st = _steps(c)
    assert c.verdict == "pass" and st["variant_switch_not_judged"].status == "info", [(s.name, s.status, s.error) for s in st.values()]
    assert "no visible option control for 'Large'" in st["variant_switch_not_judged"].detail


def test_variant_switch_without_a_form_or_address_push_reads_the_marked_pill(tmp_path):
    """Round 2 (shop099.example, shop137.example, 11 Oct): an app-built buy box (no form, no id field) and a theme that never
    pushes ?variant=. The address keeps the ?variant=201 Radar opened it with: that is not 'kept the old variant'.
    The page marks the Large pill chosen and shows ₹1,399 -> pass."""
    c = _case(_variant_only("variant_no_url_push", tmp_path), "product.variant_switch")
    st = _steps(c)
    assert c.verdict == "pass" and st["variant_switch"].status == "pass", [(s.name, s.status, s.error) for s in st.values()]
    d = st["variant_switch"].detail
    assert "202 (Large, ₹1,399.00)" in d and "₹1,299.00 → ₹1,399.00" in d and "address now" not in d, d


def test_variant_switch_waits_for_a_late_price_and_a_late_re_rendered_form(tmp_path):
    """Round 2 (theme-taste-demo): the id changes at once and the price 1.5 s later; a slow section render swaps in a
    new product form with the picked id 4 s after the click. Both pass (the old 3 s / no-wait reads warned)."""
    for mode in ("variant_price_late", "variant_form_late"):
        c = _case(_variant_only(mode, tmp_path / mode), "product.variant_switch")
        st = _steps(c)
        assert c.verdict == "pass" and st["variant_switch"].status == "pass", (mode, [(s.name, s.status, s.error) for s in st.values()])
        assert "₹1,299.00 → ₹1,399.00" in st["variant_switch"].detail, (mode, st["variant_switch"].detail)


def test_variant_switch_with_an_id_set_only_on_add_to_cart_is_not_judged(tmp_path):
    """The page shows Large picked (pill, price, ?variant=202) but the hidden id field stays Small's until the shopper
    adds to cart, which this journey never clicks: contradictory -> 'not judged' (info), never a warning; even strict."""
    for strict in (False, True):
        c = _case(_variant_only("variant_id_on_submit", tmp_path / str(strict), strict=strict), "product.variant_switch")
        st = _steps(c)
        assert c.verdict == "pass" and "variant_switch" not in st and st["variant_switch_not_judged"].status == "info", \
            [(s.name, s.status, s.error) for s in st.values()]
        assert "buy form's id stayed 201" in st["variant_switch_not_judged"].detail, st["variant_switch_not_judged"].detail



def _price_only(mode, tmp_path, strict=False, **kw):
    """Only the cart suite's cart.price_consistency case (journey 23). strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "cart":
                x.cases = [c for c in x.cases if c.check == "price_consistency"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["cart"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_price_is_the_same_on_card_product_page_and_cart_line(tmp_path):
    """Journey 23: the vase's collection card shows the struck MRP ₹1,599, a 'Save ₹300' badge and the sale price
    ₹1,299: the sale price is compared, = product page ₹1,299 = cart line ₹1,299. The item leaves Radar's cart after."""
    run = _price_only("healthy", tmp_path)
    c = _case(run, "cart.price_consistency")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert set(st) == {"collection_card_price", "product_page_price", "card_matches_product_page", "cart_line_price",
                       "cart_cleaned_up"}, list(st)
    assert "'ceramic-vase'" in st["collection_card_price"].detail and "₹1,299.00" in st["collection_card_price"].detail
    assert "struck ₹1,599.00" in st["collection_card_price"].detail
    assert "₹1,299.00" in st["cart_line_price"].detail
    assert "quantity 0" in st["cart_cleaned_up"].detail
    assert run.verdict == "healthy"


def test_stale_card_price_warns_now_and_fails_when_strict(tmp_path):
    """card_price_stale: the card says ₹999 (a stale cached section), the product page and the cart ₹1,299."""
    words = "collection card price = product page price: expected ₹1,299.00, got card shows ₹999.00"
    c = _case(_price_only("card_price_stale", tmp_path), "cart.price_consistency")
    st = _steps(c)
    assert c.verdict == "pass" and st["card_matches_product_page"].status == "warn", [(s.name, s.status, s.error) for s in st.values()]
    assert words in st["card_matches_product_page"].error
    assert st["cart_line_price"].status == "pass" and st["cart_cleaned_up"].status == "pass"
    strict = _case(_price_only("card_price_stale", tmp_path / "strict", strict=True), "cart.price_consistency")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "card_matches_product_page", \
        (strict.verdict, strict.attempts[-1].error)
    assert words in strict.attempts[-1].error


def test_cards_without_prices_are_not_judged_and_page_and_cart_still_compared(tmp_path):
    """A theme whose cards show no price (the mock in any other mode): the card step is info, never a warning."""
    c = _case(_price_only("cart_qty_broken", tmp_path), "cart.price_consistency")
    st = _steps(c)
    assert st["collection_card_price"].status == "info" and "show no price" in st["collection_card_price"].detail
    assert "card_matches_product_page" not in st
    assert st["product_page_price"].status == "pass" and st["cart_line_price"].status == "pass", \
        [(s.name, s.status, s.error) for s in st.values()]


# ---------------- journey 18: cart drawer = cart page = /cart.js (11 Oct 2026) ----------------

def _drawer_only(mode, tmp_path, strict=False, **kw):
    """Only the cart suite's cart.drawer_and_page case (journey 18). strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "cart":
                x.cases = [c for c in x.cases if c.check == "cart_drawer"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["cart"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_cart_drawer_and_cart_page_agree_with_cart_json(tmp_path):
    """Journey 18 with a Dawn-like drawer (lines, quantity box, Subtotal): drawer = cart page = /cart.js (vase ×1,
    ₹1,299), then the vase leaves Radar's cart."""
    run = _drawer_only("cart_drawer", tmp_path)
    c = _case(run, "cart.drawer_and_page")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert set(st) == {"product_loads", "add_with_buy_button", "drawer_matches_cart", "cart_page_matches_cart",
                       "cart_cleaned_up"}, list(st)
    d = st["drawer_matches_cart"].detail
    assert "opened by itself after adding" in d and "quantity 1" in d and "subtotal ₹1,299.00" in d, d
    p = st["cart_page_matches_cart"].detail
    assert "quantity 1" in p and "subtotal ₹1,299.00" in p, p
    assert "quantity 0" in st["cart_cleaned_up"].detail
    assert run.verdict == "healthy"


def test_cart_drawer_on_the_healthy_store_judges_only_what_it_shows(tmp_path):
    """The default mock's drawer names the product only: quantity and subtotal are not judged there; the page is."""
    c = _case(_drawer_only("healthy", tmp_path), "cart.drawer_and_page")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert "no quantity shown, no subtotal shown" in st["drawer_matches_cart"].detail
    assert "quantity 1, subtotal ₹1,299.00" in st["cart_page_matches_cart"].detail


def test_theme_without_a_cart_drawer_is_information_only(tmp_path):
    """Adding sends the shopper straight to /cart: 'no drawer on this theme' (info), the cart page is still compared."""
    c = _case(_drawer_only("cart_no_drawer", tmp_path), "cart.drawer_and_page")
    st = _steps(c)
    assert c.verdict == "pass" and st["no_drawer"].status == "info", [(s.name, s.status, s.error) for s in st.values()]
    assert "info: no drawer on this theme" in st["no_drawer"].detail and "drawer_matches_cart" not in st
    assert st["cart_page_matches_cart"].status == "pass", st["cart_page_matches_cart"].error


def test_stale_cart_drawer_warns_now_and_fails_when_strict(tmp_path):
    """cart_drawer_stale: the drawer says 2 vases / ₹2,598, /cart.js and the cart page 1 vase / ₹1,299."""
    words = "quantity differs: the cart drawer shows 2, /cart.js says 1"
    c = _case(_drawer_only("cart_drawer_stale", tmp_path), "cart.drawer_and_page")
    st = _steps(c)
    s = st["drawer_matches_cart"]
    assert c.verdict == "pass" and s.status == "warn", [(x.name, x.status, x.error) for x in st.values()]
    assert words in s.error and "subtotal differs: the cart drawer shows ₹2,598.00, /cart.js says ₹1,299.00" in s.error, s.error
    assert st["cart_page_matches_cart"].status == "pass" and st["cart_cleaned_up"].status == "pass"
    strict = _case(_drawer_only("cart_drawer_stale", tmp_path / "strict", strict=True), "cart.drawer_and_page")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "drawer_matches_cart", \
        (strict.verdict, strict.attempts[-1].error)
    assert words in strict.attempts[-1].error



# ---------------- journey 24: sold-out product shows sold out, buy disabled (11 Oct 2026) ----------------

def _sold_out_only(mode, tmp_path, strict=False, **kw):
    """Only the product suite's product.sold_out case. strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "product":
                x.cases = [c for c in x.cases if c.check == "sold_out_page"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["product"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_sold_out_product_says_so_and_shopify_refuses_the_add(tmp_path):
    """The mock's sold-out lamp (products.json available: false) shows a disabled 'Sold out' button: PASS. Shopify's live
    product data is re-read; /cart/add.js in Radar's own cart is refused with 422 (evidence)."""
    run = _sold_out_only("healthy", tmp_path)
    c = _case(run, "product.sold_out")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    assert "Brass Table Lamp" in c.title
    assert st["sold_out_in_store_data"].detail == "Shopify's product data: 0 of 1 variant(s) available"
    assert "page says 'Sold out'" in st["shows_sold_out"].detail, st["shows_sold_out"].detail
    assert st["store_refuses_sold_out_add"].detail.startswith("Shopify refused to add it (HTTP 422"), st["store_refuses_sold_out_add"].detail


def test_sold_out_product_with_an_enabled_buy_button_warns_and_fails_when_strict(tmp_path):
    run = _sold_out_only("soldout_buyable", tmp_path)
    c = _case(run, "product.sold_out")
    s = _steps(c)["shows_sold_out"]
    assert c.verdict == "pass" and s.status == "warn" and "'Add to cart' ENABLED and no sold-out wording" in s.error, (c.verdict, s.status, s.error)
    assert run.verdict == "healthy"
    strict = _case(_sold_out_only("soldout_buyable", tmp_path / "strict", strict=True), "product.sold_out")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "shows_sold_out", (strict.verdict, strict.attempts[-1].error)
    assert "a shopper can try to buy a product the store cannot sell" in strict.attempts[-1].error


def test_store_that_keeps_selling_when_out_of_stock_is_a_note_and_radar_cleans_its_cart(tmp_path):
    run = _sold_out_only("soldout_oversell", tmp_path)
    c = _case(run, "product.sold_out")
    st = _steps(c)
    assert c.verdict == "pass" and st["store_refuses_sold_out_add"].status == "pass", [(s.name, s.status, s.error) for s in st.values()]
    assert "ADDED the sold-out variant (0 → 1" in st["oversell_allowed"].detail and "not a bug" in st["oversell_allowed"].detail
    assert st["oversell_allowed"].status == "info"



# ---------------- journey 25: a collection filter narrows the products (11 Oct 2026) ----------------

def _filter_only(mode, tmp_path, device="desktop", strict=False):
    """Only the catalog suite's catalog.filter case. strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "catalog":
                x.cases = [c for c in x.cases if c.check == "collection_filter"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2), device=device,
                    only_suites=["catalog"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_collection_filter_in_stock_narrows_the_products_on_desktop_and_phone(tmp_path):
    """Dawn-like filters: 'Availability' is a closed group on desktop and sits behind a 'Filter' button on phones.
    Radar opens it, clicks 'In stock', the theme swaps the grid: only the 2 in-stock products are left (the sold-out
    lamp is gone), the address carries exactly filter.v.availability=1. No sort control -> sorting not judged."""
    for device, opened in (("desktop", "opened 'Availability', clicked 'In stock (2)'"),
                           ("mobile", "opened 'Filter', opened 'Availability', clicked 'In stock (2)'")):
        run = _filter_only("facets", tmp_path / device, device=device)
        c = _case(run, "catalog.filter.home-decor")
        st = _steps(c)
        assert c.verdict == "pass" and st["applies_filter"].status == "pass", (device, [(s.name, s.status, s.error) for s in st.values()])
        assert st["applies_filter"].detail == opened, (device, st["applies_filter"].detail)
        assert st["filter_narrows_results"].status == "pass", (device, st["filter_narrows_results"].error)
        assert st["filter_narrows_results"].detail == ("'In stock (2)': 2 products listed (3 without the filter), all match "
                                                       "it in the store's data"), st["filter_narrows_results"].detail
        assert st["sort_not_judged"].detail == "no sort control on the page"


def test_collection_filter_that_does_not_filter_warns_and_fails_when_strict(tmp_path):
    run = _filter_only("filter_broken", tmp_path)
    c = _case(run, "catalog.filter.home-decor")
    s = _steps(c)["filter_narrows_results"]
    assert c.verdict == "pass" and s.status == "warn" and "not matching: sold-out-lamp" in s.error, (c.verdict, s.status, s.error)
    assert run.verdict == "healthy"
    strict = _case(_filter_only("filter_broken", tmp_path / "strict", strict=True), "catalog.filter.home-decor")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "filter_narrows_results", \
        (strict.verdict, strict.attempts[-1].error)
    assert "not matching: sold-out-lamp" in strict.attempts[-1].error


def test_collection_filter_in_stock_is_judged_by_the_storefronts_own_stock(tmp_path):
    """shop099.example + shop047.example (11 Oct 2026): 'In stock' listed one product the collection's products.json called
    sold out, and Radar warned. Shopify's storefront filter counts products that keep selling (inventory policy
    'continue', untracked stock) as in stock; the product's own /products/<h>.js and page sell it, so it matches."""
    for device in ("desktop", "mobile"):
        run = _filter_only("filter_stock_differs", tmp_path / device, device=device)
        c = _case(run, "catalog.filter.home-decor")
        s = _steps(c)["filter_narrows_results"]
        assert c.verdict == "pass" and s.status == "pass", (device, s.status, s.error)
        assert "sold-out-lamp" in s.detail and "/products/sold-out-lamp.js says available" in s.detail, (device, s.detail)
        assert run.verdict == "healthy"


def test_collection_filter_listing_products_beyond_the_data_radar_read_is_not_zero_results(tmp_path):
    """shop121.example (11 Oct 2026): a 'Size' filter on a collection bigger than the 250 products Radar reads. The products it
    listed were not in that data, and Radar counted only those it knew: '0 products listed with the filter on'. Here
    ?filter.v.option.size=Large lists the vase, which the collection's products.json does not carry."""
    run = _filter_only("filter_big_collection", tmp_path)
    c = _case(run, "catalog.filter.home-decor")
    st = _steps(c)
    s = st["filter_narrows_results"]
    assert "= filter.v.option.size=Large" in st["filters_offered"].detail, st["filters_offered"].detail
    assert c.verdict == "pass" and s.status == "pass", (s.status, s.error)
    assert s.detail.startswith("'Large (1)': 1 products listed"), s.detail
    assert "not in the store's data Radar read" in s.detail, s.detail


def test_collection_filter_that_lists_nothing_while_its_own_count_says_more_warns(tmp_path):
    """A real store bug: the store's own 'In stock (2)' filter lists no products at all -> warning (strict: fail)."""
    s = _steps(_case(_filter_only("filter_empty", tmp_path), "catalog.filter.home-decor"))["filter_narrows_results"]
    assert s.status == "warn" and "products listed with the filter on" in s.error and "the store's own filter says 2" in s.error, \
        (s.status, s.error)
    strict = _case(_filter_only("filter_empty", tmp_path / "strict", strict=True), "catalog.filter.home-decor")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "filter_narrows_results"


def test_collection_filter_driven_by_a_filter_app_is_not_judged(tmp_path):
    """A filter app (Boost here) owns the grid and ignores Shopify's filter.* address: Radar cannot drive it, so the
    empty grid is 'not judged: filter app Boost' (info), never a warning."""
    run = _filter_only("filter_app", tmp_path)
    c = _case(run, "catalog.filter.home-decor")
    st = _steps(c)
    assert c.verdict == "pass" and not any(s.status in ("warn", "fail") for s in st.values()), \
        [(s.name, s.status, s.error) for s in st.values()]
    assert st["filter_not_judged"].status == "info" and "filter app Boost" in st["filter_not_judged"].detail, \
        st["filter_not_judged"].detail


def test_collection_without_filters_is_information_not_a_warning(tmp_path):
    run = _filter_only("healthy", tmp_path)
    c = _case(run, "catalog.filter.home-decor")
    st = _steps(c)
    assert c.verdict == "pass" and not any(s.status in ("warn", "fail") for s in st.values()), [(s.name, s.status) for s in st.values()]
    assert st["filter_not_judged"].status == "info" and "offers no filters" in st["filter_not_judged"].detail
    assert run.verdict == "healthy"


def test_collection_sort_is_checked_only_where_robots_txt_allows_sort_by(tmp_path):
    """Shopify's default robots.txt disallows /collections/*sort_by* and two filters. With a sort_by select in the
    filter form, the theme's own request would carry sort_by: Radar opens the one-filter address directly, and does
    not sort. Where robots.txt allows sort_by, Radar clicks the filter and chooses 'Price, low to high'."""
    run = _filter_only("facets_sort", tmp_path)
    st = _steps(_case(run, "catalog.filter.home-decor"))
    assert st["applies_filter"].status == "pass" and st["applies_filter"].detail.startswith(
        "opened /collections/home-decor?filter.v.availability=1 directly: the theme's own request"), st["applies_filter"].detail
    assert "sort_by=manual) is disallowed by robots.txt" in st["applies_filter"].detail, st["applies_filter"].detail
    assert st["filter_narrows_results"].status == "pass", st["filter_narrows_results"].error
    assert st["sort_not_judged"].status == "info" and "robots.txt disallows" in st["sort_not_judged"].detail
    assert "sorts_by_price" not in st
    run = _filter_only("facets_sort_allowed", tmp_path / "allowed")
    st = _steps(_case(run, "catalog.filter.home-decor"))
    assert st["applies_filter"].detail == "opened 'Availability', clicked 'In stock (2)'", st["applies_filter"].detail
    s = st["sorts_by_price"]
    assert s.status == "pass" and s.detail.startswith("chose 'Price, low to high': 3 products from ₹0.00 to ₹2,499.00"), (s.status, s.error, s.detail)


def test_checkout_summary_is_read_past_a_big_inline_script(tmp_path):
    """Journey 21 round 2: Shopify's checkout inlines ~100 kB of JSON in a <script> before the order summary. Radar read
    body.textContent cut at 40 000 chars, so 'order summary names the product' warned on all 24 theme-demo runs
    (run 38086965951). Script/style text is skipped now and the summary is found."""
    c = _case(_cart_edit_only("checkout_big_script", tmp_path), "cart.edit_and_checkout")
    st = _steps(c)["checkout_page_shows_order"]
    assert st.status == "pass" and all(ch["ok"] for ch in st.checks), (st.status, st.error, st.checks)


@pytest.mark.parametrize("mode", ["other_market", "other_market_norate", "other_market_offer", "other_market_price_above",
                                  "other_market_switcher"])
def test_prices_converted_for_another_country_are_location_never_down(tmp_path, mode):
    """shop005.example ($62.91) + shop065.example ($24.23), new30h 11 Oct, and shop135.example ($497), new30g: Shopify
    Markets shows a US visitor converted dollar prices, so the catalog's ₹ price is 'not on page' and Radar said DOWN.
    The cloud machines are in the US: that is 'location (US runner)', BLOCKED with the reason."""
    run, _ = _scan(mode, tmp_path)
    assert run.verdict != "down", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    for prefix in ("journey.", "product.pdp.ceramic", "cart.add_to_cart"):
        c = _case(run, prefix)
        assert c.verdict == "blocked" and "location (US runner)" in c.attempts[-1].error and ("USD" in c.attempts[-1].error or "$" in c.attempts[-1].error), \
            (prefix, c.verdict, c.attempts[-1].error)


def test_verdict_rule_no_clickable_card_is_not_judged_never_down(tmp_path):
    """Verdict rule (Anmol, 13 Oct): a store is failed only on positive evidence of breakage. Every card under a
    transparent layer Radar cannot close: it cannot find a card it is sure a shopper can tap, which is not proof the
    page is broken -> the journey is NOT JUDGED (case 'blocked', one attempt, no triage), the store 'blocked', not
    DOWN; the step says what was looked for and what the page had, and keeps its screenshot."""
    run = _scan_small("veiled_cards", tmp_path, suites=["journey"])
    j = _case(run, "journey.")
    assert j.verdict == "blocked" and len(j.attempts) == 1 and j.triage is None, (j.verdict, _fails(j))
    st = _steps(j)["click_into_product"]
    assert st.status == "skip" and st.error.startswith("not judged: product card a shopper can click") \
        and "covered by div.veil" in st.error and "not proof" in st.error, st.error
    # evidence for fixing from facts: the first covered link's box, the hit point, the cover's style + box, the scroll
    assert "first covered: a" in st.error and "hit div.veil{" in st.error and "scroll " in st.error, st.error
    assert run.verdict == "blocked", run.verdict
    assert j.attempts[-1].screenshot, "the not-judged attempt keeps its screenshot as evidence"


def test_verdict_rule_product_without_an_image_is_not_judged_but_a_broken_image_fails(tmp_path):
    """Verdict rule: no large image Radar can find on a product page (shop145.example 'Free Fabric') is NOT JUDGED with what
    was seen, and the store stays healthy; a large image that FAILED to load (404) is positive evidence and fails."""
    run = _product_only("pdp_no_image", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)["shows_title_price_image"]
    assert vase.verdict == "blocked" and st.status == "skip" and "not judged: main product image" in st.error, (vase.verdict, st.error)
    assert run.verdict == "healthy", run.verdict
    run = _product_only("pdp_broken_image", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "confirmed_fail" and "a large image failed to load: ceramic-vase.svg" in vase.attempts[-1].error, \
        (vase.verdict, vase.attempts[-1].error)


def test_verdict_rule_products_shown_by_name_without_links_are_tapped_and_an_empty_page_fails(tmp_path):
    """shop143.example desktop (verdict-rule sanity run 38403594396; full 36 on 14 Oct again NOT JUDGED with 50 of 50 names
    shown): a grid of named, priced cards a script opens, no product links. Radar taps a listed name like a shopper:
    a product page opening = PASS; nothing opening = NOT JUDGED with what was tapped (Anmol, 14 Oct: not-judged is a
    Radar bug, target 0); no names and no links while the data lists products = a failure with the data as evidence."""
    run = _scan_small("grid_without_links", tmp_path, suites=["catalog"])
    coll = _case(run, "catalog.collection.")
    st = _steps(coll)["lists_products"]
    assert coll.verdict == "pass" and len(coll.attempts) == 1 and "3 of the collection's 3 products shown by name" in st.detail \
        and "opened /products/" in st.detail, (coll.verdict, st.detail, st.error)
    run = _scan_small("grid_names_dead", tmp_path / "dead", suites=["catalog"])
    coll = _case(run, "catalog.collection.")
    st = _steps(coll)["lists_products"]
    assert coll.verdict == "blocked" and st.status == "skip" and "3 of the collection's 3 products by name" in st.error \
        and "opened nothing" in st.error, (coll.verdict, st.error)
    run = _scan_small("grid_empty_data_full", tmp_path / "empty", suites=["catalog"])
    coll = _case(run, "catalog.collection.")
    assert coll.verdict == "confirmed_fail" and "none of their names is on the page" in coll.attempts[-1].error, \
        (coll.verdict, coll.attempts[-1].error)


def test_verdict_rule_collection_with_no_grid_fails_only_when_the_store_data_lists_products(tmp_path):
    """Verdict rule: 'products listed: 0' is a failure only with the store's own data as evidence (its collection
    products.json lists products while the page shows none); unreadable data = NOT JUDGED."""
    from radar.checks.library import _collection_data_count, _why_no_grid
    def probe(ctx):
        return _collection_data_count(ctx, ctx.sess.page.url), _why_no_grid(ctx, ctx.sess.page.url)
    k, why = _on_page("healthy", tmp_path, "/collections/home-decor", probe)
    assert k and k >= 1 and why is None, (k, why)
    k = _on_page("rate_limited_all", tmp_path / "rl", "/collections/home-decor", lambda ctx: _collection_data_count(ctx, ctx.sess.page.url))
    assert k is None, k


def test_lazy_gallery_image_is_waited_for_not_called_missing(tmp_path):
    """shop110.example (new30h, desktop + phone): the product picture is plainly on screen in the evidence screenshot, yet
    'main product image loaded' said none = DOWN. A lazy gallery that fills its slide 2 s after load now passes."""
    run = _product_only("lazy_gallery", tmp_path)
    c = _case(run, "product.pdp.ceramic")
    checks = {ch["what"]: ch for s in c.attempts[-1].steps for ch in s.checks}
    assert c.verdict == "pass" and checks["main product image loaded"]["ok"], (c.verdict, c.attempts[-1].error)
    assert checks["main product image loaded"]["actual"].startswith("yes (img 300x300")


def test_collection_grid_rendered_on_scroll_is_found_by_scrolling(tmp_path):
    """shop137.example (new30h, both devices): a tall sale banner, then a grid an app renders only when it scrolls into view.
    Radar never scrolled and failed 'products listed: 0' (collection) and 'product card a shopper can click' (journey)."""
    run, _ = _scan("grid_on_scroll", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    for prefix in ("catalog.collection.", "journey."):
        c = _case(run, prefix)
        assert c.verdict == "pass", (prefix, c.verdict, c.attempts[-1].error)
    coll = _case(run, "catalog.collection.")
    assert "after scrolling" in coll.attempts[-1].steps[1].detail, coll.attempts[-1].steps[1].detail
def test_store_that_disallows_search_is_not_searched_unless_it_authorised_radar(tmp_path):
    # Shopify Web Bot Auth registration (11 Oct): Radar obeys robots.txt; the search box counts as shopper flow only on
    # stores that authorised Radar (cart flag). 'hostile' disallows /search.
    run = _info("hostile", tmp_path, suites=("search",), allow_cart_flow=False)
    assert run.verdict in ("healthy", "blocked"), run.verdict
    main = next(c for c in run.cases if c.case_id.startswith("search.") and c.check == "search_results")
    assert main.verdict == "blocked" and "robots.txt" in (main.attempts[-1].error or ""), (main.verdict, main.attempts[-1].error)
    sug = _steps(_case(run, "search.suggestions"))["suggestions_while_typing"]
    assert sug.detail == "not tested: the store's robots.txt disallows /search", sug.detail
    run = _info("hostile", tmp_path, suites=("search",))           # authorised (cart flow on): searched like a shopper
    main = next(c for c in run.cases if c.case_id.startswith("search.") and c.check == "search_results")
    assert main.verdict == "pass", main.attempts[-1].error


def test_dawn_cart_row_price_is_read_and_a_discount_code_is_not_a_mismatch(tmp_path):
    """Journey 23 round 2: all 12 theme demos said 'line shows no price' (cycle 28 re-run 38128286009). Dawn's quantity
    box carries hidden 'Decrease quantity for <title>' text, so the line was cut down to the quantity box; craft's line
    showed the regular price struck and a FIRSTTIMER sale price. Both are read now: the line passes as discounted."""
    c = _case(_price_only("cart_dawn_rows", tmp_path), "cart.price_consistency")
    st = _steps(c)
    assert st["cart_line_price"].status == "pass", (st["cart_line_price"].status, st["cart_line_price"].error)
    assert "₹1,299.00 struck, discounted in the cart to ₹1,169.10" in st["cart_line_price"].detail, st["cart_line_price"].detail


# ---------------- new30i/j false failures: cards a shopper sees, landing collections (12 Oct 2026) ----------------

def _scan_small(mode, tmp_path, device="desktop", suites=None):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2),
                    device=device, only_suites=suites)[0]
    finally:
        srv.shutdown()


def _fails(case):
    return [(s.name, s.status, s.error) for s in case.attempts[-1].steps if s.status in ("fail", "warn")]


def test_card_link_with_display_contents_is_a_card_a_shopper_can_click(tmp_path):
    """shop098.example (Baseline theme, new30j, both devices): the card link is display:contents around image + name +
    price. The products were plainly on screen (journey.shopper.a1.png), yet 'products listed: 0' and '15 links: 15
    not visible': the <a> has no box of its own. Its box is its children's."""
    run = _scan_small("contents_cards", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass", _fails(coll)
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_card_link_around_a_wrapper_of_floats_is_a_card_a_shopper_can_click(tmp_path):
    """shop098.example re-test (cycle 34 display:contents fix, run 38297409964): the same visible grid still gave
    'products listed: 0' and '15 links: 15 not visible'. A card wrapper whose image and name float has zero height
    too; any empty box takes its children's boxes, recursively."""
    run = _scan_small("zero_box_cards", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass", _fails(coll)
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_boxless_card_link_with_a_stuck_reveal_opacity_is_still_a_card_a_shopper_can_click(tmp_path):
    """shop098.example re-test 2 (run 38326679916, both devices): after the empty-box fix the collection counted 15
    products, but the journey still said '15 links: 15 not visible' under the visible grid (journey.shopper.a1.png).
    A display:contents link paints nothing itself, so its own opacity has no effect; it is visible when a child is."""
    run = _scan_small("contents_reveal_cards", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass", _fails(coll)
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_gift_sku_by_product_type_is_not_the_product_radar_tests(tmp_path):
    """shop145.example (full 36 run 38338066670, both devices): the one product tested was 'Free Fabric' (Rs 1,000, badge
    FREEBIES) whose page has no product image -> 'main product image loaded: got none', store degraded. The store labels
    it a gift SKU by its product type; such products are skipped like gift cards and samples."""
    run = _scan_small("freebie_type", tmp_path, suites=["product"])
    pdp = [c for c in run.cases if c.case_id.startswith("product.pdp.")]
    assert pdp and all("free-fabric" not in c.case_id for c in pdp), [c.case_id for c in pdp]
    assert all(c.verdict == "pass" for c in pdp), [(c.case_id, _fails(c)) for c in pdp]
    assert any("free-gift product(s) skipped" in n for n in run.notes), run.notes


def test_card_visibility_is_judged_by_what_paints_inside_the_link(tmp_path):
    """Robust card visibility (13 Oct, after shop098.example's 3 re-tests): the link's own computed style is not the
    judge; something inside it that paints is. A visibility:hidden link whose image and name override it is a card a
    shopper sees and taps."""
    run = _scan_small("hidden_link_shown_cards", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass", _fails(coll)
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_stretched_link_over_the_card_is_a_card_a_shopper_can_click(tmp_path):
    """shop098.example (Baseline theme): the first-refused evidence (run 38361019922) showed 'a.increase-target{inline,op 1,
    visible,0x0} > span.visually-hidden': an empty link whose ::before is stretched over the card. Its box is its
    pseudo-element's; the tap on the card hits the link."""
    run = _scan_small("stretched_link_cards", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass", _fails(coll)
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_no_clickable_card_names_the_first_refused_link_for_the_report(tmp_path):
    """When no card qualifies, run.json says what the first refused link looked like (tag.class, display, opacity,
    visibility, size, and its first descendants), so a theme Radar misreads is fixed from evidence, not guesses."""
    from radar.checks.library import _pick, _why_none

    def probe(ctx):
        ctx.sess.page.set_content('<main><a class="pc" href="/products/x" style="display:block;opacity:0">'
                                  '<div class="in" style="width:200px;height:100px;background:#eee">X</div></a></main>')
        got = _pick(ctx, "a[href*='/products/']", second_pass=False)
        return got, _why_none(got, "/")
    got, msg = _on_page("healthy", tmp_path, "/pages/about", probe)
    assert got.get("none") and "1 not visible" in msg, msg
    assert "first refused: a.pc{block,op 0,visible," in msg and "> div.in{block,op 1,visible,200x100}" in msg, msg


def test_grid_an_app_draws_late_is_waited_for_when_the_page_promises_products(tmp_path):
    """shop143.example phone (full 36 verification run 38379683273): collection pages announced '4643 products' but the app
    drew the cards after Radar's 6 s wait on a cold visit; four collections counted 0 and the retry passed (flaky,
    store 'degraded'); the failure screenshot shows the cards. While the page itself promises products (a count in
    its text, or still loading) Radar waits up to 15 s."""
    run = _scan_small("late_grid", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection."), _case(run, "journey.")
    assert coll.verdict == "pass" and len(coll.attempts) == 1, _fails(coll)
    assert "rendered" in _steps(coll)["lists_products"].detail, _steps(coll)["lists_products"].detail
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/products/" in _steps(j)["click_into_product"].detail


def test_landing_collection_without_a_grid_warns_and_the_journey_goes_on_to_a_collection_with_products(tmp_path):
    """shop080.example (Horizon, new30j): the menu's first collection, 'Smart Entrance', is a landing page (hero + 'Learn
    more' tiles to sub-collections, mega-menu product links hidden). Radar failed it as 'products listed: 0' and the
    journey as '104 links: 104 not visible' (DOWN). A shopper goes on to a collection that lists products."""
    run = _scan_small("landing_collection", tmp_path, suites=["journey", "catalog"])
    coll, j = _case(run, "catalog.collection.home-decor"), _case(run, "journey.")
    st = _steps(coll)["lists_products"]
    assert st.status == "warn" and "landing page" in st.error and "/collections/kitchen" in st.error, (st.status, st.error)
    assert coll.verdict != "confirmed_fail", coll.verdict
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    d = _steps(j)["click_into_collection"].detail
    assert "/collections/kitchen" in d and "listed no products" in d, d


def test_phone_brand_landing_menu_behind_the_menu_button_is_opened_for_the_hop(tmp_path):
    """shop147.example phone (new30j; desktop healthy via 'Specialty Coffee' -> /pages/coffee): on phones the brand
    landing's top menu sits behind ☰. Radar looked only at header links already on screen and failed 'no matching
    links on the page'. A shopper opens the menu and picks the section."""
    j = _case(_scan_small("phone_brand_landing", tmp_path, device="mobile", suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "(/pages/shop)" in _steps(j)["click_into_collection"].detail, _steps(j)["click_into_collection"].detail


@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_country_modal_inside_the_header_is_answered_stay_here_never_international(tmp_path, device):
    """shop112.example (new30i, both devices): 'Shopping from Outside India? International | Stay Here' covered every card
    ('covered by div.ctryModal-Content-overlay') and Radar recorded no popup closed: the modal sits inside <header>,
    which the popup rules skip (menus live there). The layer actually covering the cards is answered 'Stay Here'."""
    j = _case(_scan_small("country_modal", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    closed = [k for k in _checks(j) if "popup closed" in k["what"]]
    assert closed and all("International" not in k["actual"] for k in closed), closed
    assert any("Stay Here" in k["actual"] for k in closed), closed

@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_country_modal_answered_stay_on_brand_site_never_the_other_site(tmp_path, device):
    """shop136.example (new30l, desktop): 'Visiting from United States (USD $)? Shop on US Site | Stay on Shop136 IN Site',
    its x an unlabelled icon, covered every card; 'Stay on <brand> <country> Site' is a stay control too."""
    j = _case(_scan_small("country_modal_stay_on", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    closed = [k for k in _checks(j) if "popup closed" in k["what"]]
    assert closed and all("US Site" not in k["actual"] for k in closed), closed
    assert any("Stay on Mock IN Site" in k["actual"] for k in closed), closed

@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_region_gateway_answered_with_the_country_the_store_serves(tmp_path, device):
    """shop045.example (Contabo probe, 18 Oct, desktop): a full-page gateway 'INDIA VISIT NOW | EUROPE VISIT NOW', no
    close control, covered every card: not judged. The choice whose panel names the store's own country (Shopify.country)
    and stays on this store is the shopper's way in; the other region's link is never followed."""
    j = _case(_scan_small("region_gateway", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    closed = [k for k in _checks(j) if "popup closed" in k["what"]]
    assert closed and all("europe" not in k["actual"].split("on:")[0].lower() for k in closed), closed
    assert any("location popup" in k["what"] and "VISIT NOW" in k["actual"] for k in closed), closed
    assert not any("mockstore.invalid" in str(s.detail) for s in _steps(j).values()), _steps(j)

@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_country_modal_stay_here_as_plain_div_is_answered(tmp_path, device):
    """shop112.example re-test (run 38461923525): the layer stayed ('no stay/close control in [International]'): 'Stay Here'
    is not a <button>. A tappable element whose own text is a stay control counts; 'International' is never clicked."""
    j = _case(_scan_small("country_modal_div_stay", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    closed = [k for k in _checks(j) if "popup closed" in k["what"]]
    assert closed and all("International" not in k["actual"] for k in closed), closed
    assert any("Stay Here" in k["actual"] for k in closed), closed

@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_headless_product_url_reads_data_via_the_handle_the_page_names(tmp_path, device):
    """shop095.example (full 36, 14 Oct, both devices): /products/8904097333505 (a SKU, not the Shopify handle) loaded for
    the shopper, but its .js answered the HTML page and product_identified failed until a retry picked another
    product. The page's canonical / og:url / ld+json names the real handle; Radar reads the data through it."""
    j = _case(_scan_small("headless_alias", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert any("handle the page names" in k["what"] for k in _checks(j)), _checks(j)

def test_product_name_found_beside_sibling_variant_cards(tmp_path):
    """shop047.example (full 36, 14 Oct, both devices, two runs): the product's own 50 px <h1> sat in one box with big
    'CHOOSE VARIANTS' cards linking to sibling products; that box looked like ANOTHER product's card, so the name was
    'not shown' and only the LLM re-check passed. The page's own heading is never another product's card."""
    run = _product_only("sibling_variant_links", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass" and len(vase.attempts) == 1, (vase.verdict, vase.attempts[-1].error)
    assert "Ceramic Flower Vase" in str(_steps(vase)["shows_title_price_image"].checks)

@pytest.mark.parametrize("device", ["desktop", "mobile"])
def test_market_path_product_data_is_read_under_the_pages_market(tmp_path, device):
    """shop010.example (new30n, 14 Oct, both devices DOWN): the store sent the US runner to /en-us/, where the page
    showed the US market's price (₹1,798,800) while Radar asked the default market's .js (₹1,499,000): 'price not on
    page'. Product data is asked under the page's own market path."""
    j = _case(_scan_small("market_path", tmp_path / device, device=device, suites=["journey"]), "journey.")
    assert j.verdict == "pass" and len(j.attempts) == 1, _fails(j)
    assert "/en-us/products/" in _steps(j)["click_into_product"].detail, _steps(j)["click_into_product"].detail


def test_product_url_sent_to_the_same_product_under_a_market_path_is_reachable(tmp_path):
    """shop009.example (new30x, 16 Oct): every product URL sent the US runner to /en-us/products/<same handle>;
    Radar warned 'catalog product page reachable: redirects to /en-us/products/... (hidden from shoppers)'. The same
    product under the store's market path is the product page."""
    run = _scan_small("market_redirect_all", tmp_path, suites=["product"])
    pdp = [c for c in run.cases if c.case_id.startswith("product.pdp.")]
    assert pdp, [c.case_id for c in run.cases]
    for c in pdp:
        assert "hidden from shoppers" not in str([(s.name, s.error) for a in c.attempts for s in a.steps]), _fails(c)
        assert c.verdict == "pass", (c.case_id, c.verdict, _fails(c))


def test_collection_tile_that_does_nothing_when_tapped_goes_on_via_the_menu(tmp_path):
    """shop056.example phone (new30x, 16 Oct): the homepage's only visible collection link ('Explore Now') did nothing
    when tapped and the homepage lists no products: 'not judged: no product card'. A shopper opens the ☰ menu and
    picks a collection there; the dead tile is named as a warning-free note, the journey passes."""
    j = _case(_scan_small("dead_tile_menu", tmp_path, device="mobile", suites=["journey"]), "journey.")
    st = _steps(j)["click_into_collection"]
    assert st.status == "pass" and "did nothing" in (st.detail or ""), (st.status, st.detail, st.error)
    assert j.verdict == "pass", _fails(j)


def test_product_handle_ignores_a_trailing_space_in_the_href():
    """shop020.example (new30n, 14 Oct): the card's href ended in a space; the page opened without it and
    'opened the product that was clicked' compared 'x ' with 'x'."""
    from radar.checks.library import _handle, _market_prefix
    assert _handle("https://s.in/products/custom-spiritual-desk-calendar ") == "custom-spiritual-desk-calendar"
    assert _handle("https://s.in/products/desk%20calendar%20") == "desk calendar"
    assert _market_prefix("https://s.in/en-us/collections/all/products/x") == "/en-us"
    assert _market_prefix("https://s.in/fr/products/x") == "/fr"
    assert _market_prefix("https://s.in/products/x") == "" and _market_prefix("https://s.in/cart") == ""

def test_wishlist_app_page_on_the_404_template_is_not_a_broken_nav_link(tmp_path):
    """new30p (15 Oct): shop037.example, shop131.example and shop033.example were 'degraded' because the header's wishlist
    link answers HTTP 404 while a wishlist app draws the page into the store's 404 template. Shoppers see the app."""
    run, _ = _scan("wishlist_404", tmp_path, max_products=1, max_collections=1, max_nav_links=4)
    nav = _case(run, "smoke.nav_links")
    assert nav.verdict == "pass", nav.attempts[-1].error
    assert any("app page /pages/wishlist" in s.name for s in nav.attempts[-1].steps), [s.name for s in nav.attempts[-1].steps]

def test_size_as_plain_buttons_outside_a_variant_box_is_picked(tmp_path):
    """shop134.example (new30r, 15 Oct, both devices, 3 products failed): the colour was tapped, but the sizes are plain
    buttons in a box whose class names neither 'variant' nor 'option', so no size was chosen and the form stayed
    empty ('Choose your size'). A row of buttons showing the option's values is a picker too."""
    run = _product_only("plain_size_buttons", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "pass" and len(vase.attempts) == 1, (vase.verdict, vase.attempts[-1].error)
    assert "button Small" in str(_steps(vase)["variant_ready"].checks), _steps(vase)["variant_ready"].checks

def test_page_with_no_price_at_all_is_not_tested_never_down(tmp_path):
    """Anmol, 15 Oct: shop041.example (beds) and shop067.example (₹1,00,000 placeholder) show no price near the product
    name and no buy button: enquiry-only, 'not tested' with the reason, like 'Price on Request'; never DOWN."""
    run = _product_only("hidden_price", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "shows no price for this product" in vase.attempts[-1].error, \
        (vase.verdict, vase.attempts[-1].error)
    assert run.verdict != "down", run.verdict


def test_price_hidden_until_a_choice_with_a_disabled_buy_button_is_not_tested(tmp_path):
    """shop144.example (new30x, 16 Oct, desktop DOWN): a personalised perfume hides its price and keeps 'Add to cart' disabled
    until the shopper picks a perfume. No price near the name and no buy button a shopper can use = 'not tested'."""
    run = _product_only("price_after_choice", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "not tested" in vase.attempts[-1].error \
        and "disabled" in vase.attempts[-1].error, (vase.verdict, vase.attempts[-1].error)
    assert run.verdict != "down", run.verdict


def test_price_shown_with_gst_added_is_a_warning(tmp_path):
    """shop039.example (new31f, both devices DOWN): Shopify holds ₹32,000, the page shows 'Rs. 32,960 INR' = +3% GST
    (jewellery). The price the shopper sees is the catalog price plus a GST rate: a WARNING, never a failure."""
    run = _product_only("gst_price", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)["shows_title_price_image"]
    assert st.status == "warn" and "GST" in st.error, (vase.verdict, st.status, st.error)


def test_coming_soon_product_is_not_tested(tmp_path):
    """shop127.example (new31f, both devices DEGRADED): a pre-launch product page says 'Coming Soon' with no price and a
    'Notify me' button: not sold yet, 'not tested' with the reason."""
    run = _product_only("coming_soon_product", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    assert vase.verdict == "blocked" and "coming soon" in vase.attempts[-1].error.lower(), (vase.verdict, vase.attempts[-1].error)


def test_price_minus_a_named_prepaid_offer_is_a_warning(tmp_path):
    """Anmol, 15 Oct: shop096.example shows ₹1,092 for ₹1,149 under 'EXTRA 5% OFF ON ALL PREPAID ORDERS'. A page price
    that is the price minus a store-wide percentage the page names is a WARNING, not a failure."""
    run = _product_only("prepaid_price", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)["shows_title_price_image"]
    assert vase.verdict != "confirmed_fail" and st.status == "warn" and "the price minus 5%" in st.error, \
        (vase.verdict, st.status, st.error)


def test_customer_accounts_login_link_is_not_a_menu_page(tmp_path):
    """shop077.example (new30t, 15 Oct, both devices 'degraded'): the header's Login is Shopify's new customer accounts
    link '/customer_authentication/redirect', which answers 404 to a robot. A sign-in hand-off is not a menu page."""
    run, _ = _scan("customer_auth_link", tmp_path, max_products=1, max_collections=1, max_nav_links=6)
    nav = _case(run, "smoke.nav_links")
    assert nav.verdict == "pass", nav.attempts[-1].error
    assert not any("customer_authentication" in s.name for s in nav.attempts[-1].steps)

# ---------------- journeys 33 + 35: 'Buy it now' and third-party checkout apps (12 Oct 2026) ----------------

def _buy_now_only(mode, tmp_path, strict=False, **kw):
    """Only the cart suite's cart.buy_now case (journey 33). strict=True flips the builder's strict=False."""
    import radar.runner.executor as ex
    orig = ex.build_suites

    def built(sm, s):
        suites = orig(sm, s)
        for x in suites:
            if x.id == "cart":
                x.cases = [c for c in x.cases if c.check == "buy_now"]
                for c in x.cases:
                    c.params["strict"] = strict
        return suites
    ex.build_suites = built
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, **kw), only_suites=["cart"])[0]
    finally:
        srv.shutdown()
        ex.build_suites = orig


def test_buy_it_now_opens_shopify_checkout_showing_the_product(tmp_path):
    """Journey 33: the dynamic checkout button (rendered 600 ms after load, like Shopify's) is clicked once; the checkout
    renders fields (none filled) and names the vase. The add-to-cart tests still never click it (buy_now_first)."""
    c = _case(_buy_now_only("buy_now_ok", tmp_path), "cart.buy_now")
    st = _steps(c)
    assert c.verdict == "pass" and st["buy_now_opens_checkout"].status == "pass", [(s.name, s.status, s.error) for s in st.values()]
    d = st["buy_now_opens_checkout"].detail
    assert "clicked 'Buy it now'" in d and "Shopify checkout at /checkouts/cn/buynow" in d and "nothing typed" in d, d
    assert all(ch["ok"] for ch in st["buy_now_opens_checkout"].checks), st["buy_now_opens_checkout"].checks


def test_store_without_buy_it_now_is_information_only(tmp_path):
    c = _case(_buy_now_only("healthy", tmp_path), "cart.buy_now")
    st = _steps(c)
    assert c.verdict == "pass" and st["buy_now_not_judged"].status == "info", [(s.name, s.status, s.error) for s in st.values()]
    assert st["buy_now_not_judged"].detail == "no buy-now button on this store"
    assert "buy_now_opens_checkout" not in st


@pytest.mark.parametrize("mode,words", [
    ("buy_now_dead", "opens a checkout: expected a checkout page, popup or iframe, got nothing happened within 12 s"),
    ("buy_now_error", "checkout page HTTP status: expected < 400, got 500"),
])
def test_broken_buy_it_now_warns_now_and_fails_when_strict(tmp_path, mode, words):
    c = _case(_buy_now_only(mode, tmp_path), "cart.buy_now")
    st = _steps(c)["buy_now_opens_checkout"]
    assert c.verdict == "pass" and st.status == "warn" and words in st.error, (c.verdict, st.status, st.error)
    strict = _case(_buy_now_only(mode, tmp_path / "strict", strict=True), "cart.buy_now")
    assert strict.verdict == "confirmed_fail" and strict.attempts[-1].failed_step == "buy_now_opens_checkout", \
        (strict.verdict, strict.attempts[-1].error)
    assert words in strict.attempts[-1].error


@pytest.mark.parametrize("mode,app,kind", [("tp_checkout", "GoKwik", "iframe"), ("tp_checkout_popup", "Shopflo", "popup")])
def test_third_party_checkout_app_is_named_and_its_first_screen_renders(tmp_path, mode, app, kind):
    """Journey 35: the cart page names a checkout app; Radar clicks the store's checkout button, finds the app's iframe /
    popup on another origin, names the app and sees its mobile-number screen. Nothing typed, no OTP requested."""
    run = _cart_edit_only(mode, tmp_path)
    c = _case(run, "cart.edit_and_checkout")
    st = _steps(c)
    assert c.verdict == "pass" and all(s.status == "pass" for s in st.values()), [(s.name, s.status, s.error) for s in st.values()]
    d = st["checkout_opens"].detail
    assert d.startswith(f"{app} checkout opened ({kind}, localhost)"), d
    assert "phone-number screen ('Enter mobile number' box shown, NOT filled)" in d and "no OTP requested" in d, d
    assert "order summary names the product" in d, d
    if kind == "popup":
        assert d.endswith("popup closed"), d
    checks = {ch["what"]: ch for ch in st["checkout_opens"].checks}
    assert checks["checkout app named"]["actual"].startswith(f"{app} ({kind}"), checks
    assert st["remove_item"].status == "pass"        # the journey went on to the cart page and emptied it


@pytest.mark.parametrize("mode,words", [
    ("tp_checkout_blank", "checkout first screen rendered (GoKwik): expected phone-number / OTP screen or order summary "
                          "(nothing typed), got blank"),
    ("tp_checkout_script_404", "GoKwik checkout opens from the cart's checkout button: expected a popup, iframe or checkout "
                               "page, got nothing opened within 12 s; GoKwik file"),
])
def test_third_party_checkout_that_did_not_show_is_not_tested_never_works(tmp_path, mode, words):
    """29 Dec: it was a warning inside a PASS, so the owner read "works". Not proof of a break either: "couldn't test"."""
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    st = _steps(c)["checkout_opens"]
    assert c.verdict == "blocked" and st.status == "skip" and words[:120] in st.error, (c.verdict, st.status, st.error)
    if mode == "tp_checkout_script_404":
        assert "answered HTTP 404" in st.error, st.error


def test_product_with_an_open_incident_is_retested_every_run_until_it_passes(tmp_path):
    """14 Oct, Anmol's option (a): a problem found on a product stays re-checked on that product, whatever the
    sample picks later, and closes the moment it passes; a product that left the catalog closes with that reason."""
    from radar.core.storage import Storage
    srv, url = serve("healthy")
    try:
        s = _settings(tmp_path, max_products=1)
        run1, _ = scan(url, s)
        pdps = [c.case_id for c in run1.cases if c.case_id.startswith("product.pdp.")]
        assert pdps == ["product.pdp.ceramic-vase"], pdps          # the normal sample tests one product
        st = Storage(tmp_path)
        # pretend an earlier run found problems on the spoon set (never sampled) and on a product since removed
        st._touch_incident(f"{run1.site_id}|product.pdp.wooden-spoon-set|price", run1.site_id,
                           "product.pdp.wooden-spoon-set", "price missing")
        st._touch_incident(f"{run1.site_id}|product.pdp.old-rug|title", run1.site_id, "product.pdp.old-rug", "no title")
        st.db.commit()
        run2, _ = scan(url, s, storage=st)
        pdps = {c.case_id: c.verdict for c in run2.cases if c.case_id.startswith("product.pdp.")}
        assert set(pdps) == {"product.pdp.wooden-spoon-set", "product.pdp.ceramic-vase"}, pdps   # pin + the normal sample
        assert pdps["product.pdp.wooden-spoon-set"] == "pass"
        inc = {i["case_id"]: i for i in st.incidents(run2.site_id)}
        assert inc["product.pdp.wooden-spoon-set"]["status"] == "resolved"     # passed this run -> closed
        assert inc["product.pdp.old-rug"]["status"] == "resolved" and "no longer" in inc["product.pdp.old-rug"]["last_error"]
        assert any("old-rug" in n and "no longer in the store's catalog" in n for n in run2.notes)
        run3, _ = scan(url, s, storage=st)
        assert [c.case_id for c in run3.cases if c.case_id.startswith("product.pdp.")] == ["product.pdp.ceramic-vase"]
    finally:
        srv.shutdown()


def test_worker_scans_a_claimed_store_and_reports_back(tmp_path, monkeypatch):
    """The live runner end to end: a monitor row for the mock store is claimed, scanned on both devices in a real
    browser, and finished with the store's verdict; a second claim finds nothing due. Upload is off (no key)."""
    from radar import worker as w
    from tests.test_worker import FakeQueue
    srv, url = serve("healthy")
    try:
        q = FakeQueue([{"id": "m1", "url": url, "devices": ["desktop", "mobile"], "quick": True, "allow_cart": True}])
        monkeypatch.delenv("BUGRADAR_KEY", raising=False)
        lines = []
        ran = w.run_once(q, _settings(tmp_path), "test-box", upload=True, log=lines.append)
        assert ran["id"] == "m1"
        (mid, status, note), = q.finished
        assert (mid, status) == ("m1", "healthy"), (status, note)
        assert "desktop: healthy; mobile: healthy" in note and "NOT uploaded" in note     # no key = said so, not silent
        assert w.run_once(q, _settings(tmp_path), "test-box", upload=False, log=lines.append) is None
        assert len(list(tmp_path.glob("sites/*/runs/*/run.json"))) == 2      # one run per device on disk
    finally:
        srv.shutdown()


# ---------------- store features (14 Oct): pincode checker, discount box ----------------

def _feature(mode, tmp_path, suites, **kw):
    srv, url = serve(mode)
    try:
        return scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2, **kw),
                    only_suites=list(suites))[0]
    finally:
        srv.shutdown()


def test_store_without_a_pincode_checker_is_information_only(tmp_path):
    run = _feature("healthy", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_not_judged"].status == "info" and "no delivery-pincode checker" in st["pincode_not_judged"].detail


def test_pincode_checker_that_answers_passes_with_the_answer_recorded(tmp_path):
    run = _feature("pincode_ok", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass", (c.attempts[-1].error, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
    assert st["pincode_answers"].status == "pass" and "Delivery by Thu" in st["pincode_answers"].detail and "400001" in st["pincode_answers"].detail
    assert "pincode box 'Enter pincode', button 'CHECK'" in st["pincode_box"].detail


def test_pincode_checker_under_a_sticky_bar_is_still_used(tmp_path):
    """shop078 / shop040 / shop017 (first real run, 14 Oct): the box was found, the click timed out (a
    sticky buy bar covered it at the bottom edge). Scroll to the middle first, like a shopper would."""
    run = _feature("pincode_covered", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_answers"].status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert "Delivery by Thu" in st["pincode_answers"].detail
    assert "pressed its button" in st["pincode_answers"].detail or "through the cover" in st["pincode_answers"].detail


def test_pincode_checker_that_redraws_itself_is_still_used(tmp_path):
    """shop078 / shop040 / shop017 (15 Oct re-test): the widget is app-rendered and redraws itself every
    few hundred ms, so the nodes Radar found are gone by the time it types ('Locator.evaluate: Timeout 30000ms').
    Radar must find the widget again before every action."""
    run = _feature("pincode_rerender", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_answers"].status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert "Delivery by Thu" in st["pincode_answers"].detail and "400001" in st["pincode_answers"].detail


def test_pincode_checker_that_keeps_checking_is_waited_for(tmp_path):
    """shop017 (15 Oct): 'Checking servicability ...' for longer than 8 s. Radar waits while the widget says it is
    working (up to 25 s) and records a slow answer, not 'no answer'."""
    run = _feature("pincode_slow", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_answers"].status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert "Delivery by Sat" in st["pincode_answers"].detail and "after 1" in st["pincode_answers"].detail   # 'after 11.x s'


def test_pincode_checker_that_stays_silent_is_a_warning(tmp_path):
    run = _feature("pincode_dead", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_answers"].status == "warn", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert "nothing within 8 s" in st["pincode_answers"].error and "pressed its button" in st["pincode_answers"].error
    assert run.verdict == "healthy"          # a warning, never a down store (strict=False until a bench measures it)


def test_discount_box_rejects_a_junk_code_and_a_silent_or_crashing_one_warns(tmp_path):
    ok = _feature("coupon_ok", tmp_path / "ok", ("cart",))
    c = _case(ok, "cart.discount_code")
    st = _steps(c)
    assert c.verdict == "pass", (c.attempts[-1].error, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
    assert st["junk_code_rejected"].status == "pass" and "Invalid discount code" in st["junk_code_rejected"].detail
    assert st["cart_cleaned_up"].status == "pass"
    for mode, expect in (("coupon_dead", "no message within 8 s"), ("coupon_crash", "answered HTTP 500")):
        run = _feature(mode, tmp_path / mode, ("cart",))
        c = _case(run, "cart.discount_code")
        st = _steps(c)
        assert c.verdict == "pass" and st["junk_code_rejected"].status == "warn", (mode, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
        assert expect in st["junk_code_rejected"].error, (mode, st["junk_code_rejected"].error)
        assert st["cart_cleaned_up"].status == "pass"
    plain = _feature("healthy", tmp_path / "plain", ("cart",))
    st = _steps(_case(plain, "cart.discount_code"))
    assert "no discount / coupon box" in st["cart_page"].detail and "junk_code_rejected" not in st


def test_data_requests_come_from_inside_the_page_so_cloudflares_client_fingerprint_block_does_not_bite(tmp_path, monkeypatch):
    """Contabo vmi3647713, 18 Oct: from a datacenter address Cloudflare answered 429 to EVERY data request made with
    Playwright's context.request client (a Node HTTP client), signed or not, while the same /products.json fetched from
    inside the page answered 200 (as did a page load). The mock answers 429 to any data request without the browser's
    Sec-Fetch-Mode header. Radar must pass as healthy, and the Node client must not have been the one asking."""
    from tests.mockstore.server import Handler
    Handler.EDGE_429 = 0
    run, _ = _scan("edge_fingerprint", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    assert run.verdict == "healthy", [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases if c.verdict != "pass"]
    assert not any("rate-limit" in n for n in run.notes), run.notes
    assert Handler.EDGE_429 == 0, f"{Handler.EDGE_429} data requests still came from the non-browser client"


def test_product_shown_under_a_reworded_name_is_not_a_hidden_product(tmp_path):
    """shop014.example (Contabo probe, 18 Oct, both devices): custom product pages with no cart form show the
    product as 'STRENGTH / Back Print Acid Wash Hoodie' for the catalog's 'NBD STRENGTH — Back Print Acid Wash Hoodie';
    every word of the name is there, in another order. Radar called each page 'other content' and failed the store."""
    run = _product_only("reworded_name", tmp_path, max_products=1)
    vase = _case(run, "product.pdp.ceramic")
    st = _steps(vase)
    assert "other content" not in (st["loads"].error or ""), st["loads"].error
    assert st["loads"].status == "pass", st["loads"].error


# ---------------- store features (22 Oct): WhatsApp chat button, Cash on Delivery ----------------

WA_HOST = re.compile(r"^https?://(?:wa\.me|(?:[a-z]+\.)?whatsapp\.com|wa\.link)(?:/|$)", re.I)


@pytest.fixture
def wa_guard(monkeypatch):
    """Proves Radar never reached WhatsApp (or a shortener): every answer from those hosts must be Radar's own empty
    reply (x-radar-caught), never the real site (review, 22 Oct: GitHub's machines have internet)."""
    from radar.core.browser import Browser
    real, reached = Browser.new_context, []

    def new_context(self):
        ctx = real(self)
        ctx.on("response", lambda r: reached.append(r.url) if WA_HOST.search(r.url) and not (r.headers or {}).get("x-radar-caught") else None)
        return ctx
    monkeypatch.setattr(Browser, "new_context", new_context)
    yield reached
    assert reached == [], f"Radar reached WhatsApp / a shortener: {reached}"


def _wa(mode, tmp_path):
    run = _feature(mode, tmp_path, ("smoke",), allow_cart_flow=False)
    c = _case(run, "smoke.whatsapp")
    return c, _steps(c)


def test_a_store_without_whatsapp_is_information_only(tmp_path):
    c, st = _wa("healthy", tmp_path)
    assert c.verdict == "pass" and st["whatsapp_not_judged"].status == "info", [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]


def test_a_whatsapp_button_with_a_full_number_passes(tmp_path):
    c, st = _wa("wa_ok", tmp_path)
    assert c.verdict == "pass" and st["whatsapp_number"].status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert "+919876543210" in st["whatsapp_number"].detail and "homepage" in st["whatsapp_number"].detail


def test_a_whatsapp_button_with_a_number_that_cannot_be_dialled_fails(tmp_path):
    """wa.me/12345: every shopper who taps it reaches no one (positive evidence -> failure, confirmed on retry)."""
    c, st = _wa("wa_bad", tmp_path)
    assert c.verdict == "confirmed_fail", (c.verdict, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])
    assert "5 digits" in st["whatsapp_number"].error, st["whatsapp_number"].error
    c, st = _wa("wa_zero", tmp_path)
    assert c.verdict == "confirmed_fail" and "starts with 0" in st["whatsapp_number"].error, st["whatsapp_number"].error


def test_a_whatsapp_number_without_the_country_code_is_a_warning(tmp_path):
    c, st = _wa("wa_no_cc", tmp_path)
    assert c.verdict == "pass" and st["whatsapp_number"].status == "warn", (c.verdict, st["whatsapp_number"].error)
    assert "919876543210" in st["whatsapp_number"].error


def test_a_whatsapp_button_without_an_address_is_tapped_with_whatsapp_blocked(tmp_path, wa_guard):
    """window.open, a page navigation, a panel with a link: Radar reads where it goes and never opens WhatsApp."""
    for mode in ("wa_widget_ok", "wa_widget_nav", "wa_widget_panel"):
        c, st = _wa(mode, tmp_path / mode)
        assert c.verdict == "pass" and st["whatsapp_number"].status == "pass", \
            (mode, c.verdict, [(s.name, s.status, s.error, s.detail) for s in c.attempts[-1].steps])
        assert "+918888888888" in st["whatsapp_number"].detail, (mode, st["whatsapp_number"].detail)


def test_a_whatsapp_button_that_does_nothing_is_a_warning(tmp_path, wa_guard):
    c, st = _wa("wa_widget_dead", tmp_path)
    assert c.verdict == "pass" and st["whatsapp_button_responds"].status == "warn", \
        (c.verdict, [(s.name, s.status, s.error) for s in c.attempts[-1].steps])


def test_a_whatsapp_share_link_is_not_a_chat_button(tmp_path):
    c, st = _wa("wa_share_only", tmp_path)
    assert c.verdict == "pass" and "whatsapp_number" not in st, [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]
    assert st["whatsapp_note"].status == "info" and "share link" in st["whatsapp_note"].detail


def test_a_whatsapp_business_short_link_is_not_judged(tmp_path):
    c, st = _wa("wa_short", tmp_path)
    assert c.verdict == "pass" and "whatsapp_number" not in st and "short link" in st["whatsapp_note"].detail, \
        [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]


def test_a_whatsapp_button_only_on_product_pages_is_found_there(tmp_path):
    c, st = _wa("wa_product_only", tmp_path)
    assert c.verdict == "pass" and "product page" in st["whatsapp_number"].detail, st["whatsapp_number"].detail


def test_cod_wording_is_recorded_and_a_contradiction_is_a_warning(tmp_path):
    """The page says 'COD available on all orders', the pincode checker for Mumbai 400001 says 'COD not available'."""
    run = _feature("pincode_cod_no", tmp_path, ("product",))
    c = _case(run, "product.pincode")
    st = _steps(c)
    assert c.verdict == "pass" and st["pincode_answers"].status == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]
    assert st["cod_agrees"].status == "warn" and "COD is available" in st["cod_agrees"].error, st["cod_agrees"].error
    assert "the pincode answer for 400001 says COD is not available" in st["cod"].detail, st["cod"].detail


def test_cod_that_agrees_or_is_only_on_the_page_is_information(tmp_path):
    run = _feature("pincode_ok", tmp_path / "ok", ("product",))
    st = _steps(_case(run, "product.pincode"))
    assert "cod_agrees" not in st and "pincode answer for 400001 says COD is available" in st["cod"].detail, st["cod"].detail
    run = _feature("cod_badge_only", tmp_path / "badge", ("product",))
    st = _steps(_case(run, "product.pincode"))
    assert st["cod"].status == "info" and "the product page says COD is available" in st["cod"].detail, st["cod"].detail


def test_a_whatsapp_icon_through_a_link_shortener_is_never_clicked(tmp_path, wa_guard):
    c, st = _wa("wa_icon_shortlink", tmp_path)
    assert c.verdict == "pass" and "whatsapp_number" not in st and "link shortener" in st["whatsapp_note"].detail, \
        [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]


def test_a_whatsapp_link_to_the_stores_own_redirect_page_is_read_from_the_redirect(tmp_path, wa_guard):
    srv, url = serve("wa_store_redirect")
    try:
        run = scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2, allow_cart_flow=False),
                   only_suites=["smoke"])[0]
    finally:
        srv.shutdown()
    st = _steps(_case(run, "smoke.whatsapp"))
    assert st["whatsapp_number"].status == "pass" and "+918888888888" in st["whatsapp_number"].detail, st
    # asked for its redirect only (Playwright's HTTP client, no browser navigation), never followed to WhatsApp
    assert srv.wa_redirect_hits and all(mode == "" for _, mode in srv.wa_redirect_hits), srv.wa_redirect_hits


def test_a_whatsapp_button_that_loads_a_redirect_page_or_the_app_scheme_is_caught(tmp_path, wa_guard):
    for mode in ("wa_widget_redirect", "wa_widget_scheme", "wa_share_and_widget"):
        c, st = _wa(mode, tmp_path / mode)
        assert c.verdict == "pass" and st["whatsapp_number"].status == "pass", \
            (mode, c.verdict, [(s.name, s.status, s.error, s.detail) for s in c.attempts[-1].steps])
        assert "+918888888888" in st["whatsapp_number"].detail, (mode, st["whatsapp_number"].detail)


def test_the_hostile_themes_chat_bubble_has_a_real_number(tmp_path):
    """The hostile mock's WhatsApp bubble (it covers buttons) carries a real number, so the whole-store test stays
    about what it tests."""
    c, st = _wa("hostile", tmp_path)
    assert c.verdict == "pass", [(s.name, s.status, s.error) for s in c.attempts[-1].steps]


def test_a_whatsapp_named_link_to_another_site_is_never_tapped(tmp_path, wa_guard, monkeypatch):
    import radar.checks.features as feat
    tapped = []
    real = feat._tap_whatsapp_widget
    monkeypatch.setattr(feat, "_tap_whatsapp_widget", lambda *a, **k: tapped.append(1) or real(*a, **k))
    c, st = _wa("wa_external_named", tmp_path)
    assert c.verdict == "pass" and tapped == [] and st["whatsapp_not_judged"].status == "info", \
        [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]


def test_a_whatsapp_group_invite_is_named_not_judged(tmp_path, wa_guard):
    """shop071.example on phones (23 Oct): the only visible WhatsApp link was a community invite; it was dropped silently."""
    c, st = _wa("wa_group_only", tmp_path)
    assert c.verdict == "pass" and "whatsapp_number" not in st and "group invite" in st["whatsapp_note"].detail, \
        [(s.name, s.status, s.detail) for s in c.attempts[-1].steps]


def test_throttled_checks_get_a_second_go_after_a_pause(tmp_path, monkeypatch):
    """Contabo, 17 Nov (after #29): Add to cart, Buy it now and the cart drawer on bugradar-shopper-test said 'could not
    check' on a burst of 429s to /cart.js every run, so the store read 'blocked'. A check the platform throttled is run
    again at the end of the run, after a pause and more slowly; when it gets through, its real result counts."""
    from radar.core.browser import Session
    from radar.runner import executor
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    seen = []
    srv, url = serve("cart_burst_429")
    try:
        run, _ = scan(url, _settings(tmp_path, max_products=1, max_collections=1, max_nav_links=2),
                      progress=lambda e, d: seen.append((e, d)))
    finally:
        srv.shutdown()
    again = [c for c in run.cases if any("second go" in (a.note or "") for a in c.attempts)]
    assert again, [(c.case_id, c.verdict, c.attempts[-1].error) for c in run.cases]
    assert all(c.verdict == "pass" for c in again), [(c.case_id, c.verdict, c.attempts[-1].error) for c in again]
    assert not [c for c in run.cases if executor.throttled(c)], [(c.case_id, c.attempts[-1].error) for c in run.cases]
    assert run.verdict == "healthy", (run.verdict, [(c.case_id, c.verdict) for c in run.cases if c.verdict != "pass"])
    assert any("Shopify slowed Radar down during" in n and "got through" in n for n in run.notes), run.notes
    pauses = [d for e, d in seen if e == "throttle_pause"]
    assert len(pauses) == 1 and pauses[0]["seconds"] == executor.THROTTLE_RETRY_PAUSE
    assert not any(c.incident_signature for c in run.cases)


def test_a_store_throttled_on_the_second_go_too_stays_could_not_check(tmp_path, monkeypatch):
    """rate_limited answers 429 to every product-data read, always: the second go is throttled too, the checks stay
    'could not check' (never failed, never an incident) and the note says they were tried again."""
    from radar.core.browser import Session
    from radar.runner import executor
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    run, _ = _scan("rate_limited", tmp_path, allow_cart_flow=False, max_products=1, max_collections=1, max_nav_links=2)
    stuck = [c for c in run.cases if executor.throttled(c)]
    assert stuck and not any(c.verdict == "confirmed_fail" for c in run.cases)
    assert any("still could not be checked (not a store problem)" in n for n in run.notes), run.notes
    assert not any(c.incident_signature for c in run.cases)


def test_throttled_product_data_is_read_from_the_page_and_the_checks_run(tmp_path, monkeypatch):
    """17 Nov, GitHub bench of the 3 demo stores: Buy it now / Discount box 'could not check' on 4 of 6 runs because
    /products/<h>.js answered 429, even on a second go. The product page the check had open carries the same facts
    (Dawn's ld+json: one offer per variant, with its ?variant= link and stock; ShopifyAnalytics: ids and prices)."""
    from radar.core.browser import Session
    from radar.runner import executor
    monkeypatch.setattr(Session, "backoff_scale", 0.02, raising=False)
    run, _ = _scan("rate_limited_dawn_ld", tmp_path, max_products=1, max_collections=1, max_nav_links=2)
    # the sold-out check stays 'could not check' on purpose: a page never vouches for 'sold out' in Shopify's place
    data = [c for c in run.cases if c.suite in ("product", "journey", "cart") and c.case_id != "product.sold_out"]
    assert len(data) >= 4 and not [c for c in data if executor.throttled(c)], \
        [(c.case_id, c.verdict, (c.attempts[-1].error or "")[:80]) for c in data if c.verdict != "pass"]
    assert not any(c.verdict == "confirmed_fail" for c in run.cases), \
        [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict == "confirmed_fail"]
    from_page = [c for c in data for st in c.attempts[-1].steps for x in st.checks
                 if "read from the product page" in str(x.get("actual"))]
    assert from_page, "no check read the product from the page"
    assert run.verdict == "healthy", run.verdict
    assert [c.verdict for c in run.cases if c.case_id == "product.sold_out"] in ([], ["blocked"], ["pass"])


def test_consentx_shadow_banner_gets_only_necessary_never_allow_all(tmp_path):
    """App Review Test Store, 18-19 Nov: a ConsentX banner (all of it inside an empty host div's open shadow root, with a
    full-screen backdrop) offered 'Allow All' / 'Accept only necessary' / 'Adjust Preferences'. Radar refused 'Accept
    only necessary' (it says accept), the backdrop stayed, and Add to cart was emailed to the store owner as broken
    ('<div id="consentx-cookie-consent"> intercepts pointer events') six times in two days."""
    for device in ("desktop", "mobile"):
        srv, url = serve("consentx_shadow")
        try:
            run, _ = scan(url, _settings(tmp_path / device), device=device)
        finally:
            srv.shutdown()
        bad = [(c.case_id, c.verdict, (c.attempts[-1].error or "")[:100]) for c in run.cases
               if c.suite in ("journey", "cart") and c.verdict != "pass"]
        assert not bad, (device, bad)
        closed = [k for c in run.cases for k in _checks(c) if k["what"] == "cookie popup closed"]
        assert closed and all("'Accept only necessary'" in k["actual"] for k in closed), (device, closed[:3])
        assert not any("Allow All" in k["actual"] or "Adjust" in k["actual"] for k in closed)
        assert not any("intercepts pointer events" in (c.attempts[-1].error or "") for c in run.cases)


def test_a_cookie_wall_with_only_accept_is_set_aside_never_accepted(tmp_path):
    run, _ = _scan("cookie_accept_only", tmp_path)
    j = _case(run, "journey.")
    assert j.verdict == "pass", j.attempts[-1].error
    closed = [k for c in run.cases for k in _checks(c) if k["what"] == "cookie popup closed"]
    assert closed and all("set aside" in k["actual"] and "never accepts" in k["actual"] for k in closed), closed[:3]
    assert not any("clicked 'Accept'" in k["actual"] for k in closed)
    assert not [c for c in run.cases if c.verdict == "confirmed_fail"], \
        [(c.case_id, c.attempts[-1].error) for c in run.cases if c.verdict == "confirmed_fail"]


# ---------------- 29 Dec 2026: the store's own Checkout button is pressed, and where it leads is checked ----------------

def _why(c):
    a = c.attempts[-1]
    return f"{c.verdict} | {a.failed_step} | {a.error} | {[(s.name, s.status, (s.detail or s.error)) for s in a.steps]}"


def test_checkout_button_is_pressed_and_opens_the_stores_own_checkout(tmp_path):
    c = _case(_cart_edit_only("healthy", tmp_path), "cart.edit_and_checkout")
    st = _steps(c)
    assert c.verdict == "pass" and "pressed the store's Checkout button: opened 127.0.0.1/checkout" in st["checkout_opens"].detail, _why(c)
    assert st["checkout_page_shows_order"].status == "pass" and "none filled; nothing submitted" in st["checkout_page_shows_order"].detail, _why(c)


@pytest.mark.parametrize("mode,words", [
    ("checkout_hijack", "it opens another website: localhost"),
    ("checkout_dead", "nothing happened within 20 s of pressing it"),
    ("checkout_dead_newsletter", "nothing happened within 20 s of pressing it"),     # 31 Dec: the footer's required box excused it
    ("checkout_dead_noise", "nothing happened within 20 s of pressing it"),
    ("checkout_broken", "checkout page HTTP status: expected < 400, got 500"),
])
def test_a_checkout_nobody_can_use_fails(tmp_path, mode, words):
    """Before 29 Dec all three were a PASS for the store owner (the last one a warning inside it)."""
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    assert c.verdict == "confirmed_fail" and c.attempts[-1].failed_step == "checkout_opens" and words in c.attempts[-1].error, _why(c)
    assert len(c.attempts) >= 2, "a failure is confirmed on a second try before anyone is told"


@pytest.mark.parametrize("mode,words", [
    ("checkout_refused", "could not be verified"),
    ("checkout_sign_in", "sign in before checkout"),
])
def test_a_checkout_we_may_not_see_is_not_tested_never_broken(tmp_path, mode, words):
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    assert c.verdict == "blocked" and words in c.attempts[-1].error, _why(c)


def test_a_cart_that_was_never_reached_is_not_tested_never_passed(tmp_path):
    """31 Dec 2026, a real store: the item did not get into Radar's cart, the case ended there and said 'works'."""
    c = _case(_cart_edit_only("cart_broken", tmp_path), "cart.edit_and_checkout")
    assert c.verdict == "blocked" and "so they were not tested" in c.attempts[-1].error, _why(c)


def test_a_payment_panel_on_the_cart_page_is_the_stores_checkout(tmp_path):
    """31 Dec 2026, a real store: its app draws the payment panel into the cart page. No new page, no frame: Radar saw nothing."""
    c = _case(_cart_edit_only("checkout_panel", tmp_path), "cart.edit_and_checkout")
    d = _steps(c)["checkout_opens"].detail
    assert c.verdict == "pass" and "a payment panel opened on the cart page itself" in d and "Choose how to pay" in d, _why(c)
    assert "nothing chosen, typed or paid" in d and "checkout_page_shows_order" not in _steps(c), _why(c)
    assert _steps(c)["remove_item"].status == "pass", _why(c)


@pytest.mark.parametrize("mode,words", [
    ("checkout_minimum", "the store answered with a message: Minimum order not met for delivery"),
    ("checkout_alert", "the store answered with a message: Select a delivery date and time first"),
    ("checkout_inline", "the store answered with a message: Bitte zuerst einen Liefertag nennen"),
    ("checkout_panel_closed", "a window opened on the cart page that Radar does not read: no words"),
])
def test_a_store_that_answers_the_press_has_no_dead_button(tmp_path, mode, words):
    """31 Dec 2026, a real store: minimum order $55, then a pop-up asking for a delivery date. The button works; /checkout is
    then opened by its address, and the run says so."""
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    d = _steps(c)["checkout_opens"].detail
    assert c.verdict == "pass" and "the button was pressed but did not lead there: " + words in d, _why(c)


@pytest.mark.parametrize("mode,step,words", [
    ("checkout_terms", "checkout_opens", "accept terms first"),
    ("cart_odd_box", "cart_page_line", "quantity and remove were not tried"),
])
def test_odd_but_working_stores_pass_and_say_what_was_left_out(tmp_path, mode, step, words):
    c = _case(_cart_edit_only(mode, tmp_path), "cart.edit_and_checkout")
    assert c.verdict == "pass" and words in _steps(c)[step].detail, _why(c)
    assert "opens" in _steps(c)["checkout_opens"].detail or "opened" in _steps(c)["checkout_opens"].detail, _why(c)


@pytest.mark.parametrize("mode,stages", [("healthy", ["home", "menu", "product", "add", "cart", "checkout"]), ("checkout_dead", ["home", "menu", "product", "add", "cart", "checkout"])])
def test_the_shoppers_path_goes_up_in_six_small_pictures(mode, stages, tmp_path):
    """29 Dec: 'your shopper's path' on the dashboard. Only for a store's own checks, never for a free scan."""
    import base64
    from tools.upload_dashboard import MAX_PATH_BYTES, to_payload
    run, d = _scan(mode, tmp_path)
    raw = json.loads((d / "run.json").read_text())
    pics = [a for r in to_payload(raw, d, "", None, {"monitor_id": "m"})["results"] for a in r.get("artifacts") or [] if a["name"].startswith("path-")]
    assert [a["name"] for a in sorted(pics, key=lambda a: [f"path-{s}.jpg" for s in stages].index(a["name"]))] == [f"path-{s}.jpg" for s in stages]
    sizes = [len(base64.b64decode(a["data_base64"])) for a in pics]
    assert all(1000 < n <= MAX_PATH_BYTES for n in sizes) and sum(sizes) < 400_000, sizes
    assert not [a for r in to_payload(raw, d, "", None)["results"] for a in r.get("artifacts") or [] if a["name"].startswith("path-")]
