# Release 3.0

Roadmap: `docs/superpowers/plans/2026-11-30-release-3.0-roadmap.md`. Each phase: branch → detailed
plan → TDD → live validation (`$ORA_VALIDATE_PROFILE`, output in `runs/`) → `/tfg-review` → PR.

**Release 3.0**

- [x] Phase 0: Foundations (venv, pytest harness, goldens, CI, live baseline): `2026-11-30-phase0-test-harness.md`
- [x] Phase 1: Scan-issues ledger and exit codes: `2026-11-30-phase1-scan-issues.md`
- [x] Phase 2: Output parity (JSON, CSV): `2026-12-02-phase2-output-parity.md`
- [ ] Phase 3: Correctness batch (D4–D9, D17–D20, multicloud provider)
- [ ] Phase 4: Release 3.0 (split requirements, VERSION 3.0, README upgrade notes, tag)

**After 3.0**

- [ ] Phase 5: Quick UI fixes (print, filter, fonts), 3.1
- [ ] Phase 6: Shared view model, executive summary, findings engine, 3.2
- [ ] Phase 7: PDF layout and parity, 3.3
- [ ] Phase 8: Status and capacity visuals, 3.3
- [ ] Phase 9: Run diff, 3.4

## Review

- **Phase 2 (2026-12-02):**
  - JSON has typed inventory keys, `schema_version` 3.0, `costs_status` and a costs block.
  - CSV is written as typed sections, with costs, metrics and ISSUE rows.
  - R8, R9, R16, R17 and R19 are fixed; R20–R27 are registered.
  - 124 tests pass.
  - Live check passed: JSON lists the Exascale vault and the serverless ADB; CSV sections are consistent; the exit-4 CSV has ISSUE rows.
