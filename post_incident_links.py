#!/usr/bin/env python3
"""Field Incident Tracker -> Slack link poster.

Script version of the routine described in CLAUDE.md:
  1. Find tracker rows where "Slack link posted?" is unticked and "Slack Thread" is set.
  2. Post a threaded reply in that Slack thread linking back to the Notion page.
  3. Tick "Slack link posted?" only when the reply is confirmed as a threaded reply.
  4. Print a report and append it to today's row in the run-log database.

Standard library only (no pip install needed).

Environment variables:
  NOTION_TOKEN   (required) Notion internal integration secret
  SLACK_TOKEN    (required) Slack bot token (xoxb-...)
  DRY_RUN        "1" = only report what would be posted; no Slack posts, no Notion writes (log included)
  MAX_POSTS      maximum replies to post this run (0 or empty = no limit)
  LOG_TZ         time zone used for "today" in the run log (default Asia/Singapore)
  SKIP_LOG       "1" = do not write to the Notion run log
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Configuration (keep in sync with the Sources table in CLAUDE.md)
# ---------------------------------------------------------------------------

INCIDENT_DATA_SOURCE_ID = "466694f4-e045-4622-9077-a9af36db7db0"  # DB1
LOG_DATABASE_ID = "390ca9552bd880e19238f2dcad8df639"  # Log

ALLOWED_CHANNELS = {
    "C09H796EZQ8": "#r5-trials-support",
    "C0B0HV9HVHU": "#voc-r5-production",
    "C0CB37H8F2T": "#s3-trial-and-deployment-support",
    "C05SASEB10F": "#voc-rst-software",
    "C040F22GUH4": "#voc-rst-hardware",
}

PROP_POSTED = "Slack link posted?"
PROP_THREAD = "Slack Thread"
PROP_INCIDENT_ID = "Incident ID"
LOG_PROP_DATE = "Date"
LOG_PROP_TITLE = "Title"
LOG_HEADING = "lionsbot-notion-id-tag Notes"

MESSAGE_TEMPLATE = "🔖 {incident_id} logged in the Field Incident Tracker → {url}"

NOTION_VERSION = "2025-09-03"
MAX_RETRIES = 5

# ---------------------------------------------------------------------------
# HTTP helpers with 429 retry
# ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _request(method: str, url: str, headers: dict, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < MAX_RETRIES:
                wait = int(e.headers.get("Retry-After") or 2 ** attempt)
                print(f"  rate limited (429), waiting {wait}s (attempt {attempt}/{MAX_RETRIES})")
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)
                continue
            text = e.read().decode(errors="replace")
            code = "rate_limited" if e.code == 429 else f"http_{e.code}"
            try:
                code = json.loads(text).get("code") or code
            except ValueError:
                pass
            raise ApiError(code, text[:500]) from None
    raise ApiError("retries_exhausted")


def notion(method: str, path: str, body: dict | None = None) -> dict:
    return _request(
        method,
        f"https://api.notion.com/v1/{path}",
        {
            "Authorization": f"Bearer {os.environ['NOTION_TOKEN']}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
        body,
    )


def slack(method: str, params: dict, post: bool = False) -> dict:
    headers = {"Authorization": f"Bearer {os.environ['SLACK_TOKEN']}"}
    url = f"https://slack.com/api/{method}"
    for attempt in range(1, MAX_RETRIES + 1):
        if post:
            headers["Content-Type"] = "application/json; charset=utf-8"
            resp = _request("POST", url, headers, params)
        else:
            resp = _request("GET", f"{url}?{urllib.parse.urlencode(params)}", headers)
        if resp.get("ok"):
            return resp
        if resp.get("error") == "ratelimited" and attempt < MAX_RETRIES:
            time.sleep(2 ** attempt)
            continue
        raise ApiError(resp.get("error", "unknown_error"))
    raise ApiError("retries_exhausted")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

PERMALINK_RE = re.compile(r"/archives/([A-Z0-9]+)/p(\d{7,})")


def parse_permalink(link: str) -> tuple[str, str] | None:
    """Return (channel_id, thread_ts) from a Slack message permalink."""
    m = PERMALINK_RE.search(link or "")
    if not m:
        return None
    channel, digits = m.group(1), m.group(2)
    return channel, f"{digits[:-6]}.{digits[-6:]}"


def plain_text(rich: list) -> str:
    return "".join(part.get("plain_text", "") for part in rich or [])


def prop_text(prop: dict) -> str:
    """Text value of a url / rich_text / title property."""
    kind = prop.get("type")
    if kind == "url":
        return prop.get("url") or ""
    if kind in ("rich_text", "title"):
        # Prefer a link target if the text is a hyperlink.
        for part in prop.get(kind) or []:
            href = part.get("href") or (part.get("text") or {}).get("link", {}) or {}
            if isinstance(href, dict):
                href = href.get("url")
            if href and "/archives/" in href:
                return href
        return plain_text(prop.get(kind))
    return ""


def incident_label(prop: dict) -> tuple[str, int]:
    """Display ID as Notion shows it (e.g. INC-1024) and its number for sorting."""
    uid = prop.get("unique_id") or {}
    number = uid.get("number")
    if number is None:
        return "(no ID)", sys.maxsize
    prefix = uid.get("prefix")
    return (f"{prefix}-{number}" if prefix else str(number)), number


def compress_ids(labels: list[str]) -> str:
    """'INC-1, INC-2, INC-3, INC-5' -> 'INC-1–INC-3, INC-5'."""
    parsed = []
    for lab in labels:
        m = re.fullmatch(r"(.*?)(\d+)", lab)
        parsed.append((m.group(1), int(m.group(2))) if m else (lab, None))
    out, i = [], 0
    while i < len(parsed):
        pre, n = parsed[i]
        j = i
        while (
            n is not None
            and j + 1 < len(parsed)
            and parsed[j + 1][0] == pre
            and parsed[j + 1][1] == parsed[j][1] + 1
        ):
            j += 1
        out.append(labels[i] if j == i else f"{labels[i]}–{labels[j]}")
        i = j + 1
    return ", ".join(out)


# ---------------------------------------------------------------------------
# Step 1 - find work
# ---------------------------------------------------------------------------


def find_work() -> list[dict]:
    schema = notion("GET", f"data_sources/{INCIDENT_DATA_SOURCE_ID}")
    thread_type = schema["properties"][PROP_THREAD]["type"]  # url or rich_text

    body = {
        "filter": {
            "and": [
                {"property": PROP_POSTED, "checkbox": {"equals": False}},
                {"property": PROP_THREAD, thread_type: {"is_not_empty": True}},
            ]
        },
        "page_size": 100,
    }
    rows, cursor = [], None
    while True:
        if cursor:
            body["start_cursor"] = cursor
        resp = notion("POST", f"data_sources/{INCIDENT_DATA_SOURCE_ID}/query", body)
        for page in resp["results"]:
            props = page["properties"]
            label, number = incident_label(props.get(PROP_INCIDENT_ID, {}))
            rows.append(
                {
                    "page_id": page["id"],
                    "url": page["url"],
                    "label": label,
                    "number": number,
                    "thread": prop_text(props.get(PROP_THREAD, {})).strip(),
                }
            )
        if not resp.get("has_more"):
            break
        cursor = resp["next_cursor"]
    rows = [r for r in rows if r["thread"]]
    rows.sort(key=lambda r: r["number"])
    return rows


# ---------------------------------------------------------------------------
# Steps 2-3 - post and mark done
# ---------------------------------------------------------------------------


def process(row: dict, dry_run: bool, report: dict) -> bool:
    """Returns True if a reply was posted (or would be, in dry run)."""
    label = row["label"]
    parsed = parse_permalink(row["thread"])
    if not parsed:
        report["skipped"].append((label, "Slack Thread is not a Slack message permalink"))
        return False
    channel, thread_ts = parsed
    if channel not in ALLOWED_CHANNELS:
        report["skipped"].append((label, f"channel not in Sources ({channel})"))
        return False

    # Make sure the parent message exists first. Slack can post a top-level
    # message when thread_ts does not match, and the rules forbid that.
    try:
        replies = slack(
            "conversations.replies",
            {"channel": channel, "ts": thread_ts, "limit": 1, "inclusive": "true"},
        )
        msgs = replies.get("messages") or []
        if not msgs or msgs[0].get("ts") != thread_ts:
            raise ApiError("thread_not_found")
    except ApiError as e:
        report["skipped"].append((label, e.code))
        return False

    text = MESSAGE_TEMPLATE.format(incident_id=label, url=row["url"])
    if dry_run:
        print(f"  [dry run] would post in {ALLOWED_CHANNELS[channel]} thread {thread_ts}: {text}")
        report["posted"].append(label)
        return True

    try:
        resp = slack(
            "chat.postMessage",
            {"channel": channel, "thread_ts": thread_ts, "text": text, "unfurl_links": False},
            post=True,
        )
    except ApiError as e:
        report["skipped"].append((label, e.code))
        return False

    # Confirm it landed as a threaded reply: permalink must contain thread_ts.
    posted_ts = resp.get("ts", "")
    try:
        permalink = slack("chat.getPermalink", {"channel": channel, "message_ts": posted_ts})["permalink"]
    except ApiError:
        permalink = ""
    if resp.get("message", {}).get("thread_ts") != thread_ts or "thread_ts" not in permalink:
        report["strays"].append((label, f"reply not confirmed as threaded: {permalink or posted_ts}"))
        return True

    try:
        notion("PATCH", f"pages/{row['page_id']}", {"properties": {PROP_POSTED: {"checkbox": True}}})
    except ApiError as e:
        report["strays"].append((label, f"posted ({permalink}) but checkbox update failed: {e.code}"))
        return True

    print(f"  posted {label}: {permalink}")
    report["posted"].append(label)
    return True


# ---------------------------------------------------------------------------
# Steps 4-5 - report and log
# ---------------------------------------------------------------------------


def build_report_lines(report: dict, dry_run: bool, deferred: list[str]) -> list[str]:
    lines = []
    verb = "Would post (dry run)" if dry_run else "Posted and marked"
    lines.append(f"{verb}: {len(report['posted'])}")
    if report["posted"]:
        lines.append(f"  {compress_ids(report['posted'])}")

    lines.append(f"Strays to review: {len(report['strays']) or 'none'}")
    for label, reason in report["strays"]:
        lines.append(f"  {label} — {reason}")

    lines.append(f"Skipped (not posted, box left unticked): {len(report['skipped']) or 'none'}")
    by_reason: dict[str, list[str]] = {}
    for label, reason in report["skipped"]:
        by_reason.setdefault(reason, []).append(label)
    for reason, labels in by_reason.items():
        lines.append(f"  {compress_ids(labels)} — {reason}")

    if deferred:
        lines.append(
            f"Left for the next run (MAX_POSTS reached): {len(deferred)} — {compress_ids(deferred)}"
        )
    return lines


def _text_block(kind: str, text: str) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": [{"type": "text", "text": {"content": text[:2000]}}]}}


def write_log(lines: list[str], today: dt.date, dry_run: bool) -> None:
    db = notion("GET", f"databases/{LOG_DATABASE_ID}")
    ds_id = db["data_sources"][0]["id"]
    found = notion(
        "POST",
        f"data_sources/{ds_id}/query",
        {"filter": {"property": LOG_PROP_DATE, "date": {"equals": today.isoformat()}}, "page_size": 5},
    )["results"]

    header = f"Run report — {today.isoformat()}" + (" (dry run)" if dry_run else "")
    blocks = [_text_block("heading_2", LOG_HEADING), _text_block("paragraph", header)]
    for line in lines:
        kind = "bulleted_list_item"
        blocks.append(_text_block(kind, line.strip()))

    if found:
        page_id = found[0]["id"]
    else:
        page = notion(
            "POST",
            "pages",
            {
                "parent": {"type": "data_source_id", "data_source_id": ds_id},
                "properties": {
                    LOG_PROP_TITLE: {"title": [{"text": {"content": today.isoformat()}}]},
                    LOG_PROP_DATE: {"date": {"start": today.isoformat()}},
                },
            },
        )
        page_id = page["id"]
        blocks.insert(1, _text_block("callout", "Routine 1's section is missing — this row was created by lionsbot-notion-id-tag."))
    # Appending only adds blocks at the end; existing content is untouched.
    notion("PATCH", f"blocks/{page_id}/children", {"children": blocks})
    print(f"Logged report to Notion page {page_id}")


# ---------------------------------------------------------------------------


def main() -> int:
    for var in ("NOTION_TOKEN", "SLACK_TOKEN"):
        if not os.environ.get(var):
            print(f"Missing required environment variable {var}", file=sys.stderr)
            return 2

    dry_run = os.environ.get("DRY_RUN", "").strip() in ("1", "true", "yes")
    max_posts = int(os.environ.get("MAX_POSTS") or 0)
    today = dt.datetime.now(ZoneInfo(os.environ.get("LOG_TZ") or "Asia/Singapore")).date()

    print(f"Run date {today}  dry_run={dry_run}  max_posts={max_posts or 'unlimited'}")
    rows = find_work()
    report = {"posted": [], "skipped": [], "strays": []}
    deferred: list[str] = []

    if not rows:
        lines = ["nothing to post"]
    else:
        print(f"Found {len(rows)} row(s) to process")
        attempts = 0
        for row in rows:
            if max_posts and attempts >= max_posts:
                deferred.append(row["label"])
                continue
            print(f"- {row['label']}")
            if process(row, dry_run, report):
                attempts += 1
        lines = build_report_lines(report, dry_run, deferred)

    print("\n=== Report ===")
    print("\n".join(lines))

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"## Incident link poster — {today}\n\n")
            f.write("\n".join(f"- {l.strip()}" if not l.startswith("  ") else f"  - {l.strip()}" for l in lines))
            f.write("\n")

    if dry_run:
        print("Dry run: not writing to the Notion run log.")
    elif os.environ.get("SKIP_LOG", "").strip() not in ("1", "true", "yes"):
        try:
            write_log(lines, today, dry_run)
        except ApiError as e:
            print(f"Could not write run log: {e}", file=sys.stderr)
            return 1

    # Fail the workflow (GitHub emails you) when something needs a human.
    return 1 if report["strays"] else 0


if __name__ == "__main__":
    sys.exit(main())
