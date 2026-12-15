#!/usr/bin/env python3
"""Daily design-vacancy digest for DOU and Djinni.

Scrapes Product Design and UI/UX vacancies from both boards and writes a dated
Markdown report listing the vacancies published within the last ``WINDOW_DAYS``
days (by the board's own posting date), split into a Djinni section and a DOU
section, newest first. Run with no arguments:

    python3 daily_report.py
"""

import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import scrapers

# ``analytics`` (and its openpyxl dependency) is imported lazily inside main()'s
# normal path: a fast /start welcome run needs neither, so it can run with no
# third-party dependencies installed.

# Timezone the report is written for. The GitHub runner's clock is UTC, so the
# "generated at" stamp is converted into this zone before display.
KYIV_TZ = ZoneInfo("Europe/Kyiv")

ROOT = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(ROOT, "reports")

# How many calendar days back to include, counting today. 3 = today + the two
# previous days.
WINDOW_DAYS = 3

# How far back a posting may have been published and still have its Djinni page
# opened to look for an "Оновлено" (updated) line. A bump rewrites the date the
# window is applied to, so the check has to reach past the window itself —
# otherwise it could only ever confirm vacancies that already qualify. It does
# not have to reach the whole listing, though: Djinni keeps roughly a month of
# postings, and checking every one of them cost about 73 page loads per run,
# four fifths of everything the run requested, repeated on each half-hourly
# refresh. Fourteen days covers a bump of anything published within a little
# under five windows, which on a listing Djinni keeps for about a month is a
# little over half of it, and brings the check down to roughly 40 pages. A
# posting older than that which gets bumped is missed.
BUMP_LOOKBACK_DAYS = 14

# How many calendar days back, counting today, the bot's description counts
# vacancies over (see week_count). Well inside BUMP_LOOKBACK_DAYS, so a Djinni
# posting bumped within the week is counted by its bump date like the digest.
WEEK_DAYS = 7

SOURCE_LABEL = {"dou": "DOU", "djinni": "Djinni"}

# The board listing each source section links to as "Всі вакансії". These are
# the same pages the scrapers read, so the listing a reader opens holds the
# scanned total shown in the section heading.
SOURCE_ALL_URL = {"dou": scrapers.DOU_URL, "djinni": scrapers.DJINNI_URLS[0]}
# The emoji is followed by an invisible U+FE0F. On its own, 🗂 defaults to a
# plain text-style glyph on some platforms; the selector asks for the coloured
# emoji form.
ALL_VACANCIES_LABEL = "🗂️ Всі вакансії"

# Cloudflare fronts the subscriber Worker and answers the default urllib
# User-Agent with a 403, so requests to the Worker send an explicit one.
WORKER_USER_AGENT = "job-searcher-report"

# Vacancies matching a keyword pattern can be pulled out of their source
# sections into a block of their own at the top of the digest. The pattern
# (HIGHLIGHT_PATTERN, a regular expression matched case-insensitively) and the
# block's heading (HIGHLIGHT_LABEL) are configuration read from the
# environment, so each deployment sets its own; with no pattern there is no
# such block and every vacancy stays under its source. The pattern is matched
# across title, company, location and description. Djinni descriptions arrive
# with the listing; DOU descriptions are fetched per vacancy in _prepare and
# stashed under "description" before this runs.
DEFAULT_HIGHLIGHT_LABEL = "⭐ Вибране"


def _highlight_pattern():
    raw = os.environ.get("HIGHLIGHT_PATTERN", "").strip()
    return re.compile(raw, re.IGNORECASE) if raw else None


def highlight_label():
    return os.environ.get("HIGHLIGHT_LABEL", "").strip() or DEFAULT_HIGHLIGHT_LABEL


def is_highlight(vac):
    pattern = _highlight_pattern()
    if pattern is None:
        return False
    # Coerce each field with `or ""`: a present-but-None value (some listings
    # carry location/description as None) would break str.join otherwise.
    text = " ".join(
        (
            vac.get("title") or "",
            vac.get("company") or "",
            vac.get("location") or "",
            vac.get("description") or "",
        )
    )
    return bool(pattern.search(text))


# A vacancy that asks for vibe coding — building with AI coding tools rather
# than handing a mock-up to a developer — keeps its place in the digest and
# gets a mark at the end of its line. The pattern is matched against the title
# and the description, and names the practice and the tools. "Cursor" is left
# out because it is also ordinary interface vocabulary (a custom cursor), and a
# bare "vibe" would catch "a friendly vibe" in a culture paragraph.
VIBE_CODING = re.compile(
    r"\bvibe[\s-]*(?:cod|design)"  # vibe coding, vibe-code designer
    r"|claude\s*code"
    r"|\blovable\b(?!\s+product)"  # Lovable, not a "minimum lovable product"
    r"|\bv0\b(?!\.\d)"  # Vercel's v0, not a version number such as v0.3
    r"|bolt\.new"
    r"|figma\s*make\b"
    r"|replit"
    r"|windsurf",
    re.IGNORECASE,
)
VIBE_CODING_MARK = "⚡ vibe coding"


def is_vibe_coding(vac):
    text = "%s %s" % (vac.get("title") or "", vac.get("description") or "")
    return bool(VIBE_CODING.search(text))


def _fmt_date(iso):
    """Format an ISO date as dd-mm-yyyy for display; pass through anything else."""
    try:
        return datetime.datetime.strptime(iso, "%Y-%m-%d").strftime("%d-%m-%Y")
    except (ValueError, TypeError):
        return iso or "—"


def vac_line(vac, with_source):
    line = "- [%s](%s) — %s" % (vac["title"], vac["url"], vac["company"] or "—")
    loc = vac.get("location")
    if loc:
        line += " · %s" % loc
    if with_source:
        line += " [%s]" % SOURCE_LABEL.get(vac["source"], vac["source"])
    if is_vibe_coding(vac):
        line += " · _%s_" % VIBE_CODING_MARK
    return line


def _section(out, heading, items, with_source, total=None, all_url=None):
    # ``total`` is the raw number of vacancies the board returned before the
    # relevance filter; when given, the heading shows "shown/scanned".
    # ``all_url``, when given, appends a link to the board's full listing.
    if total is None:
        title = "## %s (%d)" % (heading, len(items))
    else:
        title = "## %s (%d/%d)" % (heading, len(items), total)
    if all_url:
        title += " · [%s](%s)" % (ALL_VACANCIES_LABEL, all_url)
    out.append(title)
    out.append("")
    if not items:
        out.append("_Немає за період._")
        out.append("")
        return
    # Group by date (items arrive newest-first, title-sorted within a day) and
    # print the date once as a sub-heading instead of on every line.
    last = None
    for v in items:
        date = _fmt_date(v.get("date_posted") or "—")
        if date != last:
            if last is not None:
                out.append("")  # close the previous date's list
            out.append("⦿ **%s**" % date)
            out.append("")  # blank line so the bullets render as a list
            last = date
        out.append(vac_line(v, with_source))
    out.append("")


def build_report(today, cutoff, djinni, dou, errors, sent_at, totals):
    # The report is committed to the public archive, so it never carries the
    # highlight block: main() passes the per-source lists with highlighted
    # vacancies folded back in, as the reduced Telegram variant has them.
    out = []
    out.append("# Design вакансії — %s" % _fmt_date(today))
    out.append("")
    out.append("🕒 Згенеровано: **%s (Київ)**" % sent_at)
    out.append("")
    out.append("Джерела: DOU + Djinni. Фільтр: Product Design, UI/UX.")
    out.append("")
    out.append(
        "Опубліковані за останні %d дні (з %s по %s)."
        % (WINDOW_DAYS, _fmt_date(cutoff), _fmt_date(today))
    )
    out.append("")

    if errors:
        out.append("> ⚠️ Помилки скрапінгу: %s" % json.dumps(errors, ensure_ascii=False))
        out.append("")

    _section(
        out, "🔵 Вакансії Djinni", djinni, with_source=False,
        total=totals.get("djinni"), all_url=SOURCE_ALL_URL["djinni"],
    )
    _section(
        out, "🟢 Вакансії DOU", dou, with_source=False,
        total=totals.get("dou"), all_url=SOURCE_ALL_URL["dou"],
    )
    return "\n".join(out)


# --- Telegram delivery -----------------------------------------------------

TELEGRAM_LIMIT = 3800  # Telegram's hard limit is 4096; leave room for tags.

# Telegram lets one bot send bulk messages at about 30 a second and answers
# anything faster with HTTP 429. The digest goes to every subscriber in a tight
# loop, so without a pause the fan-out would outrun that once the list reaches a
# few hundred chats, and the chats past the limit would silently miss the day's
# digest. Pausing after every message keeps it at 20 a second however long the
# list grows; at four subscribers it costs a fraction of a second.
TELEGRAM_SEND_INTERVAL_SEC = 0.05

# A 429 still carries the wait Telegram wants (``retry_after``). A chunk is
# retried that many times after one before it counts as failed, and each wait
# is capped so a long flood penalty cannot stall the whole run.
TELEGRAM_RETRIES_ON_429 = 3
TELEGRAM_MAX_RETRY_WAIT_SEC = 60

# A connection to Telegram that drops before the request is sent (for example
# "Connection reset by peer", which cost two recipients the digest of
# 2026-12-15) is retried that many times after a short pause. Such drops come
# and go within seconds, and at most this adds a few seconds per recipient.
TELEGRAM_RETRIES_ON_NETWORK_ERROR = 2
TELEGRAM_NETWORK_RETRY_WAIT_SEC = 3


def _esc(text):
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _tg_vac_line(vac, with_source):
    line = '• <a href="%s">%s</a> — %s' % (
        vac["url"],
        _esc(vac["title"]),
        _esc(vac["company"] or "—"),
    )
    loc = vac.get("location")
    if loc:
        line += " · %s" % _esc(loc)
    if with_source:
        line += " [%s]" % SOURCE_LABEL.get(vac["source"], vac["source"])
    if is_vibe_coding(vac):
        line += " · <i>%s</i>" % VIBE_CODING_MARK
    return line


def _days(n):
    """Return ``n`` followed by the Ukrainian word for "day" in the form the
    number takes: 1 день, 3 дні, 5 днів, 11 днів, 21 день, 22 дні."""
    if n % 10 == 1 and n % 100 != 11:
        word = "день"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "дні"
    else:
        word = "днів"
    return "%d %s" % (n, word)


def quiet_days(today, last):
    """How many days in a row, counting today, a board has had no new vacancy.

    ``last`` is the board's newest posting date (see ``last_posted``): with the
    newest posting on 27 November, 1 December is the fourth day without one.
    The "nothing new" line that shows this is only drawn when the window holds
    nothing, so the figure never drops below ``WINDOW_DAYS``, which is also the
    answer when there is no date to count from.
    """
    if not last:
        return WINDOW_DAYS
    days = (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(last)).days
    return max(WINDOW_DAYS, days)


def build_telegram_messages(
    today, cutoff, highlight, djinni, dou, sent_at, totals, notice="", last_posted=None
):
    """Render the report as one or more HTML messages under Telegram's limit.

    ``notice`` is an optional one-off line put above the heading, such as why a
    digest is being sent again. It is plain text and is escaped.

    ``last_posted`` maps a board to its newest posting date (see the function
    of that name). A board with nothing in the window says how many days it has
    gone without a new vacancy, counted from that date; with no date it says
    ``WINDOW_DAYS``.
    """
    last_posted = last_posted or {}
    lines = [
        "<b>Design вакансії 🧑‍💻✨</b>",
        "🕒 <b>%s</b> (Київ)" % _esc(sent_at),
        "За останні %d дні (%s/%s)" % (WINDOW_DAYS, _fmt_date(cutoff)[:2], _fmt_date(today)),
    ]
    if notice:
        lines[:0] = [_esc(notice), ""]

    def add_block(heading, items, with_source, total=None, all_url=None, source=None):
        # Every board gets its heading, so the reader never wonders whether it
        # was left out. A board that was scanned but has nothing in the window
        # says "nothing new" and for how many days in a row (see quiet_days),
        # however long that lasts. A board
        # whose fetch failed (it has no total) says it could not be checked
        # instead: "nothing new" is a claim that run cannot make, and on
        # 1 December 2026, when a 403 from DOU hid the block, it would have been
        # wrong. A board stays hidden only when its vacancies all moved up into
        # the highlight block, where a "nothing new" line would contradict the
        # vacancies listed above it. The highlight block (no source) is hidden
        # when it is empty.
        failed = source is not None and total is None
        if not items and not failed and (
            source is None or any(v["source"] == source for v in highlight)
        ):
            return
        lines.append("")
        if failed:
            title = "<b>%s</b>" % heading
        elif total is None:
            title = "<b>%s (%d)</b>" % (heading, len(items))
        else:
            title = "<b>%s (%d/%d)</b>" % (heading, len(items), total)
        if all_url:
            # The Djinni listing URL carries "&" between query parameters.
            # Telegram draws every link in the theme's link colour and has no
            # markup for another one, so the link is bold to stand apart from
            # the vacancy-title links below it.
            title += ' · <b><a href="%s">%s</a></b>' % (
                _esc(all_url),
                ALL_VACANCIES_LABEL,
            )
        lines.append(title)
        if failed:
            lines.append("<i>Сайт не відповів, вакансії не перевірено</i>")
        elif not items:
            days = quiet_days(today, last_posted.get(source))
            lines.append("<i>Нових вакансій за %s немає</i>" % _days(days))
        last = None
        for v in items:
            date = _fmt_date(v.get("date_posted") or "—")
            if date != last:
                lines.append("⦿ <b>%s</b>" % date)
                last = date
            lines.append(_tg_vac_line(v, with_source))

    # Both boards always draw a block (or, when every vacancy of one moved up,
    # the highlight block holds them), so no message is ever left with only
    # the header and needs a "nothing at all" line of its own.
    add_block(highlight_label(), highlight, True)
    add_block(
        "🔵 Djinni", djinni, False, totals.get("djinni"), SOURCE_ALL_URL["djinni"],
        "djinni",
    )
    add_block("🟢 DOU", dou, False, totals.get("dou"), SOURCE_ALL_URL["dou"], "dou")

    # Pack lines into chunks that each stay under the limit.
    messages, chunk = [], ""
    for line in lines:
        piece = (line + "\n")
        if len(chunk) + len(piece) > TELEGRAM_LIMIT and chunk:
            messages.append(chunk.rstrip("\n"))
            chunk = ""
        chunk += piece
    if chunk.strip():
        messages.append(chunk.rstrip("\n"))
    return messages


def _deliver(token, chat_id, messages):
    """Send every chunk of one digest to a single chat via the Bot API.

    A long digest is split into several messages. One failing chunk should not
    strand the ones after it, so a plain failure is logged and the remaining
    chunks are still attempted. The return value classifies the recipient:

    * ``"ok"`` — every chunk was delivered.
    * ``"blocked"`` — the recipient is gone for good (the user blocked the bot,
      or the chat no longer exists), reported by Telegram as HTTP 403 or a 400
      "chat not found". There is no point sending the rest, so delivery stops
      and the caller can retire the recipient.
    * ``"error"`` — at least one chunk failed for some other, likely transient
      reason; the recipient is kept for the next run.
    """
    status = "ok"
    for msg in messages:
        outcome = _send_chunk(token, chat_id, msg)
        # Pace every send, delivered or not, so the whole fan-out stays under
        # Telegram's bulk rate.
        time.sleep(TELEGRAM_SEND_INTERVAL_SEC)
        if outcome == "blocked":
            return "blocked"
        if outcome == "error":
            status = "error"
    return status


def _send_chunk(token, chat_id, msg):
    """Send one message, retrying after a 429 or a dropped connection.

    Returns "ok", "blocked" or "error".
    """
    data = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode()
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    rate_limited = network_failures = 0
    while True:
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, data=data), timeout=30
            ) as resp:
                resp.read()
            return "ok"
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and rate_limited < TELEGRAM_RETRIES_ON_429:
                rate_limited += 1
                wait = _retry_after(exc)
                sys.stderr.write(
                    "Telegram 429 for %s, retrying in %ds\n" % (chat_id, wait)
                )
                time.sleep(wait)
                continue
            # 403 = the user blocked the bot; 400 = a malformed request, which in
            # practice here means "chat not found" for a chat that was deleted.
            # Either way this recipient is unreachable and should be retired.
            if exc.code in (400, 403):
                sys.stderr.write(
                    "Telegram %d for %s: %s\n" % (exc.code, chat_id, exc)
                )
                return "blocked"
            sys.stderr.write("Telegram send failed for %s: %s\n" % (chat_id, exc))
            return "error"
        except urllib.error.URLError as exc:
            # urllib raises a plain URLError only when the request itself could
            # not be sent (connecting, the TLS handshake, writing the body), so
            # Telegram never got the message and sending it again cannot
            # duplicate it. A failure while reading the reply surfaces as a
            # different exception and is not retried, because by then the
            # message may already have been delivered.
            if network_failures < TELEGRAM_RETRIES_ON_NETWORK_ERROR:
                network_failures += 1
                sys.stderr.write(
                    "Telegram network error for %s: %s, retrying in %ds\n"
                    % (chat_id, exc, TELEGRAM_NETWORK_RETRY_WAIT_SEC)
                )
                time.sleep(TELEGRAM_NETWORK_RETRY_WAIT_SEC)
                continue
            sys.stderr.write("Telegram send failed for %s: %s\n" % (chat_id, exc))
            return "error"
        except Exception as exc:  # noqa: BLE001 - notification must not break the run
            sys.stderr.write("Telegram send failed for %s: %s\n" % (chat_id, exc))
            return "error"


def _retry_after(exc):
    """Seconds a 429 asked us to wait, from its JSON body; 1 if it named none."""
    try:
        body = json.loads(exc.read().decode())
        wait = int((body.get("parameters") or {}).get("retry_after", 1))
    except Exception:  # noqa: BLE001 - a missing or odd body just means "wait a bit"
        wait = 1
    return max(1, min(wait, TELEGRAM_MAX_RETRY_WAIT_SEC))


def send_telegram(token, chat_id, messages):
    """Send a digest to one chat, returning ``True`` only when it fully arrived.

    Thin wrapper over :func:`_deliver` kept for callers that only need the
    success flag.
    """
    return _deliver(token, chat_id, messages) == "ok"


def _worker_headers(key=None, extra=None):
    """Headers for a request to the subscriber Worker.

    Always sets an explicit ``User-Agent`` (Cloudflare answers the default one
    with a 403). When ``key`` is given it is sent as an ``Authorization: Bearer``
    token, keeping the secret out of the URL/query string; when it is ``None``
    the request relies on any key already embedded in the URL, so an unmigrated
    ``?key=`` setup keeps working.
    """
    headers = {"User-Agent": WORKER_USER_AGENT}
    if extra:
        headers.update(extra)
    if key:
        headers["Authorization"] = "Bearer " + key
    return headers


def fetch_subscribers():
    """Return the active subscriber chat ids from the bot's ``/start`` list.

    The list lives outside this repository (chat ids are personal data and must
    never be committed) and is served by the Cloudflare Worker in ``trigger/``.
    ``SUBSCRIBERS_URL`` points at that endpoint. The read key is sent as a Bearer
    token when ``WORKER_API_KEY`` is set; otherwise it must be baked into the URL
    (``?key=...``). Best-effort: any failure logs and yields an empty list, so a
    Worker outage never blocks the digest to the static recipients.

    Accepts either a bare JSON array of ids or ``{"subscribers": [...]}``.
    """
    url = os.environ.get("SUBSCRIBERS_URL")
    if not url:
        return []
    try:
        req = urllib.request.Request(
            url, headers=_worker_headers(os.environ.get("WORKER_API_KEY"))
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001 - delivery must not break the run
        sys.stderr.write("Subscriber fetch failed: %s\n" % exc)
        return []
    if isinstance(payload, dict):
        payload = payload.get("subscribers", [])
    return [str(x).strip() for x in payload if str(x).strip()]


def collect_recipients():
    """Merge the static ``TELEGRAM_CHAT_ID`` list with the dynamic subscriber
    list, de-duplicated and preserving order (static ids first).

    ``TELEGRAM_CHAT_ID`` may hold several comma-separated ids — typically the
    owner's own DM or a channel — and always receive the digest. Subscribers who
    pressed ``/start`` are appended. The owner appearing in both lists is sent to
    only once.
    """
    recipients = []
    seen = set()
    static = os.environ.get("TELEGRAM_CHAT_ID", "")
    for chat_id in (c.strip() for c in static.split(",")):
        if chat_id and chat_id not in seen:
            seen.add(chat_id)
            recipients.append(chat_id)
    for chat_id in fetch_subscribers():
        if chat_id not in seen:
            seen.add(chat_id)
            recipients.append(chat_id)
    return recipients


def mask_chat_ids(chat_ids):
    """Hide chat ids from the GitHub Actions log, which is public for this repo.

    Chat ids are personal data (see ``fetch_subscribers``), yet the delivery
    lines and send errors name the chat they are about. GitHub masks only
    secrets, and a secret only as its whole value, so the subscriber ids from the
    Worker, and each id of a comma-separated ``TELEGRAM_CHAT_ID``, would show in
    plain text. Each id is registered with ``::add-mask::``, after which the
    runner prints it as ``***`` on stdout and stderr alike. Flushed at once, so
    the masks are in place before a send error can reach stderr. A local run
    prints nothing here and keeps the ids readable.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for chat_id in chat_ids:
        print("::add-mask::%s" % chat_id)
    sys.stdout.flush()


def highlight_recipients():
    """Chat ids allowed to see the highlight block, from ``HIGHLIGHT_CHAT_IDS``.

    Empty (the variable unset) means everyone gets the full report with the
    highlight block. When it lists ids, only those get the block; everyone else
    gets a report where highlighted vacancies are folded back into the
    Djinni/DOU sections.
    """
    raw = os.environ.get("HIGHLIGHT_CHAT_IDS", "")
    return {c.strip() for c in raw.split(",") if c.strip()}


def deactivate_subscribers(chat_ids):
    """Ask the Worker to retire recipients that blocked the bot or vanished.

    Posts the ids to ``DEACTIVATE_URL`` so they are marked inactive and dropped
    from future runs. This is a destructive endpoint, so the admin key is sent as
    a Bearer token from ``WORKER_ADMIN_KEY`` (falling back to ``WORKER_API_KEY``,
    then to any key baked into the URL). Best-effort: a failure is logged and
    ignored — the worst case is retrying a dead id next run.
    """
    url = os.environ.get("DEACTIVATE_URL")
    if not url or not chat_ids:
        return
    key = os.environ.get("WORKER_ADMIN_KEY") or os.environ.get("WORKER_API_KEY")
    data = json.dumps({"chat_ids": list(chat_ids)}).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers=_worker_headers(key, {"Content-Type": "application/json"}),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001 - delivery must not break the run
        sys.stderr.write("Subscriber deactivate failed: %s\n" % exc)


# The owner hears about a digest that went out wrong when it goes out, without
# reading the run log. The Worker already writes to the owner's chat when it
# cannot dispatch the workflow at all; this covers what goes wrong inside a run
# it did dispatch. On 13 December 2026 the 20:00 digest showed DOU as "0/0"
# while the run log said "errors: none"; since #316 that case is a board error,
# and a board error is what this alert reports, along with recipients whose
# delivery failed. A recipient who blocked the bot is ordinary churn and is not
# reported. Only the twice-daily digest alerts: the half-hourly refresh runs and
# the /start welcome runs stay quiet, so an outage that lasts the afternoon
# brings one alert per digest rather than one every half hour.
def owner_alert_text(sent_at, errors, failed=0, total=0, sent=True):
    """Return the owner's alert for a digest run, or None when nothing went wrong.

    ``errors`` maps a board to the reason its scrape failed (the ``_errors`` of
    ``scrapers.fetch_all``). ``failed`` counts the recipients whose delivery
    failed for a reason other than a block, out of ``total``. ``sent`` is False
    when the run stopped before sending anything.
    """
    lines = [
        "• %s не прочитано: %s" % (SOURCE_LABEL.get(source, source), reason)
        for source, reason in sorted(errors.items())
    ]
    if failed:
        lines.append("• Не доставлено %d з %d отримувачів" % (failed, total))
    if not sent:
        lines.append("• Розсилку не надіслано, звіт не збережено")
    if not lines:
        return None
    text = "⚠️ Проблеми з розсилкою %s:\n\n%s" % (sent_at, "\n".join(lines))
    run = _run_url()
    if run:
        text += "\n\nЛог запуску: %s" % run
    return text


def _run_url():
    """Return this GitHub Actions run's page, or "" outside Actions."""
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not (server and repo and run_id):
        return ""
    return "%s/%s/actions/runs/%s" % (server, repo, run_id)


def alert_owner(text):
    """Send ``text`` to ``OWNER_CHAT_ID``; a no-op without it, a token or a text.

    ``OWNER_CHAT_ID`` is a repository secret, so GitHub masks it in the log.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    owner = os.environ.get("OWNER_CHAT_ID", "").strip()
    if not (text and token and owner):
        return
    print("Owner alert: %s" % _send_chunk(token, owner, _esc(text)))


def last_posted(data):
    """Return the newest posting date of each board, as ``{source: iso_date}``.

    Only the Product Design / UI/UX vacancies the digest lists are counted, by
    the same dates, so a Djinni bump date that ``_prepare`` has already written
    into ``date_posted`` counts as a new posting here too. A board with no dated
    vacancy of that kind in its listing (or one that failed to scrape) is left
    out.
    """
    newest = {}
    for source in ("djinni", "dou"):
        dates = [
            v["date_posted"]
            for v in data[source]
            if v.get("date_posted") and scrapers.is_product_ui_ux(v["title"])
        ]
        if dates:
            newest[source] = max(dates)
    return newest


def week_count(data, today_d):
    """Count the Product Design / UI/UX vacancies of the last ``WEEK_DAYS`` days.

    The bot's description shows this figure to people who have not subscribed
    yet, so it counts exactly what the digest would list over a week: the same
    title filter and the same dates, including a Djinni bump date that
    ``_prepare`` has already written into ``date_posted``. Both boards scrape
    their whole listing, which reaches well past a week, so the count needs no
    extra requests.

    Returns ``None`` when either board failed to scrape: a count from one board
    would understate the week, and the Worker leaves the line out rather than
    show a figure that looks like a slump. A vacancy posted on both boards is
    counted twice, as it is listed twice in the digest.
    """
    if data.get("_errors"):
        return None
    since = (today_d - datetime.timedelta(days=WEEK_DAYS - 1)).isoformat()
    return sum(
        1
        for source in ("djinni", "dou")
        for v in data[source]
        if (v.get("date_posted") or "") >= since and scrapers.is_product_ui_ux(v["title"])
    )


def publish_digest(today, sent_at, full, reduced, week=None):
    """Store the rendered digest on the Worker so ``/start`` can serve it at once.

    Without this the bot answers ``/start`` by dispatching a whole workflow run
    and scraping both boards again, which takes some twenty seconds. Posting the
    finished messages to ``DIGEST_URL`` lets the Worker reply from KV instead.

    ``reduced`` is ``None`` when the highlight block is unrestricted; the Worker
    then has only the one variant to serve, which matches what everybody gets.
    Best-effort, like the other Worker calls: a failure here leaves the stored
    digest stale but must not disturb the delivery that follows.

    The chats allowed the highlight block travel with the digest, so ``/start``
    decides with exactly the list the scheduled delivery uses. The Worker used
    to keep a copy of its own, entered separately, and the two drifted: the
    scheduled digest showed the block to a chat that ``/start`` then withheld
    it from. An empty list means no restriction, as it does here.

    ``week`` is the vacancy count for the bot's description (see
    ``week_count``); ``None`` tells the Worker to leave that line out.
    """
    url = os.environ.get("DIGEST_URL")
    if not url:
        return False
    key = os.environ.get("WORKER_ADMIN_KEY") or os.environ.get("WORKER_API_KEY")
    payload = {
        "date": today,
        "sent_at": sent_at,
        "full": full,
        "reduced": reduced,
        "highlight_chat_ids": sorted(highlight_recipients()),
        "week_count": week,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers=_worker_headers(key, {"Content-Type": "application/json"}),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001 - the digest must still go out
        sys.stderr.write("Digest publish failed: %s\n" % exc)
        return False
    return True


def select_messages(chat_id, allow_highlight, full, reduced):
    """Pick the report variant for a recipient.

    ``full`` keeps the highlight block; ``reduced`` folds highlighted vacancies
    back into Djinni/DOU. When ``allow_highlight`` is empty everyone gets
    ``full``; otherwise only the listed chat ids do.
    """
    if not allow_highlight or chat_id in allow_highlight:
        return full
    return reduced


def _prepare(data, today_d, cutoff, fast=False):
    """Rank, window, fetch DOU descriptions and split the highlight block out of
    the scraped data. Returns ``(highlight, djinni, dou, djinni_all, dou_all)``,
    where the ``*_all`` lists keep highlighted vacancies in their source (for
    the reduced variant) and ``djinni``/``dou`` exclude them (for the full
    variant).

    ``fast=True`` (used for a /start welcome digest) skips the per-vacancy HTTP
    requests — the Djinni "Оновлено" re-ranking and the DOU description fetches —
    which are the bulk of the runtime. The welcome digest then windows/sorts by
    the published date and matches the highlight pattern against the
    title/company only; that is fine because a non-privileged recipient gets
    the reduced variant anyway. A DOU vacancy there carries the vibe-coding
    mark only when its title shows it.
    """
    # Djinni's list only exposes the published date, but a posting can be bumped
    # afterwards. Rank by the "Оновлено" (updated) date when the vacancy page
    # exposes one so a re-bumped posting resurfaces; keep the published date
    # otherwise. Done before windowing because the update date decides the window.
    if not fast:
        lookback = (today_d - datetime.timedelta(days=BUMP_LOOKBACK_DAYS)).isoformat()
        for v in data["djinni"]:
            if (v.get("date_posted") or "") < lookback:
                continue
            updated = scrapers.fetch_djinni_updated(v["url"], today_d)
            if updated:
                v["date_posted"] = updated

    def window_sorted(source):
        # Graphic-design vacancies are still scraped and still counted in the
        # scanned totals, but the digest currently ships only the Product
        # Design / UI/UX family, so they are dropped here. Removing this filter
        # brings them back.
        items = [
            v
            for v in data[source]
            if (v.get("date_posted") or "") >= cutoff
            and scrapers.is_product_ui_ux(v["title"])
        ]
        # Newest first; alphabetical by title within the same day.
        items.sort(key=lambda x: x["title"].lower())
        items.sort(key=lambda x: x["date_posted"], reverse=True)
        return items

    djinni = window_sorted("djinni")
    dou = window_sorted("dou")

    # DOU listings carry no description, so open each DOU vacancy in the window
    # and stash its body text. Both the highlight pattern and the vibe-coding
    # mark read it, so every vacancy in the window is opened, including one
    # whose title already matches the highlight pattern: its line can still
    # carry the mark.
    if not fast:
        for v in dou:
            v["description"] = scrapers.fetch_dou_description(v["url"])

    # Keep the full per-source lists (highlighted vacancies included) for the
    # reduced report variant, which folds them back into Djinni/DOU with no
    # separate block.
    djinni_all = list(djinni)
    dou_all = list(dou)

    # Pull highlighted vacancies out of both source lists into a top block.
    # They keep their source label but are not repeated in the per-source
    # blocks.
    highlight = [v for v in djinni + dou if is_highlight(v)]
    highlight.sort(key=lambda x: x["title"].lower())
    highlight.sort(key=lambda x: x["date_posted"], reverse=True)
    djinni = [v for v in djinni if not is_highlight(v)]
    dou = [v for v in dou if not is_highlight(v)]
    return highlight, djinni, dou, djinni_all, dou_all


def main():
    now_kyiv = datetime.datetime.now(KYIV_TZ)
    sent_at = now_kyiv.strftime("%d-%m-%Y %H:%M")
    today_d = now_kyiv.date()
    today = today_d.isoformat()
    cutoff = (today_d - datetime.timedelta(days=WINDOW_DAYS - 1)).isoformat()

    data = scrapers.fetch_all(relevant_only=True)
    errors = data.get("_errors", {})
    # The scanned figure each digest heading shows: the whole listing the
    # heading's link opens. The analytics row below records a narrower figure
    # for Djinni, without its Design tag (see scrapers.fetch_all).
    totals = data.get("_digest_totals", {})

    only_chat = os.environ.get("ONLY_CHAT_ID", "").strip()
    # Only the scheduled digest alerts the owner (see owner_alert_text).
    digest_run = not only_chat and not os.environ.get("REFRESH_ONLY", "").strip()

    # If BOTH sources failed, exit non-zero so the run is visibly broken and no
    # empty report gets committed.
    if errors and not data["dou"] and not data["djinni"]:
        sys.stderr.write("Both scrapers failed: %s\n" % errors)
        if digest_run:
            alert_owner(owner_alert_text(sent_at, errors, sent=False))
        return 1

    # A welcome run skips the slow per-vacancy fetches for a faster reply.
    highlight, djinni, dou, djinni_all, dou_all = _prepare(
        data, today_d, cutoff, fast=bool(only_chat)
    )
    # After _prepare, so Djinni bump dates count as they do in the digest.
    week = week_count(data, today_d)
    newest = last_posted(data)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    allow_highlight = highlight_recipients()

    def variants(notice=""):
        """Build the full report messages, and the reduced ones only when the
        highlight block is restricted to specific chats."""
        full = build_telegram_messages(
            today, cutoff, highlight, djinni, dou, sent_at, totals, notice, newest
        )
        reduced = (
            build_telegram_messages(
                today, cutoff, [], djinni_all, dou_all, sent_at, totals, notice, newest
            )
            if allow_highlight
            else None
        )
        return full, reduced

    # Refresh run: keep the digest the Worker serves on /start warm, and do
    # nothing else. It sends no Telegram message, writes no report file and
    # records no analytics row — in particular the CSV is left alone, so the
    # time series keeps one deliberate reading per day instead of drifting to
    # whichever hour ran last. Triggered hourly by the Worker's cron, and on
    # demand when a /start finds the stored digest stale.
    if os.environ.get("REFRESH_ONLY", "").strip():
        full, reduced = variants()
        published = publish_digest(today, sent_at, full, reduced, week)
        print(
            "Refresh %s | Highlight %d | Djinni %d | DOU %d | %d message(s)"
            % (
                "published" if published else "NOT published",
                len(highlight),
                len(djinni),
                len(dou),
                len(full),
            )
        )
        return 0

    # Welcome digest: a single /start-triggered run that sends a fresh digest to
    # just one chat. It skips analytics, the report file and the subscriber
    # fan-out, so it leaves no daily-report commit and no analytics rows behind.
    if only_chat:
        mask_chat_ids([only_chat])
        if token:
            full, reduced = variants()
            messages = select_messages(only_chat, allow_highlight, full, reduced)
            status = _deliver(token, only_chat, messages)
            print("Telegram: welcome %s -> %s (%d message(s))" % (status, only_chat, len(messages)))
        print(
            "Welcome digest %s | Highlight %d | Djinni %d | DOU %d"
            % (only_chat, len(highlight), len(djinni), len(dou))
        )
        return 0

    # Record the day's per-source scanned totals — the raw number each board
    # returns before the relevance filter (DOU's whole Design category, and the
    # Product Design and UI UX vacancies of Djinni's listing, without Design) —
    # then regenerate the Excel workbook + chart from the running CSV. A source
    # that failed is absent from `_totals`, so `.get` yields None, which is stored
    # as a gap in the chart rather than a real zero.
    import analytics  # lazy: only the normal path needs it (and openpyxl)

    scanned = data.get("_totals", {})
    counts = {
        "dou": scanned.get("dou"),
        "djinni": scanned.get("djinni"),
    }
    analytics.record_day(counts, today)
    analytics.build_workbook()

    report = build_report(today, cutoff, djinni_all, dou_all, errors, sent_at, totals)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    report_path = os.path.join(REPORTS_DIR, "report-%s.md" % today)
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write(report)

    print("Report: %s" % report_path)
    print(
        "Window %s..%s | Highlight %d | Djinni %d/%s | DOU %d/%s | errors: %s"
        % (
            cutoff,
            today,
            len(highlight),
            len(djinni),
            totals.get("djinni", "?"),
            len(dou),
            totals.get("dou", "?"),
            errors or "none",
        )
    )

    # Deliver to Telegram as inline messages when configured (skipped locally).
    # Recipients are the static TELEGRAM_CHAT_ID list plus everyone who
    # subscribed to the bot with /start (fetched from the Worker); see
    # collect_recipients. Delivery is skipped locally, where no token is set.
    failed = total = 0
    if token:
        recipients = collect_recipients()
        mask_chat_ids(recipients)
        if recipients:
            # Full report keeps the highlight as its own top block; the reduced
            # report folds those vacancies back into Djinni/DOU. HIGHLIGHT_CHAT_IDS
            # decides who gets which (see select_messages).
            full, reduced = variants()
            # Refresh what /start serves before fanning out: the messages about
            # to be delivered are the ones a new subscriber should get, minus
            # any one-off notice, which speaks only to this delivery.
            publish_digest(today, sent_at, full, reduced, week)
            # NOTICE comes from the workflow's `notice` input on a manual run,
            # e.g. to explain why a digest is being sent again.
            notice = os.environ.get("NOTICE", "").strip()
            if notice:
                full, reduced = variants(notice)
            sent = 0
            blocked = []
            for chat_id in recipients:
                messages = select_messages(chat_id, allow_highlight, full, reduced)
                status = _deliver(token, chat_id, messages)
                if status == "ok":
                    sent += 1
                elif status == "blocked":
                    blocked.append(chat_id)
                print("Telegram: %s -> %s (%d message(s))" % (status, chat_id, len(messages)))
            # Retire recipients who blocked the bot so they are not retried.
            deactivate_subscribers(blocked)
            print(
                "Telegram: delivered to %d/%d recipients, %d blocked"
                % (sent, len(recipients), len(blocked))
            )
            total = len(recipients)
            failed = total - sent - len(blocked)

    alert_owner(owner_alert_text(sent_at, errors, failed, total))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
