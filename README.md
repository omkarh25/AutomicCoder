Dont we have any sort of progress bar that gets logged. I thought our cli was top class

For gate atoms, consider:

gate_type: Literal["approval","smoke_test","review","escalation"]

mode: Literal["manual","auto"] | None to override global CI/manual behavior per gate if needed later (e.g., always manual approval for dangerous changes).

Snapshots as hashes (direction_snapshot, guidance_snapshot, from_todo_hash) are smart, but:

Make sure you also store the raw text in DB or an archive/ JSON for debugging; hashes alone tell you “something changed” but not what.

For v0.2, you can just store the raw snippet that was used as context in the JSON itself; you can always move to hashes later.

Group escalations in TODO.md:

Instead of sprinkling many [ESCALATION] blocks inline, maintain a “Escalations” section at the bottom of TODO.md and append there; link back to the original TODO by ID/ref.

This prevents TODO.md from becoming noisy when the planner struggles.

Tag escalated items in DB:

Add escalated: bool and escalation_reason: str to plan/task records.

This gives DirectorAgent and you a clean query like “show me all escalated plans in the last 7 days”.

Wire only director propose:

Reads DB + logs + TODO.md + DirectorAgent.md.

Produces a git diff-style view of changes to TODO.md in the CLI.

You apply manually (or via a simple --apply flag that just writes the already computed diff).

Postpone:

Log scanning and git heuristics until base flow is stable.

Any “auto close TODOs” logic — keep it conservative until you see how AutomicCoder’s execution maps to real progress.

///////////////////////////

Schema changes

Update AtomicTask with kind, system_action, gate_action.

Add Pydantic models for plan/task/atomic JSON.

Add basic PlanRecord, TaskRecord, AtomicRecord tables or columns in DB to track escalation.

JSON refinement + store

Implement R1→R2→R3 as simple functions that:

Read MDs.

Call LLM.

Write plans/, tasks/, atoms/ JSON.

Wire caps + escalation writing to TODO.md (without DirectorAgent yet).

AtomExecutor + system/gate handlers

Implement dispatcher with a minimal set:

llm: call existing coder path.

system: git_commit, git_push, crystallize_to_db, update_todo_status.

gate: smoke_test (calls existing smoke) and approval (simple Y/N prompt).

Inject the standard tail automatically for atomic JSONs.

DirectorAgent (propose only)

Add director.py with:

propose command reading DB + TODO + DirectorAgent.md.

Shows a diff, no auto-apply.

Only then: Discord webhook + tiny HTMX panel for viewing sessions/logs.