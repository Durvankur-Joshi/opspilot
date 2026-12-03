# OpsPilot

OpsPilot is a co-work style AI coding agent powered by the Google Gemini API (`google-genai`). It inspects your workspace, runs read-only checks, and stages every file modification as a reviewable proposal—nothing on disk changes until you explicitly accept it.

## Key Features

- **Staged change queue**: Every write (`propose_edit`, `propose_new_file`) is queued as a proposal (`c1`, `c2`, ...) with unified diff preview and stale-edit protection on `/accept`.
- **Pre-accept verification (`/verify` / `verify_changes`)**: Tests pending proposals in a throwaway copy of the workspace against a baseline `pytest` run before you accept anything.
- **Two-layer reviewer agent (`/review` / automatic turn-end review)**: Pairs free deterministic diff checks (Layer A facts) with an adversarial, tool-less Gemini reviewer returning structured JSON (Layer B opinion) so passing tests alone don't hide test weakening or unrelated edits.
- **Workspace path jail & secret protection**: Blocks directory traversal, symlink escapes, sensitive files (`.env`, `.env.*`, `credentials*`, `*.pem`, `*.key`, `id_rsa`), and ignored directories (`.git`, `node_modules`, `__pycache__`, `.venv`). `.env.example` remains readable.
- **Hardened check runner**: `run_check` runs without a shell (`shell=False`) and restricts commands to `pytest`, read-only `ruff check` (no `--fix`, `format`, or output flags), and read-only `git status` / `diff` / `log` / `show` (blocking `--output` flags and blocked-file targets such as `HEAD:.env`).
- **Persistent sessions & resume**: Atomically persists conversation history (`messages.json` including binary `thought_signature` parts), proposals (`changes.json`), spend/notes/status (`meta.json`), JSONL audit logs (`audit.jsonl`), and deterministic end-of-session reports (`summary.md`).
- **Budget & token guardrails**: Enforces per-turn (`$5.00`) and per-session (`$25.00`) spend caps, per-turn tool-call caps (`60`), bounded tool outputs (`8,000` chars / `200`-line default reads), turn-start compaction of old tool outputs (`compact_old_results`), and automatic retry on HTTP `429` rate limits.
- **Crash recovery**: If a turn is interrupted (`Ctrl+C`) or fails on an API/network error, OpsPilot reloads the last cleanly saved state so conversation history never ends with a dangling tool call.
- **Rich terminal UI**: Renders live-streaming Markdown replies, concise tool activity lines, syntax-highlighted diffs, cost meters, and session tables.

---

## Requirements

- **Python 3.11+**
- A **Google AI Studio API key** (`GEMINI_API_KEY`) from [Google AI Studio](https://aistudio.google.com/apikey)

---

## Installation

### 1. Local development / editable install

```zsh
git clone <your-repo-url> opspilot
cd opspilot
python3 -m venv venv
source venv/bin/activate
pip install -e .
```

To also install `pytest` for running the test suite:

```zsh
pip install -r requirements-dev.txt
```

*(Alternatively, install runtime dependencies directly with `pip install -r requirements.txt` and invoke via `python -m opspilot`.)*

### 2. Install into another project's virtual environment

Because `pyproject.toml` exposes the `opspilot` console script and bundles `opspilot/prompts/*.md` via `package-data`, you can install OpsPilot directly into another project's environment:

```zsh
# Standard install
pip install /path/to/opspilot

# Or editable install (tracks local changes in the opspilot repo)
pip install -e /path/to/opspilot
```

Once installed, `opspilot` can be run from any project directory.

### 3. Configure your API key (first-run setup)

Run `opspilot init` once to store your key securely in `~/.opspilot/.env` (with `0600` file permissions):

```zsh
opspilot init
# Paste your Gemini API key (hidden):
```

OpsPilot only loads `~/.opspilot/.env` (or `$OPSPILOT_HOME/.env` when `OPSPILOT_HOME` is set) via `load_env()`—it **never** reads `.env` files inside the target project's working directory, so project secrets stay isolated. Any `GEMINI_API_KEY` or `GOOGLE_API_KEY` already exported in your shell takes precedence.

---

## Usage

### CLI Commands

Both `opspilot ...` (when installed via `pip install`) and `python -m opspilot ...` support the same interface:

```zsh
# First-time setup (saves GEMINI_API_KEY to ~/.opspilot/.env)
opspilot init

# Start a new session in the current directory (`--workspace` defaults to `.`)
opspilot
opspilot start --workspace /path/to/project --title "Fix date parser"

# Show installed version
opspilot --version

# List saved sessions (newest first)
opspilot sessions

# Resume a previous session (workspace is loaded from meta.json)
opspilot resume s_20261202_171525

# Launch the local FastAPI Web UI (binds to 127.0.0.1 only)
opspilot web --port 8000
```

> **Tip:** When testing OpsPilot for the first time, point `--workspace` at a scratch copy of a project rather than an unbacked-up working tree.

### Interactive REPL Commands

Inside a running session, type plain language prompts to start an agent turn, or use slash commands:

| Command | Description |
|---|---|
| `<any text>` | Send a prompt and run an agent turn |
| `/changes` | List all proposed changes and show unified diffs for `pending` items |
| `/verify [test_path]` | Test pending changes in a throwaway workspace copy against baseline `pytest` |
| `/review [revise]` | Run Layer A + Layer B review on pending changes (and optionally trigger 1 revision round) |
| `/accept <ids...>` | Apply specific pending changes (e.g. `/accept c1 c2`) with stale checks |
| `/accept all` | Apply all pending changes in order |
| `/reject <id> [reason]` | Reject a pending change; the reason is sent to the model on the next turn |
| `/cost` | Show current session spend against session and turn caps |
| `/sessions` | List saved sessions (`id`, `title`, `workspace`, `spend`, `status`), newest first |
| `/resume <id>` | Load and switch to another saved session |
| `/help` | Show the command reference |
| `/end` | Mark the session `ended`, save state, and write `summary.md` |

Closing with `Ctrl+C` or `Ctrl+D` exits the CLI while leaving the session `active` so you can `/resume` it later.

### Example Session

```text
$ opspilot start --workspace ./tmp --title "Fix calc add"
╭─ OpsPilot ───────────────────────────────────────────╮
│ Session    s_20261203_091500                         │
│ Workspace  /Volumes/Work/opspilot/tmp                │
│ Title      Fix calc add                              │
│ Model      gemini-3.5-flash-lite                     │
│ Commands   /changes  /accept  /reject  /cost  ...    │
╰──────────────────────────────────────────────────────╯

you> Run pytest, find why test_add fails, and propose a fix.
...
you> /changes
you> /accept c1
✓ c1 applied
you> /cost
you> /end
Session ended. Summary written to .../opspilot/sessions/s_20261203_091500/summary.md
```

---

## Agent Tools & Safety Guardrails

OpsPilot never gives the model raw shell or direct file-write access. All actions go through seven JSON-schema-validated tools:

| Tool | Purpose |
|---|---|
| `list_files` | Recursively list workspace files (with optional glob `pattern`), skipping blocked entries |
| `read_file` | Read 1-based numbered lines using `offset` and `limit` (defaults to `200` lines) |
| `search` | Regex search across workspace files (`file:line: text`), skipping blocked entries |
| `propose_edit` | Queue a single-occurrence `old_text` → `new_text` replacement (does not modify disk) |
| `propose_new_file` | Queue a new file creation (does not create disk file) |
| `run_check` | Run an allowlisted read-only check inside `session.workspace` |
| `verify_changes` | Copy the workspace to a temp folder, run baseline `pytest`, apply pending proposals in the copy, and report `Fixed`, `Newly broken`, `Still failing`, and `Unchanged` tests |

### Built-in Protections

- **Path jail**: `safe_path` resolves relative paths and symlinks, raising `ToolError` on any escape outside `session.workspace` or access to blocked paths (`.env`, `.env.*` other than `.env.example`, `credentials.json`, `credentials*`, `id_rsa`, `*.pem`, `*.key`, `.git`, `node_modules`, `__pycache__`, `.venv`).
- **Stale-edit protection**: `apply_change` verifies `old_text` still appears **exactly once** in the target file before writing; if the file was modified or deleted since the proposal, the change is marked `failed` with a note instead of overwriting or crashing.
- **Read-only `run_check` enforcement**:
  - `pytest` (any args, `shell=False`)
  - `ruff check` only (rejects `ruff format`, bare `ruff`, `--fix`, `--fix=*`, `--fix-only`, `--unsafe-fixes`, `--add-noqa`, `--output-file*`, `-o`)
  - `git` limited to `status`, `diff`, `log`, `show` (rejects `--output` / `--output=*` and any target referencing blocked paths like `HEAD:.env`)

### Verification & Security Limitations

- **How `/verify` and `verify_changes` work**: Copies the workspace (up to `200 MB`) while skipping `.git`, `node_modules`, `.venv`, `__pycache__`, and blocked secret files (with `symlinks=True` so external symlinks are never dereferenced), runs a baseline `pytest --junitxml=...` pass, applies deep-copied pending proposals inside the copy, and diffs per-test movements (`Fixed`, `Newly broken`, `Still failing`, `Unchanged`). If combined changes introduce regressions, up to `5` individual changes are isolated to pinpoint the culprit.
- **Not a full sandbox**: Although `pytest` runs inside a temporary copy with a `120s` timeout and an environment stripped of `KEY`, `TOKEN`, `SECRET`, and `PASSWORD` variables, it still runs on your host OS with host network and filesystem permissions. Treat untrusted code accordingly.
- **Scope limits**: Currently supports Python + `pytest` only. Projects whose baseline tests require `.env`, a live database, or external network access will report `could_not_verify` rather than falsely claiming regressions.
- **Roadmap**: Run verification checks inside an isolated Docker container with `--network none` and the workspace mounted read-only.

---

## Two-Agent Change Reviewer

When pending changes exist at the end of a CLI turn (or when you run `/review`), OpsPilot runs an independent review in two clearly separated sections:

1. **Layer A — Deterministic Checks (Facts, free)**:
   - Counts total lines changed (`REVIEW_MAX_LINES_CHANGED = 200`).
   - Detects deleted `def test_` functions, reduced `assert` counts, or added `skip`/`xfail` markers in test files.
   - Flags edits to config, dependency, or lockfiles, or files not named in a file-specific task.
   - Flags added `except:` / `except Exception:` handlers and `# noqa` suppressions.
   - Compares the model's stated `reason` against a harness-generated factual summary of the real diff.
2. **Layer B — Model Reviewer (Opinion, advice only)**:
   - A separate, tool-less Gemini call (`"Find problems. Do not defend the change."`) receiving the original user task, clipped diffs (`REVIEW_MAX_DIFF_CHARS`), Layer A facts, and any verification report—all framed as untrusted data, not instructions.
   - Uses Gemini structured JSON output (`verdict`: `approve` | `caution` | `block`, plus `risks`), capped at `REVIEW_MAX_OUTPUT_TOKENS` (`1,024`) and run at most once per turn.
   - Pass `--auto-revise` (or run `/review revise`) to send `caution`/`block` concerns back to the executor for **one** revision round. The human always makes the final `/accept` or `/reject` decision.

---

## Local Web UI

OpsPilot includes a single-page FastAPI + SSE Web UI (`opspilot/web/`) that reuses `run_turn` unchanged via the queue-backed `WebUI` adapter:

```zsh
opspilot web --port 8000
# Open http://127.0.0.1:8000
```

- **Panels**: Chat & live tool activity timeline, colored diffs with verification badges and reviewer notes (`Accept` / `Reject` with reason), Turn & Session cost meters, and an `Audit` tab reading `audit.jsonl`.
- **Web UI Security**: The server binds strictly to `127.0.0.1` with no authentication layer. **Do not** expose or deploy it publicly with your real `GEMINI_API_KEY` or real project paths.

---

## Session Persistence & Recovery

Each session stores its artifacts in `SESSIONS_DIR / <session_id>/` (default: `~/.opspilot/sessions/<session_id>/`, overridable via `OPSPILOT_HOME`):

| File | Contents |
|---|---|
| `messages.json` | Serialized Gemini `types.Content` history (preserving `function_call`, `function_response`, and binary `thought_signature` values) |
| `changes.json` | All `Change` proposals with `id`, `path`, `old_text`, `new_text`, `reason`, `status`, and `note` |
| `meta.json` | `id`, `workspace`, `title`, `spent_usd`, `pending_notes`, `status` (`active` / `ended`), and `started_at` |
| `audit.jsonl` | Append-only JSONL log of `turn`, `model` (finish reason, usage, cost), and `tool` events |
| `summary.md` | Deterministic Markdown summary written on `/end` (metadata, turn/tool counts from `audit.jsonl`, and a table of all changes) |

Writes use a temporary file + `fsync` + `os.replace` so mid-write failures cannot corrupt saved state. Full state is saved only at clean turn boundaries (including budget/limit early stops) and immediately after `/accept` and `/reject`.

---

## Configuration

All constants live in [`opspilot/config.py`](opspilot/config.py):

| Constant | Default | Description |
|---|---|---|
| `MODEL` | `"gemini-3.5-flash-lite"` | Gemini model ID passed to `generate_content_stream` |
| `THINKING_LEVEL` | `"MEDIUM"` | Thinking level (`LOW`, `MEDIUM`, `HIGH`) |
| `MAX_OUTPUT_TOKENS` | `65_536` | Maximum output tokens per model call |
| `TURN_CAP_USD` | `5.00` | Maximum USD spend per turn |
| `SESSION_CAP_USD` | `25.00` | Cumulative USD spend cap across the whole session (persists across `/resume`) |
| `MAX_TOOL_CALLS_PER_TURN` | `60` | Maximum tool calls allowed in a single turn |
| `MAX_TOOL_RESULT_CHARS` | `8_000` | Character limit before `clip()` truncates a tool result |
| `DEFAULT_READ_LIMIT` | `200` | Default line count for `read_file` |
| `PRICE_IN` / `PRICE_OUT` / `PRICE_CACHE_READ` | `1.50` / `7.50` / `0.075` | USD per 1M tokens used by `cost_of()` (update these to match your selected `MODEL`) |
| `SESSIONS_DIR` | `~/.opspilot/sessions` | Directory where session folders are stored (`$OPSPILOT_HOME/sessions`) |

---

## Project Structure

```text
opspilot/
├── opspilot/
│   ├── __init__.py
│   ├── __main__.py          # CLI entry point & REPL loop
│   ├── budget.py            # Token cost calculation (cost_of)
│   ├── config.py            # Model, caps, pricing, and allow/block rules
│   ├── loop.py              # Gemini streaming loop, 429 retry, compaction
│   ├── session.py           # Session/Change models, atomic save/load, summary.md
│   ├── ui.py                # Rich terminal UI & live Markdown streaming
│   ├── prompts/
│   │   └── system.md        # System instructions packaged with the module
│   └── tools/
│       ├── __init__.py      # Gemini FunctionDeclarations & tool dispatch
│       ├── changes.py       # propose_edit, propose_new_file, apply/reject, diff
│       ├── checks.py        # Hardened run_check allowlist
│       └── files.py         # safe_path, clip, list_files, read_file, search
├── tests/
│   ├── test_loop_compact.py
│   ├── test_loop_retry.py
│   ├── test_session_end.py
│   ├── test_session_improvements.py
│   ├── test_session_messages.py
│   ├── test_session_resume.py
│   ├── test_session_state.py
│   └── test_tools.py
├── pyproject.toml
├── requirements.txt
├── requirements-dev.txt
└── .env.example
```

---

## Testing

Run the full unit test suite (no API key or network access required):

```zsh
source venv/bin/activate
python -m pytest -v tests/
```

---

## Troubleshooting

- **`429` Rate Limits**: `run_turn` automatically waits for the delay suggested in the error message (`+ 1s`, or `20s` fallback) and retries up to `MAX_RETRIES = 4` times before failing.
- **Missing API key**: Ensure `GEMINI_API_KEY` is set in `.env` or exported in your shell.
- **Model/pricing mismatch**: Verify `MODEL` in `opspilot/config.py` is available for your API key and update `PRICE_IN`, `PRICE_OUT`, and `PRICE_CACHE_READ` to match its tier pricing.
- **Stale proposal on `/accept`**: If a file changed on disk between proposal and acceptance, `apply_change` marks the change `failed`. Ask the agent to inspect the updated file and propose a fresh edit.
- **Workspace moved/deleted before `/resume`**: `resume` checks that the saved `workspace` path still exists as a directory and refuses to resume if it is missing.
