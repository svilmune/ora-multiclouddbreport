# Phase 0: Foundations (test harness, CI, live baseline) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** before anything changes, make the 2.2 behaviour testable and record it. This phase delivers:
- a working venv;
- a pytest harness with hand-built fixtures and golden files;
- CI on GitHub;
- a live baseline of every output format.

**Architecture:**
- Tests load `ora-dbxchecker.py` through `importlib`, because the hyphen in its name stops a normal
  import.
- A hand-built sample model (dataclass instances with fake values) feeds every renderer.
- Golden files pin the text, HTML, CSV and JSON output after timestamps are normalised. XLSX and PDF
  get structural smoke tests.
- No production code changes.

**Tech Stack:** Python 3.14, pytest ≥ 8, oci SDK, click, rich, openpyxl, fpdf2, GitHub Actions.

**Spec:** `docs/superpowers/plans/2026-11-30-release-3.0-roadmap.md` (phase 0 row; Global constraints,
including the OneDrive rule).

## Global Constraints

- Branch `feature/test-harness` from `main`.
- Venv at `~/.venvs/ora-multiclouddbreport`, created with `/opt/homebrew/bin/python3.14`.
- Fixture data is fake:
  - OCIDs only of the form `ocid1.<type>.oc1.iad.example0001`, with a tail shorter than 40 characters.
  - IPs only from `192.0.2.0/24`, `198.51.100.0/24` and `203.0.113.0/24`.
  - Names such as `exa-infra-01`, `example-tenancy`, `db01.example.com`.
- The validation profile appears only as `$ORA_VALIDATE_PROFILE`.
- Live output goes to `runs/` only, and `runs/` is gitignored before the first live run.
- No change to `ora-dbxchecker.py`.
- OneDrive rule: `git config core.fileMode false` once (Task 1 Step 1); before every commit,
  `git diff --cached --summary` shows no `mode change`.

## Review Focus

1. **Golden files that pass on one machine only.** The HTML footer prints the script's mtime
   (`render_html`, "Script last updated"), and every renderer prints `datetime.now()`. `normalise()`
   must remove both. Pinned by `test_normalise_removes_volatile_values`, and in CI on a fresh Linux
   checkout.
2. **Golden files that hide a real change.** Only `UPDATE_GOLDEN=1` writes a golden. A golden that is
   missing is a failure; it is never created silently. Pinned by `test_golden_requires_explicit_update`.
3. **The sample model drifting from the real dataclasses.** Objects are built with keyword arguments
   only and with no `**kwargs` passthrough, so a renamed field raises `TypeError`.
4. **Fixture content the secret scan flags.** Pinned by `check_secrets.py --all` in Task 4 and in CI. CI runs the generic patterns only, because `env/deny_terms.local.txt` is local; the deny-term check runs in the local pre-commit hook.
   The Task 2 commit runs it on the staged files through the pre-commit hook.
5. **PDF on Linux (CI).** `render_pdf` loads macOS font paths and falls back to core Helvetica
   (D21), which cannot encode non-Latin-1 text. Keep the sample model's strings ASCII. If the PDF
   smoke test still fails only on Linux, mark it
   `skipif(sys.platform != "darwin", reason="D21: macOS fonts; fixed in phase 7")`.

---

### Task 1: Python environment and pytest harness

**Files:**
- Create: `requirements-dev.txt` with `-r requirements.txt` and pinned `pytest`, `rich` and `ruff` (`rich` is pinned because the text golden depends on its layout); `constraints.txt` holds the exact lock of the venv, regenerated with `pip freeze --exclude-editable`
- Create: `tests/conftest.py`, `tests/test_harness.py`
- Modify: `.gitignore`:
  - replace `!requirements.txt` with `!requirements*.txt`, because `*.txt` would ignore
    `requirements-dev.txt` now and the phase 4 extras files later;
  - add a `# Local runs and tests` block with `runs/` and `.pytest_cache/`.

**Interfaces:**
- Produces: the pytest fixture `dbx` (session scope), which is the loaded module of `ora-dbxchecker.py`.

- [ ] **Step 1: Write `requirements-dev.txt` and the `.gitignore` lines; run `git config core.fileMode false`**
- [ ] **Step 2: Create the venv and install**

```bash
/opt/homebrew/bin/python3.14 -m venv ~/.venvs/ora-multiclouddbreport
~/.venvs/ora-multiclouddbreport/bin/python -m pip install -q -r requirements-dev.txt
~/.venvs/ora-multiclouddbreport/bin/python ora-dbxchecker.py --help
```
Expected: the click help text, starting with `Usage:`.

- [ ] **Step 3: Write the failing test** in `tests/test_harness.py`

```python
def test_script_loads(dbx):
    assert dbx.VERSION == "2.2"
    assert callable(dbx.main)
```

- [ ] **Step 4: Run** `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`. Expected: ERROR `fixture 'dbx' not found`.
- [ ] **Step 5: Implement `dbx`** in `tests/conftest.py`:
  - Load with `importlib.util.spec_from_file_location("ora_dbxchecker", <repo>/ora-dbxchecker.py)`.
  - Register the module in `sys.modules["ora_dbxchecker"]` before `exec_module`, because the
    dataclasses use `from __future__ import annotations`.
  - Use `scope="session"`.
- [ ] **Step 6: Run** again. Expected: `1 passed`.
- [ ] **Step 7: Commit**: `git add requirements-dev.txt .gitignore tests/`, then `test: add pytest harness that loads ora-dbxchecker.py`.

### Task 2: Sample model and renderer golden files

**Files:**
- Create: `tests/sample_model.py`, `tests/golden.py`, `tests/test_renderers_baseline.py`
- Create: `tests/golden/sample.txt`, `sample.html`, `sample.csv`, `sample.json` (generated in Step 5)
- Modify: `.gitignore`: add `!tests/golden/**`, because `*.html`, `*.csv`, `*.json` and `*.txt` would ignore the goldens.

**Interfaces:**
- Consumes: `dbx` (Task 1).
- Produces:
  - `build_sample_model(dbx) -> dict` with keys `infras`, `exascale_vaults`, `avm_clusters`,
    `adb_serverless`, `base_systems` (lists of the script's dataclasses) and `tenancy_name`
    (`"example-tenancy"`).
    - 1 `ExadataInfrastructure` in region `us-ashburn-1`, with `next_maintenance` and
      `last_maintenance`, holding 2 `VMCluster`s.
    - Each `VMCluster` has 2 `DBNode`s and 1 `DBHome` with 2 `Database`s; each `Database` has 2 `PDB`s.
    - One `Database` is `FAILED` and one `PDB` is `FAILED`.
    - One cluster has 2 `VMClusterUpdate`s and `cloud_providers="AZURE"`.
    - 1 `ExascaleStorageVault` with 1 `ExascaleVmCluster`.
    - 1 `CloudAutonomousVmCluster` with 1 `AutonomousContainerDB` holding 1 dedicated `AutonomousDB`.
    - 1 serverless `AutonomousDB` in region `us-phoenix-1`, so the multi-region HTML and PDF paths render.
    - 1 `BaseDBSystem` with 1 node, 1 patch and 1 patch-history entry.
    - A `ResourceMetrics` on one `VMCluster`, on the serverless `AutonomousDB` and on the
      `BaseDBSystem`, so the metrics panels and the XLSX Metrics sheet render.
    - Together with `build_sample_costs`, the model meets the condition of every `create_sheet` call
      in `render_xlsx`, so every sheet is produced.
    - All strings are ASCII.
  - `build_sample_costs(dbx) -> tuple[dict, dict]` returns `(cost_map, resource_cost_map)` in the
    shapes that `collect_costs` and `collect_resource_costs` return. Read those functions for the
    shapes. The costs cover the sample infra's compartment and its id.
  - In `tests/golden.py`:
    - `normalise(text: str) -> str`.
    - `assert_matches_golden(name: str, text: str) -> None`, with goldens in `tests/golden/`. Only
      `UPDATE_GOLDEN=1` writes a golden. A missing golden fails with `missing golden: <name>`.

- [ ] **Step 1: Write the failing tests** in `tests/test_renderers_baseline.py`

```python
def test_normalise_removes_volatile_values():
    t = "Generated: 30-Nov-2026 17:31:02 | Script last updated: 13-Apr-2026 | 2026-11-30 17:31 | Version 2.2"
    assert normalise(t) == "Generated: <TS> | Script last updated: <TS> | <TS> | Version <VER>"

def test_golden_requires_explicit_update(monkeypatch):
    monkeypatch.delenv("UPDATE_GOLDEN", raising=False)
    with pytest.raises(AssertionError, match="missing golden"):
        assert_matches_golden("does-not-exist", "x")

@pytest.mark.parametrize("fmt,ext", [("text", "txt"), ("html", "html"), ("csv", "csv"), ("json", "json")])
def test_render_matches_golden(dbx, tmp_path, fmt, ext):
    # render the sample model to tmp_path/out.<ext> with each renderer's current signature
    # (text and html also get build_sample_costs; text uses output_file so it renders plain at width 120);
    # read it back; assert_matches_golden(f"sample.{ext}", content)

def test_render_xlsx_structure(dbx, tmp_path):
    # render with costs; openpyxl.load_workbook; assert wb.sheetnames == SHEETS_2_2, the sheet names of
    # every create_sheet call in render_xlsx in creation order (the sample model meets every condition);
    # each sheet has > 1 row

def test_render_pdf_smoke(dbx, tmp_path):
    # render; the file starts with b"%PDF-" and is larger than 5_000 bytes
```

- [ ] **Step 2: Run.** Expected: `ModuleNotFoundError` for `sample_model` or `golden`.
- [ ] **Step 3: Implement** `tests/sample_model.py` and `tests/golden.py`.
  - `normalise` replaces `\d{2}-[A-Z][a-z]{2}-\d{4}( \d{2}:\d{2}(:\d{2})?)?` and
    `\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?` with `<TS>`, and `Version \S+` with `Version <VER>`
    (the HTML footer prints `VERSION`, which changes in phases 1 and 4).
  - If another volatile value turns up, add a line for it to this test and to `normalise`.
- [ ] **Step 4: Run.** Expected: 4 failures with `missing golden`; everything else passes.
- [ ] **Step 5: Generate the goldens and read them.**
  - Run `UPDATE_GOLDEN=1 ~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q tests/test_renderers_baseline.py`.
  - Open each `tests/golden/sample.*`. Every sample object must appear in text and HTML. CSV and JSON
    show only the Exadata output, which is the 2.2 behaviour that phase 2 changes.
  - Goldens record the current behaviour, bugs included.
- [ ] **Step 6: Run twice without the variable.** Expected: all pass both times. Run `git check-ignore -v tests/golden/sample.html`; expected: no output.
- [ ] **Step 7: Commit**: `git add .gitignore tests/`, then `test: add sample model and renderer golden files`.

### Task 3: Live baseline of 2.2

**Files:** none committed. Output goes in `runs/baseline-2.2/` (gitignored).

- [ ] **Step 1:** Run `git check-ignore -v runs/x`. Expected: a line naming the `runs/` rule.
- [ ] **Step 2: Run every format**

```bash
export ORA_VALIDATE_PROFILE=<profile>   # in the shell only
PY=~/.venvs/ora-multiclouddbreport/bin/python
mkdir -p runs/baseline-2.2 && cd runs/baseline-2.2
for f in text html csv json xlsx pdf; do
  $PY ../../ora-dbxchecker.py --tenancy --profile "$ORA_VALIDATE_PROFILE" \
      --include-metrics --include-costs --format $f --output report.$f 2>stderr.$f.log
  echo "$f exit=$?" >> exit-codes.txt
done
```
Expected: six report files and six lines in `exit-codes.txt`.

- [ ] **Step 3: Write `runs/baseline-2.2/NOTES.md`** (gitignored). Record the following, and copy no
  identifiers into anything committed:
  - the scanned regions, from the `Region <name>…` lines in `stderr.html.log` (the HTML shows region
    headings only when resources span more than one region);
  - counts per section in HTML and XLSX;
  - each DB node's lifecycle state, from `report.json` → `data[].vm_clusters[].db_nodes[].lifecycle_state` (Resource Search
    showed TERMINATED);
  - every N/A field that the OCI console shows a value for (expected: D4 infra state, D5 vault capacity);
  - the `cloud_providers` value;
  - every warning in `stderr.*.log`;
  - the exit codes;
  - whether the costs and metrics sections appear.

### Task 4: CI, tfg test command, docs

**Files:**
- Create: `.github/workflows/ci.yml`
- Modify: `.tfg/config.json` (`test_command`); `claude.MD` (the Tests line in the `## tfg` block);
  `README.md` (a new `## Development` section, placed before the last section)

**Interfaces:**
- Produces: a CI job named `test` that runs on `push` and `pull_request` on `ubuntu-latest` with
  `actions/setup-python` and Python `3.14`. Its steps:
  1. `pip install -r requirements-dev.txt -c constraints.txt` (pytest, rich and ruff are pinned in `requirements-dev.txt`; `constraints.txt` pins everything else)
  2. `python -m py_compile ora-dbxchecker.py`
  3. `python -m pytest -q`
  4. `python scripts/check_secrets.py --all`
  5. `ruff check --select E9,F63,F7,F82 ora-dbxchecker.py tests`

- [ ] **Step 1: Write `ci.yml`.**
- [ ] **Step 2:** Set `test_command` to `~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q`, and use the same text in the `claude.MD` tfg block. Keep the CRLF line endings in `claude.MD`; check with `file claude.MD`.
- [ ] **Step 3: README Development section.** Three items:
  - create the venv (the commands from Task 1 Step 2);
  - run the tests;
  - per-clone setup: `git config core.hooksPath .githooks` and `git config core.fileMode false`.
- [ ] **Step 4: Verify locally.** Run `python3 -m json.tool .tfg/config.json && ~/.venvs/ora-multiclouddbreport/bin/python -m pytest -q && python3 scripts/check_secrets.py --all && ~/.venvs/ora-multiclouddbreport/bin/python -m pip install -q ruff && ~/.venvs/ora-multiclouddbreport/bin/ruff check --select E9,F63,F7,F82 ora-dbxchecker.py tests`. Expected: valid JSON, all tests pass, `check_secrets: OK`, and `All checks passed!`.
- [ ] **Step 5: Commit, review, PR**:
  1. Commit with `chore: add CI, run pytest as the tfg test command, document development setup`.
  2. Run `/tfg-review`.
  3. Push `feature/test-harness` and open the PR.
  4. The CI `test` job must pass on the PR.
