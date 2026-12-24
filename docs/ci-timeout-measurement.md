# CI `test` job timeout measurement

The `test` job runs only on `ubuntu-latest`. Windows full-suite timings
(~18-22 min on a local machine) do not apply to this job.

## 2026-12-23 measurement (PR #572)

Source: GitHub Actions REST API for run `51377530196` (`ci`, `pull_request`,
head `61592cb`), read on 2026-12-24. Durations come from the `test` job and
step `started_at` / `completed_at`; pytest summaries come from the attempt
logs.

| attempt | job started (UTC) | job completed (UTC) | job duration | Test step | outcome |
| --- | --- | --- | --- | --- | --- |
| 1 | 16:08:18 | 16:23:32 | 914 s (15m14s) | cancelled at 14m55s | cancelled by the 15-minute job limit |
| 2 | 16:25:55 | 16:41:46 | 951 s (15m51s) | cancelled at 15m31s | cancelled by the 15-minute job limit |
| 3 | 16:46:51 | 17:01:06 | 855 s (14m15s) | 13m57s | success |

- Attempt 1: pytest printed `6846 passed, 76 skipped, 112 warnings in
  887.17s (0:14:47)`, then the job hit its 15-minute limit before
  completing.
- Attempt 2: cancelled during the Test step.
- Attempt 3: passed; pytest printed `6846 passed, 76 skipped, 112 warnings
  in 827.60s (0:13:47)`, the Test step took 13m57s and the job 14m15s.

The worst measured job attempt was attempt 2 at 951 s (15m51s), cancelled
by the 15-minute limit. The last passing job (attempt 3) was 855 s
(14m15s), using 95.0% of the 15-minute limit and leaving only 45 s of
headroom; the two earlier attempts on the same commit were cancelled by
the limit. The job also includes network-dependent setup (`setup-uv`,
`uv sync`) and the suite is still growing.

Raising the limit to 25 minutes leaves 645 s (10m45s) of headroom over the
last passing job (14m15s) and 549 s (9m09s) over the worst measured
attempt (15m51s). This is a job-level execution limit only: no quality
gate is relaxed and no test is skipped.
