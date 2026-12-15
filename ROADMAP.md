# Roadmap

Agreed with the owner; confirm scope and order before starting a round. Details of what was built are in the
README and the git log; this file keeps what's next.
Last updated 2026-10-31 (latest release 0.10.1; design round from `studio-design-review.md`; network-break recovery;
review polish round on branch `claude/polish`).

## Released
- **0.9.0** (2026-10-14) – Workload, SQL Editor tabs/history/SELECT builder, Security and Config views (read-only),
  Cluster Monitor and Query History extensions, pytest + Playwright suite.
- **0.10.0** (2026-10-14) – SAS in the Workspace (Viya REST client, SAS/CAS sources, Run as PROC SQL / FedSQL /
  CAS, pushdown verdict), several Viya connections, Security changes from the GUI, Cluster Monitor Health /
  History / Backups, SAS EP tuning, table skew, streaming results, ~3× faster start-up, crash back-off, safe
  state files on Windows, password moved out of Claude's config, GitHub Actions.
- **0.10.1** (2026-10-14) – SAS autocomplete fetches columns itself (case-insensitive), SAS session no longer
  restarted on a missing table, Viya connection retries, SAS tests opt-in (`--sas`).

## Since 0.10.1 (committed, not released – 0.11.0 planned the week of 2026-11-02: Jonas tests Monday, fixes, release before the Zeus deploy)
- **Load file into table** (2026-10-30, branch `claude/load-file`): Schema Explorer (database / table header) and the
  SQL Editor tree. Large Open dialog on This computer; detected encoding (UTF-8 / Windows-1252 / Latin-1), delimiter,
  quote, header, NULL markers (SAS `.`), decimal comma, date / time formats (SAS DATE9 / DATETIME too); 200-row preview;
  new table with an editable CREATE TABLE (conservative types, SORT KEY on a date, SHARD KEY on a unique id) or append
  with a by-name mapping; review = confirmation with the engine chip; above `SINGLESTORE_MCP_LOAD_LIMIT_MB` (100) a
  CREATE PIPELINE template (S3 / Azure, placeholders) and a second confirmation. Every row checked locally first (bad
  rows: line + reason, skip on request), then `LOAD DATA LOCAL INFILE ':stream:'` (UTF-8 TSV, all or nothing,
  `SKIP ALL ERRORS … ERRORS HANDLE` for the cluster's own refusals) or batched INSERTs in one transaction; Cancel
  aborts / rolls back and removes a new empty table; a network break is never re-sent ("may or may not"); row count
  checked; history entries. Off in server mode. Code: `apps/load_file.py`, `apps/vendor/s2-load-file.js`.
- **Reshard script** (2026-10-30, branch `claude/reshard-dropview`): Schema Explorer Distribution tab, next to a
  simulation result, "Change shard key…" – a SQL script that never runs (Copy / Open in SQL
  Editor / Save as .sql, the Security basket's code now shared in `shared.js`): CREATE TABLE `<t>__reshard` from the
  real SHOW CREATE TABLE with only the SHARD KEY replaced, INSERT … SELECT (+ AGGREGATOR SYNC AUTO_INCREMENT), row-count
  and skew checks, the two-step rename swap, `-- DROP TABLE <t>__old`; warnings filled in (size ×2, pipelines with
  STOP / START, views and grants by name, existing work names, duration from the simulation, quiet window); unique
  keys without the new key refused (error 1744). Checked in the 9.0 docs and on 9.0.40 in `test`: no RENAME TABLE /
  atomic swap, renames keep dependent views working by name, AGGREGATOR SYNC refuses a backquoted table name (error
  1103 → database-wide sync). Code: `reshard.py`, `schema_explorer_reshard_script`.
- Security: **Drop view…** for column views (the "Grant columns (view)" form lists the views on the table; also next
  to views in a user's effective privileges and a role's privileges): preview lists the grants that go, which are
  revoked first (the docs don't say DROP VIEW removes them), then DROP VIEW; typed name to confirm, or into the
  script basket; creator / SUPER check (docs). New app-only `security_views`.
- Security: **SQL script instead of Run** – Copy / Open in SQL Editor / Save as .sql, script basket, password
  placeholder, works without change privileges.
- Security (not committed yet): **password change** (own password via SET PASSWORD without ALTER USER; optional
  update of the saved connection), **lock / unlock**, **failed-login lockout**, **REQUIRE SSL / NONE** (lock-out
  warning without TLS), **column grants through a view** (9.0.40 accepts `GRANT SELECT (cols)` but grants the
  whole table); REQUIRE SSL no longer shows as a privilege / in "revoke all"; user details reload after a change.
- SQL Editor: **open and save files on SAS Viya** – SAS Content and SAS Server (Compute file system), version
  check before overwriting, tabs remember their Viya file.
- Open / Save as as a **large dialog**; typing in its filter no longer jumps to the file name.
- Notebook: **Open / Save as as the same large dialog** (Escape closes; small prompts stay inline). **Interrupt**
  now stops a long `time.sleep()` on Windows (the kernel start-up code also sets CPython's SIGINT event); calls
  waiting in C (network read, lock, C loop) can't be interrupted on Windows, so after 5 s the cell offers
  **Restart kernel**, and a restart no longer waits behind such a cell.
- **CodeMirror sent once per Workspace**: vendor blocks are marked and `app_page(vendors=…)` leaves out the ones the
  Workspace already has – the Notebook's page after the SQL Editor 650 K → 72 K characters (perf/startup.py,
  `startup-20261016-*-before/after-vendor-cache.json`); standalone pages unchanged.
- Cluster view's **first open doesn't wait 1 s** for a CPU baseline: the metrics sampler reads one ~8 s after start
  and keeps it fresh (also in the process that skips the stored sample); no extra round trips on Workspace open (7).
- **Trend alerts** from the metrics History: disk projected full within 14 days, memory reaching max_memory within
  3 days (steady 24 h climb, days editable); History tab **Export CSV**.
- Tests: the flaky Cluster Monitor UI test was an app race (a re-render between mousedown and mouseup lost the click;
  renders now wait while a button is pressed) – 10/10 after, 2 of 8 failed before; UI fixtures moved to
  `tests/conftest.py`, so `tests/` and `tests/ui/` files mix in one call (pytest 9 built a second `tests/ui` node);
  SAS sign-in for the tests explicit (`S2_TEST_SAS_SIGNIN`, see README → Testing).

- SAS libraries (not committed yet, 2026-10-16): **SS / S2 badges** for SingleStore caslibs (SpeedyStore vs
  standard connector) and libnames; **automatic S2 libname** in the Workspace's SAS session from the active
  SingleStore connection (NOSOURCE, password never in log/history, re-assigned on connection/token change, can be
  turned off); **Show code** for a library / caslib (LIBNAME, CASLIB, table.addCaslib with placeholders);
  **SAS 9 libraries via SAS/CONNECT** (sign-on code per Viya connection, remote library services, SAS 9 source in
  the Schema Explorer; tested against CAUKI).
- SQL Editor SAS runs, round 2 (not committed yet, 2026-10-16): **Stop** for long SAS runs (Compute job cancel with
  the job's ETag / session cancel; CAS action cancel; partial log; "Restart SAS session" when the cancel doesn't
  work), time limit 4 h (`SINGLESTORE_MCP_SAS_TIMEOUT_MIN`, was 15 min); runs in the background with a **queue**
  ("waiting for the SAS run in tab X"); **per-tab SAS Viya connection** (one Compute/CAS session per connection;
  switching the active one restarts nothing); **paging** of SAS results (per-tab result tables, Compute data API
  start/limit, CAS `table.fetch` from/to, PROC SQL keeps 100,000 rows) and of confirmed SingleStore writes
  (streamed, sent once); **FedSQL pushdown SQL text** from DRIVER_TRACE=SQL on the automatic S2 library;
  **Find in Query History** opens the plan-cache entry for short queries; **tree source switch** (SingleStore /
  SAS / CAS) and language switch on tree use (asks when the tab has text).
- File browser and reshard (not committed yet, 2026-10-16): **rename / delete** in the file browser (This
  computer, SAS Content, SAS Server; one item in its folder, typed name for a folder, empty folders only, ETag /
  modified-time checks, protected roots and shortcut folders); SQL Editor tabs and Recent **follow a rename** (also
  tabs not loaded; a renamed Viya file's new version is handed over) and keep a **deleted file's text unsaved**;
  **Notebook Open / Save as on SAS Content / SAS Server** (`.ipynb`, `application/x-ipynb+json`, version check);
  **Security basket Save as .sql → choose the location**; Schema Explorer **reshard simulation** (Distribution
  tab: candidate shard key, optional sample, predicted vs current skew; the docs' PARTITION_ID() query, on a click).
- Browser tabs survive restarts (not committed yet, 2026-10-16): the browser view's **port and token are kept**
  per MCP client (`browser_address.py`: a slot lock held by the supervisor, `~/.singlestore-mcp/browser/slot-<n>.json`)
  and the next server listens on them at once (waits up to 15 s for its predecessor); the page **reconnects** (holds
  calls, "Reconnecting…", retries up to 60 s, `visibilitychange`/`online` retry at once; only read-only/idempotent
  calls are re-sent) and otherwise shows **Session ended** (app removed, polling stopped; unsent SQL Editor drafts kept
  in sessionStorage and saved after reconnecting); **Connections → Reset browser links** rotates the token; the
  standalone workspace reuses its address from `workspace.json`.
- SAS session pre-warm (not committed yet, 2026-10-23): when the Workspace opens (and when the active SAS Viya
  connection is switched, saved or signed in to) the **SAS session starts in the background** (`sas_prewarm.py`:
  Compute + automatic S2 libname + startup code, then CAS; never prompts; skips when not signed in / unreachable);
  a run or library list during the warm-up **waits for the same session** ("Waiting for the SAS session to
  start…"); **keep-alive** every 4 min while the Workspace is open (`GET …/sessions/{id}/state` resets Viya's
  `sessionInactiveTimeout`, 900 s on Zeus – checked: a 60 s session kept alive by state GETs for 200 s, its twin
  without them ended), an ended session is restarted in the background; **status badge** in the SQL Editor's SAS
  header and the Schema Explorer's SAS sources; per-connection setting (default on) and
  `SINGLESTORE_MCP_SAS_PREWARM=0` (the test suite's default). SAS 9 sign-on stays lazy.

- Faster Workspace open (not committed yet, 2026-10-26; README → Testing → Performance has the table):
  `sql_editor` **reads the editor's schema ahead** (the database given, else the active tab's draft database, else
  the first user database; the editor's first `sql_editor_schema` within 30 s gets it) – browser view link → schema
  tree 1.13 → 0.64 s; the Workspace asks for the **tab list on tool input** (with `sql_editor`, not after it); the
  browser host sends the app's **opening call while the page loads**; the **standby opens the server's database
  connections ahead** (`preconnect.py`, COM_PING every minute, at most an hour, password logins) – restart_server →
  usable 1.95 → 0.84 s; servers start with the **base Python directly** (no venv launcher: 4 Python processes per
  Claude session instead of 6); the **SAS pre-warm starts from `sql_editor`** (0.75 s after it answers) instead of
  only ~1.5 s after the page painted; a SAS **token renewal no longer blocks settings reads** (own lock: a slow SAS
  Logon held up every SAS call, e.g. 12 s behind a proxy).

- Design round "SAS SpeedyStore Studio" (not committed yet, 2026-10-26; review: `../studio-design-review.md`,
  screenshots before/after in `../studio-design-review/after/`):
  - **Where code runs**, everywhere SQL or code runs: Run buttons say the target in words ("Run on SingleStore ·
    prod", "Run in SAS Compute · Zeus", "Run in CAS · Zeus"; short "Run · S2" on narrow widths), *Run as* has a visible
    label, the status line says "Running on SingleStore… / in SAS Compute… / in CAS…", results, the run history and
    notebook cells carry an engine chip (`S2.engineChip`) with the connection, SAS runs on SingleStore libraries the
    pushdown outcome ("→ pushed down to SingleStore: full / partial / none"); the run history stores the connection and
    the pushdown verdict; Query History says "ran on SingleStore, sent by CAS / SAS Compute / SAS (embedded process)".
  - **Top 10 quick wins** done: product name + mark in the rail and the titles (browser tab "SAS SpeedyStore Studio",
    favicon: also the first-load 404); the editor's corner language chip removed (the Run button names the engine);
    CPU chart end labels fit the card; dark-mode contrast ≥ 4.5:1 for the primary button, count pills, alert badge,
    Run-as / SS / S2 colours (tokens in shared.css, `tests/test_contrast.py`); Open / Save as is a real modal
    (`S2.modal`: role=dialog, aria-modal, focus inside, Tab trapped, Escape anywhere, focus back) with a title and ✕;
    SQL Editor / Notebook as a flex column (a wrapping header no longer scrolls the page); labelled refreshes
    ("Refresh all / database / library", "Refresh usage / trends") and "Clean up work tables…"; Notebook "■ Interrupt"
    and "Restart kernel" with labels; one "Ask Claude" (`S2.askClaudeButton`, sparkle, secondary) in every view.
  - Small bugs: Config's last column (narrower category / value columns, labelled filters "Category / Sync /
    Settable"), "Click a point" under the p95 line chart, `--s2-accent`, badge case (Active, Open, Base table,
    Columnstore), focus ring on every button, toast live region created at start.
  - **Presenter mode** (rail "Present", `&present=1`; remembered per browser): ~20 % larger, connection names / hosts /
    IPs / users / e-mails / Viya addresses masked as "Connection A", "host-1", "user1", "viya-1" in every view
    (`S2.presenter`, labels from `presenter_labels`), query results and editors left as they are.
  - **Studio's own queries** hidden in Cluster → Queries and Query History unless "Show Studio's own queries" is
    ticked (`history_store.is_studio_query`: `/* s2-… */` marker, system-view reads, session checks).

- Network breaks without a restart (not committed yet, 2026-10-27; README → After a network break): `netguard.py` –
  short TCP keepalive on every cluster / Viya connection (10 s + 3×5 s instead of Windows' 2 h) and bounded connects
  (10 s TCP, 20 s cluster login); a watcher (2 s) that closes connections opened from a local address the route no
  longer uses (VPN on another gateway) and notices sleep / resume; idle pooled connections pinged (≤ 3 s) after such an
  event; a full pool waits ≤ 2 min; readable "… reconnects by itself" errors; a write cut off mid-way is never re-sent
  ("may or may not have run"); kept-alive Viya connections replaced after an event, a silent GET retried fresh; SAS
  sessions Viya ended meanwhile restarted with a one-time notice; SAS pre-warm retries after 10 s / at once on
  `online`; a token renewal over a dead network keeps the sign-in; notebook kernels reconnect at the next cell;
  health probes while down; Workspace line "Connection to SingleStore lost – retrying…" (`connection_health`) and
  `s2-reconnected` to the views. Tests: `test_network_recovery.py` (offline, fault proxy + fake MySQL / Viya, MCP
  protocol), `ui/test_network_ui.py` (cluster through a fault proxy).
- SQL Editor (not committed yet): **Ask Claude speaks the tab's SAS dialect** – the question carries the tab's
  language, library / caslib, tables and known columns, and once per session and language a SAS guide
  (`sas_guide.py`, rules checked in SAS); the **SAS function matrix** (`data/sas_functions.json`, SAS/ACCESS's own
  function map + every function run in PROC SQL / FedSQL / CAS with the pushdown verdict; `scripts/sas_functions.py`
  re-verifies and renders the README table) feeds the guide and a new pre-run **Check the functions** bar
  (unsupported functions, functions that stop pushdown on SingleStore libraries); explicit pass-through
  (`connect` / `disconnect`) no longer asks for confirmation; the FedSQL Pushdown verdict is *Pulled* when the
  driver trace shows only plain table reads (the plan claimed *Push Down* for GROUP BY + ORDER BY / LIMIT); every
  Compute run resets syntax check mode / `&SYSCC` (one failed DATA step made all later runs of the session fail).
  Measured: 15 / 80 → 80 / 80 of the assistant's answers run (README). Tests: `test_sas_guide.py`, `test_assistants.py`
  (`--assistants --sas`).

- Installer and desktop shortcut renamed **SAS SpeedyStore Studio** (agreed with Jonas 2026-10-30): the old
  "SingleStore Workspace" shortcut is replaced on the next install (pin it again if it was pinned); the shortcut's
  icon is the Studio mark (`scripts/studio.ico`, rendered by `scripts/make_studio_icon.py`). Program folder and MCP
  tool names unchanged.
- Design review polish (branch `claude/polish`, 2026-10-30; IDs from `../studio-design-review.md`):
  - **Empty states**: the SQL Editor's empty results pane offers example queries (B-2: "Top 10 cars by MSRP" when the
    database has CARS, "Rows per table in <db>" from TABLE_STATISTICS, the same cars query as PROC SQL with a SAS Viya
    connection; a click puts the SQL in and runs it; the keyboard hints folded into "Keyboard shortcuts"); Workload with
    no workload explains it in three steps with From history as the primary button and a sample workload on CARS (L-4).
  - **Result grids** (V-5): thousands separators in numeric columns (every digit kept; years / ids / codes ungrouped),
    a "#" column in the SQL Editor's grid; Export CSV and a copied selection keep the raw values (`S2.cellNumber`,
    `S2.rawCopy`); the Query Grid formats the same way.
  - **Toasts** (I-2): errors stay until dismissed (role=alert, "Error:"), info hides after 3.5 s but waits while
    hovered / focused, a ✕ on each, at most five, top centre while a dialog is open.
  - **Colour plus text** (A-5): Config's "changed" chip, Security flag severity as ▲ / ●, "▲ Errors" on a failing
    pipeline card.
  - **Keyboard**: arrow keys / Home / End in every tab bar (I-4; the focus stays on the tab through the redraws);
    the SQL Editor's tree has a roving tabindex, arrow keys, and shows a row's actions on focus (I-3).
  - **Buttons**: one danger style (`.s2-btn.danger`, `--s2-danger`, V-2); Security's account buttons one size with
    the rare ones under "More ▾", one "Change ▾" menu per table row (V-3, `S2.menuButton`).
  - Schema Explorer stat cards wrap instead of cutting off, Created shows the date (time in the tooltip) (L-2).
  - **One SAS session state** (C-3, bug 7): the badge says "starting… N s" while a view's library list starts the
    session (`sasSessionWatch.busy`, `started` from sas_prewarm); Connections re-reads the sign-in when shown again.
  - **Renders held while a button is pressed** in every view with timer re-renders (`S2.holdWhilePressed`: Cluster,
    Alerts, Pipelines, Query History, Security, Workload).
  - Tests: `tests/ui/test_polish_ui.py`, `test_contrast.py` (danger), `test_static.py` (render guard),
    `test_sas_prewarm.py` (`started`).
- Notebook **"Python in SAS" cells** (branch `claude/python-in-sas`, 2026-10-30; README → Notebook → Python in SAS
  cells): a new cell kind (`%%sas_python` + `metadata.singlestore.kind`) whose code runs as `PROC PYTHON` in the
  Workspace's SAS Compute session of the active SAS Viya connection (`sas_python.py`; `notebook_sas_python` /
  `notebook_sas_python_status`, the SQL Editor's `sas_runs` queue, pre-warmed session, `sas_stop`), so Python state
  persists between cells and WORK is shared with the SQL Editor's SAS runs; "Restart SAS session" in the header clears
  it. Output from the log: stdout without the `>>>` echo / NOTEs / page titles (`ls=max`, wrapped lines joined),
  tracebacks with `<cell>` line numbers, SAS ERROR / WARNING lines, ODS output via an ODS HTML5 file in WORK (inline
  SVG / images, read back through the Compute file API), the log collapsed; "Starting Python in SAS (first call ~8 s)…"
  until Python runs in the session; `endsubmit` refused, indentation removed. "SAS helpers" on the cell lists the
  `SAS` object's methods (checked with `dir(SAS)` on Zeus) and says to keep data on the server. Works without local
  kernels: in server mode the Notebook stays in the rail with Python in SAS and Text cells only. Ask Claude knows the
  kind (```sas_python blocks). Tests: `test_sas_python.py` (offline, logs recorded on Zeus in
  `tests/data/proc_python_logs.json`), `test_sas_python_viya.py` (`--sas`), `ui/test_pysas_ui.py`.
- SAS round (branch `claude/sas-round`, 2026-10-31; README → Schema Explorer / SQL Editor / Notebook):
  - **Load into this session** (CAS): Schema Explorer CAS source and the SQL Editor's CAS tree – `table.loadTable` into
    the Workspace's CAS session, session scope only (never promoted, same caslib and name, the caslib unchanged), size
    from `table.fileInfo`, optional WHERE / columns, a second yes for a copy above `SINGLESTORE_MCP_CAS_LOAD_CONFIRM_MB`
    (100) or of unknown size; **Unload** = `table.dropTable` of the session table (a global table is never dropped or
    replaced); after a CAS session restart **Load again** for what was loaded (`cas_loads.py`, `vendor/s2-cas-load.js`).
    Checked on Zeus with CARS: a **SpeedyStore caslib** (CSASDP) keeps the table live (`tableDetails`: TableLocation
    SINGLESTORE, 0 bytes of CAS memory; a WHERE on the load is ignored, columns apply) – the UI says "Live – queries
    run in SingleStore"; a **standard connector caslib** (SASDPSTD) copies it (TableLocation CAS, AllocatedMemory
    130 KB; WHERE / columns apply) – "Copied into CAS memory".
  - **FedSQL SELECT with a subquery** on a SingleStore library: runs as `select * from (<select>) as _s2q` in the
    CREATE TABLE (checked on Zeus: it runs and writes WORK itself; scalar and EXISTS subqueries go down whole as one
    statement, IN (select …) runs as a join in SAS with only its WHERE pushed - corrected in the 0.11 test, the
    Pushdown tab now says "partly" and suggests EXISTS or PROC SQL; the inner ORDER BY is dropped by SingleStore, so a top-level ORDER BY is
    repeated outside with the output names); the Pushdown tab says so; when the ORDER BY can't be repeated (an
    expression) the pre-run **Check the query** bar warns with the derived-table join rewrite (`sas_fedsql_check`). A
    top-level LIMIT already avoids the failure (FedSQL then doesn't push the CREATE TABLE) and is left alone.
    ODS OUTPUT of a plain FedSQL SELECT (`FEDSQL_Results`) also works but loses the formats; not used.
  - **Notebook SAS cells in the Workspace's SAS session** (`sas_cell.py`, `notebook_sas_cell`): the SQL Editor's
    session, queue, pre-warm, Stop and Restart SAS session, so WORK and macro variables are shared with Python in SAS
    cells and the SQL Editor; quiet preamble (session reset, ODS HTML5 in WORK, inline images), a guard that closes an
    open quote / step, the cell's own log only, error / warning counts, the S2 library's target named under the output;
    no local kernel needed (server mode: SAS, Python in SAS and Text cells). Older notebooks (`%%sas` + saved kernel
    output) open and run unchanged; saspy stays for Python cells that call `sas_session()`; `notebook_run`'s kernel SAS
    path kept for older callers.
  - Tests: `test_fedsql_subquery.py`, `test_cas_loads.py`, `test_sas_cell.py` (logs recorded on Zeus in
    `tests/data/sas_cell_logs.json`), `test_sas_round_viya.py` (`--sas`), `ui/test_sas_round_ui.py`.

- **Performance check of the weekend branch** (2026-10-31): `perf/perf.py` and `perf/startup.py` on `master` and
  `claude/weekend` – same within noise (warm latency, concurrency, large results, soak, cold start, restart, browser
  open); pages ~5% larger (polish, load file). New `perf/hub_load.py` for the hub (numbers in `deploy/README.md`,
  Sizing). It found the listen backlog: Python's default of 5 made a 6th simultaneous connection wait 0.5 s (Windows) /
  1 s (Linux) for a TCP retry – p95 530 ms at 5 calls a second for 10 users, now 57 ms. Hub, Studio (also the desktop
  browser view) and gateway servers queue 128 (`test_hub.py`).

- **Review round 2026-12-05** (committed, not tested against a cluster yet): saved statements / test captures; one
  `trace_guard` for every change of the event trace; pool leak and resend rules in `db.py`; desktop log rotation;
  workloads that write / trace only from the Workload view; one alert check per interval across processes; view
  races, stale state after a connection change and reconnect handlers; SAS run capture in the SQL Editor's
  SingleStore tab. **Check on Zeus:** a CAS action's capture (SpeedyStore caslib), a full-text test, a traced
  workload + capture at once.
- **Workspace round "ui-wide" 2026-12-05** (branch `claude/ui-wide`, not hand-tested yet): Home view (first in the
  rail) and the Ctrl+K command palette (also from inside a view and in the browser); Schema Explorer "Who uses it" tab
  (users, sources, top statements from the history store + plan cache); Create / Edit pipeline form in the Pipeline
  Monitor (server-built SQL, credentials masked as ***, confirm, optional TEST … LIMIT 10, Start as its own step);
  Export CSV + Ask Claude on the data tables (`S2.tableActions`); one danger confirmation (`S2.confirmDanger`),
  also in Query History and Alerts; `history_store.mask_secrets` also masks cloud keys, SAS signatures (`sig=`), Kafka
  passwords and every value in a pipeline's CREDENTIALS (stored rows masked again once).

- **SAS Viya probe** (2026-12-15, branch `claude/viya-probe`, offline tests + one run against Zeus; the panel not
  hand-tested yet): `viya_probe.py` checks that Viya answers real work (own Compute session with SAS code, own CAS
  session with actions, one VA report object rendered and read), every 5 min when turned on (Settings → Monitoring,
  off by default), with the active Viya connection's sign-in. Results in `probe.db`; the Alerts view's second tab
  shows per probe and period (day / week / month / 3 months) availability, median / p95 / slowest, a status strip
  and the response time per time bucket, the seconds per step, the failed runs and the latest runs; a
  failing probe is a `viya_probe` alert (`alerts.record_external`). The standalone version for a Datadog Agent is in
  `sas-demos/tools/viya_probe`.

## Backlog
- **SAS Viya probe, always on in the server version (needs a probe identity on the Viya side).** Today the probe runs
  in each user's Studio with their sign-in and stops with the idle stop (30 min). To probe around the clock the
  collector must run it, and the collector only has the SingleStore service account. Needs: a probe account (or an
  OAuth client with client credentials and a compute context with a shared account) from the Viya admin, its secret
  in the hub's Secret (`STUDIO_PROBE_*`), handed to the collector on stdin; then `probe_runs` in the repository
  (`repository.TABLES`, a `remote` read for the Studios' panel) and the Studios stop probing themselves, as with the
  alert checks. Also open: a UI test of the tab.
- **History tools round (2026-12-05, branch `claude/history-tools`)**: compare two tests, saved-statement slowdown
  alert, alerts checked by the collector in the server version, live top statements during a capture, test captures
  with a SAS Viya user (CAS sessions list + audit, by time). **Check on Zeus:** a VA report opened by another user
  during a capture with their user id (do the CAS session's action counts and the audit's `reportData` entries line
  up with the CAS SQL in the same seconds?); the slowdown rule on a saved statement made slow on purpose; the
  collector's checks with two users on the server pilot.
- **VA-session capture, what's left (needs an admin on Zeus).** What exists read-only (checked 2026-12-05): the CAS
  REST sessions list (`/cas-shared-default-http/cas/sessions`: every session's user, `actionCount`, `activeAction`;
  Jonas' account sees everyone's) and the audit service (`/audit/entries`: VA `reportData` create per data query,
  CAS table create / drop / update / promote with session id; near real time). Not there: each CAS action's *name,
  parameters and own start / end*. To get those, a CAS administrator would set the `App.cas.actions` logger above
  `Info` (e.g. `Debug` / `Trace`) on `cas-shared-default` (`builtins.log` / PUT `/cas/loggers/App.cas.actions`, or
  `logconfig.xml` in the CAS server's config for a lasting change), and the CAS server's log would need to be
  readable by the Studio (in Viya 4 it goes to the pod's stdout → OpenSearch in SAS Viya Monitoring for Kubernetes;
  there is no Viya REST endpoint for it, so OpenSearch read access for the Studio's account). Check the exact logger
  and the cost of the level with SAS documentation / SAS Technical Support before asking; nothing was changed on Zeus.
- **Entra login in the server version** (asked 2026-10-31): today Entra / browser-SSO connections are refused in server
  mode (they sign in on the server's machine). Option 1, no app registration: the device-code flow with the Azure CLI
  client (Studio shows microsoft.com/devicelogin + a code; refresh token kept encrypted). **Tested 2026-11-01 on the
  SAS laptop in Edge: works.** Token from the SAS tenant (v1, aud ossrdbms, exact-case `upn`, 80 min) with a refresh
  token, silent refresh OK, SingleStore accepted it (`current_user()` = the JWT user). On a phone it loops (Conditional
  Access: unmanaged device), so the Studio page must say "use your SAS laptop". Next: build it (one sign-in per
  connection, refresh token encrypted per user, renewal in the background, a clear message when it expires). Fallback
  if IT blocks device code later: the hub signs in with Entra (app registration, redirect `<public url>/entra/callback`).
  Each colleague still needs a JWT user matching their `upn` exactly.
**Design review – what's left** (`../studio-design-review.md`; IDs from there)
- Bigger ideas: a Home / overview start view (1), responsive tables with column priorities (3: L-6 Query text and
  L-7 Security flags off-screen at 1024 px), one design-token layer for font sizes and the remaining hard-coded
  colours (4: engine / source / AI tokens done), `S2.pageHeader` (5).
- Presenter mode, what it doesn't do yet: hide demo-irrelevant chrome (keyboard-hint paragraphs, env-var notes, C-6);
  inside Claude Desktop it's remembered only where the app frame may use browser storage (the browser view always
  remembers it); masking is text-based, so a customer name used as a *database* or table name is only masked when it
  is also a connection or user name.
- Open: B-3 (grouped rail, README view table), B-4 (jargon tooltips), V-1 (one primary per region; Connections still
  has several), V-6/V-7, V-9/V-10, L-3, L-5 (pipeline cards), L-9 (Trends 2×2 grid, nice duration ticks), L-10, C-2
  (pushdown verdict is now in the status bar; still opt-in "Show pushdown"; no "SAS EP" quick filter), C-7, C-8 (column
  comments as chips), C-9, C-10, I-5 (skeletons), I-7, I-8, A-1 (`--s2-text-3` under 4.5:1; comes from the host in
  Claude), A-3 (input borders).
- Left from the polish round: I-4's `aria-controls` / tabpanel pairs (arrow keys done); I-3 only in the SQL Editor's
  tree (the Schema Explorer's tree rows are buttons already); the file browser's Rename / Delete row actions still
  show only on hover / focus; Workload's Run / Saved runs / Compare switch is a pressed-button group, not tabs.
- Tests: Playwright's hit testing is off inside CSS-zoomed frames, so presenter-mode UI tests click with JS.

**Security**
- Ideas: `REQUIRE X509 / SUBJECT` (mutual TLS); `PASSWORD EXPIRE` / `ACTIVATE`; re-apply locks after a cluster
  restart (restarts clear them). Drop view: check on 9.0.40 (with a zz_test_ role) whether DROP VIEW alone removes
  the grants on a view – if it does, the REVOKEs before it could go.
- Audit view – needs an admin: `auditlog_level` (e.g. ADMIN-ONLY) in the Operator's `spec.globalVariables`, the
  node log files shipped (Fluent Bit) into a table; then an Audit tab with filters. Today: guidance tab only.

**SAS in the Workspace**
- SAS and Python in SAS cells, what's left: they always use the *active* SAS Viya connection (no per-notebook pin
  like the SQL Editor's tabs); S2 is the Workspace's automatic library (the active SingleStore connection's database),
  not re-pointed to the notebook's database (it's shared with the SQL Editor; a second libref per notebook database
  could be added); a run isn't stopped when its notebook tab is closed; ODS output is capped at 8 MB per cell; a SAS
  cell that leaves a `%macro` definition open isn't rescued by the guard (Restart SAS session).
- Ask Claude in SAS tabs (done, not committed – see "Since 0.10.1"): ideas left – a read-only SAS tool for the
  assistant (columns of any SAS table / caslib, `validate` a PROC SQL statement) so it doesn't depend on the columns
  the editor already knows; the "in the Claude chat" mode only gets the tab's language in the question, not the guide.
- CAS "Load into this session", what's left: the list of loads lives in the server process (a server restart forgets
  the "Load again" offer; the CAS session itself also ends then); SpeedyStore caslibs ignore a WHERE on loadTable
  (the dialog disables it – a WHERE-filtered *view* via `table.view` could do it if wanted); no size check for a load
  from the standard connector (CAS doesn't say – a `COUNT(*)` through the SingleStore connection could estimate it);
  Run all / batch FedSQL runs don't get the subquery pre-run check (single runs do; the server rewrites either way).
- Function matrix: re-run `scripts/sas_functions.py --verify` after a Viya / SAS/ACCESS update; rows for
  DATEPART / TIMEPART / HOUR … need a datetime column in the test tables; SQL_FUNCTIONS=ALL rows are from the engine's
  map, not run (the S2 library is assigned without it).
- FedSQL SQL text only for the automatic S2 library (DRIVER_TRACE is a LIBNAME option): libraries from the startup
  code could get `driver_trace=SQL …` in their own libname files if Jonas wants the text for them too.
- A second Compute session per connection (two tabs running at once) – today they queue; only if the queue hurts.
- SAS pre-warm: the keep-alive interval is fixed (4 min, the Workspace's poll); a compute context with an idle
  timeout under ~5 min would still lose its session between checks (read `sessionInactiveTimeout` from the session
  and poll faster if that ever matters). Optional: pre-warm a pinned tab's connection too, and the SAS 9 sign-on.
- SAS runs aren't stopped when their tab is closed (they finish in the background; Restart SAS session ends them).
- Automatic S2 libname: `authdomain=` instead of the password (needs a Viya admin to create the domain);
  TLS options for SAS/ACCESS to SingleStore if a cluster requires them (check the SAS/ACCESS docs – today the
  same options as the notebook kernels); a token connection (JWT / Entra) is untested against Zeus.
- SAS 9: the SQL Editor's "Run as" has no SAS 9 source of its own (the SAS 9 libraries are ordinary PROC SQL
  libraries once signed on from the Schema Explorer); "Show code" for SAS libraries the startup code assigned over
  SAS/CONNECT can't tell the remote libref (SAS reports the local one).
- Idea: show a tab's pinned SAS Viya connection in the Workspace tab bar (now in the editor's header and ⚙).
- File browser: rename / delete of several items at once, and moving between folders (today one item, in its own
  folder); a local delete goes straight away, not to the Recycle Bin.

**Load file into table – open items**
- Parquet and Excel (.xlsx): no reader among the dependencies (no pyarrow / openpyxl / pandas); .xlsx could be read with
  the stdlib (zip + XML, first sheet) if wanted; Parquet needs pyarrow (~100 MB) – decide before adding it.
- Server mode: upload from the browser (today the feature is shown as unavailable there).
- INSERT fallback: rows SingleStore refuses can't be skipped one by one (the transaction fails with the error and line
  range); LOAD DATA's `SKIP ALL ERRORS` covers it when local infile is allowed (it is on the test cluster).
- Gzip'd files (.csv.gz), several files at once, a fixed-width reader; type inference only sees the first 5,000 rows
  (a later value that doesn't fit is reported as a bad row – then widen the type in the CREATE TABLE).
- Presenter mode masks the path's user name and the connection like elsewhere; the CREATE TABLE text (a textarea) isn't
  masked (it only holds database / table / column names).

**Workspace / performance**
- Start-up, what's left (2026-10-26): a cold server is ~3 s of imports before the handshake, ~2 s of it the MCP SDK
  (its `__init__` loads the client, HTTP/auth and both protocol type sets) – an upstream issue, or a handshake the relay
  answers from a cache keyed by the code's file stamps (sends `list_changed` if the server's lists differ); each
  connection runs three `SET`s one by one (`SET NAMES`, extended types, vector format: ~0.4 s of its ~1.2 s) – a
  driver option or upstream change to send them as one; a sas_rest route learned "direct" (proxy skipped) is
  per process: a new server behind an `HTTPS_PROXY` that can't reach Viya waits for the proxy first again.
- singlestoredb compiles its Fusion SQL grammars on every start (~0.5 s of the connection import; no option skips
  it, also not on upstream `main`) – issue text ready for Jonas to file: `docs/upstream-singlestoredb-fusion.md`.

**SAS EP (with the SAS EP owners)**
- The fixed ~5 s wait before the EP's first SQL (no CPU or queueing in SingleStore; concurrent calls share one
  wait). Questions and hypotheses (DNS timeout / EP cold start / serialized step) are in the README.
- Re-check warm/cold split after lowering the trace threshold for a while; the daily `_hello_world` check fails
  because its output table exists (tell its owner).

## Server pilot (branch `claude/server-pilot`) – SAS SpeedyStore Studio for colleagues
Decided by Jonas 2026-10-30: colleagues (not customers), multi-user from the start, in SAS's network in the same
Kubernetes as the Zeus Viya, sign-in with SAS user + password via SAS Logon on Zeus (no Entra/SSO yet), notebooks off
in step 1, "Ask Claude" off by default (switchable later with an Anthropic / Foundry API key). Design background:
`docs/MULTI_USER_DESIGN.md` (local, not committed). How to run / deploy: [deploy/README.md](deploy/README.md),
[deploy/ADMIN-GUIDE.md](deploy/ADMIN-GUIDE.md).
- **Step 1 (built):** server mode for Studio (`studio_server.py`, `server_mode.py`: no stdio/Claude, encrypted file
  store with a hub-derived key per user, notebooks / Ask Claude / browser sign-ins off, "My files" = the user's
  folder); hub (`hub/`: SAS Logon Authorization Code + PKCE – own client with redirect or the `vscode` paste-the-code
  fallback –, one Studio process per user with the user's Viya token pre-loaded, proxy behind `/studio/`, cookies +
  CSRF, idle stop, max users, admin page, audit log, `/healthz`); `deploy/Dockerfile`; `deploy/k8s/` manifests;
  tests with a fake SAS Logon (`test_hub.py`, `test_hub_e2e.py`, `test_server_mode.py`).
- **Hardening (built 2026-10-30, branch `claude/hub-hardening`):** security review of hub + server mode, fixed with a
  test each: request smuggling (Transfer-Encoding / double Content-Length refused, GET bodies read), cross-site links
  can't pick the tool/args a Studio page runs on opening (Fetch Metadata), hub-only Studio routes (`hub/seed`) not
  proxied, sign-in rate limit per address (`STUDIO_LOGIN_RATE`), last `X-Forwarded-For` hop, `__Host-` sign-in
  cookie, 120 s client read timeout, TLS file paths of a connection only from the user's own folder. Robustness: a
  crashed or hung Studio (health ping every 30 s, call timeout `STUDIO_PROXY_TIMEOUT` + failed ping) is restarted at
  once and the page says "Your Studio is restarting" / reconnects; crash loop guard (3 in 5 min); idle stop waits for
  calls in flight; a crashed Studio doesn't hold a `max_users` place, admins may start one more; shutdown stops all
  Studios at once (≤10 s). Memory measured (hub ~36 MB flat, ~145 MB per Studio, ~210 MB per notebook kernel; K8s
  request 3Gi); admin page memory includes the process tree. `studio-hub-local.ps1` checks prerequisites (venv, also
  from a worktree; port free; Viya URL) and prints a checklist (URL, sign-in flow, logs, access, notebooks).
- **Access by SAS groups (built):** `STUDIO_USERS_GROUP=SpeedyStoreStudioUsers`, `STUDIO_NOTEBOOK_GROUP=
  SpeedyStoreStudioNotebooks` (Jonas creates them on Zeus on 2026-11-02). Checked at sign-in with the user's own token (`/identities/users/@currentUser/memberships`),
  re-checked by each Studio at every Viya token renewal (removal signs out within the token lifetime); identities
  down = new sign-ins refused, running sessions kept. Admin page shows access and which group gave it.
- **Notebooks `STUDIO_NOTEBOOKS=local` (built, test version):** kernels in the notebook user's own Studio process
  (shared read-only notebook environment, own folder, own tokens via the Studio's kernel token service), for the
  notebook group only. **No isolation between users' kernels.** On Zeus from 2026-11-10 for every member of
  `SpeedyStoreStudioNotebooks` (Jonas 2026-11-07), so that group stays small and trusted until the kernel gateway
  (step 2a) or a pod per kernel (2b) is in.
- **Next in step 1:** Jonas signs in against Zeus locally (`scripts/studio-hub-local.ps1 -Notebooks`, from 2026-11-02)
  and with a colleague; check on Zeus whether `/memberships` includes nested groups (until then members are added
  directly); re-measure memory on Linux. First image build and run done 2026-11-06 (Docker in WSL Ubuntu on Jonas'
  PC: hub, Studio, collector, sign-in against Zeus; found the SAS CA requirement). **Deploy on Zeus Tuesday
  2026-11-10** with Zeus's admin (he controls everything there: OAuth client, groups, Kubernetes, registry) –
  ADMIN-GUIDE as his checklist, plus the checklist doc https://claude.ai/artifact/NfuDtoauVKqEZ47tFanCVG.
- **Sign-in on Zeus starts with "Paste the code"** (`STUDIO_OAUTH_MODE=paste`, Viya's built-in `vscode` client;
  decided by Jonas 2026-11-07). **Later: an own OAuth client** (`redirect`, ADMIN-GUIDE 2): the Viya admin registers
  `speedystore-studio` with the redirect URI `https://studio.<domain>/oauth/callback` (needs the final DNS name), the
  secret goes into `studio-secrets`; then switch the ConfigMap and restart. Removes the copy-paste per sign-in;
  not tested against Zeus yet.
- **Step 2 – notebooks** (decided by Jonas 2026-10-30: show the full version from the start, harden later). No pod
  per user: Studio stays in the shared pod (it only runs our code); the **kernels** run behind a **Jupyter Enterprise
  Gateway**, and `notebook_kernel.py` gets a "remote" mode (HTTP/WebSocket, one access key per kernel, so a Studio only
  reaches its own kernels).
  - **2a – built 2026-10-31 (branch `claude/kernel-gateway`), `STUDIO_NOTEBOOKS=gateway`:** `notebook_gateway.py`
    (Studio side: `GatewayKernel` with the bridge's events over the Jupyter WebSocket protocol, stdlib WebSocket client,
    prelude with non-secret settings + relay token commands, installs / package list in a short-lived kernel),
    `hub/gateway.py` (kernel broker on 127.0.0.1 with a key per Studio and per kernel, WebSocket byte relay, limits,
    reaper, token relay on :8801), `kernel_gateway.py` (gateway pod entry: kernelspec + EG config, token out of the
    environment, non-dumpable PID 1), `kernel_launcher.py` (per kernel: clean env, `RLIMIT_AS`, nice, user folder,
    `pip --target`), Dockerfile `INSTALL_GATEWAY=1` (EG 3.3 in `/opt/gateway-env`, Python 3.11 - pyzmq < 25),
    `deploy/k8s/21`, `80-83` (Secret, PVC 50 Gi, Deployment, Services, NetworkPolicy per pip mode; hub policy scoped
    to the hub pod), admin page (gateway health, kernels, pip mode, warning), `studio-hub-local.ps1 -Gateway`,
    `tests/test_kernel_gateway.py` (local EG process, two users, isolation / relay / interrupt / restart / limits /
    culling / installs; skipped without `S2_TEST_EG_VENV`). ~130 MB per kernel after start (Windows). Open: first image
    build + Linux run (RLIMIT_AS value vs. real notebooks, interrupt via signals), Zeus admin's PyPI mirror answer,
    "My files" aren't visible to gateway kernels (separate volume), TLS CA files of a SingleStore connection (paths in
    the hub pod) aren't usable in gateway kernels, the quota isn't a filesystem quota.
  - **2a design (as decided):** the gateway starts kernels as processes in its own pod. Tokens come from a hub
    relay that knows each kernel's user (never in the kernel's environment); per-kernel memory cap (`RLIMIT_AS`), low
    CPU priority, max kernels per user and in total; one image environment + a per-user `pip install --target` folder.
    Package installs are a setting (`STUDIO_PIP_MODE`, decided 2026-10-30): `mirror` (default when
    `STUDIO_PIP_INDEX_URL` is set – an internal Artifactory / Nexus PyPI proxy; egress only to the mirror), `pypi`
    (alternative: straight to pypi.org + files.pythonhosted.org, needs that egress opening in the NetworkPolicy), `off`
    (only the image's packages). The deploy files ship a NetworkPolicy variant per mode; the admin page shows the mode.
    Egress otherwise only to SingleStore, Viya / SAS Logon and the relay. Notebooks only for a
    named group of colleagues. **No isolation between users' kernels** (same OS user and pod: one kernel can read
    another's files / key and act as that user; one runaway kernel can take the pod down) – say so in the docs and on
    the admin page.
  - **Test version (decided 2026-10-30):** next week's local hub and the first Zeus deploy keep notebooks on
    (`STUDIO_NOTEBOOKS=local`: kernels in the user's own Studio process, notebook group only) – used by Jonas and one
    colleague, no isolation between kernels; 2a replaces it before more users join. 2a is built in parallel.
  - **2b – one pod per kernel when needed** (customers / partners, audit that must prove who did what): switch the
    gateway to its Kubernetes process proxy (a deployment change, Studio unchanged) + NetworkPolicy, read-only root and
    limits on the kernel pods; the gateway (not the hub) then needs a ServiceAccount + Role to manage pods. Left to do
    (notes in deploy/README.md "Step 2b"): kernel image (notebook env + EG's `launch_ipykernel.py` + the launcher's env /
    pip / folder steps), kernelspec with `KubernetesProcessProxy` + pod template (resources instead of `RLIMIT_AS`,
    user folder as `subPath`), RBAC, kernel-pod NetworkPolicy (in: gateway on ZMQ ports + response port 8877), tests on
    a real cluster (kind / the Zeus namespace).
  - "Python in SAS" cells via `PROC PYTHON` in the user's own Compute session (isolated by Viya, nothing from the K8s
    admins) – **shipped 2026-10-30** ahead of 2a (see "Since 0.10.1"): the Notebook opens in server mode with Python in
    SAS and Text cells only. **Checked on Zeus 2026-10-30:** Python 3.12.12 (RHEL), pandas 2.3.3, numpy 2.5.4, swat 1.18.1,
    singlestoredb 1.18.1, pyarrow 26.0.0, scikit-learn 1.9.1; first call ~8 s (Python start), then ~0 s; state is kept
    between PROC PYTHON steps of the same SAS session ("Resuming Python state"). Can ship before 2a.
  - Who gets notebooks: the `STUDIO_NOTEBOOK_GROUP` SAS group (see the hub's group access). Groups decided
    2026-10-30: `SpeedyStoreStudioUsers` (app) and `SpeedyStoreStudioNotebooks` (notebooks); Jonas creates them on
    Zeus on 2026-11-02, so the local hub test can check real group membership.
  - Shared kernel volume: 50 GB in total, 5 GB quota per user (decided 2026-10-30; data belongs in SingleStore / Viya).
  - Question for Zeus's admin (deploy week): is there a PyPI mirror at SAS (Artifactory?) – until then `pypi`.
- **Step 2 – the rest:** Ask Claude stays **off** in the server version (decided 2026-10-30; later via an org key held by
  the hub – Foundry on SAS Azure or the Anthropic API – with a relay and per-user limits), shared metrics sampler
  instead of one per Studio, more than one hub replica (sessions out of memory), SingleStore per-user JWT logins, a separate origin for
  Studio pages (today they share the hub's origin: an XSS in a Studio app could act as that user on the hub), streaming
  large Studio responses instead of buffering them in the hub. 2a plugs in behind `notebook_kernel`'s server seam
  (`_shared_environment`, `_server_kernel_env`, `_kernel_cwd`, `kernel_tokens`) - done as `notebook_kernel._gateway()` /
  `_new_kernel` / `_gateway_prelude` and `kernel_tokens.RELAY_CLIENT`.

- **Step 2 – Studio repository** (decided by Jonas 2026-11-02, for the Zeus deploy 2026-11-09; branch
  `claude/repository`): one shared store in SingleStore instead of each Studio's SQLite files.
  - **Where:** database `SSSTUDIO` (8 characters, so it also works as a SAS libref; case-sensitive) on the monitored cluster. Written and read only by the service account
    `svc_studio_collector` (PROCESS + SHOW METADATA on `*.*` to collect every user's queries, ALL on the repository;
    password in Windows Credential Manager `speedystore-studio-collector` here, a K8s secret in the pod). No person
    gets PROCESS and users get **no grants on the repository**: their own SingleStore logins can't read it.
  - **One collector in the hub pod** samples metrics, syncs MV_TRACE_EVENTS and snapshots the plan cache once for all
    users (server-mode Studios turn their own samplers off). Repository down (it lives in the cluster it watches):
    the collector buffers in SQLite on the pod volume and flushes when the cluster is back. The desktop keeps SQLite.
  - **Who sees what:** new SAS group `SpeedyStoreStudioMonitor` (checked by the hub at sign-in and token renewal like
    the other two): members see every user's queries and SQL text; others only the queries of the SingleStore user
    in their own connection. Metrics, pipelines and cluster health: everyone. Studios get the data from the
    collector (filtered by the hub-confirmed groups), never from the repository directly.
  - **Alerts:** each user's own settings and state; Studio admins see everyone's. **Workloads:** shared by all users.
  - **Retention:** raw metrics 30 days (coarse 1 year), query runs 90 days, plan-cache samples 30 days.
  - **Built (2026-11-02):** database + `svc_studio_collector` on Zeus (Jonas ran the script: named grants, since admin
    lacks REFERENCES/EVENT/TRIGGER for `ALL`); `collector.py` + `repository.py` (write-through via a SQLite outbox,
    restore onto an empty folder, retention both sides, bad rows skipped and counted), `remote.py` (Studios read
    through the collector, own sampler / sync / plan saving off), hub: `STUDIO_MONITOR_GROUP`, `STUDIO_COLLECTOR_*`,
    collector process with restart and reseed, admin page line + everyone's open alerts; workloads shared
    (`<data>/shared/workloads`); Query History says "all users" / "only your queries". Tested end to end on Zeus
    (1669 rows written, restore of 1447 runs / 74 plans in 3 s) and `tests/test_repository.py` (+ a `zz_test_` database).
    Local pilot: `scripts/studio-hub-local.ps1 -Repository -MonitorGroup SpeedyStoreStudioMonitor`.
  - Released in 0.11.1 (2026-11-03). `perf/hub_load.py` doesn't cover the collector (it can't be faked yet): the hub
    alone adds ~9 ms per call with 10 users; the collector used ~130 MB in the local pilot (Windows).
  - Built (2026-11-03, Jonas: for the Zeus deploy): alerts and workloads with their runs in the repository
    (`repository_files.py`): the files stay what Studios use, the collector mirrors them once a minute and restores
    them onto an empty volume. Later: SAS views over `SSSTUDIO` (it is a valid libref).
  - Known gaps: a collector that starts with the cluster away on an empty volume doesn't restore `runs` / `plans` /
    `metrics` later (only the files are retried).

## Known small issues
- Network breaks: a query whose connection goes silent *without* a route change or sleep (e.g. a firewall that drops
  packets mid-query) still waits for the TCP keepalive (~25 s) before it's retried; a SAS job POST on a kept-alive
  connection that went silent the same way waits for its HTTP timeout (60 s) – it's not re-sent. Entra (token) logins
  to SingleStore: a silent token renewal while offline reports "sign in again" until the network is back.
  Notebook SAS cells now run in the Workspace's SAS session, so they get the same recovery.
- Notebook on Windows: calls waiting in C (socket read, lock, long C loop) still can't be interrupted – Restart
  kernel is offered after 5 s.
- A Compute session can get stuck after some SAS errors (seen once in a test after a failed CAS `promote=`
  DATA step: later PROC SQL steps "stopped because of errors" without an ERROR line); Restart SAS session fixes it.
