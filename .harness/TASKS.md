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
