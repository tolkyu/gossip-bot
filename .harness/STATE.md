# STATE
- Phase: release 2.0 deployed 2026-11-30 (includes 1.1, 1.2); owner live check pending
- Evidence: 2.0 final pytest 1813 passed (2026-11-30); security T28 no critical/high; migration and rollback rehearsed in Docker
- MVP pushed to github.com/tolkyu/gossip-bot; no Claude attribution in commits. Production container runs from this repo: do not restart it without owner OK
- Limitations: no author blocking (D20); T13 LOW-A..D; cooldown resets on restart; unknown posts are handled manually; final small edits (D25) not re-reviewed by security/QA agents
- Active: none. Rollback: volume gossip-bot_backup-mvp and image gossip-bot-mvp:rollback (v1 data; delete both after owner acceptance)
- Decisions: `.harness/DECISIONS.md` D1-D38
- The owner has a local `.env`: never read it
