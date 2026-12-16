#!/usr/bin/env python3
"""A small mock of the OJS 3.4 endpoints used by fetch_stats.py, for offline testing.

Response shapes follow pkp-lib/ojs stable-3_4_0 handler source. Includes fields the
script must NOT copy (editorId, urlWorkflow, _href, an e-mail in a decision description)
so the public-safety checks are exercised.

Run:  python3 tests/mock_ojs.py 8765
"""
import datetime as dt
import json
import random
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

TOKEN = "test-token-not-real"
PREFIX = "/DesignTechnologyEducation/api/v1"
CONTEXT_ID = 7
BASE = "https://openjournals.ljmu.ac.uk/DesignTechnologyEducation"
rng = random.Random(42)

TOPICS = [
    "Designerly thinking in primary classrooms", "Assessing iterative prototyping",
    "Teacher identity in design and technology", "Sustainability in the D&T curriculum",
    "Making and tinkering in early years settings", "Engineering design pedagogy in secondary schools",
    "Computational thinking through physical computing", "Craft knowledge and tacit learning",
    "Student agency in design projects", "Comparative judgement for design portfolios",
    "Technological literacy and citizenship", "Gender and participation in D&T",
]
SUBS = []
d = dt.date(2023, 1, 5)
sid = 3000
while d < dt.date(2026, 12, 1):
    sid += 1
    SUBS.append({"id": sid, "contextId": CONTEXT_ID, "dateSubmitted": d.isoformat() + " 10:12:00",
                 "urlWorkflow": f"{BASE}/workflow/index/{sid}/1", "_href": "x"})
    d += dt.timedelta(days=rng.randint(4, 9))
for k in range(40):  # imported back-catalogue items: no submission date
    SUBS.append({"id": 100 + k, "contextId": CONTEXT_ID, "dateSubmitted": None})
SUBS.sort(key=lambda s: s["dateSubmitted"] or "", reverse=True)

DECISIONS = {}
for s in SUBS:
    if not s["dateSubmitted"]:
        continue
    sub = dt.date.fromisoformat(s["dateSubmitted"][:10])
    out, day = [], sub
    r = rng.random()
    if r < 0.35:
        day += dt.timedelta(days=rng.randint(3, 25))
        out.append((8, day))  # desk reject
    else:
        day += dt.timedelta(days=rng.randint(5, 20)); out.append((3, day))   # send to review
        day += dt.timedelta(days=rng.randint(40, 120)); out.append((9, day))  # recommendation
        day += dt.timedelta(days=rng.randint(2, 10))
        if rng.random() < 0.3:
            out.append((6, day))
        else:
            out.append((4, day))
            day += dt.timedelta(days=rng.randint(30, 90)); out.append((2, day))
    DECISIONS[s["id"]] = [{"id": i, "decision": c, "dateDecided": x.isoformat() + " 09:00:00",
                           "editorId": 55, "submissionId": s["id"], "stageId": 3,
                           "description": "contact editor@example.org"} for i, (c, x) in enumerate(out)
                          if x < dt.date(2026, 12, 8)]


def months(start, end):
    cur = dt.date(start.year, start.month, 1)
    while cur <= end:
        yield cur
        cur = dt.date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)


def series(seed, base, start, end):
    out = []
    for m in months(start, end):
        r = random.Random(f"{seed}{m}")
        growth = 1 + 0.012 * ((m.year - 2023) * 12 + m.month)
        season = 0.75 if m.month in (7, 8, 12) else 1.0
        out.append({"date": m.strftime("%Y-%m"), "label": m.strftime("%B %Y"),
                    "value": int(base * growth * season * r.uniform(0.85, 1.15))})
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if self.headers.get("Authorization") != f"Bearer {TOKEN}" and q.get("apiToken") != TOKEN:
            return self.send(403, {"error": "api.403.unauthorized", "errorMessage": "You are not authorized."})
        if not u.path.startswith(PREFIX):
            return self.send(404, {"error": "api.404.endpointNotFound"})
        p = u.path[len(PREFIX):]
        yesterday = dt.date.today() - dt.timedelta(days=1)
        ds = de = None
        for key in ("dateStart", "dateEnd"):
            if key in q:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", q[key]):
                    return self.send(400, {"error": "api.stats.400.wrongDateFormat"})
        if "dateStart" in q:
            ds = dt.date.fromisoformat(q["dateStart"])
            if ds < dt.date(2001, 1, 1):
                return self.send(400, {"error": "api.stats.400.earlyDateRange"})
        if "dateEnd" in q:
            de = dt.date.fromisoformat(q["dateEnd"])
            if de > yesterday and p.startswith("/stats/") and not p.startswith("/stats/editorial"):
                return self.send(400, {"error": "api.stats.400.lateDateRange"})
        ds = ds or dt.date(2023, 1, 1)
        de = de or yesterday
        count = min(100, int(q.get("count", 30)))
        offset = int(q.get("offset", 0))

        if p == "/submissions":
            return self.send(200, {"items": SUBS[offset:offset + count], "itemsMax": len(SUBS)})
        m = re.fullmatch(r"/submissions/(\d+)/decisions", p)
        if m:
            return self.send(200, DECISIONS.get(int(m.group(1)), []))
        if p == "/stats/publications/timeline":
            if q.get("type") == "files":
                return self.send(200, series("dl", 2100, ds, de))
            return self.send(200, series("abs", 3300, ds, de))
        if p == f"/stats/contexts/{CONTEXT_ID}/timeline":
            return self.send(200, series("home", 900, ds, de))
        if p == "/stats/publications":
            span = max(1, (de - ds).days / 365)
            items = []
            for i, t in enumerate(TOPICS[:count]):
                a = int(rng.uniform(300, 900) * span / (1 + i * 0.25))
                g = int(a * rng.uniform(0.4, 0.9))
                items.append({"abstractViews": a, "galleyViews": g, "pdfViews": g, "htmlViews": 0, "otherViews": 0,
                              "publication": {"_href": "x", "id": 3100 + i,
                                              "fullTitle": {"en": f"<i>Sample:</i> {t} &amp; practice"},
                                              "authorsStringShort": "Sample Author et al.",
                                              "urlPublished": f"{BASE}/article/view/{3100 + i}",
                                              "urlWorkflow": f"{BASE}/workflow/index/{3100 + i}/5"}})
            return self.send(200, {"items": items, "itemsMax": 412})
        if p == "/stats/issues":
            items = []
            labels = ["Vol. 31 No. 3 (2026)", "Vol. 31 No. 2 (2026)", "Vol. 31 No. 1 (2026)",
                      "Vol. 30 No. 3 (2025)", "Vol. 30 No. 2 (2025)", "Vol. 30 No. 1 (2025)",
                      "Vol. 29 No. 3 (2024)", "Vol. 29 No. 2 (2024)", "Vol. 29 No. 1 (2024)", "Vol. 28 No. 3 (2023)"]
            for i, lab in enumerate(labels[:count]):
                toc = int(900 / (1 + i * 0.3)); gal = int(toc * 0.1)
                items.append({"totalViews": toc + gal, "tocViews": toc, "issueGalleyViews": gal,
                              "issue": {"_href": "x", "id": 200 - i, "identification": lab,
                                        "publishedUrl": f"{BASE}/issue/view/{200 - i}"}})
            return self.send(200, {"items": items, "itemsMax": 60})
        if p == "/stats/editorial":
            n = sum(1 for s in SUBS if s["dateSubmitted"] and ds <= dt.date.fromisoformat(s["dateSubmitted"][:10]) <= de)
            vals = {"submissionsReceived": n, "submissionsAccepted": int(n * 0.38), "submissionsDeclined": int(n * 0.5),
                    "submissionsDeclinedDeskReject": int(n * 0.33), "submissionsDeclinedPostReview": int(n * 0.17),
                    "submissionsPublished": int(n * 0.35), "submissionsSkipped": 0, "submissionsInProgress": 0,
                    "submissionsImported": 0, "daysToDecision": 19, "daysToAccept": 214, "daysToReject": 120,
                    "acceptanceRate": 0.43, "declineRate": 0.57, "declinedDeskRate": 0.38, "declinedReviewRate": 0.19}
            return self.send(200, [{"key": k, "name": f"stats.name.{k}", "value": v} for k, v in vals.items()])
        if p == "/stats/publications/countries":
            rows = [("United Kingdom", 9100), ("United States", 4300), ("Australia", 1900), ("India", 1700),
                    ("South Africa", 1250), ("Canada", 980), ("Ireland", 760), ("Nigeria", 640),
                    ("Sweden", 590), ("New Zealand", 520), ("Germany", 470), ("Philippines", 410),
                    ("Indonesia", 380), ("Malaysia", 300), ("Finland", 220), ("Iceland", 3), ("", 150)]
            return self.send(200, {"items": [{"country": c, "total": t, "unique": int(t * .7)} for c, t in rows],
                                   "itemsMax": len(rows)})
        return self.send(404, {"error": "api.404.endpointNotFound"})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
