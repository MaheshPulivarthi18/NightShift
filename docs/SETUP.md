# Setting up NightShift

NightShift runs on your machine: a Python server, a Postgres database in Docker, and a Docker sandbox
where repo code runs. This guide takes a fresh clone to a working web app, then lists every setting.

## 1. Prerequisites

| Tool | Version | Why |
| --- | --- | --- |
| Docker (Docker Desktop on macOS) | recent | Postgres, and the sandbox every repo runs in |
| Python | 3.12 | the server and agents |
| [uv](https://docs.astral.sh/uv/) | recent | Python dependencies and running commands |
| Node.js | 20 or later | building the web app |
| [GitHub CLI](https://cli.github.com) (`gh`) | recent | publishing PRs and replies from your own account |
| git | any | |

Give Docker at least 4 CPUs and 8 GB of memory. Sandbox images take disk space: most repos need 1 to
3 GB, large ML repos much more (one we tested needs 25 GB).

You also need:

- An **OpenRouter API key** from [openrouter.ai/keys](https://openrouter.ai/keys), with credit on it.
  Every model call goes through OpenRouter.
- A **read-only GitHub token**: a fine-grained personal access token with public repository access only
  ([github.com/settings/tokens](https://github.com/settings/tokens?type=beta)). NightShift reads with it;
  it never writes with it.
- **`gh` logged in as you** (`gh auth login`). Only this login publishes, and only after you approve.
  Publishing pushes a branch to your fork of the repo, so `gh` must be able to create forks.

## 2. Install

```bash
git clone https://github.com/MaheshPulivarthi18/NightShift.git
cd NightShift
uv run nightshift setup
```

`setup` checks the tools above, creates `.env`, asks for the keys it lacks and tries each one, then does every step
below and the web app build. It takes several minutes the first time, and its output is kept in `setup.log`. It is
safe to run again: after an error it repeats what is needed. `uv run nightshift setup --check` only looks at the tools
and keys, for example when a key may have expired. Then go to [step 3](#3-build-and-start-the-web-app) and run `serve`.

### By hand

Copy the settings first: `cp .env.example .env`.

Fill in `.env`: `OPENROUTER_API_KEY`, `GITHUB_TOKEN` and `NIGHTSHIFT_GITHUB_LOGIN` (your GitHub
username). Keys live only in `.env`, which git ignores.

```bash
docker compose up -d                 # Postgres 16 with pgvector, on 127.0.0.1:5432
uv sync                              # Python dependencies, including dev tools
uv run alembic upgrade head          # app tables
uv run nightshift db-setup           # checkpoint tables for resumable runs
uv run nightshift sandbox build      # the base sandbox image (Python, Node, uv, git, language servers)
```

`sandbox build` takes several minutes the first time.

## 3. Build and start the web app

```bash
cd frontend && npm install && npm run build && cd ..
uv run nightshift serve              # http://127.0.0.1:8000
```

The first time in each browser, open the link `serve` prints (`uv run nightshift link` shows it again). It signs
that browser in, because the app can publish as you: keep the link private. To sign every browser out, delete
`~/.nightshift/web-token`.

Rebuild the frontend after changing anything in `frontend/`. For UI work, run `npm run dev` in
`frontend/` instead: it serves the app with hot reload and proxies `/api` to a running
`nightshift serve`. Sign in there too: open the same link with `localhost:5173` in place of
`127.0.0.1:8000`. `uv run nightshift serve --reload` restarts the server when Python code changes.

## 4. First run

1. **Add a repo:** "+ Add repo" at the bottom of the sidebar, or `uv run nightshift watch add owner/repo`.
   Adding it in the app also sets it up in the background: the Setup agent reads the repo's CI, dev
   container, contributing guide and toolchain files, tries install and test commands in the sandbox and
   saves what works; then the code map and the repo brief (its PR rules, including any about AI) are
   built. Later work in that repo reuses all of it. From the CLI, run
   `uv run nightshift sandbox setup owner/repo` yourself.
2. **Choose where to contribute:** **Where to contribute** ranks your repos by how outside pull requests
   fare there; a repo's report lists starter issues, each checked live so taken ones are left out. To find
   new repos, **Find repos to add** on the same page scouts any list you give it (it starts with popular
   Google, Microsoft, Amazon and AI repos) from public GitHub data: outside-PR merge rate, response time,
   fit with you, starter issues, CLA and AI rules, and size. Nothing is set up until you press **Add**.
3. **Fix an issue:** choose **plan** next to an issue, or `uv run nightshift task plan owner/repo 123`.
   Approve the plan; NightShift writes a failing test and the fix, verifies it and has it reviewed. Then
   answer the short understanding check, review the diff, PR text, commit message and branch, and
   publish. Your published PRs are followed by the background sync: review comments, red CI and an issue
   left open after the merge come back to **Needs you** on the Overview.
4. **Check a PR:** paste a pull request URL under Settings → All PR checks, or
   `uv run nightshift check-pr <url>`. For a repo you maintain, set its view to **maintainer** under
   Settings → Manage repos and tick **check new PRs**: each sync then checks new PRs by others, and the
   results wait in Needs you until you post the review or dismiss it.

Check spend with `uv run nightshift spend`; stop every model call with `uv run nightshift kill`
(`uv run nightshift resume` clears it).

## 5. Settings

All settings are environment variables, read from `.env`. Nested ones use a double underscore, for
example `NIGHTSHIFT_CODER__MODEL`.

| Variable | Default | What it does |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | (required) | Key for every model call |
| `GITHUB_TOKEN` | (required) | Read-only token for GitHub data |
| `NIGHTSHIFT_GITHUB_LOGIN` | empty | Your login, so your own PRs and assignments are not treated as someone else's claim |
| `NIGHTSHIFT_DATABASE_URL` | local Postgres from `docker-compose.yml` | Database connection |
| `NIGHTSHIFT_DAILY_BUDGET_USD` | 5 | Daily spend cap for everything, counted in UTC days |
| `NIGHTSHIFT_MONTHLY_BUDGET_USD` | 40 | Monthly spend cap |
| `NIGHTSHIFT_TASK_BUDGET_USD` | 5 | Cap per fix; a task that hits it stops with its work saved |
| `NIGHTSHIFT_TASK_MINUTES` | 30 | Time limit per fix |
| `NIGHTSHIFT_PR_CHECK_BUDGET_USD` | 1.5 | Cap per checked PR |
| `NIGHTSHIFT_AUTO_CHECK_DAILY_BUDGET_USD` | 1.5 | What PR checks started by the sync may use of the daily cap; PRs past it are checked the next day |
| `NIGHTSHIFT_SETUP_BUDGET_USD` | 1.0 | Cap for setting up one repo |
| `NIGHTSHIFT_<AGENT>__MODEL` | see `nightshift models` | First model an agent tries (any OpenRouter id) |
| `NIGHTSHIFT_<AGENT>__LADDER` | see `nightshift models` | Models tried next, as a JSON list |
| `NIGHTSHIFT_ROUTER_LEARNING` | true | Reorder each agent's models from past outcomes |
| `NIGHTSHIFT_SYNC_MINUTES` | 60 | How often to check your published PRs for new review feedback (also when the app starts); 0 = only with Sync now |
| `NIGHTSHIFT_QUIET_PR_DAYS` | 14 | Your open PRs without a comment, review or push for this many days are listed on the Overview; 0 = never |
| `NIGHTSHIFT_MAX_OPEN_PRS_PER_REPO` | 3 | With this many of your PRs open on one repo, a new plan and Publish warn you; 0 = never. It never blocks |
| `NIGHTSHIFT_AUTO_CHECK_PER_SYNC` | 3 | On repos where "check new PRs" is on (Repos page, maintainer view): new open PRs by others checked per repo on each sync, newest first. Each costs about $0.15 and waits in Needs you; nothing is posted until you click |
| `NIGHTSHIFT_IMAGE_BUILD_SECONDS` | 600 | How long an environment image build may run before it is stopped |
| `NIGHTSHIFT_SCOPE_LIMITS` | `{"small": 250, "medium": 600, "large": 2500}` | Changed lines (tests and lock files left out) a fix of each planned size may have before it goes back to the Coder |
| `NIGHTSHIFT_GITHUB_OUTAGE_SECONDS` | 300 | How long a GitHub request waits for GitHub to be reachable again (no network, DNS) before it fails; the sync bar shows the outage |
| `NIGHTSHIFT_MODEL_CALL_SECONDS` | 300 | How long one model request may take before the next model on the route is tried |
| `NIGHTSHIFT_REVIEWER_FOLLOWUP` | `openai/gpt-5.6-terra` | The reviewer's model from the second review round on; empty keeps the reviewer's own models |
| `NIGHTSHIFT_WATCHLIST_MAX` | 30 | How many repos the watchlist holds; adding one past it is refused |
| `NIGHTSHIFT_COMMIT_ATTRIBUTION` | `Generated by NightShift` | The attribution line offered at every Publish (a checkbox, off by default); empty leaves it out |
| `NIGHTSHIFT_BRANCH_PREFIX` | `nightshift` | Branches pushed to your fork are `<prefix>/<issue>-<slug>`; editable at Publish |
| `NIGHTSHIFT_CODER_MAX_STEPS` | 60 | Tool steps the Coder may take in one attempt |
| `NIGHTSHIFT_REVIEW_ROUNDS` | 2 | Times a fix may go back to the Coder after review before it stops for you |
| `NIGHTSHIFT_SETUP_ATTEMPTS` | 5 | Install-and-test attempts the Setup agent makes before it reports the repo as blocked |
| `NIGHTSHIFT_WORKTREES_DIR` | `~/.nightshift` | Where each task's change is kept as a git worktree you can open and edit (one shared clone per repo under `clones/`, one worktree per task under `worktrees/`) |
| `NIGHTSHIFT_REPO_IMAGES_KEPT` | 2 | Sandbox images kept per repo; older ones are removed after each setup (Settings → Sandbox images) |
| `NIGHTSHIFT_BACKUPS_DIR` | `backups` | Where `nightshift backup` and a purge write database dumps |
| `NIGHTSHIFT_ALLOWED_HOSTS` | `[]` | Names the web app answers to besides `127.0.0.1` and `localhost`, as a JSON list |
| `NIGHTSHIFT_TEST_DATABASE_URL` | `…/nightshift_test` beside the main database | The database the tests use (created and migrated when they run); never the main one |
| `NIGHTSHIFT_REQUIRE_TEST_DATABASE` | empty | `1` makes the tests fail when Postgres is missing instead of skipping the ones that need it; CI sets it |
| `NIGHTSHIFT_SANDBOX_CPUS` / `_MEMORY` / `_PIDS` | 2 / 4g / 1024 | Limits for each sandbox container |
| `NIGHTSHIFT_SANDBOX_COMMAND_TIMEOUT` | 900 | Seconds per command in the sandbox |

Agents: `planner`, `plan_checker`, `coder`, `reviewer`, `setup`, `pr_writer`, `pr_checker`, `tutor` (the
understanding check), `chat`, `cartographer`, `scout`, `briefer`, `relevance`, `pr_assessor`, `verifier`.

## 6. Updating

```bash
git pull
uv run nightshift setup              # new packages, tables and the web app
```

Then restart `nightshift serve`. Until you do, every page shows a banner saying the server runs older
code than the checkout.

## 7. Troubleshooting

| Problem | Fix |
| --- | --- |
| `connection refused` on port 5432 | `docker compose up -d`, then wait for the healthcheck (`docker compose ps`) |
| A model call fails with 402 | Your OpenRouter key is out of credit or over its limit; raise it at openrouter.ai |
| A model call fails with 401 or 403 | `OPENROUTER_API_KEY` is missing, wrong or expired: `uv run nightshift setup --check` says which key it is |
| A sandbox fails to start because its image is missing | `uv run nightshift sandbox build` |
| A repo's setup is "blocked" | Read the reason on the Repos page; pass working commands to `nightshift sandbox try` |
| Its tests need a database | PostgreSQL and Redis run inside the sandbox when the Setup agent asks for them (`services`); press **Set up again** on the repo's Knowledge tab for a repo set up before this. Other services (MySQL, Kafka, …) still block the setup |
| Publishing fails with a permission error | `gh auth status`: `gh` must be logged in as you, and able to fork |
| The web app says to open the link `serve` prints | `uv run nightshift link`, and open it in that browser |
| A repo's setup cannot reach a server on your network | By design: a sandbox reaches the internet only, never your machine or local network |
| The web app shows an old UI | Rebuild it: `cd frontend && npm run build` |
| Docker runs out of disk | Remove old sandbox images: `docker image ls nightshift-repo/*`, keep the newest per repo |
| A banner says the server runs old code | Restart `nightshift serve` (see Updating) |
| The sync bar says GitHub is unreachable | Check your network; jobs wait up to `NIGHTSHIFT_GITHUB_OUTAGE_SECONDS` for GitHub, then fail with one message |
| Spend hit the daily cap | Raise `NIGHTSHIFT_DAILY_BUDGET_USD` in `.env` and restart; `nightshift spend` shows where it went |

To remove a repo and everything stored about it: `uv run nightshift watch remove owner/repo --purge`. It dumps the database
to `backups/` first and stops if it cannot. To back up any time: `uv run nightshift backup`; to restore a dump:
`docker exec -i nightshift-postgres-1 pg_restore --clean -U nightshift -d nightshift < backups/<file>.dump`.
