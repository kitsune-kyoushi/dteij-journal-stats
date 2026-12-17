#!/usr/bin/env python3
"""
fetch_submissions.py: build a public, aggregated submissions.json for DTEIJ from the OJS 3.4 REST API.

Companion to fetch_stats.py (readership). Same rules: the API token comes from the
environment and is never written out; only aggregate counts leave this script; no titles,
names, e-mail addresses, reviewer or editor data are published.

What it reports
  * Volume: manuscripts submitted per month (last 24 complete months) and per year.
  * Countries: country of the corresponding author, last 12 months, small counts grouped.
  * Outcomes and timing, for a completed cohort (default: submissions received in the
    previous calendar year): desk rejected / declined after review / accepted / still open;
    median days to first decision, to desk decision, to decision after review, to acceptance
    and to publication.
  * Current workload: manuscripts under consideration now, by stage.

Endpoints (OJS 3.4, checked against pkp/ojs stable-3_4_0 swagger and pkp-lib schemas):
  GET /submissions                                        list; dateSubmitted, status, stageId, publications summary
  GET /submissions/{id}/decisions                         decision codes and dates
  GET /submissions/{id}/publications/{publicationId}      authors (country) and primaryContactId

Extra configuration (environment), in addition to OJS_BASE_URL / OJS_API_TOKEN:
  SUBMISSIONS_OUT       output path (default submissions.json)
  SUBMISSIONS_SNIPPET   optional script-free HTML snippet for OJS
  COHORT_PERIOD         previous-year (default) or rolling-12
  VOLUME_SINCE          first year shown in annual totals (default 2024; earlier years include
                        the 2023 archive migration)
  MIN_COUNTRY_SUBMISSIONS  countries below this are grouped as "Other" (default 3)
  PAGE_URL, STATS_URL   public URLs of the interactive submissions and readership pages (for links)
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import statistics
import sys
import time
from pathlib import Path

from fetch_stats import (OJS, ApiError, ConfigError, add_months, assert_public_safe, atomic_write,
                         env_int, iso, last_complete_month, month_end, parse_ojs_date, ym)
from country_names import COUNTRY_NAMES

SCHEMA_VERSION = "1.0"

# Decision codes (pkp-lib classes/decision/Decision.php, 3.4)
ACCEPT, EXTERNAL_REVIEW, PENDING_REVISIONS, RESUBMIT, DECLINE = 2, 3, 4, 5, 6
SEND_TO_PRODUCTION, INITIAL_DECLINE, NEW_EXTERNAL_ROUND = 7, 8, 14
REVERT_DECLINE, REVERT_INITIAL_DECLINE, SKIP_EXTERNAL_REVIEW = 15, 16, 17
ACCEPTS = {ACCEPT, SEND_TO_PRODUCTION, SKIP_EXTERNAL_REVIEW}
AUTHOR_FACING = {ACCEPT, PENDING_REVISIONS, RESUBMIT, DECLINE, SEND_TO_PRODUCTION,
                 INITIAL_DECLINE, SKIP_EXTERNAL_REVIEW}
# Submission status (PKPSubmission)
STATUS_QUEUED, STATUS_PUBLISHED, STATUS_DECLINED, STATUS_SCHEDULED = 1, 3, 4, 5
STAGES = {1: "Initial assessment", 3: "Peer review", 4: "Copyediting", 5: "Production"}
DIRECT_ENTRY_DAYS = int(os.environ.get("DIRECT_ENTRY_DAYS", "7") or 7)


def median(xs):
    return round(statistics.median(xs)) if xs else None


def classify(decisions: list[tuple[dt.date, int]], status: int) -> str:
    """Final outcome from the decision history; reverts undo a decline."""
    state = "open"
    for _, code in decisions:
        if code == INITIAL_DECLINE:
            state = "desk_rejected"
        elif code == DECLINE:
            state = "declined_after_review"
        elif code in (REVERT_DECLINE, REVERT_INITIAL_DECLINE):
            state = "open"
        elif code in ACCEPTS:
            state = "accepted"
    if state == "open" and status in (STATUS_PUBLISHED, STATUS_SCHEDULED):
        state = "accepted"
    if state == "open" and status == STATUS_DECLINED:
        state = "declined_other"   # e.g. withdrawn or declined without a recorded decision
    return state


def list_submissions(api: OJS, since: dt.date) -> list[dict]:
    """All submitted (not incomplete) manuscripts since `since`, newest first."""
    out, offset = [], 0
    while True:
        page = api.get("/submissions", {"count": 100, "offset": offset,
                                        "orderBy": "dateSubmitted", "orderDirection": "DESC"})
        items = page.get("items", [])
        stop = False
        for s in items:
            d = parse_ojs_date(s.get("dateSubmitted"))
            if d is None or s.get("submissionProgress"):
                continue
            if d < since:
                stop = True
                continue
            pubs = s.get("publications") or []
            cur = next((p for p in pubs if p.get("id") == s.get("currentPublicationId")), pubs[-1] if pubs else {})
            published = parse_ojs_date(cur.get("datePublished"))
            out.append({"id": int(s["id"]), "submitted": d, "status": int(s.get("status") or 0),
                        "stage": int(s.get("stageId") or 0), "pub_id": cur.get("id"), "published": published,
                        # Entered by editors for publication (editorials, back content, items handled
                        # outside the OJS workflow): published within a few days of "submission".
                        "direct": bool(published and (published - d).days <= DIRECT_ENTRY_DAYS)})
        offset += len(items)
        if stop or not items or offset >= int(page.get("itemsMax") or 0):
            break
    return out


def corresponding_country(api: OJS, sub: dict) -> str | None:
    if not sub.get("pub_id"):
        return None
    try:
        pub = api.get(f"/submissions/{sub['id']}/publications/{sub['pub_id']}")
    except ApiError:
        return None
    authors = pub.get("authors") or []
    pc = pub.get("primaryContactId")
    a = next((x for x in authors if x.get("id") == pc), authors[0] if authors else None)
    code = (a or {}).get("country") or None
    return code.upper() if code else None


def build(api: OJS, cfg: dict, today: dt.date) -> dict:
    last = last_complete_month(today, cfg["lag_days"])
    w12_start, w_end = add_months(last, -11), month_end(last)
    w24_start = add_months(last, -23)
    if cfg["cohort_period"] == "rolling-12":
        c_start, c_end = w12_start, w_end
        c_label = f"Manuscripts submitted {c_start:%b %Y} to {c_end:%b %Y}"
    else:
        year = last.year - 1 if last.month < 12 else last.year
        c_start, c_end = dt.date(year, 1, 1), dt.date(year, 12, 31)
        c_label = f"Manuscripts submitted in {year}"
    vol_since = dt.date(cfg["volume_since"], 1, 1)
    list_since = min(w24_start, c_start, vol_since)

    listed = list_submissions(api, list_since)
    direct = [s for s in listed if s["direct"]]
    subs = [s for s in listed if not s["direct"]]
    print(f"  {len(listed)} submissions since {iso(list_since)}; {len(direct)} direct entries excluded", file=sys.stderr)

    # ---- volume
    in_range = lambda s, a, b: a <= s["submitted"] <= b
    monthly = []
    for i in range(24):
        m = add_months(w24_start, i)
        monthly.append({"month": ym(m), "received": sum(1 for s in subs if in_range(s, m, month_end(m)))})
    annual = []
    for y in range(cfg["volume_since"], last.year + 1):
        a, b = dt.date(y, 1, 1), min(dt.date(y, 12, 31), w_end)
        annual.append({"year": y, "received": sum(1 for s in subs if in_range(s, a, b)),
                       "partial": b < dt.date(y, 12, 31)})
    last12 = sum(1 for s in subs if in_range(s, w12_start, w_end))
    prev12 = sum(1 for s in subs if in_range(s, add_months(w12_start, -12), w12_start - dt.timedelta(days=1)))

    # ---- decisions for the cohort (held back until the cohort ends in COHORT_FIRST_YEAR or later)
    cohort_published = c_end.year >= cfg["cohort_first_year"]
    need = [s for s in subs if in_range(s, c_start, c_end)] if cohort_published else []
    for s in need:
        raw = api.get(f"/submissions/{s['id']}/decisions") or []
        s["decisions"] = sorted(((parse_ojs_date(x.get("dateDecided")), int(x.get("decision") or 0))
                                 for x in raw if x.get("dateDecided")), key=lambda t: t[0])
        time.sleep(0.15)

    cohort = [s for s in subs if in_range(s, c_start, c_end)]
    counts = {"desk_rejected": 0, "declined_after_review": 0, "declined_other": 0, "accepted": 0, "open": 0}
    t_first, t_desk, t_review, t_accept, t_publish = [], [], [], [], []
    for s in cohort:
        dec = s.get("decisions", [])
        outcome = classify(dec, s["status"])
        counts[outcome] += 1
        first = next(((d, c) for d, c in dec if c in AUTHOR_FACING), None)
        if first:
            t_first.append((first[0] - s["submitted"]).days)
            if first[1] == INITIAL_DECLINE and outcome == "desk_rejected":
                t_desk.append((first[0] - s["submitted"]).days)
        sent = next((d for d, c in dec if c == EXTERNAL_REVIEW), None)
        if sent:
            after = next((d for d, c in dec if d >= sent and c in AUTHOR_FACING and c != INITIAL_DECLINE), None)
            if after:
                t_review.append((after - s["submitted"]).days)
        acc = next((d for d, c in dec if c in ACCEPTS), None)
        if acc and outcome == "accepted":
            t_accept.append((acc - s["submitted"]).days)
        if outcome == "accepted" and s.get("published") and s["published"] <= today:
            t_publish.append((s["published"] - s["submitted"]).days)
    decided = counts["accepted"] + counts["desk_rejected"] + counts["declined_after_review"] + counts["declined_other"]
    rate = lambda n: round(n / decided, 3) if decided else None

    # ---- countries (corresponding author), last 12 months
    tally: dict[str, int] = {}
    for s in subs:
        if in_range(s, w12_start, w_end):
            code = corresponding_country(api, s)
            tally[code or "??"] = tally.get(code or "??", 0) + 1
            time.sleep(0.15)
    known = sorted(((COUNTRY_NAMES.get(c, c), n) for c, n in tally.items() if c != "??"), key=lambda t: (-t[1], t[0]))
    shown = [(c, n) for c, n in known if n >= cfg["min_country"]][:cfg["top_countries"]]
    total_c = sum(tally.values())

    # ---- current workload
    open_now = [s for s in subs if s["status"] == STATUS_QUEUED]
    by_stage = [{"stage": STAGES.get(k, "Other"), "count": sum(1 for s in open_now if s["stage"] == k)}
                for k in (1, 3, 4, 5)]

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "journal": {"name": "Design and Technology Education: An International Journal",
                    "abbreviation": "DTEIJ", "url": cfg["base_url"], "platform": "OJS 3.4"},
        **({"page_url": cfg["page_url"]} if cfg["page_url"] else {}),
        **({"stats_url": cfg["stats_url"]} if cfg["stats_url"] else {}),
        "period": {"window_start": iso(w12_start), "window_end": iso(w_end),
                   "window_label": f"{w12_start:%B %Y} to {w_end:%B %Y}", "last_complete_month": ym(last)},
        "volume": {"monthly": monthly, "annual": annual, "last_12m": last12, "prev_12m": prev12,
                   "excluded_direct_entries": [{"year": y, "count": sum(1 for s in direct if s["submitted"].year == y)}
                                               for y in range(cfg["volume_since"], last.year + 1)]},
        "countries": {"window": "last 12 months", "items": [{"country": c, "submissions": n} for c, n in shown],
                      "other": total_c - sum(n for _, n in shown), "unknown": tally.get("??", 0),
                      "total": total_c, "country_count": len(known), "suppressed_below": cfg["min_country"]},
        "cohort": {"published": False, "start": iso(c_start), "end": iso(c_end), "label": c_label,
                   "available_from_year": cfg["cohort_first_year"] + 1} if not cohort_published else {
            "published": True,
            "start": iso(c_start), "end": iso(c_end), "label": c_label, "received": len(cohort),
            "outcomes": counts, "decided": decided,
            "acceptance_rate": rate(counts["accepted"]),
            "desk_rejection_rate": rate(counts["desk_rejected"]),
            "timing": {
                "median_days_first_decision": median(t_first), "n_first_decision": len(t_first),
                "median_days_desk_decision": median(t_desk), "n_desk_decision": len(t_desk),
                "median_days_decision_after_review": median(t_review), "n_decision_after_review": len(t_review),
                "median_days_to_acceptance": median(t_accept), "n_acceptance": len(t_accept),
                "median_days_to_publication": median(t_publish), "n_publication": len(t_publish),
                "pct_first_decision_within_30_days": round(sum(1 for d in t_first if d <= 30) / len(t_first), 3) if t_first else None,
            },
        },
        "workload": {"open_total": len(open_now), "by_stage": by_stage},
        "notes": [
            "Counts are manuscripts, by date first submitted. Incomplete submissions are excluded.",
            f"Items entered by editors and published within {DIRECT_ENTRY_DAYS} days of entry (editorials, content handled outside the OJS workflow) are excluded.",
            "Outcome is the latest decision on record; a reverted decline counts as still open.",
            "Acceptance and desk-rejection rates are shares of manuscripts in the cohort with a final decision.",
            "First decision = first decision sent to authors (accept, revisions or decline); sending to review is not counted.",
            "Country is that of the corresponding author as entered in OJS.",
        ],
    }


# ------------------------------------------------------------------------- snippet

def render_snippet(s: dict) -> str:
    e = lambda x: html.escape(str(x if x is not None else "–"))
    fmt = lambda n: "–" if n is None else f"{n:,}"
    pct = lambda r: "–" if r is None else f"{round(r * 100)}%"
    navy, teal, muted, line = "#0a303f", "#1b7f86", "#5b6770", "#dde3e7"
    h2 = (f'style="font-size:1.45rem;font-weight:900;color:{navy};margin:2rem 0 .7rem;'
          f'padding-bottom:.35rem;border-bottom:3px solid {navy};line-height:1.3;"')
    th = f'style="text-align:left;padding:6px 8px;border-bottom:2px solid {line};color:{navy};"'
    thr = f'style="text-align:right;padding:6px 8px;border-bottom:2px solid {line};color:{navy};"'
    td = f'style="padding:6px 8px;border-bottom:1px solid {line};"'
    tdr = f'style="padding:6px 8px;border-bottom:1px solid {line};text-align:right;white-space:nowrap;"'
    bar = lambda w: (f'<td style="padding:6px 8px;border-bottom:1px solid {line};width:35%;" aria-hidden="true">'
                     f'<div style="height:10px;width:{w}%;background:{teal};border-radius:2px;"></div></td>')

    def card(label, value, note):
        return (f'<div style="display:inline-block;vertical-align:top;box-sizing:border-box;width:31%;'
                f'min-width:160px;margin:0 1.5% 12px 0;padding:14px;background:#fff;border:1px solid {line};'
                f'border-top:4px solid {teal};border-radius:6px;"><p style="margin:0;font-size:.78rem;'
                f'font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:{muted};">{e(label)}</p>'
                f'<p style="margin:.25rem 0 .2rem;font-size:2rem;font-weight:900;color:{navy};line-height:1.1;">'
                f'{e(value)}</p><p style="margin:0;font-size:.82rem;color:{muted};">{e(note)}</p></div>')

    v, c, co, w = s["volume"], s["cohort"], s["countries"], s["workload"]
    t = c.get("timing", {})
    out = [f'<!-- DTEIJ submission statistics: generated {e(s["generated_at"])} by fetch_submissions.py. '
           'Replace the whole page content each month. -->', '<div id="dteij-subs" style="line-height:1.55;">']
    if s.get("page_url"):
        out.append(f'<p style="font-size:1rem;margin:0 0 .6rem;"><a href="{e(s["page_url"])}" style="color:#006798;'
                   'font-weight:700;">Open the interactive version of this page</a> (updated daily, with charts).</p>')
    out.append(f'<p style="margin:0 0 .6rem;">Readership figures are on the <a style="color:#006798;" '
               f'href="{e(s["journal"]["url"])}/statistics">Journal Statistics</a> page; citation indicators are on the '
               f'<a style="color:#006798;" href="{e(s["journal"]["url"])}/metrics">Journal Metrics</a> page.</p>')
    out.append(f'<p style="font-size:.9rem;color:{muted};">Last updated {e(s["generated_at"][:10])}.</p>')

    out.append(f'<h2 {h2}>Submissions</h2><div>')
    out.append(card("Manuscripts received", fmt(v["last_12m"]), "last 12 months"))
    out.append(card("Under consideration", fmt(w["open_total"]), "manuscripts in progress now"))
    out.append(card("Countries", fmt(co["country_count"]), "of corresponding authors, last 12 months"))
    out.append('</div>')
    mx = max([m["received"] for m in v["monthly"]] + [1])
    out.append(f'<table style="width:100%;border-collapse:collapse;font-size:.88rem;margin:.6rem 0;"><caption '
               f'style="text-align:left;font-weight:700;color:{navy};padding:0 0 .4rem;">Manuscripts received per month'
               f'</caption><thead><tr><th {th}>Month</th><th {thr}>Received</th><th {th}><span style="position:absolute;'
               'left:-9999px;">Bar</span></th></tr></thead><tbody>')
    for m in v["monthly"][-12:]:
        label = dt.date.fromisoformat(m["month"] + "-01").strftime("%b %Y")
        out.append(f'<tr><td {td}>{e(label)}</td><td {tdr}>{fmt(m["received"])}</td>{bar(round(m["received"] / mx * 100))}</tr>')
    out.append('</tbody></table>')
    out.append(f'<table style="width:100%;border-collapse:collapse;font-size:.88rem;margin:.6rem 0;"><caption '
               f'style="text-align:left;font-weight:700;color:{navy};padding:0 0 .4rem;">Manuscripts received per year'
               f'</caption><thead><tr><th {th}>Year</th><th {thr}>Received</th></tr></thead><tbody>')
    for a in v["annual"]:
        out.append(f'<tr><td {td}>{a["year"]}{" (to date)" if a["partial"] else ""}</td><td {tdr}>{fmt(a["received"])}</td></tr>')
    out.append('</tbody></table>')

    if not c.get("published", True):
        out.append(f'<h2 {h2}>Decisions and timing</h2><p style="font-size:.95rem;">Acceptance rates and decision '
                   f'times will be published from January {c["available_from_year"]}, based on manuscripts submitted '
                   f'in {c["available_from_year"] - 1}.</p>')
    else:
        out.append(f'<h2 {h2}>Decisions and timing</h2><p style="font-size:.9rem;color:{muted};">{e(c["label"])} '
                   f'({fmt(c["received"])} manuscripts; {fmt(c["decided"])} with a final decision).</p><div>')
        out.append(card("Acceptance rate", pct(c["acceptance_rate"]), "of manuscripts with a final decision"))
        out.append(card("Desk rejection rate", pct(c["desk_rejection_rate"]), "declined without external review"))
        out.append(card("Median days to first decision", fmt(t["median_days_first_decision"]), f'n = {fmt(t["n_first_decision"])}'))
        out.append(card("Median days to decision after review", fmt(t["median_days_decision_after_review"]),
                        f'n = {fmt(t["n_decision_after_review"])}'))
        out.append(card("Median days to acceptance", fmt(t["median_days_to_acceptance"]), f'n = {fmt(t["n_acceptance"])}'))
        out.append(card("Median days to publication", fmt(t["median_days_to_publication"]), f'n = {fmt(t["n_publication"])}'))
        out.append('</div>')
        o = c["outcomes"]
        out.append(f'<table style="width:100%;border-collapse:collapse;font-size:.88rem;"><caption style="text-align:left;'
                   f'color:{muted};padding:0 0 .4rem;">Outcomes, {e(c["label"].lower())}</caption><thead><tr><th {th}>Outcome'
                   f'</th><th {thr}>Manuscripts</th></tr></thead><tbody>')
        for lab, k in [("Accepted", "accepted"), ("Declined after review", "declined_after_review"),
                       ("Declined without review (desk rejection)", "desk_rejected"),
                       ("Withdrawn or declined, other", "declined_other"), ("Still under consideration", "open")]:
            out.append(f'<tr><td {td}>{lab}</td><td {tdr}>{fmt(o[k])}</td></tr>')
        out.append('</tbody></table>')

    if co["items"]:
        out.append(f'<h2 {h2}>Where submissions come from</h2><table style="width:100%;border-collapse:collapse;'
                   f'font-size:.88rem;"><caption style="text-align:left;color:{muted};padding:0 0 .4rem;">Country of the '
                   f'corresponding author, last 12 months</caption><thead><tr><th {th}>Country</th><th {thr}>Manuscripts'
                   f'</th></tr></thead><tbody>')
        for it in co["items"]:
            out.append(f'<tr><td {td}>{e(it["country"])}</td><td {tdr}>{fmt(it["submissions"])}</td></tr>')
        out.append(f'<tr><td {td}>All other countries</td><td {tdr}>{fmt(co["other"])}</td></tr></tbody></table>')

    out.append(f'<h2 {h2}>About these statistics</h2><p style="font-size:.9rem;">Figures come from the journal\'s '
               'Open Journal Systems (OJS 3.4) records and are refreshed daily. Manuscripts are counted by the date they '
               'were first submitted; items entered directly for publication (such as editorials) are not counted. Decision rates and times refer to a completed year of submissions, so that most '
               'manuscripts have reached a decision; medians are used because a few long cases would distort an average. '
               '"First decision" is the first decision sent to authors (accept, revise or decline); sending a manuscript '
               'out for review is not counted. Days to publication run from first submission to online publication. '
               f'Countries with fewer than {co["suppressed_below"]} manuscripts are grouped together. No information '
               'about individual manuscripts, authors or reviewers is published.</p></div>')
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build submissions.json from the OJS 3.4 API")
    ap.add_argument("--out", default=os.environ.get("SUBMISSIONS_OUT", "submissions.json"))
    ap.add_argument("--snippet", default=os.environ.get("SUBMISSIONS_SNIPPET", ""))
    ap.add_argument("--today")
    args = ap.parse_args(argv)
    base_url = os.environ.get("OJS_BASE_URL", "").strip()
    token = os.environ.get("OJS_API_TOKEN", "").strip()
    if not base_url or not token:
        print("OJS_BASE_URL and OJS_API_TOKEN must be set.", file=sys.stderr)
        return 2
    cfg = {
        "base_url": base_url.rstrip("/"),
        "lag_days": env_int("LAG_DAYS", 2),
        "cohort_period": os.environ.get("COHORT_PERIOD", "previous-year").strip() or "previous-year",
        "volume_since": env_int("VOLUME_SINCE", 2024),
        # Decision figures start with this submission year (earlier years predate the full OJS workflow)
        "cohort_first_year": env_int("COHORT_FIRST_YEAR", 2026),
        "min_country": env_int("MIN_COUNTRY_SUBMISSIONS", 3),
        "top_countries": env_int("TOP_COUNTRIES", 15),
        "page_url": os.environ.get("PAGE_URL", "").strip(),
        "stats_url": os.environ.get("STATS_URL", "").strip(),
    }
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    api = OJS(base_url, token, os.environ.get("OJS_TOKEN_IN_QUERY", "") == "1")
    try:
        doc = build(api, cfg, today)
    except (ApiError, ConfigError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    try:
        import jsonschema  # type: ignore
        jsonschema.validate(doc, json.loads(Path(__file__).with_name("submissions.schema.json").read_text()))
        print("  schema validation passed", file=sys.stderr)
    except ImportError:
        pass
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
