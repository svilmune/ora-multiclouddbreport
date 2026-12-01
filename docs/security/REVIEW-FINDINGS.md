# Review findings register: ora-multiclouddbreport

Findings that were not fixed where they were raised. How findings are triaged, rated and given deadlines:
`/tfg-triage`. Created 2026-11-30.

- **Ids:** `R<n>` for a tfg reviewer finding, `CP<pr>-<n>` for a deferred Copilot comment on PR `#<pr>`,
  `G<version>-<n>` for a finding from the Gemini review of tag `v<version>`. Ids are never reused.
- **Severity:** as rated after triage. If it differs from the reviewer's rating, the reason is in Notes.
- **Due:** the release or milestone the fix is due in (Critical and High: the next release at the latest).
- **Status:** `Open`, `Fixed in <version> (<commit>)`, `False positive`, `Duplicate of <id>`,
  `Won't fix` (Low and Medium only), `Accepted risk (<owner>, <date>)`.

| Id | Source | Severity | Location | Finding | Due | Status | Notes |
|---|---|---|---|---|---|---|---|
| R1 | tfg-correctness-reviewer | Medium | scripts/check_secrets.py:105-125 | A named path that does not exist (or is resolved against the repo root instead of the current directory, or is a symlink) is skipped silently and the scan prints OK with exit 0. Reproduced: `check_secrets.py does-not-exist.py` → OK. | Next two releases | Open | File is the unmodified tfg plugin template: fix upstream in `~/.claude/tfg/templates/light/scripts/check_secrets.py`, then re-render. Hook and `--all` modes are not affected. Location is a path:line, not a secret: `check_secrets: allow=secret-like-value`. |
| R2 | tfg-correctness-reviewer | Low | scripts/check_secrets.py:46,131 | `check_secrets: allowed` (or `allow-<x>`) matches the marker with no rule list, so every pattern on the line is allowed. Reproduced with a hex token. Mixed-case rule names in `allow=` never match (fails safe). | Backlog | Open | Upstream tfg template, as R1. |
| R3 | tfg-correctness-reviewer, tfg-rules-reviewer | Low | scripts/check_secrets.py:47,171 | Files with a `SKIP_EXT` extension (`.pdf`, `.zip`, …) and `.xlsx` archives are never content-scanned or reported, so a force-added report or wallet zip passes the hook. | Backlog | Open | Upstream tfg template, as R1. Mitigated here by `.gitignore` (reports, PDFs, wallets, keystores); needs `git add -f` to reach. Location is a path:line, not a secret: `check_secrets: allow=secret-like-value`. |
| R4 | tfg-rules-reviewer | Low | scripts/check_secrets.py:23-45 | No rule for OCI API key fingerprints (`xx:xx:…`, 16 pairs), which invariant 3 names. | Backlog | Open | Upstream tfg template, as R1. A copied `~/.oci/config` is still caught by the full-OCID rule. |
| R5 | tfg-rules-reviewer, tfg-correctness-reviewer | Low | .github/workflows/ci.yml:14-15 | actions/checkout@v4 and actions/setup-python@v5 are movable tags; a retagged action runs in CI unchanged. | Backlog | Open | Mitigated: workflow has permissions: contents: read and no secrets. Pin to commit SHAs in a hardening pass. |
| R6 | tfg-correctness-reviewer | Low | ora-dbxchecker.py:2426 (render_text) | render_text opens its output file without encoding="utf-8"; on a non-UTF-8 locale the text output and its golden differ. | Next phase touching render_text | Open | Pre-existing 2.2 behaviour; macOS and Ubuntu CI are UTF-8. |
| R7 | tfg-rules-reviewer, tfg-correctness-reviewer | Low | .tfg/config.json:4, claude.MD | tfg test_command hardcodes ~/.venvs/ora-multiclouddbreport. | n/a | Won't fix | Venv location is the owner's decision (outside OneDrive); README Development documents creating it. |
| R8 | phase 1 task reviews | Low | tests/test_scan_issues.py, tests/fakes.py | Test tidy-ups: FakeClient test uses `pytest.raises(Exception)` and an in-function import; the 300-character trim is tested only on the ServiceError path; `FakeClient` raises a bare KeyError for an unconfigured key; the thread-safety test cannot fail without the lock (list.append is atomic). | Phase 2 | Open | Lock itself is correct. |
| R9 | phase 1 task reviews | Low | tests/test_no_silent_handlers.py | The handler gate accepts a `.record(` anywhere in the body (a conditional branch passes), and cannot enforce that marker-(b) Base DB handlers record non-400 errors; only one of the five Base DB operations is pinned by a behaviour test. | Phase 2 | Open | Parametrize the Base DB test over all five operations plus a timeout case. |
| R10 | phase 1 task review | Low | ora-dbxchecker.py `_adb_from_oci` | `region` and `scan_region` parameters side by side because the dedicated-ADB caller passes no region. | Phase 3 (D7) | Open | Fold into one when D7 is fixed. |
| R11 | phase 1 task review | Low | ora-dbxchecker.py `_render_issues_text` | Issue cells are passed to Rich as markup; a `[...]` in a value would be parsed or raise MarkupError. | Phase 5 | Open | Values today are OCI identifiers, region names and fixed operation names. |
| R12 | phase 1 task review | Low | ora-dbxchecker.py `render_pdf` | Scan-issue example scopes (OCIDs) overflow the PDF cell (no wrapping). | Phase 7 | Open | Same pattern as other PDF tables. |
| R13 | phase 1 task review | Low | ora-dbxchecker.py text/HTML/PDF issue renderers | Summary-row field mapping duplicated in three renderers. | Phase 6 (view model) | Open | |
| R14 | phase 1 task review | Low | ora-dbxchecker.py HTML header CSS | `.cost-unavailable` note has no CSS rule, so it is not emphasised. | Phase 5 | Open | |
| R15 | phase 1 reviews | Low | ora-dbxchecker.py `main` cost block | The cost block runs with zero resources; `--include-costs` with an unknown tenancy OCID warns but records no issue (exit 0 without costs). | Phase 3 | Open | |
| R16 | phase 1 final re-review | Low | ora-dbxchecker.py `main` cost boundary | The cost boundary prints raw `{e}` to stderr (endpoint, request id) instead of `_issue_message(e)`. | Phase 2 | Open | No credentials; stderr only. |
| R17 | phase 1 reviews | Low | tests/ | Untested paths: exit 4 with text to stdout; empty-log PDF; the VM-cluster future-loop boundary; first cost query OK and second failing; legacy shape where the filtered list is empty and the unfiltered retry is denied. | Phase 2 | Open | Code read as correct by reviewers. |
| R18 | phase 1 final review | Low | ora-dbxchecker.py `main` get_tenancy | A denied tenancy-name lookup is recorded, so a scan that only lost the "Tenancy:" header exits 3. | Owner decision | Open | Kept per the phase 1 plan; could become an ignore-marker name lookup. |
