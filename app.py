#!/usr/bin/env python3
"""
nightlight-notifier
--------------------
Polls the DBD "Shrine of Secrets" API (api.nightlight.gg) and sends
notifications via shoutrrr (email, ntfy, discord, telegram, etc.) whenever
the shrine rotates / changes.

Also supports:
  - Favorite perks: get a special, separate alert when one of your favorite
    perks appears in the shrine.
  - Minimum tier alerts: get a separate alert when a perk with a usage_tier
    at or above a configured threshold (e.g. "high") appears. Note: the
    API's usage_tier reflects pick RATE, not quality (free/base-kit perks
    get picked constantly regardless of how good they are).
  - Custom rating DB: bring your own SQLite database of perk ratings (your
    own opinion of perk quality, not usage) and configure a comparison rule
    (column, comparator, threshold) entirely via env vars - no code changes.

All configuration is via environment variables (see README.md / .env.example).
"""

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import requests

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

API_URL = os.environ.get("API_URL", "https://api.nightlight.gg/v1/shrine")
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "3600"))
REQUEST_TIMEOUT_SECONDS = int(os.environ.get("REQUEST_TIMEOUT_SECONDS", "30"))

# General notifications, sent whenever the shrine changes at all.
SHOUTRRR_URLS = os.environ.get("SHOUTRRR_URLS", "").strip()
NOTIFY_ON_ANY_CHANGE = os.environ.get("NOTIFY_ON_ANY_CHANGE", "true").lower() == "true"

# Favorites: comma-separated perk names (case-insensitive, exact match on name).
FAVORITE_PERKS = [
    p.strip().lower()
    for p in os.environ.get("FAVORITE_PERKS", "").split(",")
    if p.strip()
]
# Falls back to SHOUTRRR_URLS if not set.
FAVORITE_SHOUTRRR_URLS = os.environ.get("FAVORITE_SHOUTRRR_URLS", "").strip() or SHOUTRRR_URLS

# Tier alerts: notify separately if a perk's usage_tier is >= MIN_TIER.
# Known tier values from the API: low, average, high, veryhigh
TIER_ORDER = ["low", "average", "high", "veryhigh"]
MIN_TIER = os.environ.get("MIN_TIER", "").strip().lower()  # e.g. "high" ; blank = disabled
TIER_SHOUTRRR_URLS = os.environ.get("TIER_SHOUTRRR_URLS", "").strip() or SHOUTRRR_URLS

# --- Custom rating DB (your own perk quality ratings, e.g. S/A/B/C/D or 1-10) ---
# Point this at a SQLite file (see init_db.py / README for how to build one).
# Blank = feature disabled.
RATING_DB_PATH = os.environ.get("RATING_DB_PATH", "").strip()
RATING_TABLE = os.environ.get("RATING_TABLE", "ratings").strip()
RATING_VALUE_COLUMN = os.environ.get("RATING_VALUE_COLUMN", "rating").strip()

# Which shrine perk field to match against the DB, and which DB column holds it.
# RATING_MATCH_FIELD: "name" or "id" (the perk's field from the API response)
RATING_MATCH_FIELD = os.environ.get("RATING_MATCH_FIELD", "name").strip().lower()
RATING_MATCH_COLUMN = os.environ.get("RATING_MATCH_COLUMN", "perk_name").strip()

# Comparator + threshold, e.g. RATING_COMPARATOR=">=" RATING_THRESHOLD="A"
RATING_COMPARATOR = os.environ.get("RATING_COMPARATOR", ">=").strip()
RATING_THRESHOLD = os.environ.get("RATING_THRESHOLD", "").strip()

# How to interpret the rating value when comparing:
#   "ordinal" - a rank in RATING_ORDER (e.g. letter grades), lowest first
#   "numeric" - parsed as a float
#   "text"    - compared as a lowercased string (only == and != make sense)
RATING_VALUE_MODE = os.environ.get("RATING_VALUE_MODE", "ordinal").strip().lower()
RATING_ORDER = [
    x.strip().lower()
    for x in os.environ.get("RATING_ORDER", "F,D,C,B,A,S").split(",")
    if x.strip()
]

RATING_SHOUTRRR_URLS = os.environ.get("RATING_SHOUTRRR_URLS", "").strip() or SHOUTRRR_URLS

_VALID_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Whether to send a notification the very first time the app runs (i.e. when
# there is no prior state to compare against). Default off, to avoid noise
# on first deploy - the baseline is just captured silently.
NOTIFY_ON_FIRST_RUN = os.environ.get("NOTIFY_ON_FIRST_RUN", "false").lower() == "true"

# --- Test / debug mode ---
# RUN_ONCE: run a single check then exit, instead of looping forever. Handy
#   for `docker compose run --rm` test invocations.
# FORCE_NOTIFY: treat the current shrine as "changed" even if it's identical
#   to the saved state, so you can test the whole pipeline (general +
#   favorites + tier + rating alerts) against whatever's live right now,
#   without waiting for an actual weekly rotation. Does NOT overwrite the
#   saved state, so it won't cause a missed/duplicate detection later.
RUN_ONCE = os.environ.get("RUN_ONCE", "false").lower() == "true"
FORCE_NOTIFY = os.environ.get("FORCE_NOTIFY", "false").lower() == "true"

# Send a nicely formatted HTML version to smtp:// (email) destinations
# specifically, while other destinations (ntfy, discord, etc.) still get
# plain text. Default on - it's a no-op for non-email destinations.
EMAIL_HTML = os.environ.get("EMAIL_HTML", "true").lower() == "true"

TIER_COLORS = {"low": "#8a8a8a", "average": "#4a90d9", "high": "#e08a2c", "veryhigh": "#c0392b"}
RATING_COLORS_FALLBACK = "#6b6bd6"  # used for custom rating badges, which have arbitrary values

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("nightlight-notifier")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def tier_rank(tier: str) -> int:
    """Return a numeric rank for a usage_tier string. Unknown tiers rank -1."""
    tier = (tier or "").strip().lower()
    try:
        return TIER_ORDER.index(tier)
    except ValueError:
        return -1


def fetch_shrine() -> dict:
    resp = requests.get(API_URL, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"API returned non-success status: {payload}")
    return payload["data"]


def load_state() -> dict | None:
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Could not read state file (%s), treating as no prior state.", e)
        return None


def save_state(data: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp_path = STATE_FILE + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp_path, STATE_FILE)


def perk_signature(data: dict) -> list:
    """A stable, sortable signature of the current shrine's perks, used to
    detect whether anything actually changed."""
    return sorted(p["id"] for p in data.get("perks", []))


def format_perk_line(p: dict) -> str:
    return f"- {p['name']} ({p['character']}) — tier: {p['usage_tier']}"


def format_general_message(data: dict) -> str:
    lines = [
        f"Shrine of Secrets rotated (week {data.get('week')})",
        f"Valid: {data.get('start')} → {data.get('end')}",
        "",
    ]
    lines += [format_perk_line(p) for p in data.get("perks", [])]
    return "\n".join(lines)


def format_favorites_message(data: dict, matched: list) -> str:
    lines = ["⭐ One of your favorite perks is in the shrine!", ""]
    lines += [format_perk_line(p) for p in matched]
    lines += ["", f"(Shrine week {data.get('week')}, valid until {data.get('end')})"]
    return "\n".join(lines)


def format_tier_message(data: dict, matched: list) -> str:
    lines = [f"🔥 High-tier perk(s) in the shrine (>= {MIN_TIER})!", ""]
    lines += [format_perk_line(p) for p in matched]
    lines += ["", f"(Shrine week {data.get('week')}, valid until {data.get('end')})"]
    return "\n".join(lines)


# --- HTML variants (used for smtp:// destinations when EMAIL_HTML=true) ---

def _html_escape(s) -> str:
    return (
        str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _html_shell(heading: str, subheading: str, perk_rows: str, footer: str) -> str:
    return f"""\
<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#1a1a1e;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a1a1e;padding:24px 0;">
    <tr><td align="center">
      <table role="presentation" width="560" cellpadding="0" cellspacing="0"
             style="background:#242429;border-radius:10px;overflow:hidden;">
        <tr><td style="background:#8b0000;padding:20px 24px;">
          <div style="color:#fff;font-size:20px;font-weight:700;">{_html_escape(heading)}</div>
          <div style="color:#f2c6c6;font-size:13px;margin-top:4px;">{_html_escape(subheading)}</div>
        </td></tr>
        <tr><td style="padding:8px 24px 4px 24px;">
          {perk_rows}
        </td></tr>
        <tr><td style="padding:16px 24px 22px 24px;">
          <div style="color:#8a8a92;font-size:12px;border-top:1px solid #35353c;padding-top:14px;">
            {_html_escape(footer)}
          </div>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def _html_perk_row(p: dict, badge_text: str, badge_color: str) -> str:
    return f"""\
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="margin:8px 0;background:#2c2c33;border-radius:8px;">
        <tr>
          <td style="padding:12px 14px;">
            <div style="color:#fff;font-size:15px;font-weight:600;">{_html_escape(p['name'])}</div>
            <div style="color:#a0a0a8;font-size:13px;margin-top:2px;">{_html_escape(p['character'])}</div>
          </td>
          <td align="right" style="padding:12px 14px;white-space:nowrap;">
            <span style="display:inline-block;background:{badge_color};color:#fff;font-size:12px;
                         font-weight:700;padding:4px 10px;border-radius:12px;text-transform:uppercase;
                         letter-spacing:.03em;">{_html_escape(badge_text)}</span>
          </td>
        </tr>
      </table>"""


def format_general_message_html(data: dict) -> str:
    rows = "\n".join(
        _html_perk_row(p, p.get("usage_tier", "?"), TIER_COLORS.get(p.get("usage_tier"), "#555"))
        for p in data.get("perks", [])
    )
    return _html_shell(
        heading=f"Shrine of Secrets — Week {data.get('week')}",
        subheading="The shrine just rotated",
        perk_rows=rows,
        footer=f"Valid {data.get('start')} → {data.get('end')}",
    )


def format_favorites_message_html(data: dict, matched: list) -> str:
    rows = "\n".join(
        _html_perk_row(p, p.get("usage_tier", "?"), TIER_COLORS.get(p.get("usage_tier"), "#555"))
        for p in matched
    )
    return _html_shell(
        heading="⭐ Favorite perk in the shrine!",
        subheading=f"Week {data.get('week')}",
        perk_rows=rows,
        footer=f"Valid until {data.get('end')}",
    )


def format_tier_message_html(data: dict, matched: list) -> str:
    rows = "\n".join(
        _html_perk_row(p, p.get("usage_tier", "?"), TIER_COLORS.get(p.get("usage_tier"), "#555"))
        for p in matched
    )
    return _html_shell(
        heading=f"🔥 High-tier perk(s) in the shrine",
        subheading=f"Week {data.get('week')} — usage tier ≥ {MIN_TIER}",
        perk_rows=rows,
        footer=f"Valid until {data.get('end')}",
    )


def format_rating_message_html(data: dict, matched: list) -> str:
    rows = "\n".join(
        _html_perk_row(p, str(rating), RATING_COLORS_FALLBACK) for p, rating in matched
    )
    return _html_shell(
        heading="⭐ Shrine perk matching your rating rule",
        subheading=f"Week {data.get('week')} — rating {RATING_COMPARATOR} {RATING_THRESHOLD}",
        perk_rows=rows,
        footer=f"Valid until {data.get('end')}",
    )


def _validate_identifier(name: str, what: str) -> str:
    """Guard against garbage/unsafe table or column names before interpolating
    them into SQL (these come from your own env config, not the API, but
    it's cheap insurance against typos and injection alike)."""
    if not _VALID_IDENTIFIER.match(name):
        raise ValueError(f"Invalid {what}: {name!r} (must be a plain identifier)")
    return name


def get_rating(perk: dict) -> str | None:
    """Look up a perk's rating value from the configured SQLite DB.
    Returns None if the DB is disabled, the file is missing, or there's no
    matching row."""
    if not RATING_DB_PATH:
        return None
    if not os.path.exists(RATING_DB_PATH):
        log.warning("RATING_DB_PATH=%s does not exist; skipping rating lookup.", RATING_DB_PATH)
        return None

    match_value = perk["id"] if RATING_MATCH_FIELD == "id" else str(perk["name"]).strip()

    try:
        table = _validate_identifier(RATING_TABLE, "RATING_TABLE")
        value_col = _validate_identifier(RATING_VALUE_COLUMN, "RATING_VALUE_COLUMN")
        match_col = _validate_identifier(RATING_MATCH_COLUMN, "RATING_MATCH_COLUMN")
    except ValueError as e:
        log.error("%s", e)
        return None

    # Open read-only so a concurrently-edited/rebuilt db file can't get corrupted.
    # immutable=1 tells SQLite not to bother with locking/journal checks -
    # required when the db file lives on a read-only bind mount (as it does
    # in docker-compose.yml here), otherwise SQLite tries to create a lock
    # file next to it and fails with "disk I/O error".
    uri = f"file:{RATING_DB_PATH}?mode=ro&immutable=1"
    try:
        with sqlite3.connect(uri, uri=True, timeout=5) as conn:
            if RATING_MATCH_FIELD == "name":
                query = f"SELECT {value_col} FROM {table} WHERE LOWER({match_col}) = LOWER(?) LIMIT 1"
            else:
                query = f"SELECT {value_col} FROM {table} WHERE {match_col} = ? LIMIT 1"
            row = conn.execute(query, (match_value,)).fetchone()
            return str(row[0]).strip() if row and row[0] is not None else None
    except sqlite3.Error as e:
        log.error("Rating DB query failed: %s", e)
        return None


def compare_rating(value: str, comparator: str, threshold: str) -> bool:
    """Evaluate value <comparator> threshold according to RATING_VALUE_MODE."""
    if value is None or not threshold:
        return False

    if RATING_VALUE_MODE == "numeric":
        try:
            v, t = float(value), float(threshold)
        except ValueError:
            log.warning("Rating value %r or threshold %r is not numeric; skipping.", value, threshold)
            return False
    elif RATING_VALUE_MODE == "ordinal":
        vl, tl = value.strip().lower(), threshold.strip().lower()
        if vl not in RATING_ORDER or tl not in RATING_ORDER:
            log.warning(
                "Rating value %r or threshold %r not in RATING_ORDER=%s; skipping.",
                value, threshold, RATING_ORDER,
            )
            return False
        v, t = RATING_ORDER.index(vl), RATING_ORDER.index(tl)
    else:  # "text"
        v, t = value.strip().lower(), threshold.strip().lower()

    ops = {
        ">=": lambda a, b: a >= b,
        ">": lambda a, b: a > b,
        "<=": lambda a, b: a <= b,
        "<": lambda a, b: a < b,
        "==": lambda a, b: a == b,
        "!=": lambda a, b: a != b,
    }
    op = ops.get(comparator)
    if op is None:
        log.warning("Unknown RATING_COMPARATOR=%r (use one of %s); skipping.", comparator, list(ops))
        return False
    return op(v, t)


def format_rating_message(data: dict, matched: list) -> str:
    lines = [f"⭐ Shrine perk(s) matching your rating rule ({RATING_COMPARATOR} {RATING_THRESHOLD})!", ""]
    for p, rating in matched:
        lines.append(f"- {p['name']} ({p['character']}) — rating: {rating}")
    lines += ["", f"(Shrine week {data.get('week')}, valid until {data.get('end')})"]
    return "\n".join(lines)


def split_shoutrrr_urls(raw: str) -> list:
    """Split a comma-separated list of shoutrrr service URLs into individual
    URLs. Only splits on a comma that's immediately followed by a new
    scheme (e.g. "smtp://"), so commas *inside* a URL - like
    toAddresses=a@x.com,b@x.com - are left alone."""
    if not raw:
        return []
    parts = re.split(r",(?=[A-Za-z][A-Za-z0-9+.-]*://)", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def _ensure_usehtml_param(url: str) -> str:
    """Add ?usehtml=yes (or &usehtml=yes) to an smtp:// URL if not already
    specified, so shoutrrr renders the message as HTML instead of plain text."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if not any(k.lower() == "usehtml" for k, _ in query):
        query.append(("usehtml", "yes"))
    new_query = urllib.parse.urlencode(query)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def send_notification(urls: str, title: str, message: str, html_message: str = None) -> None:
    url_list = split_shoutrrr_urls(urls)
    if not url_list:
        log.warning("No shoutrrr URL(s) configured for this notification; skipping send. Message was:\n%s", message)
        return

    html_urls, plain_urls = [], []
    if EMAIL_HTML and html_message:
        for u in url_list:
            scheme = u.split("://", 1)[0].lower()
            if scheme in ("smtp", "smtps"):
                html_urls.append(_ensure_usehtml_param(u))
            else:
                plain_urls.append(u)
    else:
        plain_urls = url_list

    def _run(dest_urls, body):
        if not dest_urls:
            return
        try:
            cmd = ["shoutrrr", "send"]
            for u in dest_urls:
                cmd += ["--url", u]
            cmd += ["--title", title, "--message", body]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                log.error("shoutrrr send failed (exit %s): %s", result.returncode, result.stderr.strip())
            else:
                log.info("Notification sent to %d destination(s): %s", len(dest_urls), title)
        except FileNotFoundError:
            log.error("shoutrrr binary not found on PATH. Is it installed in the image?")
        except subprocess.TimeoutExpired:
            log.error("shoutrrr send timed out.")

    _run(plain_urls, message)
    _run(html_urls, html_message)


# --------------------------------------------------------------------------
# Core check
# --------------------------------------------------------------------------

def run_check() -> None:
    try:
        data = fetch_shrine()
    except Exception as e:
        log.error("Failed to fetch shrine data: %s", e)
        return

    perks = data.get("perks", [])
    new_sig = perk_signature(data)

    prev_state = load_state()
    prev_sig = prev_state.get("signature") if prev_state else None
    is_first_run = prev_state is None

    changed = new_sig != prev_sig

    if FORCE_NOTIFY and not changed:
        log.info("FORCE_NOTIFY=true: treating current shrine as changed for testing purposes.")

    if changed or FORCE_NOTIFY:
        if changed:
            log.info(
                "Shrine change detected (week %s). Previous signature: %s New: %s",
                data.get("week"), prev_sig, new_sig,
            )

        should_notify = NOTIFY_ON_ANY_CHANGE and (not is_first_run or NOTIFY_ON_FIRST_RUN)
        if should_notify:
            send_notification(
                SHOUTRRR_URLS,
                title=f"Shrine of Secrets — Week {data.get('week')}",
                message=format_general_message(data),
                html_message=format_general_message_html(data),
            )
        elif is_first_run:
            log.info("First run: capturing baseline state without sending a notification.")

        # Favorites check
        if FAVORITE_PERKS and (not is_first_run or NOTIFY_ON_FIRST_RUN):
            matched = [p for p in perks if p["name"].strip().lower() in FAVORITE_PERKS]
            if matched:
                send_notification(
                    FAVORITE_SHOUTRRR_URLS,
                    title="⭐ Favorite perk in the shrine!",
                    message=format_favorites_message(data, matched),
                    html_message=format_favorites_message_html(data, matched),
                )

        # Tier check
        if MIN_TIER and (not is_first_run or NOTIFY_ON_FIRST_RUN):
            threshold = tier_rank(MIN_TIER)
            if threshold >= 0:
                matched = [p for p in perks if tier_rank(p.get("usage_tier")) >= threshold]
                if matched:
                    send_notification(
                        TIER_SHOUTRRR_URLS,
                        title=f"🔥 Shrine has a {MIN_TIER}+ tier perk!",
                        message=format_tier_message(data, matched),
                        html_message=format_tier_message_html(data, matched),
                    )
            else:
                log.warning("MIN_TIER=%r is not a recognized tier (%s); skipping tier check.", MIN_TIER, TIER_ORDER)

        # Custom rating DB check
        if RATING_DB_PATH and RATING_THRESHOLD and (not is_first_run or NOTIFY_ON_FIRST_RUN):
            matched = []
            for p in perks:
                rating = get_rating(p)
                if rating is not None and compare_rating(rating, RATING_COMPARATOR, RATING_THRESHOLD):
                    matched.append((p, rating))
            if matched:
                send_notification(
                    RATING_SHOUTRRR_URLS,
                    title=f"⭐ Shrine perk rated {RATING_COMPARATOR} {RATING_THRESHOLD}!",
                    message=format_rating_message(data, matched),
                    html_message=format_rating_message_html(data, matched),
                )

        save_state({
            "signature": new_sig,
            "week": data.get("week"),
            "start": data.get("start"),
            "end": data.get("end"),
            "perks": perks,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })
    else:
        log.info("No change (week %s, %d perks). Next check in %ss.", data.get("week"), len(perks), POLL_INTERVAL_SECONDS)


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

def main() -> None:
    log.info("nightlight-notifier starting up.")
    log.info("API URL: %s", API_URL)
    log.info("Poll interval: %ss", POLL_INTERVAL_SECONDS)
    log.info("General notifications configured: %s", bool(SHOUTRRR_URLS))
    log.info("Favorite perks: %s", FAVORITE_PERKS or "(none)")
    log.info("Min tier alert: %s", MIN_TIER or "(disabled)")
    if RATING_DB_PATH:
        log.info(
            "Rating DB: %s (table=%s, match_field=%s, rule: %s %s %s, mode=%s)",
            RATING_DB_PATH, RATING_TABLE, RATING_MATCH_FIELD,
            RATING_VALUE_COLUMN, RATING_COMPARATOR, RATING_THRESHOLD, RATING_VALUE_MODE,
        )
    else:
        log.info("Rating DB: (disabled)")
    if RUN_ONCE or FORCE_NOTIFY:
        log.info("Test mode: RUN_ONCE=%s FORCE_NOTIFY=%s", RUN_ONCE, FORCE_NOTIFY)

    if not SHOUTRRR_URLS and not FAVORITE_SHOUTRRR_URLS and not TIER_SHOUTRRR_URLS:
        log.warning("No SHOUTRRR_URLS configured anywhere — notifications will only be logged, not sent.")

    while True:
        run_check()
        if RUN_ONCE:
            log.info("RUN_ONCE=true: exiting after a single check.")
            break
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
