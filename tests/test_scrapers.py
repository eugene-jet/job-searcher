"""Offline unit tests for the DOU and Djinni scraper helpers.

Everything here runs against in-memory fixture HTML/JSON — no network — so the
suite is fast and deterministic and can run in the sandboxed CI environment that
cannot reach the boards.
"""

import datetime
import urllib.error

import pytest

import scrapers


# --- relevance filter ------------------------------------------------------

def test_is_relevant_keeps_design_titles():
    kept = [
        "Product Designer",
        "Senior Product Design Lead",
        "UI/UX Designer",
        "UX/UI Designer",
        "UX Designer",
        "UI Designer",
        "User Experience Researcher",
        "User Interface Engineer",
        "Graphic Designer",
        "Senior Graphic Designer",
        "Middle Graphic Design Specialist",
        # Ukrainian
        "Графічний дизайнер",
        "Продуктовий дизайнер",
        "Продакт-дизайнер",
        "UX-дизайнер",
        "UI дизайнер",
        "Дизайнер інтерфейсів",
    ]
    for title in kept:
        assert scrapers.is_relevant(title), title


def test_is_relevant_drops_unrelated_titles():
    dropped = [
        "Backend Engineer",
        "Motion Designer",
        "Brand Designer",
        "Дизайнер",  # bare "designer" must not match the Ukrainian rules
        "Моушн дизайнер",
        "",
    ]
    for title in dropped:
        assert not scrapers.is_relevant(title), title


def test_is_relevant_handles_none():
    assert scrapers.is_relevant(None) is False


def test_is_product_ui_ux_excludes_graphic_only_titles():
    for title in ("Graphic Designer", "Senior Graphic Designer", "Графічний дизайнер"):
        assert scrapers.is_relevant(title), title
        assert not scrapers.is_product_ui_ux(title), title


def test_is_product_ui_ux_keeps_mixed_and_ui_ux_titles():
    for title in (
        "Product Designer",
        "UI/UX Designer",
        "Graphic/UX Designer",
        "Продуктовий дизайнер",
    ):
        assert scrapers.is_product_ui_ux(title), title


def test_is_product_ui_ux_keeps_head_of_design():
    for title in ("Head of Design", "Head of Design (Arbitrage)", "head of design"):
        assert scrapers.is_relevant(title), title
        assert scrapers.is_product_ui_ux(title), title
    for title in ("Head of SMM", "Lead Design Engineer"):
        assert not scrapers.is_product_ui_ux(title), title


def test_is_product_ui_ux_keeps_ui_visual_designer():
    for title in (
        "UI/Visual Designer (Global E-commerce & Gamification)",
        "UI / Visual Designer",
        "Visual/UI Designer",
    ):
        assert scrapers.is_relevant(title), title
        assert scrapers.is_product_ui_ux(title), title
    for title in ("Visual Designer", "Brand / Visual Designer"):
        assert not scrapers.is_product_ui_ux(title), title


def test_is_product_ui_ux_keeps_vibe_coding_titles():
    for title in ("Vibe-code designer", "Web designer / Vibe designer", "Vibe Coding Designer"):
        assert scrapers.is_relevant(title), title
        assert scrapers.is_product_ui_ux(title), title
    for title in ("Motion Designer (good vibes)", "Vibe Manager"):
        assert not scrapers.is_product_ui_ux(title), title


def test_is_product_ui_ux_handles_none():
    assert scrapers.is_product_ui_ux(None) is False


# --- _clean ----------------------------------------------------------------

def test_clean_strips_tags_entities_and_whitespace():
    raw = "  <b>Product</b>&nbsp;Design\n  &amp;   Research  "
    assert scrapers._clean(raw) == "Product Design & Research"


# --- _parse_dou_date -------------------------------------------------------

def test_parse_dou_date_basic():
    today = datetime.date(2026, 9, 14)
    assert scrapers._parse_dou_date("4 вересня", today) == "2026-09-04"


def test_parse_dou_date_rolls_back_to_previous_year():
    # A December list date seen in January belongs to the previous year.
    today = datetime.date(2026, 1, 5)
    assert scrapers._parse_dou_date("31 грудня", today) == "2025-12-31"


def test_parse_dou_date_rejects_garbage():
    today = datetime.date(2026, 9, 14)
    for bad in ["", "вчора", "31 foo", "notaday вересня", None]:
        assert scrapers._parse_dou_date(bad, today) is None


# --- DOU list parsing ------------------------------------------------------

DOU_FIXTURE = """
<ul>
  <li class="l-vacancy __hot">
    <div class="date"> 4 вересня </div>
    <a class="vt" href="https://jobs.dou.ua/companies/acme/vacancies/12345/?from=list">
      Senior <b>Product</b> Designer
    </a>
    <a class="company" href="https://jobs.dou.ua/companies/acme/">Acme</a>
    <span class="cities">Київ, віддалено</span>
  </li>
  <li class="l-vacancy">
    <div class="date"> 3 вересня </div>
    <a class="vt" href="https://jobs.dou.ua/companies/globex/vacancies/67890/">
      Backend Engineer
    </a>
    <a class="company" href="https://jobs.dou.ua/companies/globex/">Globex</a>
  </li>
</ul>
"""


def test_parse_dou_html_extracts_fields():
    items = scrapers._parse_dou_html(DOU_FIXTURE, today=datetime.date(2026, 9, 14))
    assert len(items) == 2

    first = items[0]
    assert first["source"] == "dou"
    assert first["id"] == "12345"
    assert first["title"] == "Senior Product Designer"
    assert first["company"] == "Acme"
    # The query string is dropped from the stored URL.
    assert first["url"] == "https://jobs.dou.ua/companies/acme/vacancies/12345/"
    assert first["location"] == "Київ, віддалено"
    assert first["date_posted"] == "2026-09-04"

    # A block without a cities span still parses, with an empty location.
    assert items[1]["id"] == "67890"
    assert items[1]["location"] == ""


# --- Djinni JSON-LD parsing ------------------------------------------------

def _djinni_html(*postings):
    import json

    blocks = "".join(
        '<script type="application/ld+json">%s</script>' % json.dumps(p)
        for p in postings
    )
    return "<html><head>%s</head></html>" % blocks


def test_parse_djinni_ld_extracts_fields_and_remote():
    posting = {
        "@type": "JobPosting",
        "title": "Product Designer",
        "url": "https://djinni.co/jobs/555-product-designer/?utm=x",
        "hiringOrganization": {"name": "Initech"},
        "jobLocationType": "TELECOMMUTE",
        "datePosted": "2026-09-08T11:33:14.49",
        "description": "We build <b>fintech</b> products.",
    }
    items = scrapers._parse_djinni_ld(_djinni_html(posting))
    assert len(items) == 1
    v = items[0]
    assert v["source"] == "djinni"
    assert v["id"] == "555"
    assert v["title"] == "Product Designer"
    assert v["company"] == "Initech"
    assert v["url"] == "https://djinni.co/jobs/555-product-designer/"
    assert v["location"] == "Remote"
    assert v["date_posted"] == "2026-09-08"
    assert "fintech" in v["description"]


def test_parse_djinni_ld_non_remote_uses_country():
    posting = {
        "@type": "JobPosting",
        "title": "UX Designer",
        "url": "https://djinni.co/jobs/777/",
        "hiringOrganization": {"name": "Umbrella"},
        "applicantLocationRequirements": {"address": {"addressCountry": "Ukraine"}},
        "datePosted": "2026-09-07T09:00:00",
    }
    v = scrapers._parse_djinni_ld(_djinni_html(posting))[0]
    assert v["location"] == "Ukraine"


def test_parse_djinni_ld_location_requirements_as_list():
    # schema.org permits a list of AdministrativeArea entries; the first one
    # still yields a location rather than being dropped.
    posting = {
        "@type": "JobPosting",
        "title": "UI/UX Designer",
        "url": "https://djinni.co/jobs/888/",
        "applicantLocationRequirements": [
            {"address": {"addressCountry": "Poland"}},
            {"address": {"addressCountry": "Ukraine"}},
        ],
        "datePosted": "2026-09-06T09:00:00",
    }
    v = scrapers._parse_djinni_ld(_djinni_html(posting))[0]
    assert v["location"] == "Poland"


def test_parse_djinni_ld_ignores_non_jobposting_and_bad_dates():
    good = {
        "@type": "JobPosting",
        "title": "UI Designer",
        "url": "https://djinni.co/jobs/999/",
        "datePosted": "not-a-date",
    }
    other = {"@type": "Organization", "name": "Ignore me"}
    items = scrapers._parse_djinni_ld(_djinni_html(good, other))
    assert len(items) == 1
    assert items[0]["date_posted"] is None


# --- fetch_all: scanned totals ---------------------------------------------


def _vac(vid, title, category=None, source="djinni"):
    v = {"source": source, "id": vid, "title": title}
    if category is not None:
        v["category"] = category
    return v


def test_fetch_all_leaves_djinni_design_tag_out_of_analytics_total(monkeypatch):
    # On 9 December 2026 Angle2 filed a UX/UI vacancy under Djinni's broad
    # Design tag, and the digest, which read only Product Design and UI UX,
    # never showed it. The listing now takes in Design as well.
    djinni = [
        _vac("1", "Product Designer", "Product Design"),
        _vac("2", "Art Director", "UI UX"),
        _vac("3", "Middle/Senior UX/UI Designer", "Design"),
        _vac("4", "Sound Designer", "Design"),  # dropped by the title filter
    ]
    dou = [_vac("10", "UI Designer", source="dou"), _vac("11", "3D Artist", source="dou")]
    monkeypatch.setattr(scrapers, "fetch_dou", lambda: dou)
    monkeypatch.setattr(scrapers, "fetch_djinni", lambda: djinni)
    data = scrapers.fetch_all()
    assert [v["id"] for v in data["djinni"]] == ["1", "3"]
    # The digest heading counts the whole listing, as DOU's does.
    assert data["_digest_totals"] == {"dou": 2, "djinni": 4}
    # The analytics series keeps counting Product Design and UI UX alone.
    assert data["_totals"] == {"dou": 2, "djinni": 2}
    assert data["_errors"] == {}


def test_parse_djinni_ld_keeps_the_category():
    posting = {
        "@type": "JobPosting",
        "title": "UX/UI Designer",
        "url": "https://djinni.co/jobs/861736-ux-ui-designer/",
        "category": "Design",
        "datePosted": "2026-12-09T14:36:03.529710",
    }
    other = dict(posting, url="https://djinni.co/jobs/1/", category=["Design"])
    items = scrapers._parse_djinni_ld(_djinni_html(posting, other))
    assert [v["category"] for v in items] == ["Design", ""]


# --- listing retry ---------------------------------------------------------


class _Body:
    def __init__(self, text):
        self._text = text

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._text.encode("utf-8")


class _FlakyOpener:
    """Fail with the queued HTTP codes in turn, then serve ``body``."""

    def __init__(self, codes, body="ok"):
        self.codes = list(codes)
        self.body = body
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        if self.codes:
            code = self.codes.pop(0)
            raise urllib.error.HTTPError("u", code, "err", {}, None)
        return _Body(self.body)


def test_read_listing_retries_a_server_error(monkeypatch):
    waits = []
    monkeypatch.setattr(scrapers.time, "sleep", waits.append)
    opener = _FlakyOpener([502, 503], body="listing")
    assert scrapers._read_listing(opener, "u") == "listing"
    assert opener.calls == 3
    assert waits == [scrapers.LISTING_RETRY_DELAY_SEC] * 2


def test_read_listing_gives_up_after_the_last_retry(monkeypatch):
    monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
    opener = _FlakyOpener([502] * (scrapers.LISTING_RETRIES + 1))
    with pytest.raises(urllib.error.HTTPError) as exc:
        scrapers._read_listing(opener, "u")
    assert exc.value.code == 502
    assert opener.calls == scrapers.LISTING_RETRIES + 1


@pytest.mark.parametrize("code", [403, 429])
def test_read_listing_retries_a_block_or_rate_limit(monkeypatch, code):
    # On 1 December 2026 a single 403 from DOU dropped the board from the
    # 11:00 digest, while the runs half an hour either side read it fine.
    waits = []
    monkeypatch.setattr(scrapers.time, "sleep", waits.append)
    opener = _FlakyOpener([code], body="listing")
    assert scrapers._read_listing(opener, "u") == "listing"
    assert opener.calls == 2
    assert waits == [scrapers.LISTING_RETRY_DELAY_SEC]


def test_read_listing_does_not_retry_a_client_error(monkeypatch):
    waits = []
    monkeypatch.setattr(scrapers.time, "sleep", waits.append)
    opener = _FlakyOpener([404])
    with pytest.raises(urllib.error.HTTPError):
        scrapers._read_listing(opener, "u")
    assert opener.calls == 1
    assert waits == []


# --- empty DOU listing -----------------------------------------------------

EMPTY_DOU_PAGE = "<html><head><title>Just a moment...</title></head><body></body></html>"


class _PagesOpener:
    """Serve the queued page bodies in turn, repeating the last one."""

    def __init__(self, bodies):
        self.bodies = list(bodies)
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        return _Body(body)


def test_fetch_dou_reads_an_empty_listing_again(monkeypatch):
    # On 13 December 2026 DOU answered the 20:00 digest with a listing page
    # that held no vacancies and no HTTP error, and the digest showed DOU 0/0.
    waits = []
    monkeypatch.setattr(scrapers.time, "sleep", waits.append)
    opener = _PagesOpener([EMPTY_DOU_PAGE, DOU_FIXTURE])
    monkeypatch.setattr(scrapers, "_build_opener", lambda: (opener, []))
    items = scrapers.fetch_dou()
    assert [v["id"] for v in items] == ["12345", "67890"]
    assert opener.calls == 2
    assert waits == [scrapers.LISTING_RETRY_DELAY_SEC]


def test_fetch_dou_raises_when_the_listing_stays_empty(monkeypatch):
    monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
    opener = _PagesOpener([EMPTY_DOU_PAGE])
    monkeypatch.setattr(scrapers, "_build_opener", lambda: (opener, []))
    with pytest.raises(RuntimeError, match="no vacancies.*Just a moment"):
        scrapers.fetch_dou()
    assert opener.calls == scrapers.LISTING_RETRIES + 1
