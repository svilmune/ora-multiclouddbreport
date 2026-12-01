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
