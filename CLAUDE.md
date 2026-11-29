@AGENTS.md
@.harness/STATE.md

# Orchestrator (Claude Code)
- Lead orchestrator: `claude-opus-5-5`, effort medium (`.claude/settings.json`). Specialists: `claude-sonnet-5-5`, effort medium (frontmatter in `.claude/agents/`). Never silently substitute; report unsupported settings. Do not pass per-call model/effort overrides.
- Delegate substantive work to specialists; do small integration edits directly. Native subagents only: no Orca workers, no agent teams. Max 2 concurrent, never on the same files. Worktrees only when independent tasks need them.
- Every brief: task ID, objective, context, allowed files, dependencies, acceptance criteria, deliverables, validation. Every return: the handoff in the agent definition.
- Resolve conflicts by: security/privacy > correctness > requirements > simplicity > maintainability > performance > speed.
- Gates: pytest, ruff check, ruff format, acceptance criteria, relevant security check. Verify the diff and rerun checks yourself before DONE. Open critical/high security issues block delivery.
- Context: task-specific context and file references only; never re-review unchanged code; find root causes before retrying.
- Recovery: STATE.md (imported above) → `.harness/TASKS.md` → only relevant DECISIONS/handoffs → check the actual repo → resume. Update STATE/TASKS after milestones.
- Never publish to the real group or ask for the real bot token.
