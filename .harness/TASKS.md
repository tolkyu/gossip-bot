# TASKS
| ID | Description | Pri | Agent | Deps | Acceptance | Status |
|---|---|---|---|---|---|---|
| T0 | Harness bootstrap | P0 | orchestrator | - | Fresh session shows 6 agents, correct model and effort | DONE |
| T1 | docs/REQUIREMENTS.md | P0 | business-analyst | T0 | Testable numbered requirements | DONE |
| T2 | bot/texts.py, docs/UX.md | P0 | ux-writer | T0 | All copy Ukrainian, privacy warning | DONE |
| T3 | docs/ARCHITECTURE.md | P0 | solution-architect | T1,T2 | Schema, modules, state transitions | DONE |
| T4 | Privacy review of the design | P0 | security-reviewer | T3 | No open critical/high | DONE |
| T5 | Slices 1-5: config, db, membership, navigation, drafts, publishing (text) | P0 | python-developer | T4 | Tests, ruff green | DONE |
| T6 | Slices 6-10: media, replies, deletion, reports, stats, Docker | P0 | python-developer | T5 | Tests, ruff green | DONE |
| T7 | Independent QA | P0 | qa-engineer | T6 | Section 16 list covered | DONE |
| T8 | Security audit | P0 | security-reviewer | T6 | No open critical/high | DONE |
| T9 | Fix defects | P0 | python-developer | T7,T8 | Regression tests | DONE |
| T10 | README, delivery, Docker validation | P0 | orchestrator | T12,T13 | Section 20 | DONE |
| T11 | Commands and navigation R55-R62 | P0 | python-developer | T9 | Tests, ruff green; existing flows preserved | DONE |
| T12 | Independent QA of R55-R62 and T9 | P0 | qa-engineer | T11 | Full suite green | DONE |
| T13 | Security review of the T9+T11 diff | P0 | security-reviewer | T11 | No open critical/high | DONE |
| T14 | Release 1.1 R63-R69 | P1 | python-developer | T10 | Tests, ruff green; migration safe | DONE |
| T15 | QA of T14 | P1 | qa-engineer | T14 | Full suite green | DONE |
| T16 | Security review of T14 and D25 edits | P1 | security-reviewer | T14 | No open critical/high | DONE |
| T17 | Release 1.2 R70-R76 | P2 | python-developer | T14,T18 | Tests, ruff green | DONE |
| T18 | bot/questions.py | P2 | ux-writer | - | 60 safe Ukrainian questions | DONE |
| T19 | QA of T17 | P2 | qa-engineer | T17 | Full suite green | DONE |
| T20 | Security review of T17 | P2 | security-reviewer | T17 | No open critical/high | DONE |
| T21 | Design docs/MULTITENANT.md (R77-R92) | P0 | solution-architect | - | Schema, migration, staged plan | DONE |
| T22 | Security review of the T21 design | P0 | security-reviewer | T21 | No open critical/high | DONE |
| T23 | Stage A: schema, migration, group_id everywhere, one group in use | P0 | python-developer | T19,T20,T22 | Full suite green | DONE |
| T24 | Stage B (a: S3+S4 registration, migration signals; b: S5-S7 selection, links, UI, fan-out, docs) | P0 | python-developer | T23 | Full suite green | DONE |
| T25 | QA: isolation and migration | P0 | qa-engineer | T24 | Full suite green | DONE |
| T26 | Security audit of isolation | P0 | security-reviewer | T24 | No open critical/high | DONE |
| T27 | Fix T25 defects and D37 items | P0 | python-developer | T25,T26 | Regression tests, full suite green | DONE |
| T28 | Focused re-check of the T27 diff (security, QA) | P0 | security-reviewer, qa-engineer | T27 | No open critical/high | DONE |
| T29 | Deploy 2.0: owner OK, DB backup, redeploy, verify, push | P0 | orchestrator | T28 | startup_ok, legacy group active | DONE |
