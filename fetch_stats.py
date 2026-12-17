#!/usr/bin/env python3
"""
fetch_stats.py: build a public, aggregated stats.json for DTEIJ from the OJS 3.4 REST API.

Design rules
  * The OJS API token is read from an environment variable and is never written,
    printed or logged. The script refuses to write output that contains it.
  * Output is built from a whitelist of aggregate fields only. Editor IDs,
    user records, e-mail addresses and per-reader data are never copied.
  * Only complete calendar months are reported, because OJS compiles usage
    logs once a day and the most recent days are always incomplete.

Endpoints used (all checked against the OJS 3.4 API spec, pkp/ojs stable-3_4_0,
docs/dev/swagger-source.json, and the pkp-lib 3.4 handler source):
  GET /submissions                              contextId discovery; submission dates
  GET /submissions/{id}/decisions               decision dates (for medians)
  GET /stats/publications/timeline              abstract views by month
  GET /stats/publications/timeline?type=files   file downloads by month
  GET /stats/contexts/{contextId}/timeline      journal homepage views by month
  GET /stats/publications                       most-read articles
  GET /stats/issues                             issue views (TOC + issue galleys)
  GET /stats/editorial                          received, acceptance rate, OJS 80th-percentile days
  GET /stats/publications/countries             country-level views (needs geo stats enabled)

Standard library only (Python 3.9+). Optional: `pip install jsonschema` to
validate the output against stats.schema.json.

Configuration (environment variables; see SETUP.md):
  OJS_BASE_URL         required  e.g. https://openjournals.ljmu.ac.uk/DesignTechnologyEducation
  OJS_API_TOKEN        required  API key of the stats service account (Journal Manager role)
  OJS_CONTEXT_ID       optional  journal (context) ID; discovered automatically if blank
  STATS_OUT            optional  output path (default: stats.json)
  SNIPPET_OUT          optional  also write a script-free HTML snippet for pasting into OJS
  TOP_N                optional  rows in most-read lists (default 10)
  LAG_DAYS             optional  days allowed for OJS log processing (default 2)
  STATS_SINCE          optional  start date for "since" totals (default 2023-01-01, move to LJMU OJS)
  EDITORIAL_PERIOD     optional  previous-year (default) or rolling-12
  COMPUTE_MEDIANS      optional  1 (default) to compute medians from decision dates; 0 to skip
  MIN_COUNTRY_VIEWS    optional  countries below this are folded into "Other" (default 5)
  TOP_COUNTRIES        optional  countries listed individually (default 10)
  OJS_TOKEN_IN_QUERY   optional  1 = send token as ?apiToken= (deprecated in 3.4; last resort only)
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

SCHEMA_VERSION = "1.0"
USER_AGENT = "DTEIJ-journal-stats/1.0 (+https://openjournals.ljmu.ac.uk/DesignTechnologyEducation)"

# OJS decision constants (pkp-lib classes/decision/Decision.php, OJS 3.4)
ACCEPT, EXTERNAL_REVIEW, PENDING_REVISIONS, RESUBMIT, DECLINE = 2, 3, 4, 5, 6
SEND_TO_PRODUCTION, INITIAL_DECLINE, SKIP_EXTERNAL_REVIEW = 7, 8, 17
# Same set OJS uses for "accepted" (PKPStatsEditorialService::getAcceptedDecisions)
ACCEPT_DECISIONS = {ACCEPT, SEND_TO_PRODUCTION, SKIP_EXTERNAL_REVIEW}
# Author-facing first decisions. Deliberately excludes "send to review" (3) and
# editor recommendations (9-13), which OJS's own "days to first decision" counts.
FIRST_DECISIONS = {ACCEPT, PENDING_REVISIONS, RESUBMIT, DECLINE, SEND_TO_PRODUCTION,
                   INITIAL_DECLINE, SKIP_EXTERNAL_REVIEW}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class ConfigError(RuntimeError):
    pass


class ApiError(RuntimeError):
    def __init__(self, status: int, path: str, message: str):
        super().__init__(f"HTTP {status} on {path}: {message}")
        self.status = status
        self.path = path


# --------------------------------------------------------------------------- utils

class _TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(value) -> str:
    """OJS returns titles as {locale: html}. Return clean plain text."""
    if isinstance(value, dict):
        for key in ("en", "en_GB", "en_US"):
            if value.get(key):
                value = value[key]
                break
        else:
            value = next((v for v in value.values() if v), "")
    p = _TextOnly()
    p.feed(str(value or ""))
    return re.sub(r"\s+", " ", html.unescape("".join(p.parts))).strip()


def month_start(d: dt.date) -> dt.date:
    return d.replace(day=1)


def add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + (d.month - 1) + n, 12)
    return dt.date(y, m + 1, 1)


def month_end(d: dt.date) -> dt.date:
    return add_months(month_start(d), 1) - dt.timedelta(days=1)


def last_complete_month(today: dt.date, lag_days: int) -> dt.date:
    """First day of the latest month whose usage logs OJS has fully processed."""
    safe_day = today - dt.timedelta(days=lag_days)   # latest day assumed fully processed
    return add_months(month_start(safe_day + dt.timedelta(days=1)), -1)


def iso(d: dt.date) -> str:
    return d.strftime("%Y-%m-%d")


def ym(d: dt.date) -> str:
    return d.strftime("%Y-%m")


def parse_ojs_date(value) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


# ----------------------------------------------------------------------------- API

class OJS:
    def __init__(self, base_url: str, token: str, token_in_query: bool = False):
        self.base = base_url.rstrip("/") + "/api/v1"
        self._token = token
        self._token_in_query = token_in_query
        self.calls = 0

    def get(self, path: str, params: dict | None = None, retries: int = 3):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if self._token_in_query:
            params["apiToken"] = self._token
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if not self._token_in_query:
            headers["Authorization"] = "Bearer " + self._token
        last_err = None
        for attempt in range(1, retries + 1):
            self.calls += 1
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:300]
                msg = body
                try:
                    msg = json.loads(body).get("errorMessage") or json.loads(body).get("error") or body
                except Exception:
                    pass
                if e.code in (401, 403):
                    raise ApiError(e.code, path, f"{str(msg).rstrip('.')}. Check that api_key_secret is set in "
                                   "config.inc.php, the API key is enabled on the account, the account "
                                   "has the Journal Manager role, and Apache passes the Authorization "
                                   "header (pkp-lib issue 9320).") from None
                if e.code < 500:
                    raise ApiError(e.code, path, msg) from None
                last_err = ApiError(e.code, path, msg)
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = ApiError(0, path, f"network error: {getattr(e, 'reason', e)}")
            time.sleep(2 ** attempt)
        raise last_err


# ----------------------------------------------------------------------- collectors

def timeline(api: OJS, path: str, start: dt.date, end: dt.date, **extra) -> dict[str, int]:
    rows = api.get(path, {"timelineInterval": "month", "dateStart": iso(start),
                          "dateEnd": iso(end), **extra})
    return {r["date"][:7]: int(r.get("value") or 0) for r in rows}


def discover_context_id(api: OJS) -> int:
    data = api.get("/submissions", {"count": 1})
    items = data.get("items") or []
    if not items or "contextId" not in items[0]:
        raise ConfigError("Could not discover the journal context ID; set OJS_CONTEXT_ID.")
    return int(items[0]["contextId"])


def collect_usage(api: OJS, context_id: int, first: dt.date, last: dt.date, since: dt.date):
    prev_first = add_months(first, -12)
    end = month_end(last)
    abstracts = timeline(api, "/stats/publications/timeline", prev_first, end)
    downloads = timeline(api, "/stats/publications/timeline", prev_first, end, type="files")
    try:
        homepage = timeline(api, f"/stats/contexts/{context_id}/timeline", prev_first, end)
    except ApiError as e:
        print(f"  homepage timeline unavailable ({e}); continuing", file=sys.stderr)
        homepage = {}

    def months(a: dt.date, n: int = 12):
        return [ym(add_months(a, i)) for i in range(n)]

    cur, prev = months(first), months(prev_first)
    monthly = [{"month": m,
                "abstract_views": abstracts.get(m, 0),
                "downloads": downloads.get(m, 0),
                "homepage_views": homepage.get(m, 0) if homepage else None} for m in cur]

    def tot(series, ms):
        return sum(series.get(m, 0) for m in ms)

    since_abs = timeline(api, "/stats/publications/timeline", since, end)
    since_dl = timeline(api, "/stats/publications/timeline", since, end, type="files")
    return {
        "monthly": monthly,
        "totals_12m": {"abstract_views": tot(abstracts, cur), "downloads": tot(downloads, cur),
                       "homepage_views": tot(homepage, cur) if homepage else None},
        "totals_prev_12m": {"abstract_views": tot(abstracts, prev), "downloads": tot(downloads, prev),
                            "homepage_views": tot(homepage, prev) if homepage else None},
        "totals_since": {"since": iso(since), "abstract_views": sum(since_abs.values()),
                         "downloads": sum(since_dl.values())},
    }


def collect_top_articles(api: OJS, start: dt.date, end: dt.date, n: int):
    data = api.get("/stats/publications", {"dateStart": iso(start), "dateEnd": iso(end),
                                           "count": n, "orderDirection": "DESC"})
    rows = []
    for it in data.get("items", []):
        pub = it.get("publication") or {}
        a, g = int(it.get("abstractViews") or 0), int(it.get("galleyViews") or 0)
        rows.append({"id": pub.get("id"), "title": plain_text(pub.get("fullTitle")),
                     "authors": plain_text(pub.get("authorsStringShort")),
                     "url": pub.get("urlPublished"), "abstract_views": a,
                     "downloads": g, "total": a + g})
    rows.sort(key=lambda r: r["total"], reverse=True)
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows[:n]


def collect_top_issues(api: OJS, start: dt.date, end: dt.date, n: int):
    data = api.get("/stats/issues", {"dateStart": iso(start), "dateEnd": iso(end),
                                     "count": n, "orderDirection": "DESC"})
    rows = []
    for it in data.get("items", []):
        iss = it.get("issue") or {}
        toc, gal = int(it.get("tocViews") or 0), int(it.get("issueGalleyViews") or 0)
        label = re.sub(r"^(.*?\(\d{4}\))\s*:.*$", r"\1", plain_text(iss.get("identification")))
        rows.append({"id": iss.get("id"), "label": label,
                     "url": iss.get("publishedUrl"), "toc_views": toc,
                     "galley_downloads": gal, "total": toc + gal})
    rows.sort(key=lambda r: r["total"], reverse=True)
    return rows[:n]


def editorial_stats(api: OJS, start: dt.date, end: dt.date) -> dict:
    rows = api.get("/stats/editorial", {"dateStart": iso(start), "dateEnd": iso(end)})
    return {r["key"]: r.get("value") for r in rows}


def collect_medians(api: OJS, start: dt.date, end: dt.date) -> dict:
    """Median days from submission to (a) first author-facing decision and
    (b) acceptance, for submissions received in [start, end] that have
    reached that decision. OJS exposes only an 80th percentile, so the
    medians are computed here from decision dates."""
    subs, offset = [], 0
    while True:
        page = api.get("/submissions", {"count": 100, "offset": offset,
                                        "orderBy": "dateSubmitted", "orderDirection": "DESC"})
        items = page.get("items", [])
        stop = False
        for s in items:
            d = parse_ojs_date(s.get("dateSubmitted"))
            if d is None:
                continue
            if d < start:
                stop = True
                continue
            if d <= end:
                subs.append((int(s["id"]), d))
        offset += len(items)
        if stop or not items or offset >= int(page.get("itemsMax") or 0):
            break

    first_days, accept_days = [], []
    for sid, submitted in subs:
        decisions = api.get(f"/submissions/{sid}/decisions") or []
        dated = sorted(((parse_ojs_date(x.get("dateDecided")), int(x.get("decision") or 0))
                        for x in decisions if x.get("dateDecided")), key=lambda t: t[0])
        first = next((d for d, code in dated if code in FIRST_DECISIONS), None)
        acc = next((d for d, code in dated if code in ACCEPT_DECISIONS), None)
        if first:
            first_days.append((first - submitted).days)
        if acc:
            accept_days.append((acc - submitted).days)
        time.sleep(0.2)  # be gentle with the shared LJMU server

    med = lambda xs: round(statistics.median(xs)) if xs else None
    return {"submissions_in_window": len(subs),
            "median_days_first_decision": med(first_days), "n_first_decision": len(first_days),
            "median_days_to_acceptance": med(accept_days), "n_acceptance": len(accept_days)}


def collect_editorial(api: OJS, last: dt.date, period: str, compute_medians: bool, publish: bool = True):
    if period == "rolling-12":
        start, end = add_months(last, -11), month_end(last)
        label = f"Submissions received {start:%b %Y} to {end:%b %Y}"
    else:
        year = last.year - 1 if last.month < 12 else last.year
        start, end = dt.date(year, 1, 1), dt.date(year, 12, 31)
        label = f"Submissions received in {year}"
    if not publish:  # held back: publish no editorial figures at all
        return {"published": False,
                "window": {"start": iso(start), "end": iso(end), "label": label, "basis": "submission date"},
                "submissions_received": None, "acceptance_rate": None}
    s = editorial_stats(api, start, end)
    r12 = editorial_stats(api, add_months(last, -11), month_end(last))
    out = {
        "published": True,
        "window": {"start": iso(start), "end": iso(end), "label": label, "basis": "submission date"},
        "submissions_received": s.get("submissionsReceived"),
        "submissions_received_last_12m": r12.get("submissionsReceived"),
        "accepted": s.get("submissionsAccepted"),
        "declined": s.get("submissionsDeclined"),
        "desk_rejected": s.get("submissionsDeclinedDeskReject"),
        "acceptance_rate": s.get("acceptanceRate"),
        "ojs_p80_days_first_decision": s.get("daysToDecision"),
        "ojs_p80_days_to_acceptance": s.get("daysToAccept"),
        "median_days_first_decision": None, "n_first_decision": None,
        "median_days_to_acceptance": None, "n_acceptance": None,
    }
    if compute_medians:
        m = collect_medians(api, start, end)
        out.update({k: m[k] for k in ("median_days_first_decision", "n_first_decision",
                                      "median_days_to_acceptance", "n_acceptance")})
    return out


def collect_readership(api: OJS, start: dt.date, end: dt.date, top: int, min_views: int):
    items, offset = [], 0
    try:
        while True:  # page through every country so totals and counts are complete
            data = api.get("/stats/publications/countries", {"dateStart": iso(start), "dateEnd": iso(end),
                                                             "count": 100, "offset": offset,
                                                             "orderDirection": "DESC"})
            page = data.get("items", [])
            items += [(plain_text(i.get("country")) or "Unknown", int(i.get("total") or 0)) for i in page]
            offset += len(page)
            if not page or offset >= int(data.get("itemsMax") or 0):
                break
    except ApiError as e:
        return {"available": False, "reason": str(e).split(":")[0], "countries": [],
                "other_views": 0, "total_views": 0, "country_count": 0,
                "suppressed_below": min_views}
    items.sort(key=lambda t: t[1], reverse=True)
    total = sum(v for _, v in items)
    shown = [(c, v) for c, v in items if v >= min_views and c != "Unknown"][:top]
    other = total - sum(v for _, v in shown)
    return {"available": bool(items), "countries": [{"country": c, "views": v} for c, v in shown],
            "other_views": other, "total_views": total,
            "country_count": len([c for c, v in items if c != "Unknown" and v > 0]),
            "suppressed_below": min_views,
            **({} if items else {"reason": "no geographic data returned"})}


# ------------------------------------------------------------------------- snippet

def render_snippet(s: dict) -> str:
    """Script-free, inline-styled HTML for pasting into an OJS Static Page.
    Mirrors the house style of the existing Journal Metrics page."""
    e = lambda x: html.escape(str(x if x is not None else "–"))
    fmt = lambda n: "–" if n is None else f"{n:,}"
    pct = lambda r: "–" if r is None else f"{round(r * 100)}%"
    navy, teal, muted, line = "#0a303f", "#1b7f86", "#5b6770", "#dde3e7"
    h2 = (f'style="font-size:1.45rem;font-weight:900;color:{navy};margin:2rem 0 .7rem;'
          f'padding-bottom:.35rem;border-bottom:3px solid {navy};line-height:1.3;"')
    th = f'style="text-align:left;padding:6px 8px;border-bottom:2px solid {line};color:{navy};"'
    thr = f'style="text-align:right;padding:6px 8px;border-bottom:2px solid {line};color:{navy};"'
    td = f'style="padding:6px 8px;border-bottom:1px solid {line};vertical-align:top;"'
    tdr = f'style="padding:6px 8px;border-bottom:1px solid {line};text-align:right;white-space:nowrap;"'

    def card(label, value, note):
        return (f'<div style="display:inline-block;vertical-align:top;box-sizing:border-box;width:31%;'
                f'min-width:160px;margin:0 1.5% 12px 0;padding:14px;background:#fff;border:1px solid {line};'
                f'border-top:4px solid {teal};border-radius:6px;"><p style="margin:0;font-size:.78rem;'
                f'font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:{muted};">{e(label)}</p>'
                f'<p style="margin:.25rem 0 .2rem;font-size:2rem;font-weight:900;color:{navy};line-height:1.1;">'
                f'{e(value)}</p><p style="margin:0;font-size:.82rem;color:{muted};">{e(note)}</p></div>')

    u, ed, per = s["usage"], s["editorial"], s["period"]
    t = u["totals_12m"]
    out = [f'<!-- DTEIJ journal statistics: generated {e(s["generated_at"])} by fetch_stats.py. '
           f'Replace the whole page content each month. -->',
           '<div id="dteij-stats" style="line-height:1.55;">',
           (f'<p style="font-size:1rem;margin:0 0 .6rem;"><a href="{e(s["page_url"])}" style="color:#006798;'
            f'font-weight:700;">Open the interactive version of this page</a> (updated daily, with charts).</p>'
            if s.get("page_url") else ''),
           f'<p style="margin:0 0 .6rem;">Submission volumes, decision times and acceptance rates are on the '
           f'<a style="color:#006798;" href="{e(s["journal"]["url"])}/submission-statistics">Submission Statistics</a> page. '
           f'Citation indicators (Scopus, SCImago and OpenAlex) are on the '
           f'<a style="color:#006798;" href="{e(s["journal"]["url"])}/metrics">Journal Metrics</a> page.</p>',
           f'<p style="font-size:.9rem;color:{muted};">Figures for the 12 complete months '
           f'{e(per["window_label"])}. Last updated {e(s["generated_at"][:10])}.</p>',
           f'<h2 {h2}>Readership</h2><div>',
           card("Abstract views", fmt(t["abstract_views"]), "last 12 months"),
           card("Downloads", fmt(t["downloads"]), "article files, last 12 months"),
           card("Journal homepage views", fmt(t.get("homepage_views")), "last 12 months"),
           '</div>']
    mx = max([m["abstract_views"] + m["downloads"] for m in u["monthly"]] + [1])
    out.append(f'<table style="width:100%;border-collapse:collapse;font-size:.88rem;margin:.6rem 0;">'
               f'<caption style="text-align:left;font-weight:700;color:{navy};padding:0 0 .4rem;">'
               f'Monthly views and downloads</caption><thead><tr><th {th}>Month</th>'
               f'<th {thr}>Abstract views</th><th {thr}>Downloads</th><th {th}><span style="position:absolute;'
               f'left:-9999px;">Bar</span></th></tr></thead><tbody>')
    for m in u["monthly"]:
        w = round((m["abstract_views"] + m["downloads"]) / mx * 100)
        label = dt.date.fromisoformat(m["month"] + "-01").strftime("%b %Y")
        out.append(f'<tr><td {td}>{e(label)}</td><td {tdr}>{fmt(m["abstract_views"])}</td>'
                   f'<td {tdr}>{fmt(m["downloads"])}</td><td style="padding:6px 8px;border-bottom:1px solid {line};width:35%;" aria-hidden="true">'
                   f'<div style="height:10px;width:{w}%;background:{teal};border-radius:2px;"></div></td></tr>')
    out.append('</tbody></table>')

    out.append(f'<h2 {h2}>Most-read articles</h2><table style="width:100%;border-collapse:collapse;'
               f'font-size:.88rem;"><caption style="text-align:left;color:{muted};padding:0 0 .4rem;">'
               f'Last 12 months</caption><thead><tr><th {th}>#</th><th {th}>Article</th>'
               f'<th {thr}>Abstract views</th><th {thr}>Downloads</th></tr></thead><tbody>')
    for a in s["top_articles"]["last_12_months"]:
        title = f'<a href="{e(a["url"])}" style="color:#006798;">{e(a["title"])}</a>' if a.get("url") else e(a["title"])
        out.append(f'<tr><td {td}>{a["rank"]}</td><td {td}>{title}<br><span style="color:{muted};'
                   f'font-size:.82rem;">{e(a["authors"])}</span></td><td {tdr}>{fmt(a["abstract_views"])}</td>'
                   f'<td {tdr}>{fmt(a["downloads"])}</td></tr>')
    out.append('</tbody></table>')

    if ed.get("published", True):
      out.append(f'<h2 {h2}>Editorial snapshot</h2><p style="font-size:.9rem;color:{muted};">'
               f'{e(ed["window"]["label"])}.</p><div>')
      out.append(card("Submissions received", fmt(ed["submissions_received"]), ed["window"]["label"]))
      out.append(card("Acceptance rate", pct(ed["acceptance_rate"]), "of submissions with a final decision"))
      out.append(card("Median days to first decision", fmt(ed["median_days_first_decision"]),
                      f'n = {fmt(ed["n_first_decision"])} submissions'))
      out.append(card("Median days to acceptance", fmt(ed["median_days_to_acceptance"]),
                      f'n = {fmt(ed["n_acceptance"])} accepted'))
      out.append('</div>')

    rd = s["readership"]
    if rd["available"]:
        out.append(f'<h2 {h2}>Readership by country</h2><table style="width:100%;border-collapse:collapse;'
                   f'font-size:.88rem;"><thead><tr><th {th}>Country</th><th {thr}>Views</th></tr></thead><tbody>')
        for c in rd["countries"]:
            out.append(f'<tr><td {td}>{e(c["country"])}</td><td {tdr}>{fmt(c["views"])}</td></tr>')
        out.append(f'<tr><td {td}>All other countries</td><td {tdr}>{fmt(rd["other_views"])}</td></tr></tbody></table>')
        out.append(f'<p style="font-size:.85rem;color:{muted};">Country figures include some automated traffic '
                   'that OJS does not filter out, which can inflate counts for countries that host large data centres.</p>')

    out.append(f'<h2 {h2}>About these statistics</h2><p style="font-size:.9rem;">Usage figures come from the '
               'journal\'s Open Journal Systems (OJS 3.4) statistics. OJS compiles its access logs once a day, '
               'filters out known bots and removes repeat clicks within 30 seconds, following the COUNTER '
               'Release 5 Code of Practice. OJS\'s list of known bots does not catch all automated traffic, such '
               'as some AI and search crawlers, so the figures include some non-human access and large '
               'month-to-month changes should be read with caution. Only complete months are shown. '
               + ('Editorial figures cover submissions received in the stated period; the acceptance rate counts '
                  'only submissions that have received a final decision. ' if ed.get("published", True) else '')
               + 'Country figures are aggregated from IP-based location and no individual '
               'reader data are published.</p></div>')
    return "\n".join(out)


# ---------------------------------------------------------------------------- main

def build(api: OJS, cfg: dict, today: dt.date) -> dict:
    last = last_complete_month(today, cfg["lag_days"])
    first = add_months(last, -11)
    win_start, win_end = first, month_end(last)
    since = dt.date.fromisoformat(cfg["since"])

    context_id = cfg["context_id"] or discover_context_id(api)
    print(f"  context {context_id}; window {iso(win_start)} to {iso(win_end)}", file=sys.stderr)

    usage = collect_usage(api, context_id, first, last, since)
    top12 = collect_top_articles(api, win_start, win_end, cfg["top_n"])
    top_since = collect_top_articles(api, since, win_end, cfg["top_n"])
    issues = collect_top_issues(api, win_start, win_end, cfg["top_n"])
    editorial = collect_editorial(api, last, cfg["editorial_period"], cfg["compute_medians"],
                                  cfg["publish_editorial"])
    readership = collect_readership(api, win_start, win_end, cfg["top_countries"], cfg["min_country_views"])

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "journal": {"name": "Design and Technology Education: An International Journal",
                    "abbreviation": "DTEIJ", "url": cfg["base_url"], "platform": "OJS 3.4"},
        "period": {"window_start": iso(win_start), "window_end": iso(win_end),
                   "window_label": f"{win_start:%B %Y} to {win_end:%B %Y}",
                   "last_complete_month": ym(last), "lag_days": cfg["lag_days"]},
        **({"page_url": cfg["page_url"]} if cfg["page_url"] else {}),
        "usage": usage,
        "top_articles": {"last_12_months": top12, "since": iso(since), "since_start": top_since},
        "top_issues": {"last_12_months": issues},
        "editorial": editorial,
        "readership": readership,
        "notes": [
            "Usage counts are total (not unique) views compiled nightly by OJS, with known bots and double-clicks removed.",
            "OJS's bot list does not catch all automated traffic; usage and country figures include some.",
            "Days to first decision counts author-facing decisions (accept, revisions, decline); sending a "
            "manuscript to review is not counted as a decision.",
            "ojs_p80_* fields are OJS's own figures: the number of days within which 80% of submissions "
            "received that decision.",
        ],
    }


def assert_public_safe(text: str, token: str):
    if token and token in text:
        raise RuntimeError("Refusing to write output: it contains the API token.")
    hit = EMAIL_RE.search(text)
    if hit:
        raise RuntimeError("Refusing to write output: it contains an e-mail address.")


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def validate(doc: dict, schema_path: Path):
    try:
        import jsonschema  # type: ignore
    except ImportError:
        print("  jsonschema not installed; skipping schema validation", file=sys.stderr)
        return
    jsonschema.validate(doc, json.loads(schema_path.read_text(encoding="utf-8")))
    print("  schema validation passed", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out", default=os.environ.get("STATS_OUT", "stats.json"))
    ap.add_argument("--snippet", default=os.environ.get("SNIPPET_OUT", ""))
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    args = ap.parse_args(argv)

    base_url = os.environ.get("OJS_BASE_URL", "").strip()
    token = os.environ.get("OJS_API_TOKEN", "").strip()
    if not base_url or not token:
        print("OJS_BASE_URL and OJS_API_TOKEN must be set.", file=sys.stderr)
        return 2

    cfg = {
        "base_url": base_url.rstrip("/"),
        "context_id": env_int("OJS_CONTEXT_ID", 0),
        "top_n": env_int("TOP_N", 10),
        "lag_days": env_int("LAG_DAYS", 2),
        "since": os.environ.get("STATS_SINCE", "2023-01-01").strip() or "2023-01-01",
        "editorial_period": os.environ.get("EDITORIAL_PERIOD", "previous-year").strip() or "previous-year",
        "compute_medians": os.environ.get("COMPUTE_MEDIANS", "1").strip() != "0",
        "publish_editorial": os.environ.get("PUBLISH_EDITORIAL", "0").strip() == "1",
        "page_url": os.environ.get("PAGE_URL", "").strip(),
        "min_country_views": env_int("MIN_COUNTRY_VIEWS", 5),
        "top_countries": env_int("TOP_COUNTRIES", 10),
    }
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    api = OJS(base_url, token, os.environ.get("OJS_TOKEN_IN_QUERY", "") == "1")

    try:
        doc = build(api, cfg, today)
    except (ApiError, ConfigError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    validate(doc, Path(__file__).with_name("stats.schema.json"))
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    assert_public_safe(text, token)
    atomic_write(Path(args.out), text)
    print(f"  wrote {args.out} ({api.calls} API calls)", file=sys.stderr)

    if args.snippet:
        snip = render_snippet(doc)
        assert_public_safe(snip, token)
        atomic_write(Path(args.snippet), snip + "\n")
        print(f"  wrote {args.snippet}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
