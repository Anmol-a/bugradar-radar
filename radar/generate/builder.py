"""Generator: SiteMap -> Suites of TestCases. No hand-written journeys per site.

Deterministic rules, not an LLM: the same site map always produces the same suites, so
results are comparable run to run. (LLM-proposed extra cases are a later layer.)

Suites and why they exist:
  journey  critical  Can a shopper get from the homepage to checkout by clicking? (one session)
  smoke    critical  Is the store up at all? Homepage health + nav links resolve.
  catalog  major     Can shoppers browse? Each sampled collection loads and lists products.
  product  major     Can shoppers evaluate? PDP loads, has title/price/image, buy button visible.
  cart     critical  Can shoppers buy? Add to cart -> cart has it -> checkout button visible.
  search   major     Can shoppers find? A search for a real product returns results.
  health   minor     SEO/meta basics and a correct 404.
  info     minor     Footer policy + contact pages have real content; the account login page opens.
"""
from __future__ import annotations

import re

from radar.core.config import Settings
from radar.core.models import SiteMap, Suite, TestCase
from radar.discovery.shopify_data import price_ok


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40] or "x"


def _pinned_first(items, pinned_handles, n):
    """The normal sample of n, plus every item with an open incident in front of it (14 Oct, Anmol's option (a)):
    a product or collection that failed once is tested in EVERY later run until it passes, and the pins never eat
    into the normal coverage. Pinned items missing from `items` (e.g. a sold-out pin when only in-stock ones are
    offered) are not re-added here; discovery already put them in sm.products / sm.collections."""
    pins = [x for x in items if x.handle in pinned_handles]
    rest = [x for x in items if x not in pins]
    return pins + rest[:n]


GENERIC = {"with", "pack", "size", "combo", "free", "mens", "women", "womens", "unisex", "kids", "new", "the",
           "and", "for", "set", "pcs", "piece", "pieces", "travel", "mini", "gift", "copy", "plain", "regular",
           # promo / bundle words: stores often keep these items out of search on purpose (shop040.example
           # 'Mystery Merch', bench 9: the store's search app showed 12 other products for 'mystery')
           "mystery", "merch", "bundle", "bundles", "sampler", "trial", "surprise", "offer", "offers", "freebie",
           "hamper", "limited", "edition", "exclusive", "special", "value", "saver", "deal", "deals", "full", "half"}


NO_MATCH_TERM = "qzxvbugradar"    # a word no store sells (journey 27)


def _stems(w: str) -> set[str]:
    """'plums' -> {'plums', 'plum'}; 'berries' -> {'berries', 'berry'}; 'glasses' -> {'glasses', 'glass'}."""
    out = {w}
    if w.endswith("ies") and len(w) > 4:
        out.add(w[:-3] + "y")
    if w.endswith("es") and len(w) > 4:
        out.add(w[:-2])
    if w.endswith("s") and len(w) > 3:
        out.add(w[:-1])
    return out


def _search_term(handle: str, title: str, brand_words: set[str]) -> str:
    """A word a shopper would search for: from the product handle/title, never the brand name or
    a generic word, letters only, 4+ chars. Pure, unit-tested."""
    def brand(w: str) -> bool:
        # a brand word, or part of a run-together brand like the domain label 'thehouseofrare' ('rare', 'house'):
        # thehouseofrare.com, bench 7 searched 'rare' and every product matched by brand, none by name
        # plural of a brand word too: shop040.example, bench 9 searched 'plums' and got all 246 products by brand
        return any(s in brand_words or any(len(b) >= len(s) + 3 and s in b for b in brand_words) for s in _stems(w))
    for source in (handle.replace("-", " "), title):
        for w in re.findall(r"[A-Za-z]{4,}", source or ""):
            if not brand(w.lower()) and w.lower() not in GENERIC:
                return w.lower()
    return ""


def _brand_words(sm: SiteMap) -> set[str]:
    """Store-name words: the domain label (whole and hyphen-split) and EVERY part of the homepage title
    ('Premium Clothing Brand in India - The House of Rare': the brand is after the dash)."""
    label = sm.site_id.split(".")[0]
    words = {label.replace("-", "")} | set(re.findall(r"[a-z]{3,}", label.replace("-", " ")))
    words |= {w.lower() for w in re.findall(r"[A-Za-z]{3,}", sm.home_title or "")}
    for p in sm.products:                    # Shopify 'vendor' = the brand(s): 'Rare Rabbit', 'Rareism', 'Thor'
        v = getattr(p, "vendor", "") or ""
        words |= {w.lower() for w in re.findall(r"[A-Za-z]{3,}", v)} | ({re.sub(r"[^a-z]", "", v.lower())} if v else set())
    return words


def build_suites(sm: SiteMap, s: Settings) -> list[Suite]:
    if sm.platform != "shopify":
        return []
    base = sm.base_url
    suites: list[Suite] = []

    priced = [p for p in sm.products if price_ok(p.price)]          # skip free samples / gifts
    if sm.collections and priced:
        cart = " → add to cart → cart → checkout button" if s.allow_cart_flow else ""
        suites.append(Suite("journey", "Shopper journey", "Click through the store like a shopper, one session", [
            TestCase("journey.shopper", "journey", f"Home → collection → product{cart}", "shopper_journey",
                     {"home": base + "/", "collection_url": sm.collections[0].url,
                      "product_handles": [p.handle for p in priced if p.available][:15],
                      "allow_cart": s.allow_cart_flow, "cart_path": sm.cart_path}, "critical",
                     "End to end by clicking: menu link, product card, buy button, cart. Checkout never clicked.")]))

    smoke = Suite("smoke", "Smoke", "Store is up and navigable")
    smoke.cases.append(TestCase("smoke.home_health", "smoke", "Homepage loads healthy", "page_health",
                                {"url": base + "/", "max_load_secs": 8}, "critical",
                                "HTTP < 400, has title, no JS errors, images load, under 8s"))
    if sm.nav:
        smoke.cases.append(TestCase("smoke.nav_links", "smoke", "Navigation links resolve", "links_resolve",
                                    {"urls": [n["url"] for n in sm.nav[:15]], "max_links": s.max_nav_links}, "major",
                                    "Each menu page opens in the browser and shows content"))
    if s.shopify_menu:     # 29 Oct (Shopify review 2.2.1): the menus as the store's Shopify admin defines them
        left = s.shopify_menu_note or {}
        out = ", ".join(x for x in (f"{left.get('over_cap')} more over the limit" if left.get("over_cap") else "",
                                    f"{left.get('offsite')} to other sites" if left.get("offsite") else "",
                                    f"{left.get('skipped')} account / cart pages" if left.get("skipped") else "") if x)
        smoke.cases.append(TestCase("smoke.shopify_menu", "smoke", "Every link in your Shopify menus opens (read from Shopify)",
                                    "links_resolve", {"urls": [m["url"] for m in s.shopify_menu],
                                                      "max_links": len(s.shopify_menu)}, "major",
                                    "The store's menus read from Shopify (main menu, footer and others): each link opens "
                                    "in the browser and shows content, including links the theme hides in a drawer or "
                                    "mega menu" + (f". Not opened: {out}" if out else "")))
    smoke.cases.append(TestCase("smoke.mobile_menu", "smoke", "Menu opens on phones", "mobile_menu", {"home": base + "/"},
                                "minor", "On a phone-sized screen, tapping the menu button shows the menu's links "
                                "(judged on phones only)"))      # journey 16
    if sm.more_links:      # journey 15: links beyond the menu (announcement bar, homepage sections, footer)
        smoke.cases.append(TestCase("smoke.more_links", "smoke", "Links beyond the menu open (announcement bar, homepage, footer)",
                                    "more_links_resolve", {"links": sm.more_links}, "minor",
                                    "Each opens in the browser, is not an error / 'page not found' page and not the homepage"))
    suites.append(smoke)

    catalog = Suite("catalog", "Catalog", "Collections load and list products")
    for c in _pinned_first(sm.collections, sm.pinned_collections, s.max_collections):
        catalog.cases.append(TestCase(f"catalog.collection.{_slug(c.handle)}", "catalog",
                                      f"Collection '{c.title}' lists products", "collection_page",
                                      {"url": c.url}, "major"))
    # journey 26: the biggest collection must let a shopper see past its first page (judged only when it holds more
    # in-stock products than the first page shows)
    big = max(sm.collections[:10], key=lambda c: c.product_count or 0, default=None)
    if big is not None and (big.product_count or 0) >= 2:
        catalog.cases.append(TestCase(f"catalog.more.{_slug(big.handle)}", "catalog",
                                      f"Collection '{big.title}' shows products past the first page", "collection_more",
                                      {"url": big.url, "products_json": f"{big.url}/products.json?limit=250"}, "minor",
                                      "Page 2 / 'Load more' / infinite scroll brings NEW products; judged only when the "
                                      "collection has more in-stock products than its first page shows"))
    # journey 25: a filter narrows the biggest collection (ONE filter: Shopify's default robots.txt disallows two, and
    # sort_by; sorting is checked only where robots.txt allows it). No filters on the page = information only.
    if big is not None and (big.product_count or 0) >= 2:
        catalog.cases.append(TestCase(f"catalog.filter.{_slug(big.handle)}", "catalog",
                                      f"Filtering collection '{big.title}' narrows its products", "collection_filter",
                                      {"url": big.url, "products_json": f"{big.url}/products.json?limit=250",
                                       "strict": False}, "minor",
                                      "One filter ('In stock' first) applied like a shopper: the address carries exactly "
                                      "that filter and every listed product matches it in the store's data"))
    suites.append(catalog)

    pinned = [p for p in priced if p.handle in sm.pinned_products]      # open incident: re-tested whatever its stock
    picks = _pinned_first([p for p in priced if p.available] or priced, sm.pinned_products, s.max_products)
    picks = pinned + [p for p in picks if p not in pinned]
    product = Suite("product", "Product pages", "PDPs show what a shopper needs")
    spare = [p for p in priced if p.available and p not in picks]      # used only if a pick's page is unreachable
    vurl = lambda p: p.url + (f"?variant={p.variant_id}" if p.variant_id else "")
    for p in picks:
        i = (picks.index(p) - len(pinned)) if p not in pinned else -1     # spare pairs belong to the normal sample
        product.cases.append(TestCase(
            f"product.pdp.{_slug(p.handle)}", "product", f"PDP '{p.title[:50]}'", "product_page",
            {"url": vurl(p), "expect_buyable": p.available,
             # a pinned product gets no fallback: its open incident must be judged on that very page
             "fallbacks": [vurl(x) for x in spare[i * 2:(i + 1) * 2]] if p.available and i >= 0 else []}, "major",
            "Structured title/price/image present, price > 0, buy button visible when in stock"))
    # 29 Oct (Shopify review 2.2.1): prices and stock as the store's Shopify admin lists them, compared with the page
    if s.shopify_products:
        product.cases.append(TestCase(
            "product.shopify_admin", "product", "Product prices and stock match your Shopify admin (read from Shopify)",
            "admin_match", {"products": [dict(p) for p in s.shopify_products], "currency": s.shopify_currency,
                            "strict": False}, "major",
            "For a few products read from Shopify's admin: the product page shows the admin's price, and a product the "
            "admin lists as sold out isn't offered as buyable (and the reverse). Prices are compared only in the store's "
            "own currency. Nothing is clicked"))
    # journey 22: a product with several variants (size, colour), in stock first: picking another one updates the page
    multi = next((p for p in priced if p.variants >= 2 and p.available), None) or next((p for p in priced if p.variants >= 2), None)
    if multi and product.cases:
        product.cases.append(TestCase(
            "product.variant_switch", "product", f"Picking another variant of '{multi.title[:40]}' updates the page",
            "variant_switch", {"url": vurl(multi), "strict": False}, "minor",
            "Click another size/colour like a shopper: the page selects it and shows its price; a sold-out one cannot be "
            "bought. The buy button is never clicked; judged only when the theme shows clickable options"))
    # journey 24: the first sold-out product in the store's own data must SAY it is sold out and not offer an enabled
    # buy button (warnings until a bench measures it). No sold-out product -> no case.
    sold = next((p for p in priced if not p.available), None)
    if sold:
        product.cases.append(TestCase(
            "product.sold_out", "product", f"Sold-out '{sold.title[:40]}' shows sold out, buy disabled", "sold_out_page",
            {"url": vurl(sold), "strict": False, "cart_probe": s.allow_cart_flow}, "minor",
            "Sold out in products.json (re-checked live): buy button disabled / absent or 'sold out' wording shown; "
            "/cart/add.js in Radar's own cart should be refused. Buy and checkout never clicked"))
    # store feature (14 Oct): a delivery-pincode checker on the product page. No checker = information only.
    if picks:
        product.cases.append(TestCase(
            "product.pincode", "product", f"Pincode checker on '{picks[0].title[:40]}' answers for a delivery pincode",
            "pincode_check", {"url": vurl(picks[0]), "probe": s.probe_pincode, "strict": False}, "minor",
            "If the product page has a pincode / zip box: type a real pincode, press check, an answer (deliverable or "
            "not, days) must appear. No box = nothing to judge"))
    if product.cases:
        suites.append(product)
    # store feature (22 Oct): a WhatsApp chat button opens a chat with a real number. No button = information only.
    smoke.cases.append(TestCase(
        "smoke.whatsapp", "smoke", "WhatsApp chat button opens a chat with a real phone number", "whatsapp_button",
        {"home": base + "/", "product": vurl(picks[0]) if picks else None, "strict": False}, "minor",
        "If the store shows a WhatsApp chat button (homepage, else a product page): the number it opens must be a full "
        "international number. Links are read from their address; a button without one is tapped once with WhatsApp "
        "itself blocked, and the address it tried to open is read. Nothing is sent. No button = nothing to judge"))

    buyable = next((p for p in priced if p.available and p.variant_id), None)
    if buyable and s.allow_cart_flow:
        suites.append(Suite("cart", "Cart", "Shopper can add to cart and reach checkout", [TestCase(
            "cart.add_to_cart", "cart", f"Add '{buyable.title[:40]}' to cart", "add_to_cart",
            {"url": f"{buyable.url}?variant={buyable.variant_id}", "variant_id": buyable.variant_id,
             "cart_path": sm.cart_path}, "critical",
            "Click add to cart, /cart.js contains the variant, checkout button visible (never clicked)"),
            TestCase("cart.edit_and_checkout", "cart", "Cart page: change quantity, checkout opens, remove item", "cart_edit",
                     {"url": f"{buyable.url}?variant={buyable.variant_id}", "variant_id": buyable.variant_id,
                      "cart_path": sm.cart_path, "strict": False}, "critical",       # 29 Dec: a dead checkout is the worst thing there is
                     "Quantity + updates line and subtotal; the Checkout button opens this store's checkout (never filled); remove empties the cart")]))
        if sm.collections:      # journey 23: one price everywhere the shopper sees it
            next(x for x in suites if x.id == "cart").cases.append(TestCase(
                "cart.price_consistency", "cart", "Same price on the collection card, the product page and the cart line",
                "price_consistency", {"collection_url": sm.collections[0].url,
                                      "product_handles": [p.handle for p in priced if p.available][:10],
                                      "cart_path": sm.cart_path, "strict": False}, "minor",
                "Card price (the sale price, not the struck MRP; 'From' = lowest) = product page price = cart line price; "
                "the item is taken out of Radar's cart afterwards"))
        # journey 18: the drawer the theme opens after adding, the cart page and /cart.js tell the shopper one story
        next(x for x in suites if x.id == "cart").cases.append(TestCase(
            "cart.drawer_and_page", "cart", "Cart drawer and cart page show the same product, quantity and subtotal",
            "cart_drawer", {"url": f"{buyable.url}?variant={buyable.variant_id}", "variant_id": buyable.variant_id,
                            "cart_path": sm.cart_path, "strict": False}, "minor",
            "Add with the store's buy button; the drawer (if the theme opens one) and then the cart page each match "
            "Shopify's /cart.js; the item is taken out of Radar's cart afterwards. No drawer = information only"))
        # store feature (14 Oct): a discount / coupon box on the cart page rejects a junk code with a message
        next(x for x in suites if x.id == "cart").cases.append(TestCase(
            "cart.discount_code", "cart", "Discount box on the cart page rejects a code no store has, total unchanged",
            "discount_code", {"url": f"{buyable.url}?variant={buyable.variant_id}", "variant_id": buyable.variant_id,
                              "cart_path": sm.cart_path, "strict": False}, "minor",
            "If the cart page has a discount / coupon box: a made-up code must get a 'not valid' message and the total "
            "must not change. No box = information only (Shopify's own box is on the checkout page, never filled)"))
        # journey 33: 'Buy it now' (Shopify's dynamic checkout button) opens a working checkout. Inside the cart flow only:
        # the checkout it opens is what robots.txt keeps from bots unless the store authorised Radar
        next(x for x in suites if x.id == "cart").cases.append(TestCase(
            "cart.buy_now", "cart", f"'Buy it now' on '{buyable.title[:40]}' opens a checkout showing the product", "buy_now",
            {"url": f"{buyable.url}?variant={buyable.variant_id}", "variant_id": buyable.variant_id, "strict": False}, "minor",
            "Clicks the product page's enabled 'Buy it now' / 'Buy now' once; Shopify's checkout or the checkout app's popup / "
            "iframe must render and name the product. Nothing typed or submitted, never paid. No buy-now = information only"))

    terms = []
    for p in picks + spare:
        t = _search_term(p.handle, p.title, _brand_words(sm))
        if t and t not in terms:
            terms.append(t)
        if len(terms) == 3:          # up to 3 words: the search FAILS only if all of them find nothing relevant
            break
    if terms and sm.search_path:
        q = lambda t: f"{base}{sm.search_path}?q={t}&type=product"
        suites.append(Suite("search", "Search", "Search returns real products", [TestCase(
            f"search.{_slug(terms[0])}", "search", f"Search for '{terms[0]}' returns products", "search_results",
            {"url": q(terms[0]), "alt_urls": [q(t) for t in terms[1:]]}, "major"),
            # journey 27: a word no store sells still gives a working 'no results' page; search-as-you-type suggests
            TestCase("search.no_results", "search", "Search for a word no store sells shows a 'no results' page",
                     "search_no_results", {"url": q(NO_MATCH_TERM)}, "minor",
                     "The search page opens (not an error or blank page) and tells the shopper nothing matched"),
            TestCase("search.suggestions", "search", f"Typing '{terms[0]}' in the search box suggests products",
                     "search_suggestions", {"home": base + "/", "term": terms[0]}, "minor",
                     "Judged only when the store has search-as-you-type; Enter is never pressed")]))

    health = Suite("health", "Health & SEO", "Basics that cost traffic when missing")
    health.cases.append(TestCase("health.meta.home", "health", "Homepage meta tags", "meta_tags",
                                 {"url": base + "/"}, "seo"))
    if picks:
        health.cases.append(TestCase("health.meta.pdp", "health", "Product page meta tags", "meta_tags",
                                     {"url": picks[0].url, "fallbacks": [x.url for x in spare[:2]]}, "seo"))
    health.cases.append(TestCase("health.not_found", "health", "Missing page returns 404", "not_found",
                                 {"url": base + "/products/bugradar-check-does-not-exist"}, "seo"))
    suites.append(health)

    # Journeys 28 + 29: the pages a shopper checks before trusting a store with money. Only links robots.txt
    # allows reach here (discovery lists the rest in the notes).
    info = Suite("info", "Store info pages", "Policy, contact and account pages a shopper checks before buying")
    if sm.info_pages:
        kinds = ", ".join(p["kind"] for p in sm.info_pages)
        info.cases.append(TestCase("info.policy_pages", "info", f"Footer info pages load with real content ({kinds})",
                                   "info_pages", {"pages": sm.info_pages[:6]}, "minor",
                                   "Each footer policy / contact link opens, is not an error page or the homepage, and "
                                   "shows real text (contact: a form, an email or a phone number)"))
    if sm.account_url:
        info.cases.append(TestCase("info.account_page", "info", "Account login page loads", "account_page",
                                   {"url": sm.account_url}, "minor",
                                   "The header's account link opens a sign-in page. Nothing is typed or submitted"))
    suites.append(info)
    return [x for x in suites if x.cases]
