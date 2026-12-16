# DTEIJ Journal Statistics: setup guide

Draft, 9 December 2026. A daily job reads the OJS 3.4 statistics API with a manager-level token, writes an aggregated `stats.json` with no personal data and no token, and a public page renders it.

| File | Purpose |
|---|---|
| `stats-page.html` | The public page. Sample data is embedded for preview (`data-preview="on"`); the deploy scripts switch that off. |
| `fetch_stats.py` | Builds `stats.json` (and an optional script-free `stats-snippet.html`). Python 3.9+, standard library only. |
| `stats.schema.json` / `stats.example.json` | Data contract and a worked example. |
| `.github/workflows/journal-stats.yml` | Route A: GitHub Actions + Pages. (OneDrive copy: `github-workflow/journal-stats.yml`; it must sit at `.github/workflows/` in the repo. `dteij-journal-stats.zip` has the full repo layout.) |
| `cron/run_stats.sh` | Route B: LJMU server cron. |
| `tests/mock_ojs.py` | Offline mock of the OJS endpoints, for testing. |

## 1. One-off preparation

1. **Admin tasks.** Send the draft email (`EMAIL_to_OJS_admin.md`). The script cannot work until `api_key_secret` is set and the `Authorization` header reaches OJS.
2. **Service account.** Create a dedicated OJS user (e.g. `dteij-stats`) with the **Journal Manager** role in DTEIJ only. The stats endpoints accept only admins and managers, so a lower role won't do. Don't use a personal account.
3. **API key.** Log in as that user. Open **Edit Profile > API Key**, tick the option that lets external applications use the key, then generate it. Keep it in a password manager only.
4. **Geographic stats.** Once the admin has enabled them at site level, go to **Settings > Website > Setup > Statistics**, choose **country only**, and save. Country data accumulate from that day; there is no back-fill. *Check this menu path in the LJMU build. PKP documents the site-level path, not the journal-level one.*

## 2a. Route A: GitHub Actions + Pages (no LJMU server needed)

1. Create a repository (public is fine: it never holds the token) and push this folder.
2. **Settings > Secrets and variables > Actions**: add secret `OJS_API_TOKEN`; add variable `OJS_BASE_URL` = `https://openjournals.ljmu.ac.uk/DesignTechnologyEducation`.
3. **Settings > Pages > Source: GitHub Actions**.
4. **Actions > Journal statistics > Run workflow**. Check the log, then open `https://<account>.github.io/<repo>/`.

It runs daily at 05:17 UTC. A failed run deploys nothing, so yesterday's page stays live. A dated copy of the data is committed to `data/` whenever the figures change (about monthly). This keeps an audit trail and stops GitHub pausing the schedule after 60 days without activity.

## 2b. Route B: LJMU server cron

Copy the folder to the server (e.g. `/opt/dteij-stats`). Create `/etc/dteij-stats.env` (chmod 600, owned by the service user) containing `OJS_BASE_URL`, `OJS_API_TOKEN` and `PUBLISH_DIR`. Then add the crontab line shown at the top of `cron/run_stats.sh`. The page and data are published to `PUBLISH_DIR`, with monthly copies kept in `archive/`.

**Test either route first:** `OJS_BASE_URL=… OJS_API_TOKEN=… python3 fetch_stats.py --out stats.json`

## 3. Getting it into OJS: ranked options

The Static Pages editor and custom blocks run content through HTMLPurifier, which removes `<script>` (and normally `<style>` and `<iframe>`). Your existing Metrics page had to go inline-styles-only for this reason.

1. **Host externally and link (works now, no admin help).** Add a **Remote URL** item to the journal menu (**Settings > Website > Setup > Navigation**) pointing to the Pages or LJMU URL. It is fully live, with full accessibility and charts. The only downside is that readers leave the OJS frame. *Recommended to start.*
2. **Script-free static page inside OJS (works now; manual monthly paste).** Every run also writes `stats-snippet.html`: inline styles, tables and CSS bars, no script, matching the Metrics page. Paste it into a Static Page (path `statistics`) once a month. OJS has no API for static pages, so the snippet regenerates automatically but must be pasted by hand. Combine it with option 1 ("interactive version" link).
3. **Theme-level include (best long-term; needs the admin).** The admin installs PKP's **Custom Header** plugin from the Plugin Gallery and adds one footer `<script>` that runs only on `/statistics`. That script fetches `stats.json` (GitHub Pages sends `Access-Control-Allow-Origin: *`) and renders into a `<div id="dteij-stats">` placeholder on the static page. The page's script block can be lifted out into that file with small changes. Add the stats host to `connect-src` if the theme sets a CSP.
4. **iframe (least preferred).** It only works if the admin permits iframes in the purifier configuration. Fixed heights cause scrolling problems on mobile and are worse for screen readers.

## 4. Points to check before going live

1. **Medians vs OJS's figure.** OJS does not report medians. Its `daysToDecision` and `daysToAccept` are **80th percentiles**, and its "first decision" includes *send to review* and editor recommendations. The script therefore computes medians from decision dates (about one API call per submission in the window) and counts only author-facing decisions as "first decision". The OJS 80% figure is shown alongside. Confirm this definition suits the Board.
2. **Editorial window.** The default is the **previous complete calendar year** (2025 until December 2026's data is complete). Recent submissions have no decisions yet, which would bias times downward and make rates unstable. Set `EDITORIAL_PERIOD=rolling-12` if you prefer.
3. **"Since 2023" totals** assume the move to LJMU OJS in 2023 (`STATS_SINCE=2023-01-01`). Adjust if the stats history starts later.
4. **API docs typo.** The 3.4 API reference calls the setting `api_secret_key`; the real `config.inc.php` key is **`api_key_secret`**.
5. **Chart.js integrity hash.** The SRI hash was computed from the npm release of Chart.js 4.4.1. cdnjs could not be reached from here, so I couldn't check it against the cdnjs file. If the chart doesn't appear but the data table does, copy the SRI for `chart.umd.js` from cdnjs.com.
6. **Firewall.** GitHub runners use cloud IP ranges. If LJMU's firewall or WAF blocks them, use Route B.
7. **Untested against the live server.** The script was tested end-to-end against a mock built from the 3.4 handler source, not against LJMU. Check the first real `stats.json` against the OJS dashboard (**Statistics > Articles / Editorial Activity**) for the same dates.
8. **Sample titles** in the embedded preview data are placeholders, labelled "Sample:".
