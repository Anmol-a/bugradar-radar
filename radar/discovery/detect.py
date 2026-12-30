"""Platform detection from homepage HTML. Pure Python, unit-tested.
First piece of auto-discovery: before testing anything, know what the site is.
"""
import re

SHOPIFY_MARKERS = [
    "cdn.shopify.com",
    "/cdn/shop/",
    "myshopify.com",
    "shopify-digital-wallet",
    "Shopify.theme",
    "Shopify.shop",
    "shopify-features",
]


def detect_platform(html: str) -> dict:
    """Returns {platform: 'shopify'|'unknown', evidence: [markers found]}.
    Needs >=2 distinct markers to call it Shopify (one stray CDN link, e.g. an
    embedded video, is not enough)."""
    html = html or ""
    found = [m for m in SHOPIFY_MARKERS if m in html]
    return {"platform": "shopify" if len(found) >= 2 else "unknown", "evidence": found}


CHECKOUT_APPS = [
    ("GoKwik", ("gokwik",)),
    ("Shopflo", ("shopflo",)),
    ("Shiprocket Fastrr", ("fastrr", "shiprocket checkout")),
    ("Razorpay Magic Checkout", ("magic-checkout", "magiccheckout", "razorpay magic")),
    ("Simpl", ("getsimpl.com", "simpl-checkout")),
    ("Zecpe", ("zecpe",)),
]


# Journeys 33 + 35 (12 Oct 2026): the hosts each third-party checkout app serves its checkout from (the iframe src, the
# popup / redirect address, the cart page's script src). THE one list: add a new app's hosts here, nothing else.
CHECKOUT_APP_HOSTS: dict[str, tuple[str, ...]] = {
    "GoKwik": ("gokwik.co", "gokwik.in"),
    "Shopflo": ("shopflo.co", "shopflo.com"),
    "Shiprocket Fastrr": ("fastrr.com", "pickrr.com", "shiprocket.in", "shiprocket.co"),
    "Razorpay Magic Checkout": ("razorpay.com", "rzp.io"),
    "Simpl": ("getsimpl.com", "simpl.in"),
    "Zecpe": ("zecpe.com",),
}


def checkout_app_of(url: str) -> str:
    """Which third-party checkout app a URL belongs to: by its host (CHECKOUT_APP_HOSTS, suffix match), else by the
    app's name in the address (e.g. a store-hosted '/apps/gokwik/...' proxy). '' = none. Pure, unit-tested."""
    from urllib.parse import urlparse
    try:
        u = urlparse(url or "")
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    for name, hosts in CHECKOUT_APP_HOSTS.items():
        if any(host == h or host.endswith("." + h) for h in hosts):
            return name
    rest = (u.path + "?" + u.query).lower()
    return next((name for name, keys in CHECKOUT_APPS if any(k in rest for k in keys)), "")


def checkout_apps_in(urls, html: str = "") -> list[str]:
    """Every third-party checkout app named by these script / iframe URLs or the page's HTML, in CHECKOUT_APPS
    order. Pure, unit-tested."""
    found = {checkout_app_of(u) for u in urls or ()} - {""}
    low = (html or "").lower()
    found |= {name for name, keys in CHECKOUT_APPS if any(k in low for k in keys)}
    return [name for name, _ in CHECKOUT_APPS if name in found]


# 29 Dec 2026: where a store's Checkout button may lead. In October 2026 hijacked Shopify apps sent shoppers from the
# Checkout button to a copy of the checkout on another website that stole card details. Shopify's own checkout hosts, and
# payment / checkout services a store may use on purpose (only as a DESTINATION: their scripts on a cart page say nothing,
# so they are not in CHECKOUT_APP_HOSTS).
SHOPIFY_CHECKOUT_HOSTS = ("shopify.com", "shop.app", "myshopify.com", "shopifypreview.com")
KNOWN_CHECKOUT_HOSTS = ("boldcommerce.com", "rechargeapps.com", "rechargepayments.com", "getrecharge.com", "carthook.com",
                        "paypal.com", "breeze.in", "juspay.in", "cashfree.com", "payu.in", "phonepe.com", "paytm.com", "paytm.in",
                        "easebuzz.in", "nimbbl.tech", "snapmint.com", "instamojo.com", "ccavenue.com", "stripe.com", "klarna.com",
                        "afterpay.com", "affirm.com", "adyen.com", "mollie.com", "checkout.com", "amazon.com", "amazon.in",
                        "flowcheckout.com", "global-e.com", "zonos.com", "reachship.com", "samcart.com", "loopwork.co")
_TWO_PART_TLD = {"co", "com", "net", "org", "gov", "edu", "ac"}


def _site_of(host: str) -> tuple[str, str]:
    """('brand.co.uk', 'brand') for checkout.brand.co.uk: the registrable name, near enough for this use."""
    parts = [p for p in (host or "").lower().strip(".").split(".") if p]
    n = 3 if len(parts) >= 3 and parts[-2] in _TWO_PART_TLD and len(parts[-1]) == 2 else 2
    keep = parts[-n:]
    return ".".join(keep), (keep[0] if keep else "")


def checkout_destination(url: str, store_hosts) -> tuple[str, str]:
    """Where a Checkout button led: ('shopify' | 'app' | 'store_page' | 'sign_in' | 'maybe_own' | 'other', name). store_hosts = every address
    known to be this store's (its site, its .myshopify.com address). 'other' = a website that is neither the store's, nor
    Shopify's, nor a known checkout service: what a hijacked checkout looks like. The word "checkout" in an address proves
    nothing (secure-checkout-brand.example is exactly how a copy is named). Pure, unit-tested."""
    from urllib.parse import urlparse
    try:
        u = urlparse(url or "")
    except ValueError:
        return "other", ""
    host, path = (u.hostname or "").lower(), u.path or "/"
    mine = {h.lower().removeprefix("www.") for h in store_hosts if h}
    sites = {_site_of(h) for h in mine if not h.endswith(".myshopify.com")}
    under = lambda hs: any(host == h or host.endswith("." + h) for h in hs)
    own = host.removeprefix("www.") in mine or _site_of(host)[0] in {s for s, _ in sites}
    # the same name on another ending (brand.com -> brand.shop): Shopify Markets does this, and so does a copy. Not proof.
    if not own and not under(SHOPIFY_CHECKOUT_HOSTS) and _site_of(host)[1] in {b for _, b in sites}:
        return "maybe_own", host
    if own or under(SHOPIFY_CHECKOUT_HOSTS):
        if any(x in path for x in ("/account/login", "/authentication", "/customer_authentication")) or path.rstrip("/").endswith("/account"):
            return "sign_in", host
        if checkout_app_of(url) and "/checkout" not in path:
            return "app", checkout_app_of(url)
        if host.endswith(".myshopify.com") and host not in mine:      # another Shopify store's checkout is not this store's
            return "other", host
        if re.search(r"/checkouts?(/|$)", path) or (own and host.split(".")[0] in ("checkout", "pay", "secure")) or under(("shop.app",)):
            return "shopify", host
        return "store_page", path
    app = checkout_app_of(url)
    if app and under(h for hs in CHECKOUT_APP_HOSTS.values() for h in hs):
        return "app", app
    if under(KNOWN_CHECKOUT_HOSTS):
        return "app", host
    return "other", host


def detect_checkout_app(html: str) -> str:
    """Third-party one-click checkouts common on Indian Shopify stores; else Shopify's own."""
    low = (html or "").lower()
    found = [name for name, keys in CHECKOUT_APPS if any(k in low for k in keys)]
    return " + ".join(found) if found else "Shopify checkout"


def detect_access(status: int | None, title: str, html: str, url_path: str) -> str:
    """open | password | bot_blocked. Pure function, unit-tested."""
    low = (html or "")[:200_000].lower()
    t = (title or "").lower()
    if url_path.rstrip("/").endswith("/password") or 'action="/password"' in low or "form_type=\"storefront_password" in low \
            or 'value="storefront_password"' in low:
        return "password"
    if (status in (403, 429, 503) and ("cf-chl" in low or "challenge-platform" in low or "captcha" in low)) \
            or t.startswith("just a moment") or t.startswith("attention required") or "cf-chl-widget" in low:
        return "bot_blocked"
    return "open"
