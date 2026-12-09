"""Scrapers for DOU and Djinni design vacancies.

Standard library only (urllib) so the script runs in a fresh cloud environment
without installing any dependencies. Each scraper returns a list of normalized
vacancy dicts with the keys: source, id, title, company, url, location,
date_posted (an ISO ``YYYY-MM-DD`` string, or ``None`` when the board does not
expose a parseable date).
"""

import datetime
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

DOU_URL = "https://jobs.dou.ua/vacancies/?category=Design"
DOU_XHR = "https://jobs.dou.ua/vacancies/xhr-load/?category=Design"
# Djinni scopes its listing by canonical primary-keyword tags, not by title
# text. Its broad "Design" tag is mostly other design roles (Motion, Sound,
# Creative, Art Director...), so the main listing is scoped to the two tags we
# actually want: Product Design and UI UX. The Graphic Design tag was listed here as well until
# the digest narrowed to Product Design / UI/UX; it is left out again so the
# scanned total this scraper reports — the number the analytics time series
# plots — keeps counting the same two tags it counted before, rather than
# stepping up by a tag whose vacancies are no longer sent. Both tags are passed
# to one basic-search listing so the scraper sees the same result set a visitor
# sees at that URL — including Djinni's default filters, which trim the raw
# per-tag union down to what the site shows. Fetching each tag separately would
# bypass those filters and surface more than the site reports.
DJINNI_URLS = (
    "https://djinni.co/jobs/?search_type=basic-search"
    "&primary_keyword=Product%20Design&primary_keyword=UI%20UX",
)

# A recruiter can still file a Product Design or UI/UX vacancy under the broad
# Design tag instead of the two above. On 9 December 2026 Angle2's
# "Middle/Senior UX/UI Designer" went up there and never reached the digest, and
# five more such vacancies had done the same over the month before. So the
# Design listing is read as well, after the main one. Its vacancies go through
# the same title filter, which drops the motion, sound and art-direction roles
# that make up most of it, and they are left out of the scanned total, which
# keeps counting DJINNI_URLS alone so the analytics series does not step up.
DJINNI_DESIGN_URLS = (
    "https://djinni.co/jobs/?search_type=basic-search&primary_keyword=Design",
)

# Pause between consecutive requests to a board. One run opens roughly ninety
# pages — the listings, then one page per vacancy to read its "Оновлено"
# line or its description — and with the digest refreshed every half hour that
# is a steady, unattended load on somebody else's site. Without a pause the run
# issues them back to back at over two a second, which is the shape of traffic
# that trips rate limiting and bot protection, and the boards are reached from
# shared GitHub runner addresses, so being throttled would not only affect us.
# Neither board publishes a Crawl-delay, so this is a courtesy, not a rule.
REQUEST_PAUSE_SEC = 0.25


def _pause():
    time.sleep(REQUEST_PAUSE_SEC)


# A listing page that fails takes its whole board out of the digest, so a
# server error there is worth waiting out. On 16 October 2026 a single HTTP 502
# from Djinni left the 11:00 digest without any Djinni vacancies, while the
# refresh run half an hour earlier had read the same listing fine. A
# server-side 5xx is retried after a pause. So are a 403 and a 429, which the
# boards' bot protection and rate limiting answer with for a while and then let
# the same runner through again: on 1 December 2026 a single HTTP 403 from DOU
# left the 11:00 digest without DOU, and with it a vacancy posted that morning,
# while the refresh runs half an hour before and after read the listing fine.
# Anything else (another 4xx, a timeout, a refused connection) is raised at
# once, as before.
LISTING_RETRIES = 2
LISTING_RETRY_DELAY_SEC = 15
LISTING_RETRY_CLIENT_CODES = (403, 429)


def _read_listing(opener, req, timeout=30):
    """Open a listing page and return its decoded body, retrying a 5xx, 403 or 429."""
    for attempt in range(LISTING_RETRIES + 1):
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            retryable = exc.code >= 500 or exc.code in LISTING_RETRY_CLIENT_CODES
            if not retryable or attempt == LISTING_RETRIES:
                raise
            time.sleep(LISTING_RETRY_DELAY_SEC)


# Djinni serves 15 vacancies per results page. Once the real results run out on
# a partial page, Djinni appends a further full page of *recommended* vacancies
# with fresh ids; pagination stops at the first short page so those extras stay
# out of the listing.
DJINNI_PAGE_SIZE = 15

# Titles we care about: Product Design, UI/UX and Graphic Design families, in
# English and Ukrainian. "graphic\s*design" also matches "graphic designer"
# (which contains it). The Ukrainian alternatives anchor on the specialty word so
# a bare "дизайнер" does not match everything. The two families are kept as
# separate patterns because the digest currently ships only the Product
# Design / UI/UX one (see daily_report._prepare) while the scraper, and the
# scanned totals it reports, still cover both.
_PRODUCT_UI_UX = (
    r"product\s*design"
    r"|ui\s*/?\s*ux"
    r"|ux\s*/?\s*ui"
    r"|\bux\s*designer\b"
    # "UI/Visual Designer" also counts, e.g. Ralabs' posting on DOU on
    # 5 November 2026; "Visual/UI Designer" already ends in "UI Designer".
    r"|\bui\s*(?:/\s*visual\s*)?designer\b"
    r"|user\s*experience"
    r"|user\s*interface"
    # A design-leadership title that often names no specialty at all, e.g.
    # MacPaw's "Head of Design" on DOU on 21 October 2026.
    r"|\bhead\s+of\s+design"
    # A designer who builds with AI coding tools, e.g. Onepage's "Vibe-code
    # designer" on DOU and Djinni on 25 October 2026, or a "Vibe designer". Both
    # listings are already scoped to design, so a developer's "Vibe Coder"
    # posting does not reach this filter.
    r"|\bvibe[\s-]*(?:cod|design)"
    # Ukrainian
    r"|продуктов\w*\s*дизайн"  # продуктовий дизайн(ер)
    r"|продакт[\s-]*дизайн"  # продакт-дизайнер
    r"|\bux[\s-]*дизайн"  # UX-дизайнер
    r"|\bui[\s-]*дизайн"  # UI-дизайнер
    r"|дизайн\w*\s*інтерфейс"  # дизайн(ер) інтерфейсів
)

_GRAPHIC = (
    r"graphic\s*design"
    r"|графічн\w*\s*дизайн"  # графічний дизайн(ер)
)

RELEVANT = re.compile(_PRODUCT_UI_UX + r"|" + _GRAPHIC, re.IGNORECASE)
PRODUCT_UI_UX = re.compile(_PRODUCT_UI_UX, re.IGNORECASE)


def is_relevant(title):
    return bool(RELEVANT.search(title or ""))


def is_product_ui_ux(title):
    """True for the Product Design / UI/UX subset of :func:`is_relevant`.

    A title that names both families (e.g. "Graphic/UX Designer") still counts as
    Product Design / UI/UX.
    """
    return bool(PRODUCT_UI_UX.search(title or ""))


def _build_opener():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    # Send the headers a real browser would. Djinni serves a bare User-Agent
    # request a differently ordered (and easier to truncate) listing than a
    # browser-like one; the Ukrainian Accept-Language in particular changes
    # which vacancies land on the first result pages. No Accept-Encoding: urllib
    # would not transparently decode a gzip response. No Referer here either, so
    # the DOU XHR calls keep setting their own.
    opener.addheaders = [
        ("User-Agent", USER_AGENT),
        ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
        ("Accept-Language", "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7"),
        ("Upgrade-Insecure-Requests", "1"),
    ]
    return opener, jar


def _clean(text):
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text).strip()


# --- DOU -------------------------------------------------------------------

# DOU shows the date as a Ukrainian day + genitive month, e.g. "4 вересня",
# with no year. Map the month names so the list dates can be parsed.
_UA_MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4,
    "травня": 5, "червня": 6, "липня": 7, "серпня": 8,
    "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}


def _parse_dou_date(text, today):
    """Turn "4 вересня" into an ISO date string, or return None.

    DOU omits the year, so assume the current year and roll back to the
    previous one when the month lies in the future (a December listing seen
    in January).
    """
    parts = (text or "").strip().split()
    if len(parts) < 2:
        return None
    try:
        day = int(parts[0])
    except ValueError:
        return None
    month = _UA_MONTHS.get(parts[1].lower())
    if not month:
        return None
    year = today.year
    if month > today.month + 1:
        year -= 1
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


# Each <li class="l-vacancy"> block holds the date div, the title anchor, the
# company anchor and an optional cities span. Attributes wrap across lines, so
# every sub-pattern matches with DOTALL.
_DOU_LI = re.compile(r'<li class="l-vacancy.*?</li>', re.S)
_DOU_DATE = re.compile(r'<div class="date">\s*([^<]+?)\s*</div>')
_DOU_VT = re.compile(
    r'<a class="vt" href="(https://jobs\.dou\.ua/[^"?]+/vacancies/(\d+)/[^"]*)"\s*>(.*?)</a>',
    re.S,
)
_DOU_COMPANY = re.compile(r'<a\s+class="company"[^>]*>(.*?)</a>', re.S)
_DOU_CITY = re.compile(r'<span class="cities[^"]*">([^<]*)</span>')


def _parse_dou_html(html, today=None):
    today = today or datetime.date.today()
    items = []
    for block in _DOU_LI.finditer(html):
        chunk = block.group(0)
        vt = _DOU_VT.search(chunk)
        if not vt:
            continue
        date_div = _DOU_DATE.search(chunk)
        company = _DOU_COMPANY.search(chunk)
        city = _DOU_CITY.search(chunk)
        items.append(
            {
                "source": "dou",
                "id": vt.group(2),
                "title": _clean(vt.group(3)),
                "company": _clean(company.group(1)) if company else "",
                "url": vt.group(1).split("?")[0],
                "location": _clean(city.group(1)) if city else "",
                "date_posted": _parse_dou_date(date_div.group(1) if date_div else "", today),
            }
        )
    return items


def fetch_dou(max_pages=40):
    opener, jar = _build_opener()

    html = _read_listing(opener, DOU_URL)
    items = _parse_dou_html(html)

    csrf = None
    for c in jar:
        if c.name == "csrftoken":
            csrf = c.value

    # DOU's xhr-load `count` parameter is the offset — the number of vacancies
    # already loaded — and each response returns the next batch. Advance the
    # offset by however many the batch actually held; the response's `num` is
    # the batch size (e.g. 40), not a cumulative offset, so assigning it back
    # would pin the offset at one batch width and re-request the same window
    # every page, leaving de-duplication to collapse the run to ~80 vacancies.
    count = len(items)
    for _ in range(max_pages):
        if not csrf:
            break
        data = urllib.parse.urlencode(
            {"csrfmiddlewaretoken": csrf, "count": count, "category": "Design"}
        ).encode()
        req = urllib.request.Request(
            DOU_XHR,
            data=data,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": DOU_URL,
                "User-Agent": USER_AGENT,
            },
        )
        _pause()
        payload = json.loads(_read_listing(opener, req))
        batch = _parse_dou_html(payload.get("html", ""))
        items.extend(batch)
        count += len(batch)
        if payload.get("last") or not batch:
            break

    # De-duplicate by vacancy id (pages can overlap).
    seen, unique = set(), []
    for it in items:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        unique.append(it)
    return unique


# The DOU vacancy body lives in a "b-typo vacancy-section" div and ends where
# the reply/apply block begins.
_DOU_DESC = re.compile(
    r'class="b-typo vacancy-section">(.*?)<div class="reply', re.S
)


def fetch_dou_description(url):
    """Return the plain-text body of a single DOU vacancy page, or "".

    Used to match the digest's highlight pattern and its vibe-coding mark
    against keywords that appear in the description but not in the title.
    Network or parse failures degrade to an empty string.
    """
    try:
        opener, _ = _build_opener()
        _pause()
        with opener.open(url, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - detection is best-effort
        return ""
    m = _DOU_DESC.search(html)
    if m:
        return _clean(m.group(1))
    # Fallback: a bounded slice from the section start if the reply anchor moved.
    start = html.find("b-typo vacancy-section")
    return _clean(html[start:start + 12000]) if start != -1 else ""


# --- Djinni ----------------------------------------------------------------

_LD_BLOCK = re.compile(
    r'<script type="application/ld\+json">\s*(.*?)</script>', re.S
)
_DJINNI_ID = re.compile(r"/jobs/(\d+)")


def _parse_djinni_ld(html):
    items = []
    for block in _LD_BLOCK.finditer(html):
        try:
            data = json.loads(block.group(1))
        except json.JSONDecodeError:
            continue
        entries = data if isinstance(data, list) else [data]
        for j in entries:
            if not isinstance(j, dict) or j.get("@type") != "JobPosting":
                continue
            url = (j.get("url") or "").split("?")[0]
            m = _DJINNI_ID.search(url)
            org = j.get("hiringOrganization") or {}
            loc = ""
            req = j.get("applicantLocationRequirements") or {}
            # schema.org allows either a single AdministrativeArea or a list of
            # them. Take the first entry when it is a list so a posting that
            # names several countries still yields a location instead of an
            # empty string.
            if isinstance(req, list):
                req = req[0] if req else {}
            if isinstance(req, dict):
                addr = req.get("address") or {}
                loc = addr.get("addressCountry", "") if isinstance(addr, dict) else ""
            # datePosted is an ISO datetime like "2026-09-08T11:33:14.49"; keep
            # the date part when it is well formed.
            posted = (j.get("datePosted") or "")[:10]
            if not re.match(r"\d{4}-\d{2}-\d{2}$", posted):
                posted = None
            items.append(
                {
                    "source": "djinni",
                    "id": m.group(1) if m else url,
                    "title": _clean(j.get("title", "")),
                    "company": _clean(org.get("name", "") if isinstance(org, dict) else ""),
                    "url": url,
                    "location": "Remote" if j.get("jobLocationType") == "TELECOMMUTE" else loc,
                    "date_posted": posted,
                    # The list JSON-LD already carries the full description, so
                    # Djinni needs no per-vacancy fetch to search its text.
                    "description": _clean(j.get("description", "")),
                }
            )
    return items


def fetch_djinni(max_pages=20, urls=DJINNI_URLS):
    opener, _ = _build_opener()
    seen, unique = set(), []
    for base in urls:
        # Djinni's rel="next" marker is unreliable — a middle page can omit it
        # while later pages still hold results — so don't trust it to end
        # pagination. Walk pages until one is short (fewer than DJINNI_PAGE_SIZE,
        # i.e. the last page of real results, after which Djinni pads the listing
        # with a page of recommended vacancies) or adds no new vacancy id (an
        # empty page, or Djinni clamping an out-of-range page to a repeat),
        # bounded by max_pages. `seen` de-duplicates in case DJINNI_URLS ever
        # holds more than the single combined listing again.
        tag_seen = set()
        for page in range(1, max_pages + 1):
            url = "%s&page=%d" % (base, page)
            _pause()
            html = _read_listing(opener, url)
            page_items = _parse_djinni_ld(html)
            fresh = False
            for it in page_items:
                if it["id"] in tag_seen:
                    continue
                tag_seen.add(it["id"])
                fresh = True
                if it["id"] not in seen:
                    seen.add(it["id"])
                    unique.append(it)
            if not fresh or len(page_items) < DJINNI_PAGE_SIZE:
                break
    return unique


# The list JSON-LD only carries datePosted (the "Опубліковано" date). The
# vacancy detail page additionally shows an "Оновлено <day> <month>" line when a
# posting was bumped after publication, in the same year-less Ukrainian format
# DOU uses. Match the day + genitive month that follows the word.
_DJINNI_UPDATED = re.compile(r"Оновлено\s+(\d{1,2}\s+[а-яіїєґ']+)", re.IGNORECASE)


def fetch_djinni_updated(url, today=None):
    """Return the ISO "Оновлено" (updated) date for a Djinni vacancy, or None.

    Djinni omits the line entirely for a posting that was never updated, so a
    None result means the caller should keep the published date. Network or
    parse failures degrade to None for the same reason.
    """
    today = today or datetime.date.today()
    try:
        opener, _ = _build_opener()
        _pause()
        with opener.open(url, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - best-effort, fall back to datePosted
        return None
    m = _DJINNI_UPDATED.search(html)
    if not m:
        return None
    return _parse_dou_date(m.group(1), today)


def _fetch_djinni_design(known_ids):
    """Return the vacancies on Djinni's Design listing that ``known_ids`` lacks.

    Best-effort: the listing adds a vacancy or two a week to the main Djinni
    one, so a failure here is reported on stderr and yields an empty list
    rather than taking the whole board out of the digest.
    """
    try:
        found = fetch_djinni(urls=DJINNI_DESIGN_URLS)
    except Exception as exc:  # noqa: BLE001 - keep the main Djinni listing
        sys.stderr.write(
            "Djinni Design listing skipped: %s: %s\n" % (type(exc).__name__, exc)
        )
        return []
    return [v for v in found if v["id"] not in known_ids]


def fetch_all(relevant_only=True):
    """Return {'dou': [...], 'djinni': [...]} of vacancies.

    Each source is fetched independently; a failure in one does not abort the
    other. Errors are attached under the '_errors' key. The '_totals' key holds
    the raw number of vacancies each board returned *before* the relevance
    title filter, so the report can show "kept/scanned" per source; a source
    that failed is absent from '_totals'. For Djinni that is the main listing
    alone: the vacancies found only on its Design listing are added afterwards
    and not counted (see DJINNI_DESIGN_URLS).
    """
    result = {"dou": [], "djinni": [], "_errors": {}, "_totals": {}}
    for name, fn in (("dou", fetch_dou), ("djinni", fetch_djinni)):
        try:
            found = fn()
            result["_totals"][name] = len(found)
            if name == "djinni":
                found += _fetch_djinni_design({v["id"] for v in found})
            if relevant_only:
                found = [v for v in found if is_relevant(v["title"])]
            result[name] = found
        except Exception as exc:  # noqa: BLE001 - report, don't crash the run
            result["_errors"][name] = "%s: %s" % (type(exc).__name__, exc)
    return result


if __name__ == "__main__":
    data = fetch_all()
    for src in ("dou", "djinni"):
        print("== %s: %d relevant ==" % (src, len(data[src])))
        for v in data[src]:
            print("  [%s] %s — %s (%s)" % (v["id"], v["title"], v["company"], v["location"]))
    if data["_errors"]:
        print("ERRORS:", data["_errors"])
