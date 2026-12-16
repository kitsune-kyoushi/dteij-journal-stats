**To:** Cath Dishman (LJMU Open Journals)
**Subject:** DTEIJ: enabling API access for a public journal statistics page

Dear Cath,

DTEIJ would like to publish a public "Journal Statistics" page. It will show monthly views and downloads, the most-read articles, issue views, a short editorial snapshot and country-level readership, all taken from the OJS statistics dashboard.

The design keeps credentials off the public web. Once a day, a scheduled script reads the OJS 3.4 statistics API using a token stored as a secret. It then writes an aggregated `stats.json` file with no personal data, which is the only thing the public page loads. It makes about 70 read-only API calls a day, at around 05:15 UK time.

Could you help with the following?

1. **API key secret.** Please set `api_key_secret` in the `[security]` section of `config.inc.php`. Without it, OJS rejects all API keys. If it is already set, please leave it unchanged, because changing it invalidates existing keys.
2. **Authorization header.** Please confirm that Apache passes the `Authorization: Bearer …` header through to PHP (for example with `CGIPassAuth On` or the usual rewrite rule). Some configurations strip it (pkp-lib issue #9320).
3. **Statistics processing.** Please confirm that OJS scheduled tasks and the job queue are running, so usage logs are compiled nightly. A quick check is that **Administration > Jobs** shows no failed `ProcessUsageStatsLogFile` jobs.
4. **Geographic statistics.** Please enable **country-level** statistics at site level (**Administration > Site Settings > Site Setup > Statistics**), so that we can switch them on for DTEIJ. We don't need region or city data.
5. **Service account.** We plan to create a dedicated account, "dteij-stats", with the Journal Manager role in DTEIJ only, purely to hold the API key. The statistics endpoints are restricted to managers. Is that acceptable, or would you prefer to create it?
6. **Network access.** The script may run on GitHub Actions, which uses cloud IP addresses. Is there any firewall, WAF or rate limit that would block requests to `openjournals.ljmu.ac.uk/DesignTechnologyEducation/api/v1/` from outside LJMU? If so, could it run on an LJMU server under cron instead?
7. **Showing the page inside OJS.** Static pages strip `<script>`, so for now we will link to the externally hosted page from the journal menu. Longer term, would you be willing to install PKP's **Custom Header** plugin from the Plugin Gallery? It would let us add one small script that renders the statistics only on our Statistics page. Alternatively, is there a theme-level route you would prefer?

Items 1 to 3 are the essentials; the rest can follow. I'm happy to share the code and the data format for review, and to join a short call.

Many thanks,
Matt

Dr Matt McLain
Associate Professor of Design and Technology Education
LJMU School of Education / LIFE
