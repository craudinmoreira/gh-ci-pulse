# ci-pulse

A terminal dashboard (TUI) showing the **live** CI progress of every PR/MR in a
repository, grouped by author. Works with **GitHub Actions** (through `gh`) and
**GitLab CI** (through `glab`), on Linux, macOS and Windows.

Each job is a bar split into its steps, and the width of each segment (and of each
bar) is proportional to that step's **historical median**: at a glance you see where
every pipeline is and how long is left.

```
 ci-pulse  acme/app · CI  filter: all
runners @build-01 #42 test · @github ×2 · ⏳gpu ×1

● alice (2, 1 running)
  ▶ #42 feat: add export to CSV                                 5m12s · ETA ~6m30s
      lint    ███████████████████▓▓▒▒▒░░░░░░░ ▶ Run linter 0m40s/1m10s · ~3m02s left
      test    ██████████████▓▒▒▒▒░░░░░░░░░░░░░░░░░░░░░░░░░ ▶ Run tests 2m01s/7m10s · ~6m30s left
      build   ████████████████████ ✓ 4m01s (med 4m15s)
      docs ✓ · changelog ✓
  ✓ #37 fix: handle empty config                                            11m21s
      …
● push · main (1)
  …
```

Common tasks (the same list closes `gh ci-pulse --help`):

```sh
gh ci-pulse                                  # live panel of your PRs' runs (--all: everyone's)
gh ci-pulse usage --html usage.html          # hosted vs self-hosted hours and cost, last 14 days
gh ci-pulse usage --workflow test.yml --phase before=2026-12-01T00:00 --phase after=2026-12-17T18:00
                                             # gate time and runner share before/after a CI change
gh ci-pulse metrics html                     # charts of job and step durations, last 30 days
gh ci-pulse metrics sync                     # fetch the last 30 days of finished runs into the history
gh ci-pulse metrics export                   # the history as CSV
gh ci-pulse demo                             # the panel with made-up data (see Demo mode)
```

No dependencies beyond Python 3.9+ (standard library only) and your provider's CLI,
already logged in: [`gh`](https://cli.github.com/) for GitHub or
[`glab`](https://gitlab.com/gitlab-org/cli) for GitLab.

## Installation

**As a `gh` extension** (GitHub; Linux, macOS and Windows):

```sh
gh extension install craudinmoreira/gh-ci-pulse
gh ci-pulse --version
gh extension upgrade ci-pulse      # later: latest main
```

To stay on a release instead of `main`, pin it:
`gh extension install craudinmoreira/gh-ci-pulse --pin v0.3.0`. Releases and their notes
are on the [Releases](https://github.com/craudinmoreira/gh-ci-pulse/releases) page and in
[CHANGELOG.md](CHANGELOG.md).

**As a standalone `ci-pulse` command** (GitHub or GitLab, no `gh` needed):

```sh
pipx install git+https://github.com/craudinmoreira/gh-ci-pulse
# or: uv tool install git+https://github.com/craudinmoreira/gh-ci-pulse
ci-pulse --version
```

Both accept the same commands; in the examples below, replace `gh ci-pulse` with
`ci-pulse` if you installed it with pipx/uv.

Per-OS notes:

- **macOS:** the system `python3` (Xcode Command Line Tools, 3.9) is enough.
- **Windows:** needs Python 3.9+ in PATH (`python` or the `py` launcher) and an
  ANSI-capable terminal (Windows Terminal, or the Windows 10+ console). The `gh`
  extension runs through Git for Windows' `sh`, which ships with Git. To force an
  interpreter: `CI_PULSE_PYTHON=C:\path\to\python.exe`.

## Usage

```sh
cd my-project
gh ci-pulse --all                              # works right away: see "First run" below
gh ci-pulse init --workflow ci.yml --workflow deploy.yml  # writes .ci-pulse.toml at the repo root
gh ci-pulse init --workflow ci.yml --global    # or in the user config folder (project untouched)
gh ci-pulse calibrate                          # rebuilds the profile (local history, else the API)
gh ci-pulse                                    # live panel (only my PRs)
gh ci-pulse --all                              # everyone's PRs
gh ci-pulse --once --all                       # a single frame, no colour when not a TTY
gh ci-pulse --all --blocked                    # only PRs that cannot be merged as they stand
gh ci-pulse --all --columns 2                  # runs side by side (default: auto, by width)
gh ci-pulse --density compact                  # the narrow-terminal layout (default: auto, by width)
gh ci-pulse profile                            # show the calibrated profile
gh ci-pulse metrics                            # history: runners, jobs, failures
gh ci-pulse usage --since 2026-12-01            # hosted vs self-hosted hours, cost, gate time
```

Keys in the panel: `s` opens the [settings](#settings-in-the-panel), `m` toggles
mine/all, `b` toggles blocked PRs only, `r` refreshes now, `c` recalibrates the profile
in the background (same as `calibrate`; the running jobs' ETAs switch to the new medians
as soon as it ends), `q` quits. A profile rewritten by a `calibrate` in another terminal
is picked up on its own. When the runs do not fit, the list scrolls between the fixed header and footer:
`↑`/`↓` (or `k`/`j`, or the mouse wheel), `PgUp`/`PgDn` (or space), `Home`/`End` (or
`g`/`G`).

On a wide terminal the runs go **side by side**: one column per ~100 cells (up to 4),
each run whole in a column, a group's header repeated as `(cont.)` where it carries
over. `l` cycles auto → 1 → 2 → 3 columns; `--columns N|auto` sets the start.

On a **narrow** terminal (a column under 90 cells) the panel switches to a compact
layout that keeps the same facts in fewer cells, rather than cutting the line's end:

```
 ci-pulse  app · all · CI, Deploy
runners @github ×3

● alice (2, 1 running)
 ▶ CI #971 feat(reports): observed timeserie…  16m06s · ~54s
    checks ██████░ ▶ Dialyzer +5m31s · ~1m00s
    test   ████████▒▒░░ ▶ Cobertura (relatorio) · ~5m00s
    boot   ████████ ✓ 6m34s
    merge  ✓ @bob · 4 threads
 ✗ CI #963 feat(plant3d): active temperature overlay  13m21s
    checks @linux-note… ███ ✗ Auditoria de deps · 2m40s
08:17:04 · next in 3s · profile 26h00m · API 4812/5000
m mine/all  b blocked  r refresh  c profile  l cols  q quit
```

- The header drops the repo's owner and shows the filter before the workflow names.
- Jobs on the provider's own runners leave out `@github`/`@gitlab` (the `runners`
  line counts them); self-hosted runners and `⏳` stay.
- A job's status keeps its times whole: the step's overrun (`+5m31s`) and the job ETA.
  When space runs out, the step name is cut first, then the bar shrinks.
- The `merge` line says the same in fewer words (`✓ @bob` for "approved by @bob").
- The footer drops the column count and the 304 counts, and puts errors first.

`density = "full"` (or `--density full`) keeps the wide layout at any width;
`"compact"` forces the narrow one.

### Settings in the panel

`s` opens a box over the panel with what can change while it runs:

```
╭─ Settings ─────────────────────────────────────────── esc close ─╮
│ View                                                             │
│   Filter               all •                                     │
│   Blocked only         off                                       │
│   Columns              auto                                      │
│ › Density              ‹ auto (now compact) ›                    │
│ Polling                                                          │
│   Poll interval        30s                                       │
│   Keep finished runs   20m                                       │
│   Merge status         on                                        │
│   New step weight      10s                                       │
│ Steps and runners                                                │
│   Hidden steps         1 regex  ›                                │
│   Runner name strip    none  ›                                   │
│ History and profile                                              │
│   Record history       on                                        │
│   Recalibrate profile  Enter to run                              │
│ Files                                                            │
│   config   ~/code/app/.ci-pulse.toml                             │
│   saved to ~/.config/gh-ci-pulse/acme__app.local.toml (not yet)  │
├──────────────────────────────────────────────────────────────────┤
│ Layout. auto: compact when a column is under 90 cells.           │
│ • 1 change in use, not saved: w keeps them                       │
│ ↑↓ pick  ←→ change  enter edit  u reset  w save  esc close       │
╰──────────────────────────────────────────────────────────────────╯
```

- `↑↓` pick, `←→` (or Enter) change, Enter on a number types it, Enter on a list opens
  it (`a` add, Enter edit, `d` delete; regexes are checked as you confirm).
- Changes apply **at once**: the poll interval, which finished runs stay, merge status,
  hidden steps and runner names, recording the history. **Recalibrate profile** runs
  `calibrate` in the background and puts the new medians in use when it ends.
- `•` marks a value that differs from what the files say. `w` saves: only the settings
  that differ from the configuration file go to a personal overrides file,
  `<owner>__<repo>.local.toml` in the user config folder, applied on top of the file
  (every workflow) the next time. The project's `.ci-pulse.toml` is never written. `u`
  puts back the file's value; saving with nothing left to override removes the file.
- Command-line flags (`--all`, `--blocked`, `--columns`, `--density`, `--interval`) win
  over both files for that run; save afterwards to keep them.

`-R owner/repo` runs outside the project directory (the repo URL works too).

## GitLab

The provider is detected from the `origin` remote: a host with "gitlab" in its name
uses `glab`. For a self-managed instance with another name, pass `--provider gitlab`
(and, outside the repo, `--hostname`), or set `CI_PULSE_PROVIDER=gitlab`.

```sh
glab auth login                               # once
cd my-project
ci-pulse init                                 # no --workflow needed: it is .gitlab-ci.yml
ci-pulse calibrate
ci-pulse --all
ci-pulse --once -R https://gitlab.example.com/group/sub/project   # from outside the repo
```

How GitLab shows up in the panel:

| GitLab | In the panel |
|---|---|
| pipeline | run (one `[[workflows]]` with `file = ".gitlab-ci.yml"`) |
| job | bar; the API does not expose the script's steps, so each job is **one** segment and the bar measures the whole job |
| merge request | PR (`#iid`, title, author, draft); a branch pipeline with an open MR is joined to the MR too |
| shared runner | `@gitlab` |
| own runner | `@runner-description`; a `pending` job without a runner shows `⏳tags` |
| pipeline started from the web UI | grouped under whoever started it |

Events use GitHub's names: `pull_request` (MR pipeline), `push`, `workflow_dispatch`
(web), `schedule`, `api`, `trigger`… Example in
[`examples/ci-pulse.gitlab.toml`](examples/ci-pulse.gitlab.toml). With sequential
stages, set `sequential = true` (`init` detects it).

## Reading the bar

| Symbol | Step state |
|---|---|
| green `█` | done (alternating shades mark the split between steps) |
| yellow `█` + `▒` | running: the filled part is `elapsed / median` |
| grey `░` | pending |
| red `█` | failed |
| `·` | skipped |

- **Segment width** = the step's historical median. A step with no history (new or
  renamed) gets a share of the time the job's median leaves unexplained by its known
  steps (at least `default_step_seconds`), shown as `elapsed/~guess`; the job is
  marked "(no history)" if the job itself is not in the profile.
- **Bar length** = the job's expected duration, on the same scale for every line: the
  longest job takes the full width.
- **Job ETA** = medians of the pending steps + what is left of the current step. Past
  its median, the current step is expected to run up to its p75 (and `+Xs` is shown).
  While a step with no history is still to run, the job ETA is never below the job's
  median minus its elapsed time. **Run ETA** = the
  largest job ETA, since jobs run in parallel (or the sum, with `sequential = true`).
- A queued job (no steps yet) uses the profile's steps.
- A run whose bar jobs were all skipped shows "all jobs skipped" (or
  "draft: jobs skipped" for a draft PR).
- Finished runs stay on screen for `linger_minutes` with their final result.

## Runners

Each job shows the runner that picked it up (`@build-01`; the provider's own runners
show as `@github` or `@gitlab`). Until a runner takes the job, `⏳` shows the
requested labels/tags (`⏳gpu·arm64`, without the generic `self-hosted`/`Linux`). At
the top, the `runners` line shows, for **all** PRs (regardless of the filter), who is
busy with what, how many jobs run on provider runners and how many wait for a runner,
per label. A run that only has jobs without a runner shows "waiting for runner …"
instead of the ETA.

This comes from each job's data, with no extra permissions. The list of idle or
offline runners would need admin rights on the repository and is not queried.

## Merge status

Under each PR/MR run, a `merge` line says what still stands between it and the merge,
besides the checks, and the run's header shows the most pressing item:

```
  ▶ #42 feat: add export to CSV                    ✎ changes · 5m12s · ETA ~6m30s
      lint    ███████████████▓▓▒▒▒░░░░ ▶ Run linter 0m40s/1m10s · ~3m02s left
      merge   ✎ changes requested by @bob · ✓ approved by @carol · 3 open threads
  ✓ #37 fix: handle empty config                               ⚠ conflict · 11m21s
      merge   ⚠ conflicts with main
  ✓ #35 chore: bump deps                                          ✓ ready · 8m02s
```

| Header | Meaning |
|---|---|
| `⚠ conflict` (red) | conflicts with the base branch |
| `✎ changes` (yellow) | a reviewer requested changes |
| `↓ behind` | the branch must be updated with the base before merging |
| `✓ ready` (green) | checks finished green and the provider says it can be merged |

- Conflicts and requested changes show even while the pipeline runs (they block the
  merge either way); `✓ ready` and "review required" only once the checks finish.
- The `merge` line only shows when there is something to act on; a PR with several
  workflows gets it once, under its first run. Runs without a PR have none.
- GitHub: one GraphQL call per minute (~2 points of GraphQL's own 5,000/hour budget),
  repeated right away when a run finishes. GitLab: read from the MR list already
  polled, no extra call; it has no approver names nor the number of open threads.
- While the provider is still computing mergeability, nothing is shown until the
  next refresh.
- `merge_status = false` in `.ci-pulse.toml` turns it off (and the call with it).
- `b` in the panel (or `--blocked`) shows only blocked PRs: failed checks, or a
  `merge` line to act on (conflict, behind, changes requested, open threads, or a
  review still required after the checks). Runs without a PR are hidden.

## Historical profile

`gh ci-pulse calibrate` computes, per job and per step, the **median** and **p75**
duration of the last `profile.runs` **successful** jobs (successful steps only). Where
the durations come from (`--source`):

- `history`: the local [history](#history-and-metrics-gh-ci-pulse-metrics), which the
  panel fills as runs finish. No API calls, takes a second, and counts the successful
  jobs of failed runs too.
- `api`: the workflow's last green runs, fetched from the API.
- `auto` (default): the history when it has at least 10 successful jobs of the
  workflow, else the API. `c` in the panel and **Recalibrate profile** do the same.

A step not seen in the last 3 jobs of its group has left the workflow and is dropped.
Recalibrate when the CI changes or to refresh the numbers. When a step on screen ran
but is not in the profile, the footer says `⚠ profile stale` and, with the history on,
the panel rebuilds the profile from it by itself (at most every 10 minutes). Without the
history, a weekly schedule works well (cron, launchd or Task Scheduler):

```sh
0 8 * * 1  cd ~/my-project && gh ci-pulse calibrate >/dev/null
```

**Runner class:** the profile keeps provider runners (`github-hosted`,
`gitlab-hosted`) and `self-hosted` apart, because the same step may take twice as
long on your own runner. A class with fewer than 3 samples falls back to the
all-runners aggregate (`*`). There is no level per self-hosted machine: tried on a real
history, each runner's own medians predicted worse than its class's, because a job's
spread on one machine (load, caches) is larger than the gap between machines.

By default the profile lives in the user cache folder (see [Files](#files)). To share
it with your team, set `profile.path` in `.ci-pulse.toml` (relative to the repo root)
and commit the file.

## History and metrics (`gh ci-pulse metrics`)

The panel records in SQLite every run it sees finish (run and all jobs completed),
with each job's runner, queue time, duration, result and steps. For the past, `sync`
fetches finished runs from the API. One database serves every repository (`repo`
column), one per provider (`gh ci-pulse metrics path` shows where).

`sync` remembers which days it listed in full (a day counts once its runs had 6 hours to
finish), and the reports use that: `metrics`, `metrics html` and `usage` say which days
of their period were never synced, with the command that fills them, in the terminal
and as a banner on the HTML page. The pages also end with the command that generated
them. History filled only by the panel shows as not synced, since the panel misses what
finishes while it is closed.

```sh
gh ci-pulse metrics sync --days 30        # workflows in the .toml; --all-workflows for all
gh ci-pulse metrics                       # report: runners, jobs per runner, failures
gh ci-pulse metrics html                  # the same history as charts, in the browser
gh ci-pulse metrics --days 7 --job "Unit tests"
gh ci-pulse metrics export --out ./csv    # tables and views as CSV
gh ci-pulse metrics query "SELECT * FROM v_runner_summary"
```

The report shows, per runner: jobs, successes, failures (and how many were
**infrastructure** failures: runner preparation, containers, checkout/setup or a lost
runner; on GitLab, from `failure_reason`), cancellations, success rate, busy time and
median queue time; per job × runner: median, mean and p75 of green jobs; and the
steps where self-hosted runners fail most.

**Sync cost:** 1 call per finished run not yet recorded (plus the listing, day by
day, because the GitHub API caps each filter at 1000 results). Recorded runs are
never fetched again, so a daily sync only costs one day. Sync stops when the token's
remaining quota drops below `--rate-floor` (default 1000), and whatever is left goes
into the next one. Re-runs record the jobs of every attempt.

**For dashboards:** open the file in Grafana (SQLite plugin), Metabase, DuckDB or
Datasette, or export CSV. Raw tables (`runs`, `jobs`, `steps`, ISO UTC timestamps)
and aggregated views, recreated on every open:

| View | One row per |
|---|---|
| `v_jobs` | job + run data (event, branch, PR, actor), local `day`, `outcome`, `failure_kind` (`infra`/`code`) |
| `v_runner_summary` | runner: jobs, success, failure, infra failure, cancelled, rate, busy, avg queue |
| `v_gate_by_runner` | job × runner: n, success/failure, avg/min/max green duration, queue |
| `v_step_by_runner` | step × runner: avg green duration, failures |
| `v_runner_daily` | day × runner: jobs, failures, busy time |
| `v_failed_steps` | runner × job × failed step, with its kind |
| `v_billable_daily` | day × runner class: minutes rounded up per job (as GitHub bills) |
| `v_run_daily` | day × workflow: runs, success, failure, re-runs, avg duration |

Turn off recording from the panel with `[metrics] enabled = false`; `[metrics] path`
changes the file.

### Charts (`metrics html`)

`gh ci-pulse metrics html` writes one self-contained HTML file and opens it in the
browser (`--days 30` by default, `--out file.html` to choose where, `--no-open` to only
write it). It needs no server or internet connection and can be sent to someone as is.
By default it goes to `reports/<owner>__<repo>.html` in the user data folder.

- **Filters** in one row on top (period, workflow, gate, runner class, runner, and
  whether to split by runner or by runner class) re-slice every chart and number below.
  The period is a row of pills (everything in the file, last 24 hours, 7 days, 30 days)
  plus **Custom**, which picks a first and last day (both included) within the file's
  window: handy to compare the days before and after a pipeline change.
- **Summary**: jobs, success rate, infrastructure failures, queue time, self-hosted busy
  time and provider minutes (rounded up per job, as billed).
- **Gate duration**: median of each gate per runner, with a line out to the p90 (9 in
  10 jobs finish by then). Green jobs only, so a failure cut short does not make a gate
  look fast.
- **Trend**: one small chart per gate with its median over time and a band up to the p90.
- **Runners**: queue time per runner, and busy time over time stacked by runner.
- **Failures and steps**: failures per gate (code against infrastructure) with the
  failure rate, the steps that fail most, and each gate's time split into its steps,
  per runner. The step split uses the latest 150 green jobs of each gate × runner.

Every bar chart has a **Sort** menu next to its **Table** button: fastest or slowest
median (or p90) first, most jobs first, or by name; the table follows the same order.
On the gate duration chart it ranks the runners inside each gate, and hovering a bar
shows its place in the gate and how far it is behind the fastest runner (the table has
the same as **Rank** and **vs fastest**). The step breakdown ranks runners on the steps
shown, so picking one step in its legend ranks them on that step alone.

Each runner keeps one colour across the page, however many runners there are. Click the
legend entries to compare: the first click shows only that series, the next ones add
(or take out) others, and **Show all** clears the pick. Runner legends filter the whole
page (the **Runner** dropdown shows "N selected"); the step and failure-kind legends
filter only their own chart.

Medians and p90s are computed in the page, from the jobs it carries. Every chart has a
**Table** button with the same numbers, and the page follows the system's light or dark
mode (the button at the top switches it). Runner names lose the `runner_strip` patterns
and steps the `hide_steps` ones, as on the panel. The page needs history: keep the panel
open (it records runs as they finish) or run `metrics sync` first.

### Hosted vs self-hosted usage (`usage`)

`gh ci-pulse usage` (also `gh ci-pulse metrics usage`) answers "how much ran on the
provider's runners, how much on ours, what did it cost and what did the self-hosted
runners save", and, split into named phases, "did that CI change make the gate faster,
and at what machine cost". It first fetches the days of the period that no sync has
listed yet (today always, until it settles), then reports from the history; days
already synced cost no API call. `--offline` skips the fetch and reports what the
history has, flagging the days never synced.

```sh
gh ci-pulse usage --since 2026-12-01 --workflow test.yml
gh ci-pulse usage --since 2026-12-01 --until 2026-12-22 --price-per-hour 0.36 \
    --phase "before=2026-12-08T03:23" --phase "sharded=2026-12-17T18:20" \
    --gate '^Tests' --html usage.html
```

- **Window**: runs *created* from `--since` to `--until` (both days included; default
  the last 14 days), every workflow or only `--workflow`.
- **Hosted vs self-hosted**: a job is self-hosted when its labels say `self-hosted` or
  its runner is not one of GitHub's (`GitHub Actions <n>`). Jobs that never got a runner
  (skipped) do not count.
- **Cost**: each hosted job rounded up to the minute, as GitHub bills, times
  `--price-per-hour` (default `[metrics] price_per_hour`, else 0.36 USD). *Avoided* is
  what the self-hosted jobs would have cost on hosted runners at the same price.
- **Per day, per runner and per job**: hours on each side and the self-hosted share;
  runners show their last job, and self-hosted runners silent for 2+ days are flagged
  idle (a machine that went offline). Matrix legs merge (`Tests shard 3/4` →
  `Tests shard N`).
- **Phases** (`--phase NAME=YYYY-MM-DDTHH:MM`, repeatable, UTC unless a zone is given):
  each run falls in the last phase started before it was created. Per phase: runs,
  hours and cost, *gates* (runs whose latest attempt has every job matching `--gate`
  green), gate time p50/p90 (run creation to the last gate job's end), machine time per
  gate (all jobs of that attempt) and median queue time on each side.
- `--html PATH` also writes a self-contained page (no scripts, no network; light and
  dark) with the same numbers as charts.

The fetch uses `--workers 4` parallel calls by default, waits out short (secondary) rate
limits and stops at `--rate-floor`, like `metrics sync`; completed runs already in the
history are never fetched again. If it fails (no network, no token), the report still
comes out, from the history, with the missing days flagged. The first run on a long
period lists every day once (one call per day, plus one per run not recorded yet).

### Demo mode (`demo`)

The same panel and reports over a made-up repository (`acme/storefront`), for a tour or
for screenshots that show nobody's code. It needs no login, no network and no
repository, and neither reads nor writes your configuration and history: everything
lives in a temporary folder removed on exit.

```sh
gh ci-pulse demo                          # live panel; jobs advance in real time
gh ci-pulse demo metrics                  # history report in the terminal
gh ci-pulse demo metrics html             # history charts (./ci-pulse-demo-metrics.html)
gh ci-pulse demo usage --html usage.html  # hosted vs self-hosted, before/after two CI changes
```

From a clone, without installing: `./gh-ci-pulse demo`. Each command takes its usual
options (`demo --columns 1`, `demo metrics html --days 60`).

## Configuration (`.ci-pulse.toml`)

Lookup order: `--config`, `<repo root>/.ci-pulse.toml`, and the personal file in the
user config folder (`<owner>__<repo>.toml`; see [Files](#files)). Examples in
[`examples/`](examples/).

**First run.** When none of them exists, `watch`, `calibrate` and `profile` build the
configuration themselves, as `init --global` would: they follow the repo's active
workflows that ran in the last 30 days (or, failing that, those that ever ran), pick
the bar jobs from the latest green runs and save the result in the personal file,
leaving the project untouched. It costs a few API calls once per repo. Edit that file,
or replace it with `init --workflow … --force`. `CI_PULSE_NO_AUTOINIT=1` turns this
off.

A file follows **one or more workflows** (`[[workflows]]`, each with its jobs and its
profile). Top-level keys apply to all of them; each `[[workflows]]` may override
them. With more than one workflow, each run shows its label (`[CI]`, `[Deploy]`). The
older format, with top-level `workflow` + `[[jobs]]`, is still accepted.

| Key | Default | What it does |
|---|---|---|
| `linger_minutes` | `20` | how long a finished run stays on screen |
| `interval_seconds` | `30` | seconds between API polls (top level) |
| `default_step_seconds` | `10` | weight of a step with no history |
| `hide_steps` | `["^Complete job$"]` | regexes of steps left out of the bar (and the ETA) |
| `runner_strip` | `[]` | regexes stripped from runner names on screen (e.g. `"^my-project-"`). Each one runs on the original name, so the order does not matter and overlapping prefixes like `"^ci-"` and `"^ci-linux-"` both apply |
| `merge_status` | `true` | PR conflicts and reviews under each run (see [Merge status](#merge-status)) |
| `density` | `"auto"` | layout: `auto` (compact below 90 cells per column), `full` or `compact` |
| `filter` | `"mine"` | whose PRs the panel starts with: `mine` or `all` (`--all`/`--mine` win) |
| `blocked_only` | `false` | start with only blocked PRs (`--blocked`) |
| `columns` | `"auto"` | runs side by side: `"auto"` or 1 to 4 (`--columns`) |
| `profile.runs` | `50` | green runs used for calibration |
| `profile.path` | user cache | where to write/read the profile (only with a single workflow) |
| `metrics.enabled` | `true` | the panel records finished runs in the history |
| `metrics.path` | user data folder | history database |
| `metrics.price_per_hour` | `0.36` | USD per hosted runner hour, for `usage` |
| `[[workflows]]` `file` | (required) | file in `.github/workflows/` (GitLab: `.gitlab-ci.yml`) |
| `[[workflows]]` `label` | the file | short name on screen |
| `[[workflows]]` `events` | `["*"]` | run events shown (`"*"` = any) |
| `[[workflows]]` `sequential` | `false` | jobs chained by `needs`/stages: the run ETA adds up the remaining jobs instead of taking the largest |
| `[[workflows.jobs]]` `name`/`alias` | generated by `init` | jobs shown as bars, in order; the others go on the compact line |

`gh ci-pulse init --workflow a.yml --workflow b.yml` builds the configuration from
each workflow's last 5 green runs: jobs that took 20 s or more in any of them become
bars, the alias is the first unused word of the name, the label is the workflow name
without any parenthesised part, and `sequential` is turned on when jobs do not
overlap in time.

A manually triggered deploy (`workflow_dispatch`, or "Run pipeline" on GitLab) is
grouped under whoever triggered it (and counts as "mine"); other runs without a PR
are grouped as `event · branch`.

## Files

| | Linux / macOS | Windows |
|---|---|---|
| personal configuration (and `*.local.toml` saved settings) | `~/.config/gh-ci-pulse/` | `%APPDATA%\gh-ci-pulse\` |
| profiles (cache) | `~/.cache/gh-ci-pulse/` | `%LOCALAPPDATA%\gh-ci-pulse\cache\` |
| history (SQLite) | `~/.local/share/gh-ci-pulse/` | `%LOCALAPPDATA%\gh-ci-pulse\` |

`XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and `XDG_DATA_HOME` take precedence on any OS.
GitLab files get a `gitlab__` prefix (and the history goes to
`metrics-gitlab.sqlite`), so they never clash with a GitHub repo of the same name.

## How it polls and what it costs

It polls the REST API with your CLI's token (nothing is installed in the repository
or organization, no pipeline is triggered and no CI minutes are used; it only makes
`GET` requests). One thread polls every `interval_seconds`; the screen redraws every
second from the latest snapshot, without calling the API.

Per cycle: 1 call per workflow to list runs + 1 per **running** run (jobs of a
finished run are fetched once) + the list of open PRs/MRs every 60 s (on GitHub,
plus one GraphQL call for their merge status, which has no ETag). Recording the
history costs no extra calls, except for re-runs (1 call for the earlier attempts).

**Conditional requests (ETag):** every response keeps its `ETag`; the next identical
call sends `If-None-Match`, and if nothing changed the server answers **304**. On
GitHub a 304 **does not count** against the token's 5,000/hour limit. In practice an
idle panel, or a run sitting in a long step, costs almost nothing; only calls whose
result changed are paid for. The footer shows `API: <left>/<limit>, <304s>/<calls>
free` (GitLab only reports the limit when the instance enforces one).

Ceiling on GitHub (with no 304s at all), at a 30 s interval: ~180/h idle, ~420/h with
3 runs in progress, ~1,300/h with 10. The limit is per user and shared with
everything else that uses your `gh`.

**When the quota runs out** (403/429 with the quota at zero, or a secondary limit),
the panel keeps the last data it has and says so on a yellow line under the header:
data frozen since when, and when polling resumes (the reset time the API gave, or
one minute for a secondary limit without `Retry-After`). Until then it makes no API
calls at all, `r` included, and the elapsed times of running jobs are estimates.
Polling resumes by itself after the reset. `metrics sync` stops at the same point
and leaves the remaining runs for the next sync.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m ci_pulse --help        # run straight from the clone
```

Layout: `api.py` (client base: CLI call, ETag, rate limit), `github.py` /
`gitlab.py` (one per provider; GitLab is translated into GitHub's shape),
`providers.py` (provider detection), `paths.py` (per-OS folders), `_toml.py` (TOML
reader for Python < 3.11), `profile.py` (calibration, pure), `metrics.py` (SQLite
history, sync and report), `model.py` (display state, pure, takes `now`),
`render.py` (ANSI), `settings.py` (the settings overlay), `tui.py` (alternate screen
and keyboard, POSIX and Windows), `dashboard.py` + `dashboard.html` (`metrics html` page), `usage.py` (`usage` report:
hosted vs self-hosted, pure, plus its HTML), `cli.py` (commands).

### Releases

Commit messages (or squash-merge titles) follow
[Conventional Commits](https://www.conventionalcommits.org/): `feat:` bumps the minor
version, `fix:` the patch, and `feat!:` / `BREAKING CHANGE:` the minor too while below
1.0. `docs:` goes into the notes; `ci:`, `test:`, `chore:` and `refactor:` do not.

After the tests pass on `main`, [release-please](https://github.com/googleapis/release-please)
keeps a "release x.y.z" pull request open with the version bump and the
`CHANGELOG.md` entry. Merge it when you want to release: that tags `vX.Y.Z` and
publishes the GitHub Release with the notes. The version lives in `pyproject.toml`
and `ci_pulse/__init__.py`; do not edit it by hand.

## License

[MIT](LICENSE)
