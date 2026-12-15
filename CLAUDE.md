# SingleStore MCP server + Workspace – notes for Claude

MCP server for SingleStore (SAS SpeedyStore) with a browser "Workspace" of MCP Apps
(SQL Editor, Schema Explorer, Notebook, Cluster Monitor, Query History, Workload, Security, Config, …).
The owner (Jonas, SAS pre-sales) usually writes Norwegian – reply in the language he writes in.
Backlog and agreed designs: [ROADMAP.md](ROADMAP.md). User docs: [README.md](README.md).

## Layout
- `src/singlestore_mcp/server_impl.py` – the MCP tools and prompts; `server.py` / `supervisor.py` start it.
- `src/singlestore_mcp/apps/` – one `<name>.py` (tools + data) and `<name>.html` (view) per app.
  `workspace.html` is the shell (rail of views, tabs); `browser_host.html` + `browser_view.py` serve the
  apps in a normal browser – only app tools and `_EXTRA_TOOLS` in `browser_view.py` are callable there,
  so a new tool an app calls must be added to that allowlist.
- `apps/shared.js` / `shared.css` – common helpers: `S2.h` (DOM builder; sets `value` as a property),
  `S2.copy`, `S2.openView`, error banner. Charts in `apps/vendor/s2-charts.js`.
- State lives under `SINGLESTORE_MCP_HOME` (default `~/.singlestore-mcp`): SQLite history
  (`history_store.py`), SQL Editor drafts/tabs (`sql_editor_state.py`), workloads, connections.
- `sas_viya.py` / `sas_ep.py` – SAS Viya access and the SAS EP (embedded process) analysis.
- Server pilot: `server_mode.py` (switches: notebooks / assistants / keyring off, hub key for secrets),
  `studio_server.py` (one user's Studio as an HTTP app), `hub/` (SAS Logon sign-in, one Studio process per user,
  proxy, admin, audit). Deploy files in `deploy/`. Keep normal (stdio) behaviour unchanged when server mode is off.
- Studio repository (server version): `collector.py` (one process next to the hub, service account, samples / syncs
  for every user and answers the Studios' reads), `repository.py` (write-through of its SQLite stores to the
  `SSSTUDIO` database, outbox buffer, restore, retention), `remote.py` (a Studio's stores ask the collector;
  `LOCAL` = no collector, use SQLite), `hub/collector.py` (starts it, signs each Studio's token). A new read
  function in `history_store` / `metrics_store` that a Studio uses needs the `_remote(...)` hook and an entry in
  `collector._calls()` (with its filter kind: runs per user, plans for the monitor group, metrics open).
  `repository_files.py` mirrors users' alerts and the shared workloads from their files to the same database and
  restores them onto an empty volume (a missing file never deletes).
- `netguard.py` – recovery from network breaks (keepalive, route/sleep watcher, health probes, the Workspace's
  "connection lost" line). New code that opens cluster or Viya connections uses `connections.connect_kwargs` /
  `db.open_connection` / `sas_rest.request`, so it gets the same timeouts; test network faults with
  `tests/faultproxy.py` (+ `fake_mysql.py`, `fake_viya.py`).

## Running and testing
- Start the server with `uv run --no-sync` (plain `uv run` fails on the locked .exe). After code
  changes, restart the running server with the `restart_server` tool.
- Tests (pytest + Playwright, Edge channel by default; isolated `SINGLESTORE_MCP_HOME` in a temp folder):
  - `.venv\Scripts\python.exe -m pytest -m "not cluster and not ui"` – offline subset, no VPN
  - `.venv\Scripts\python.exe -m pytest` – everything except the assistants and SAS (~8–12 min, needs VPN)
  - `--assistants` also asks the in-app Claude assistants (uses Claude)
  - `--sas` also runs the SAS Viya tests (slow – cold SAS sessions); run them before a release and after SAS changes
  - GitHub Actions (`.github/workflows/tests.yml`) runs ruff + the offline subset on Windows and Linux on every push;
    keep offline tests free of cluster, credentials and Windows-only paths.
- Markers: `cluster`, `notebook`, `sas`, `assistants`, `ui` (`--strict-markers`). Lint: `ruff check`.
- Notebook packages: `notebook_kernel.PACKAGES` = the `notebook` dependency group in `pyproject.toml`, locked in `uv.lock`
  together with the app (so shared packages get one version). After `uv lock`, run `python scripts/lock_notebook.py` to
  refresh `notebook_constraints.txt` (the desktop and the image install with it; `tests/test_notebook_lock.py` checks it).
- Add a test for every bug fixed in a UI app (`tests/ui/test_apps.py`) and every new tool.
- `perf/perf.py` – timing report; the cluster is ~120 ms+ per round trip, so fewer, pooled and
  parallel queries matter more than anything else. `perf/startup.py` – how fast the Workspace opens
  (cold and after `restart_server`); run it before and after start-up changes. `perf/hub_load.py` – the server
  pilot's hub under load (simulated users, fake SAS Logon, no cluster); run it after hub / Studio changes.

## Rules
- **Cluster is read-only** for Claude except actions the user confirms in the app (e.g. Analyze,
  workloads). Never change shared infrastructure (users, roles, cluster settings, caslibs) – give the SQL.
- **Never run PROFILE on SAS EP calls** (`sasepFunction`, `EP.h<32hex>_EP(...)`).
- **No secrets in the repo or in config files.** The SingleStore password lives in the OS credential store
  via saved connections (`connections.py`; `move_password.py` moves old env passwords there); never print
  or log it. Check the diff for passwords/tokens before every commit.
- SAS connection files in `/Users/norjni/My Folder/mcp` are read with `%include`; never show their contents.
- SingleStore syntax/capability questions: check docs.singlestore.com, don't guess. Table names in
  `SASDP` are case-sensitive.
- Match existing style: plain JS with `S2.h`, no frameworks; small focused changes.

## Releases
1. User tests → fix findings → full test suite green.
2. Bump `version` in `pyproject.toml`, write release notes since the previous tag, update README.
3. Commit on a branch (messages end with the Co-Authored-By line).
4. **The user pushes** – pushes from Claude's environment are blocked; never work around the proxy.
5. Create the GitHub release (github.com/jonasliesas/singlestore-mcp-server).
6. The tag push builds the server image (`.github/workflows/image.yml`) to `ghcr.io/jonasliesas/speedystore-studio:<version>`;
   check it with `gh run list --workflow image.yml`.
