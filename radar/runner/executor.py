"""Executor: URL in, stored + reported RunResult out. The whole pipeline in one place.

  scan(url)
    -> discovery (own browser context)          SiteMap       -> data/sites/<id>/sitemap.json
    -> generator                                Suites        -> data/sites/<id>/suites.json
    -> for each TestCase: attempts in FRESH contexts with confirm-retry
         pass first time          -> pass
         fail then pass           -> flaky            (reported, no incident)
         2 of 3 attempts fail     -> confirmed_fail   (incident opened / updated)
         robots.txt disallows     -> blocked          (no retry, not a site bug)
         Radar itself offline     -> no_network       (checked before any failure is confirmed; the run stops,
                                                       nothing is reported against the store; bench 8, 6 Oct)
    -> run verdict: down (critical confirmed_fail) | degraded | healthy | unsupported | no_network
    -> SQLite rows + run.json + report.html + site index.html

  scan_devices(url)   = scan() on desktop, then on mobile (the default everywhere since 7 Oct: every check runs
                        on both screen sizes). Mobile is skipped when desktop could not be tested at all
                        (blocked, unreachable, offline, not Shopify): a store that refused or could not be
                        reached is not asked a second time.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from radar.checks.library import REGISTRY, Ctx, Steps, StepFailed
from radar.core.browser import Browser, DEFAULT_DEVICES, RateLimited, RobotsBlocked, Session
from radar.core.config import Settings, normalize_url, site_id_from_url
from radar.core.models import AttemptResult, CaseResult, RunResult, SiteMap, StepResult, TestCase
from radar.core.network import NO_NETWORK_NOTE, online
from radar.core.storage import Storage
from radar.discovery.discover import discover
from radar.generate.builder import build_suites
from radar.healing.llm import LLMClient, make_client
from radar.healing.locator import Healer
from radar.healing.triage import triage
from radar.runner.confirm import Attempt, should_retry, verdict as confirm_verdict, signature

Progress = Callable[[str, dict], None]
MAX_FAILED_REQUESTS = 25
SERVER_ERROR_RX = re.compile(r"(got|HTTP) 5\d\d\b")
TESTED = ("healthy", "degraded", "down")        # verdicts that mean tests really ran against the store


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _attempt(browser: Browser, case: TestCase, run_dir, robots, healer: Healer, n: int,
             assist: bool = False):
    """One attempt in a FRESH browser context. Returns (AttemptResult, Session, blocked)."""
    fn = REGISTRY[case.check]
    t0 = time.time()
    failed: StepFailed | None = None
    blocked = False
    with browser.attempt(run_dir, f"{case.id}.a{n}") as sess:
        sess.robots = robots
        steps = Steps(shooter=sess.step_shot if case.suite == "journey" else None)
        try:
            fn(Ctx(sess, healer, steps, llm_assist=assist), **case.params)
        except StepFailed as f:
            failed, blocked = f, f.blocked
            sess.failed = (not f.blocked) or f.not_judged      # a not-judged step keeps its screenshot as evidence
        except (RateLimited, RobotsBlocked) as e:
            # raised outside a named step (a data read between steps): the platform refused Radar, so this check is
            # BLOCKED, never a failure (16 Nov: 'Add to cart' on the test store was confirmed FAILED on a 429 this way)
            failed, blocked = StepFailed("blocked", str(e)[:400], blocked=True), True
            steps.items.append(StepResult("blocked", "skip", None, str(e)[:400]))
        except Exception as e:  # noqa: BLE001  a bug in Radar itself must not kill the run
            failed = StepFailed("radar_internal", f"{type(e).__name__}: {str(e)[:200]}")
            steps.items.append(StepResult("radar_internal", "fail", None, failed.args[0]))
            sess.failed = True
        sess.record_load()               # the page the attempt ended on (evidence only)
    server_errors = list(dict.fromkeys(getattr(sess, "server_errors", [])))[:5]
    ar = AttemptResult(n, failed is None, steps.items, failed.step if failed else None,
                       str(failed) if failed else None, sess.screenshot, sess.trace,
                       round(time.time() - t0, 2), console=list(sess.console),
                       failed_requests=list(dict.fromkeys(sess.failed_requests))[:MAX_FAILED_REQUESTS],
                       loads=list(sess.loads))
    if server_errors and failed is not None:
        ar.note = "store pages answered a server error during this try: " + ", ".join(server_errors)
    return ar, sess, blocked


def _run_case(browser: Browser, case: TestCase, run_dir, robots, healer: Healer, retries: int,
              progress: Progress, probes: tuple = (), device: str = "desktop") -> CaseResult:
    cr = CaseResult(case.id, case.suite, case.title, case.check, case.severity)
    confirm_attempts: list[Attempt] = []
    last_fail = None
    while True:
        ar, sess, blocked = _attempt(browser, case, run_dir, robots, healer, len(cr.attempts) + 1)
        cr.attempts.append(ar)
        progress("attempt", {"case": case, "attempt": ar})
        if blocked:
            cr.verdict = "blocked"
            return cr
        if not ar.ok:
            last_fail = (ar, sess)
        confirm_attempts.append(Attempt(ar.ok, ar.failed_step, ar.error))
        if not should_retry(confirm_attempts) or len(cr.attempts) > retries:
            break
        if not ar.ok and (SERVER_ERROR_RX.search(ar.error or "") or "answered a server error" in (ar.note or "")):
            # the page answered 5xx: wait before re-checking so one short platform hiccup (9 Oct: 503s on 3 Shopify
            # demo stores within 2 minutes) is not confirmed by retries seconds apart. A real outage still confirms.
            pause = (20, 60)[min(len(cr.attempts) - 1, 1)]
            time.sleep(pause * Session.backoff_scale)
            ar.note = (ar.note + "; " if ar.note else "") + f"server error: waited {pause} s before the next try"
    cr.verdict = confirm_verdict(confirm_attempts)
    if cr.verdict == "flaky" and cr.attempts[-1].ok and all(
            "answered a server error" in (a.note or "") or SERVER_ERROR_RX.search(a.error or "")
            for a in cr.attempts if not a.ok):
        # every failed try coincided with the store's pages answering 5xx, and the re-check after waiting passed: a short
        # server hiccup, kept as a note (evidence), not a flaky test that marks the store degraded
        cr.verdict = "pass"
        cr.attempts[-1].note = ((cr.attempts[-1].note + "; ") if cr.attempts[-1].note else "") + \
            "passed after the store recovered from a short server error (see the earlier try)"
    if cr.verdict == "confirmed_fail" and not online(probes):
        # Radar's own connection is gone: this failure says nothing about the store (bench 8, 6 Oct)
        cr.verdict = "no_network"
        cr.attempts[-1].note = "Radar was offline when this failure would have been confirmed"
        return cr
    if cr.verdict == "confirmed_fail" and last_fail and healer.llm.enabled and case.severity != "seo":
        _triage_and_recheck(browser, case, cr, last_fail, run_dir, robots, healer, progress)
    if cr.verdict == "confirmed_fail" and case.severity != "seo":      # SEO notes never open incidents (no alerts)
        cr.incident_signature = signature(healer.site_id, case.id, cr.attempts[-1].failed_step, device)
    return cr


def _triage_and_recheck(browser, case, cr: CaseResult, last_fail, run_dir, robots, healer: Healer, progress):
    """Confirmed failure -> the LLM looks at the evidence. If it blames Radar, ONE more attempt runs with
    LLM help (product name, overlays). Only a passing re-check (same code assertions) clears the failure."""
    ar, sess = last_fail
    failed = next((s for s in ar.steps if s.status == "fail"), None)
    cr.triage = triage(healer.llm, case.title, case.check, ar.failed_step, ar.error,
                       failed.checks if failed else [], sess.fail_url, sess.fail_text, sess.fail_jpeg)
    progress("triage", {"case": case, "triage": cr.triage})
    if not cr.triage or cr.triage["verdict"] != "radar_problem":
        return
    re_ar, _, blocked = _attempt(browser, case, run_dir, robots, healer, len(cr.attempts) + 1, assist=True)
    re_ar.note = "re-check with LLM help after triage"
    cr.attempts.append(re_ar)
    progress("attempt", {"case": case, "attempt": re_ar})
    if re_ar.ok:
        cr.verdict, cr.healed_after_triage = "pass", True


def perf_summary(cases: list[CaseResult]) -> dict:
    """Page-load and console evidence of a run in a few numbers (pure, unit-tested). From each case's last attempt;
    one value per page (the slowest time seen for that URL). Evidence only: nothing here changes a verdict.
    Empty dict when no page timing was captured."""
    pages: dict[str, float] = {}
    console: dict[tuple, dict] = {}
    failed: set[str] = set()
    for c in cases:
        if not c.attempts:
            continue
        a = c.attempts[-1]
        for l in a.loads:
            if l.get("load") is not None:
                pages[l["url"]] = max(pages.get(l["url"], 0), l["load"])
        for e in a.console:
            console[(e["type"], e["text"][:120])] = e
        failed.update(a.failed_requests)
    if not pages and not console and not failed:
        return {}
    vals = sorted(pages.values())
    median = None
    if vals:
        mid = len(vals) // 2
        median = vals[mid] if len(vals) % 2 else round((vals[mid - 1] + vals[mid]) / 2, 2)
    slow = max(pages.items(), key=lambda kv: kv[1]) if pages else None
    return {"pages": len(pages), "median_load_secs": median,
            "slowest": {"url": slow[0], "load_secs": slow[1]} if slow else None,
            "console_errors": sum(1 for k in console if k[0] in ("error", "pageerror")),
            "console_warnings": sum(1 for k in console if k[0] == "warning"),
            "failed_requests": len(failed)}


REFUSED_RX = re.compile(r"HTTP status: expected < 400, got (401|403|423|429)\b")


def _refused_mid_run(cases: list[CaseResult]) -> str | None:
    """The store refused Radar's browser while the run was on (the homepage health check and at least half of the
    failed cases answered 401 / 403 / 423 / 429): the note for a 'blocked' verdict, else None. A single refused page
    among working ones is still that page's finding."""
    home = next((c for c in cases if c.case_id == "smoke.home_health"), None)
    if not home or home.verdict != "confirmed_fail" or not REFUSED_RX.search(home.attempts[-1].error or ""):
        return None
    failed = [c for c in cases if c.verdict == "confirmed_fail"]
    refused = [c for c in failed if REFUSED_RX.search(c.attempts[-1].error or "")]
    if len(refused) * 2 < len(failed):
        return None
    code = REFUSED_RX.search(home.attempts[-1].error).group(1)
    return (f"the store refused Radar's browser during this run: the homepage answered HTTP {code} and so did "
            f"{len(refused)} of {len(failed)} failed checks (bot protection or rate limiting, not an outage); "
            "nothing is counted as broken. The store can allowlist the BugRadar User-Agent.")


def run_verdict(cases: list[CaseResult]) -> str:
    # SEO notes (soft 404, meta tags; severity "seo", 9 Oct) are shown in reports but never make a store
    # degraded or down: a shopper can still find and buy everything.
    cases = [c for c in cases if c.severity != "seo"]
    if any(c.verdict == "confirmed_fail" and c.severity == "critical" for c in cases):
        return "down"
    if any(c.verdict in ("confirmed_fail", "flaky") for c in cases):
        return "degraded"
    if any(c.verdict == "blocked" and c.severity == "critical" for c in cases):
        return "blocked"          # the critical path could not be tested (age gate, robots.txt): not "healthy"
    return "healthy"


def scan(url: str, settings: Settings, device: str = "desktop", storage: Storage | None = None,
         llm: LLMClient | None = None, progress: Progress | None = None,
         only_suites: list[str] | None = None, profile: str | None = None,
         catalog: SiteMap | None = None, store_cookies: list | None = None) -> tuple[RunResult, "Path"]:
    """profile: None / 'full' = every built case; 'basic' = the free first check (radar/runner/profiles.py).
    catalog / store_cookies (16 Nov): the earlier device's catalog and store-password cookies, so the second device
    neither asks Shopify's data endpoints again nor posts the store password again (both were being throttled)."""
    from radar.runner.profiles import filter_suites, settings_for_profile
    progress = progress or (lambda *_: None)
    from radar.discovery.shopify_data import set_money_currency
    set_money_currency("")                  # INR until the store's pages say its own currency (checks/library.py _load)
    base = normalize_url(url)
    site_id = site_id_from_url(base)
    s = settings_for_profile(profile, settings).for_site(site_id)
    storage = storage or Storage(s.data_dir)
    llm = llm or make_client(s)
    if catalog is None:
        Session.reset_governor()        # a new store (the next device of the same store keeps the governor's pace)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-{device[0]}-" + uuid.uuid4().hex[:4]
    run_dir = storage.run_dir(site_id, run_id)
    run = RunResult(run_id, site_id, base, device, _now())
    progress("start", {"site_id": site_id, "run_id": run_id, "llm": llm.usage(), "device": device})

    with Browser(s, device, base) as browser:
        if store_cookies:
            browser.store_cookies = list(store_cookies)
        # ---- discovery
        with browser.attempt(run_dir, "discovery") as sess:
            pins = tuple(storage.open_incident_cases(site_id, device))     # products / collections with an open incident
            try:
                sm = discover(sess, base, s, pins, catalog=catalog)
            except RateLimited as e:          # the platform throttled Radar before anything was tested (9 Oct)
                sm = SiteMap(site_id=site_id, base_url=base, notes=[f"rate-limited: {e}"[:300]])
                sm.access = "rate_limited"
            except Exception as e:  # noqa: BLE001
                sess.failed = True
                sm = SiteMap(site_id=site_id, base_url=base, notes=[f"discovery crashed: {e}"[:300]])
            robots = sess.robots
            # the store password worked (discover.enter_store_password): every check after this starts logged in
            if sess.password_cookies and sm.access == "open":
                browser.store_cookies = sess.password_cookies
        run.platform = sm.platform
        run.notes = list(sm.notes)
        run.sitemap = sm                                   # not serialised (dataclass field=False): for the next device
        run.store_cookies = list(browser.store_cookies)
        run.sitemap_summary = {
            "platform": sm.platform, "evidence": sm.platform_evidence, "home_title": sm.home_title,
            "theme": sm.theme, "checkout_app": sm.checkout_app, "access": sm.access,
            "nav": len(sm.nav), "collections": len(sm.collections), "products": len(sm.products),
            "in_stock": sum(p.available for p in sm.products), "search_path": sm.search_path,
            "robots_loaded": sm.robots_loaded, "home_slow": sm.home_slow,
            "store_up_robots_down": sm.store_up_robots_down}
        if sm.pins_gone:    # the product / collection left the catalog: nothing left to re-test, incident closed with that reason
            storage.resolve_incidents_for_cases(site_id, set(sm.pins_gone), "no longer in the store's catalog", device)
        storage.save_json(site_id, "sitemap.json", sm.to_dict())
        storage.upsert_site(site_id, sm.base_url, sm.platform)
        progress("discovered", {"sitemap": sm})

        if sm.access == "no_network":
            run.verdict = "no_network"
        elif sm.access in ("password", "bot_blocked", "robots_blocked", "robots_unreachable", "refused", "rate_limited"):
            run.verdict = "blocked"
        elif sm.access in ("unreachable", "offsite"):
            run.verdict = "unreachable"
        elif sm.platform != "shopify":
            # Discovery only gets here after the homepage answered < 400 and was read: a site with no title, no
            # Shopify marker and no robots.txt is still a site Radar looked at and found not to be Shopify, never a
            # Radar crash (shop130.example, cycle 34: 'error' / 'Radar crashed' for a non-Shopify page with an empty title).
            run.verdict = "unsupported"
        else:
            suites = build_suites(sm, s)
            if only_suites:
                suites = [x for x in suites if x.id in only_suites]
            suites = filter_suites(suites, profile)
            # 17 Nov: the cart checks run LAST. Cart actions (adds, removals, cart reads) are what Shopify throttles
            # hardest; run in the middle, they made the checks after them hit 429s on plain pages ('Search' and 'Info
            # pages' could-not-check on '/' and '/pages/contact' in every GitHub bench run and on Contabo). The shopper
            # journey (with its add to cart) stays first: it is the one check that must always run.
            suites = [x for x in suites if x.id != "cart"] + [x for x in suites if x.id == "cart"]
            storage.save_json(site_id, "suites.json", [
                {"id": x.id, "name": x.name, "description": x.description,
                 "cases": [c.__dict__ for c in x.cases]} for x in suites])
            progress("suites", {"suites": suites})
            healer = Healer(site_id, run_id, storage, llm, s.selectors, device)
            lost = None
            total = sum(len(x.cases) for x in suites)
            for suite in suites:
                for case in suite.cases:
                    cr = _run_case(browser, case, run_dir, robots, healer, s.retries, progress, s.net_probe_urls, device)
                    run.cases.append(cr)
                    if cr.verdict == "no_network":
                        lost = cr
                        break
                if lost:
                    break
            if not lost:
                _second_go(browser, {c.id: c for x in suites for c in x.cases}, run, run_dir, robots, healer,
                           s.retries, progress, s.net_probe_urls, device)
                lost = next((c for c in run.cases if c.verdict == "no_network"), None)
            run.healing_events = healer.events
            if lost:
                run.verdict = "no_network"
                run.notes.append(NO_NETWORK_NOTE.format(
                    where=f" during '{lost.title}' ({total - len(run.cases)} of {total} tests not run)"))
            else:
                run.verdict = run_verdict(run.cases)
                refused = _refused_mid_run(run.cases)
                if refused:
                    # shop036.example phone (new30l, 13 Oct): the desktop run was healthy; on the phone the store's
                    # bot protection answered HTTP 403 to the homepage and every page after it (0.07 s loads), and
                    # Radar said DOWN. A refusal of Radar's browser is 'blocked' (could not check), never an outage.
                    run.verdict = "blocked"
                    run.notes.append(refused)

    run.finished_at = _now()
    run.perf = perf_summary(run.cases)
    run.llm_usage = llm.usage()
    d = run.to_dict()
    (run_dir / "run.json").write_text(json.dumps(d, indent=2, default=str))
    storage.save_run(d, run_dir)
    if run.cases and run.verdict != "no_network":   # nothing tested = nothing proven fixed: incidents stay open
        storage.resolve_missing_incidents(site_id, {c.incident_signature for c in run.cases if c.incident_signature},
                                          device)
    storage.prune(site_id, s.retention_pass_days, s.retention_fail_days)

    from radar.reporting.html import write_run_report, write_site_index
    write_run_report(d, run_dir, storage.history(site_id, 60), storage.incidents(site_id))
    write_site_index(site_id, storage)
    progress("done", {"run": run, "run_dir": run_dir})
    return run, run_dir


DEVICE_PAUSE = 20                 # seconds between the desktop and the mobile run of one store (16 Nov)
DEVICE_PAUSE_AFTER_429 = 90       # when the run before it was throttled by the platform (Shopify's edge says Retry-After 60)
# 17 Nov: checks the platform throttled ('could not check' on an HTTP 429) get ONE more go at the end of the run, after
# a pause and at a slower pace, so a store's key checks are not lost to a burst. Capped so a heavily throttled store
# cannot double the run's time.
THROTTLE_RETRY_PAUSE = 60         # seconds before the second go
THROTTLE_RETRY_PACE = 4.0         # seconds between Radar's requests during the second go
THROTTLE_RETRY_MAX = 14           # checks
THROTTLE_RETRY_BUDGET = 480       # seconds of second-go time per device run
THROTTLE_RX = re.compile(r"HTTP 429|Too Many Requests|rate-limiting Radar", re.I)


def throttled(cr: CaseResult) -> bool:
    """A check that could not be done only because the platform answered HTTP 429 (never an age gate, robots.txt,
    a password page or a pincode gate: those stay 'could not check' for their own reason)."""
    if cr.verdict != "blocked" or not cr.attempts:
        return False
    a = cr.attempts[-1]
    return bool(THROTTLE_RX.search(a.error or "") or any(THROTTLE_RX.search(st.error or "") for st in a.steps
                                                          if st.status in ("skip", "fail")))


def _second_go(browser, cases_by_id: dict, run: "RunResult", run_dir, robots, healer, retries: int, progress: Progress,
               probes: tuple, device: str) -> None:
    """Run the throttled checks again after a pause, slower. A check that now passes or truly fails replaces the
    throttled result; one throttled again stays 'could not check'. Adds one plain note to the run."""
    idx = [i for i, c in enumerate(run.cases) if throttled(c)]
    if not idx:
        return
    # page checks first, cart checks last (cart actions are what re-trigger Shopify's limit); critical first within each
    idx.sort(key=lambda i: (run.cases[i].suite == "cart", run.cases[i].severity != "critical", i))
    todo = idx[:THROTTLE_RETRY_MAX]
    progress("throttle_pause", {"seconds": THROTTLE_RETRY_PAUSE, "checks": len(todo)})
    time.sleep(THROTTLE_RETRY_PAUSE * Session.backoff_scale)
    Session.pace = max(Session.pace, THROTTLE_RETRY_PACE)
    Session._calm = 0
    t0, done, through = time.time(), 0, 0
    for i in todo:
        if time.time() - t0 > THROTTLE_RETRY_BUDGET * Session.backoff_scale:
            break
        case = cases_by_id.get(run.cases[i].case_id)
        if case is None:
            continue
        cr = _run_case(browser, case, run_dir, robots, healer, retries, progress, probes, device)
        done += 1
        if cr.verdict == "no_network":
            break                               # Radar's own connection dropped: keep the first result
        if cr.verdict != "blocked":
            through += 1
            cr.attempts[0].note = ((cr.attempts[0].note + "; ") if cr.attempts[0].note else "") + \
                "second go: the first try could not check this because the platform answered HTTP 429 (Shopify " \
                "slowing Radar down), so it was run again after a pause"
            run.cases[i] = cr
    left = len(idx) - through
    run.notes.append(
        f"Shopify slowed Radar down during {len(idx)} check(s); {done} were run again after a "
        f"{THROTTLE_RETRY_PAUSE} s pause, more slowly: {through} got through"
        + (f", {left} still could not be checked (not a store problem)" if left else ""))


def scan_devices(url: str, settings: Settings, devices: tuple[str, ...] = DEFAULT_DEVICES,
                 progress: Progress | None = None, only_suites: list[str] | None = None,
                 profile: str | None = None) -> list[tuple[RunResult, "Path"]]:
    """Run the scan on every device, in order (desktop first). Returns one (run, run_dir) per device that RAN.
    A later device is skipped when the first one could not test the store at all (blocked, unreachable, offline,
    not Shopify): same answer, and a store that refused Radar is not asked again.
    profile 'basic' (the free scan page) runs on the desktop only, whatever devices says."""
    from radar.runner.profiles import devices_for_profile
    progress = progress or (lambda *_: None)
    out: list[tuple[RunResult, "Path"]] = []
    Session.limited_hits = 0
    for dev in devices_for_profile(profile, devices):
        if out and out[0][0].verdict not in TESTED and not (out[0][0].verdict == "blocked" and out[0][0].cases):
            # 16 Nov: a 'blocked' run that still ran checks (the platform throttled some data reads) is a tested store;
            # only a run that could test nothing (password, bot wall, robots, not Shopify, offline) skips the next device
            progress("device_skipped", {"device": dev, "why": f"not tested on {devices[0]} ({out[0][0].verdict}), "
                                                                "so not asked again"})
            continue
        catalog = cookies = None
        if out:
            prev = out[-1][0]
            catalog, cookies = getattr(prev, "sitemap", None), getattr(prev, "store_cookies", None)
            # 16 Nov: the second device used to start the very second the first finished, from the same address, and
            # Shopify throttled it at once (every blocked mobile run of the week to 16 Nov). After a throttled run the
            # next device waits for the limit to clear; after a clean run a short breath is enough.
            pause = DEVICE_PAUSE_AFTER_429 if Session.limited_hits else DEVICE_PAUSE
            progress("device_pause", {"device": dev, "seconds": pause, "throttled": Session.limited_hits})
            time.sleep(pause * Session.backoff_scale)
            Session.limited_hits = 0
        out.append(scan(url, settings, dev, progress=progress, only_suites=only_suites, profile=profile,
                        catalog=catalog, store_cookies=cookies))
    return out
