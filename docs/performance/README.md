# Dashboard performance measurements

Reproduce with:

```powershell
python scripts/perf_dashboard.py --sizes small large --repeat 5 --out docs/performance/result.json
```

The script seeds a throwaway SQLite database (WAL) through the ORM and calls the real API in-process. It reports the median of 5 requests after one warm-up request, and counts the SQL statements each request executes.

- **small:** 5 applications, 340 rows.
- **large:** 60 applications, 31,200 rows (analysis and build jobs, assets and approvals, workflow runs, events, agent executions, audit rows).

Raw results: [phase11-before.json](phase11-before.json) (Phase 10 code, before any change) and [phase11-after.json](phase11-after.json). Both were measured on the same Windows development machine with Python 3.13. Absolute times vary by machine; SQL statement counts do not.

## Large dataset (60 applications, 31,200 rows)

| Endpoint | Before ms | After ms | Before SQL | After SQL |
| --- | ---: | ---: | ---: | ---: |
| `GET /applications/summaries` | 190.7 | 20.5 | 602 | 13 |
| `GET /overview` | 99.0 | 12.8 | 351 | 35 |
| `GET /activity?limit=100` | 68.1 | 14.5 | 114 | 13 |
| `GET /activity?q=failed` | 71.6 | 31.8 | 114 | 13 |
| `GET /activity?application_id=…` | 41.7 | 12.6 | 114 | 13 |
| `GET /activity?category=build` | 73.6 | 6.3 | 114 | 3 |
| `GET /activity/export?format=json` | 146.0 | 1745.4 | 314 | 241 |

## Small dataset (5 applications, 340 rows)

| Endpoint | Before ms | After ms | Before SQL | After SQL |
| --- | ---: | ---: | ---: | ---: |
| `GET /applications/summaries` | 19.8 | 9.9 | 52 | 13 |
| `GET /overview` | 16.7 | 11.1 | 76 | 35 |
| `GET /activity?limit=100` | 13.5 | 13.5 | 34 | 13 |
| `GET /activity/export?format=json` | 29.5 | 27.3 | 34 | 13 |

## What changed and why

- **Summaries and overview.**
  - **Before:** one query per application for each evidence type (an N+1 pattern).
  - **After:** one grouped "latest row per application" query per model, a grouped asset count, and SQL counts for the approval inbox.
- **Activity history.**
  - **Before:** loaded the newest 100–300 rows of each of 11 sources, plus every workflow run. It then looked up related rows one at a time and filtered and searched in Python. Searches therefore missed matches older than that window: the old search returned 15 KB on the large set, the new one 35 KB because it finds the complete set.
  - **Now:** every source applies the application, category, search and cursor conditions in SQL, joins its owning application, and returns at most `limit + 1` rows. Keyset pagination on `(timestamp, record id)` is exact across sources, and migration 0015 adds supporting indexes.
- **Export.**
  - **Before:** silently capped at 500 records, with 185 KB returned on the large set.
  - **Now:** pages through the complete history up to 10,000 records (3.5 MB on the large set). It is slower because it returns about 20× more data; this is a deliberate correctness change.
- **Large files.** AAB checksums in the publishing path are streamed in 1 MiB chunks instead of `read_bytes()`. The creative-asset ZIP export uses a spooled temporary file and a chunked response instead of an in-memory copy.

## Not changed (measured as acceptable or out of scope)

- **Polling:** dashboard pages poll every 5–15 s while the page is mounted, including in a background tab. Each poll now costs 3–35 statements. Pausing polls for hidden tabs is a possible future refinement.
- **Image processing:** creative-asset rendering is bounded to 12 MiB images.
- **Browser memory:** limited by `ORCHESTRATION_MAX_BROWSER_SESSIONS=1`.
