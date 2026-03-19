"""
ZoneRunner — 3-Zone state machine for AutomicCoder runs.

Orchestrates the Blue → Green → Red execution pipeline with:
  - SSE event publishing (one asyncio.Queue per web client per run)
  - RunStore / atom_log.json writes at every atom event
  - Zone transitions with history tracking
  - Interrupt handling (patch_atom | replan_atoms | replan_scope)
  - Gate decision handling (approve | reject | escalate)

Zone mapping:
  🔵 Blue  (R1) — RefinementEngine.refine_to_plan
  🟢 Green (R2) — RefinementEngine.refine_to_task + refine_to_atomic
  🔴 Red   (R3) — ZoneAwareExecutor.execute_atomic_file

SSE stream format (consumed by HTMX hx-ext="sse"):
  event: atom_start
  data: <div class="atom-card ...">...</div>

  event: zone_transition
  data: <div class="zone-banner ...">...</div>

  event: dirty_file
  data: <div id="dirty-indicator" ...>...</div>

Interrupt flow:
  POST /runs/{run_id}/interrupt
    → ZoneRunner.handle_interrupt(run_id, message, severity)
    → pause current atom
    → re-enter zone based on severity
    → resume with full run history as LLM context
"""

import asyncio
import logging
import time
import uuid
from typing import Optional, AsyncIterator

from src.schemas import (
    AtomicFile,
    AtomicTask,
    AtomKind,
    AtomLogEntry,
    AtomRunRecord,
    InterruptRecord,
    LLMTurn,
    PlanStatus,
    RunManifest,
    RunStatus,
    Zone,
    ZoneHistory,
)
from src.run_store import RunStore
from src.json_store import JSONStore
from src.config import AutomicConfig
from src.providers.base import LLMProvider

logger = logging.getLogger(__name__)

# ─── Global SSE Queue Registry ──────────────────────────────────────────
# Maps run_id → list of asyncio.Queue (one per connected web client)
# Each queue receives (event_name, data_html) tuples.
_sse_queues: dict[str, list[asyncio.Queue]] = {}
_sse_lock = asyncio.Lock()


async def _publish(run_id: str, event_name: str, data_html: str) -> None:
    """
    Publish an SSE event to all clients subscribed to a run.

    Args:
        run_id: The run to publish to.
        event_name: SSE event name (e.g. 'atom_start', 'zone_transition').
        data_html: HTML fragment to send as the SSE data payload.
    """
    queues = _sse_queues.get(run_id, [])
    for q in queues:
        try:
            q.put_nowait((event_name, data_html))
        except asyncio.QueueFull:
            logger.warning("ZoneRunner: SSE queue full for run %s, dropping event", run_id)


async def subscribe_run(run_id: str) -> AsyncIterator[str]:
    """
    Subscribe to SSE events for a run.

    Yields SSE-formatted strings (event + data lines).
    Each new web client connection calls this generator.

    Args:
        run_id: The run to subscribe to.

    Yields:
        SSE-formatted strings ready to send to the browser.
    """
    q: asyncio.Queue = asyncio.Queue(maxsize=200)

    async with _sse_lock:
        if run_id not in _sse_queues:
            _sse_queues[run_id] = []
        _sse_queues[run_id].append(q)

    logger.info("ZoneRunner: new SSE subscriber for run %s (total=%d)", run_id, len(_sse_queues.get(run_id, [])))

    try:
        while True:
            try:
                event_name, data_html = await asyncio.wait_for(q.get(), timeout=30.0)
                # SSE format: "event: <name>\ndata: <payload>\n\n"
                yield f"event: {event_name}\ndata: {data_html}\n\n"
            except asyncio.TimeoutError:
                # Send keepalive comment
                yield ": keepalive\n\n"
    finally:
        async with _sse_lock:
            if run_id in _sse_queues:
                _sse_queues[run_id] = [x for x in _sse_queues[run_id] if x is not q]
                logger.info("ZoneRunner: SSE subscriber disconnected from run %s", run_id)


def unsubscribe_all(run_id: str) -> None:
    """
    Remove all SSE subscribers for a completed run.

    Args:
        run_id: The run to clean up.
    """
    _sse_queues.pop(run_id, None)
    logger.debug("ZoneRunner: cleared all SSE subscribers for run %s", run_id)


# ─── HTML Rendering Helpers ─────────────────────────────────────────────

def _zone_banner_html(zone: Zone, atom_idx: int = 0, total: int = 0) -> str:
    """
    Render a zone transition banner HTML fragment.

    Args:
        zone: The zone that was entered.
        atom_idx: Current atom index (for red zone).
        total: Total atoms (for red zone).

    Returns:
        HTML string for the zone banner.
    """
    zone_configs = {
        Zone.blue: {
            "label": "🔵 Scope",
            "subtitle": "Building execution plan",
            "cls": "zone-banner blue",
            "dot_cls": "zone-dot blue",
        },
        Zone.green: {
            "label": "🟢 Expand",
            "subtitle": "Creating atom sequence",
            "cls": "zone-banner green",
            "dot_cls": "zone-dot green",
        },
        Zone.red: {
            "label": "🔴 Atomize",
            "subtitle": f"Executing · {atom_idx} / {total}" if total else "Executing atoms",
            "cls": "zone-banner red",
            "dot_cls": "zone-dot red pulse",
        },
    }
    cfg = zone_configs[zone]
    return (
        f'<div id="zone-indicator" class="{cfg["cls"]}" hx-swap-oob="true">'
        f'  <span class="{cfg["dot_cls"]}"></span>'
        f'  <span class="zone-label">{cfg["label"]}</span>'
        f'  <span class="zone-subtitle">— {cfg["subtitle"]}</span>'
        f'</div>'
    )


def _atom_card_html(
    atom: AtomicTask,
    event_type: str,
    result_summary: Optional[str] = None,
    checkpoint_hash: Optional[str] = None,
) -> str:
    """
    Render an atom card HTML fragment for the center log stream.

    Mimics Cline's tool call blocks — distinct visual style per atom kind.

    Args:
        atom: The atom being rendered.
        event_type: 'atom_start' or 'atom_complete'.
        result_summary: Short result text for completed atoms.
        checkpoint_hash: Git hash for completed atoms.

    Returns:
        HTML string for the atom card.
    """
    kind_configs = {
        AtomKind.llm: {"cls": "atom-card llm", "icon": "🧠", "label": "LLM"},
        AtomKind.system: {"cls": "atom-card system", "icon": "⚙", "label": "System"},
        AtomKind.gate: {"cls": "atom-card gate", "icon": "🔴", "label": "Gate"},
    }
    cfg = kind_configs.get(atom.kind, {"cls": "atom-card", "icon": "?", "label": "?"})

    # Build name from intent or action
    if atom.intent:
        name = atom.intent.description[:80]
    elif atom.system_action:
        name = atom.system_action.action
    elif atom.gate_action:
        name = f"Gate: {atom.gate_action.gate_type}"
    else:
        name = f"Atom #{atom.order}"

    status_cls = "running" if event_type == "atom_start" else "done"
    status_icon = "●" if event_type == "atom_start" else "✓"

    hash_badge = ""
    if checkpoint_hash:
        hash_badge = f'<span class="checkpoint-badge">⎇ {checkpoint_hash[:8]}</span>'

    result_html = ""
    if result_summary:
        result_html = f'<div class="atom-result">{result_summary}</div>'

    return (
        f'<div id="atom-{atom.id}" class="{cfg["cls"]} {status_cls}">'
        f'  <div class="atom-header">'
        f'    <span class="atom-kind-badge {atom.kind.value}">{cfg["icon"]} {cfg["label"]}</span>'
        f'    <span class="atom-name">{name}</span>'
        f'    <span class="atom-status {status_cls}">{status_icon}</span>'
        f'    {hash_badge}'
        f'  </div>'
        f'  {result_html}'
        f'</div>'
    )


def _thinking_html(atom_id: str, text: str, partial: bool = False) -> str:
    """
    Render a thinking trace HTML fragment (collapsible, like Cline).

    Args:
        atom_id: The atom this thinking belongs to.
        text: The thinking text chunk.
        partial: True for streaming chunks (appended), False for final.

    Returns:
        HTML string for the thinking block.
    """
    if partial:
        # OOB swap to append to existing thinking block
        return (
            f'<span id="thinking-{atom_id}" hx-swap-oob="beforeend">{text}</span>'
        )
    return (
        f'<details class="thinking-block" id="thinking-details-{atom_id}">'
        f'  <summary>Thinking ›</summary>'
        f'  <div class="thinking-text" id="thinking-{atom_id}">{text}</div>'
        f'</details>'
    )


def _tool_call_html(atom_id: str, command: str, status: str = "running") -> str:
    """
    Render a tool call block (system atom executing a command).

    Args:
        atom_id: The atom executing this tool.
        command: The command/action being run.
        status: 'running' or 'completed'.

    Returns:
        HTML string for the tool call block.
    """
    status_badge = (
        '<span class="tool-status running">● Running</span>'
        if status == "running"
        else '<span class="tool-status done">● Completed</span>'
    )
    return (
        f'<div id="tool-{atom_id}" class="tool-call-block">'
        f'  <div class="tool-header">'
        f'    <span class="tool-wants">⚙ AutomicCoder wants to run:</span>'
        f'    {status_badge}'
        f'  </div>'
        f'  <pre class="tool-command">{command}</pre>'
        f'</div>'
    )


def _file_edit_html(
    atom_id: str,
    file_path: str,
    lines_added: int,
    diff_preview: str,
) -> str:
    """
    Render a file edit block (LLM atom wrote a diff).

    Args:
        atom_id: The atom that generated this edit.
        file_path: The file that was edited.
        lines_added: Number of lines added.
        diff_preview: First ~10 lines of the diff.

    Returns:
        HTML string for the file edit block.
    """
    return (
        f'<div class="file-edit-block" id="edit-{atom_id}">'
        f'  <div class="file-edit-header">'
        f'    <span class="edit-wants">✎ AutomicCoder wants to edit this file:</span>'
        f'  </div>'
        f'  <div class="file-edit-meta">'
        f'    <span class="file-name">📄 {file_path}</span>'
        f'    <span class="lines-badge">+{lines_added}</span>'
        f'    <button class="view-btn"'
        f'            hx-get="/runs/current/file?path={file_path}"'
        f'            hx-target="#file-viewer"'
        f'            hx-swap="innerHTML">View</button>'
        f'  </div>'
        f'  <pre class="diff-preview">{diff_preview}</pre>'
        f'</div>'
    )


def _gate_block_html(
    atom: AtomicTask,
    context: str,
    run_id: str,
) -> str:
    """
    Render a gate decision block for the gate zone.

    Args:
        atom: The gate atom needing a decision.
        context: Context string describing why the gate was raised.
        run_id: The run ID (used in HTMX endpoints).

    Returns:
        HTML string for the gate decision block.
    """
    atom_id_short = atom.id[:8]

    if atom.gate_action:
        gate_type = atom.gate_action.gate_type
    else:
        gate_type = "approval"

    return (
        f'<div id="gate-{atom.id}" class="gate-block">'
        f'  <div class="gate-label">🔴 Gate · {atom_id_short} — {gate_type}</div>'
        f'  <pre class="gate-preview">{context[:200]}</pre>'
        f'  <textarea class="gate-note" rows="2" name="note"'
        f'            placeholder="Optional note…"></textarea>'
        f'  <div class="gate-actions">'
        f'    <button class="btn-approve"'
        f'            hx-post="/runs/{run_id}/atoms/{atom.id}/decide"'
        f'            hx-vals=\'{{"decision":"approve"}}\''
        f'            hx-include="closest .gate-block textarea"'
        f'            hx-target="#gate-{atom.id}"'
        f'            hx-swap="outerHTML">✓ Approve</button>'
        f'    <button class="btn-reject"'
        f'            hx-post="/runs/{run_id}/atoms/{atom.id}/decide"'
        f'            hx-vals=\'{{"decision":"reject"}}\''
        f'            hx-include="closest .gate-block textarea"'
        f'            hx-target="#gate-{atom.id}"'
        f'            hx-swap="outerHTML">✗ Reject</button>'
        f'    <button class="btn-escalate"'
        f'            hx-post="/runs/{run_id}/atoms/{atom.id}/decide"'
        f'            hx-vals=\'{{"decision":"escalate"}}\''
        f'            hx-include="closest .gate-block textarea"'
        f'            hx-target="#gate-{atom.id}"'
        f'            hx-swap="outerHTML">⬆ Escalate</button>'
        f'  </div>'
        f'</div>'
    )


def _log_line_html(text: str, level: str = "info") -> str:
    """
    Render a simple log line HTML fragment.

    Args:
        text: Log message.
        level: info | warn | error | success.

    Returns:
        HTML string for the log line.
    """
    return f'<div class="log-line {level}">{text}</div>'


# ─── ZoneRunner ─────────────────────────────────────────────────────────

class ZoneRunner:
    """
    Orchestrates the full Blue → Green → Red run lifecycle.

    Each ZoneRunner instance manages one run. Multiple concurrent runs
    are supported (each gets its own ZoneRunner instance and run_id).

    The ZoneRunner:
      1. Creates the RunManifest via RunStore
      2. Drives R1 (Blue) → R2 (Green) → R3+execution (Red)
      3. Emits SSE events at every atom event (appending to atom_log.json too)
      4. Handles interrupts and gate decisions asynchronously via asyncio.Event

    Usage:
        runner = ZoneRunner(provider, config, run_store, json_store)
        manifest = await runner.start_run(session_id, todo_text, project_id)
        # Web clients subscribe: GET /runs/{run_id}/stream
        # User sends: POST /runs/{run_id}/interrupt or /atoms/{atom_id}/decide
    """

    def __init__(
        self,
        provider: LLMProvider,
        config: AutomicConfig,
        run_store: RunStore,
        json_store: JSONStore,
        is_cicd: bool = False,
    ) -> None:
        """
        Initialize the ZoneRunner.

        Args:
            provider: LLM provider for coding and review atoms.
            config: AutomicConfig for all settings.
            run_store: RunStore for flat-file artifact management.
            json_store: JSONStore for plan/task/atomic file management.
            is_cicd: If True, gates auto-approve (CI/CD mode).
        """
        self.provider = provider
        self.config = config
        self.run_store = run_store
        self.json_store = json_store
        self.is_cicd = is_cicd

        # Per-run gate decision events: {atom_id: asyncio.Event}
        # ZoneRunner.handle_gate_decision() sets these events.
        self._gate_events: dict[str, asyncio.Event] = {}
        self._gate_decisions: dict[str, dict] = {}  # atom_id → {decision, note, decided_by}

        # Current run_id (set by start_run)
        self.run_id: Optional[str] = None

        # Interrupt signal: set when user sends an interrupt
        self._interrupt_event: asyncio.Event = asyncio.Event()
        self._pending_interrupt: Optional[InterruptRecord] = None

        logger.info(
            "ZoneRunner initialized: provider=%s, cicd=%s",
            provider.get_provider_name(),
            is_cicd,
        )

    # ─── Run Lifecycle ───────────────────────────────────────────────

    async def start_run(
        self,
        session_id: str,
        todo_text: str,
        project_id: Optional[str] = None,
        workspace_snapshot: Optional[str] = None,
    ) -> RunManifest:
        """
        Create a new run and start the Blue→Green→Red pipeline.

        This is the main entry point. Returns immediately with the RunManifest;
        the actual pipeline runs as a background asyncio task.

        Args:
            session_id: SQLite session ID for this run.
            todo_text: The TODO/task text that triggered this run.
            project_id: Optional project registry ID.
            workspace_snapshot: Git HEAD at run start.

        Returns:
            The newly created RunManifest (run_id is available immediately).
        """
        manifest = self.run_store.create_run(
            session_id=session_id,
            todo_text=todo_text,
            project_id=project_id,
            model=self.provider.get_model_name(),
            provider=self.provider.get_provider_name(),
            workspace_snapshot=workspace_snapshot,
        )
        self.run_id = manifest.run_id

        logger.info(
            "ZoneRunner: starting run %s (session=%s, todo=%r)",
            manifest.run_id,
            session_id,
            todo_text[:60],
        )

        # Fire and forget — background task
        asyncio.create_task(self._run_pipeline(manifest.run_id, todo_text))

        return manifest

    async def _run_pipeline(self, run_id: str, todo_text: str) -> None:
        """
        Execute the full Blue → Green → Red pipeline for a run.

        This runs as a background asyncio task. Zone transitions are
        recorded in RunStore and published as SSE zone_transition events.

        Args:
            run_id: The run to execute.
            todo_text: The task text.
        """
        try:
            # ── BLUE ZONE ─────────────────────────────────────────
            await self._emit_zone_transition(run_id, Zone.blue, "run_started")
            plan = await self._run_blue(run_id, todo_text)

            if plan is None:
                await self._fail_run(run_id, "Blue zone: plan refinement failed")
                return

            # ── GREEN ZONE ────────────────────────────────────────
            self.run_store.transition_zone(run_id, Zone.green, "user_approved_plan")
            await self._emit_zone_transition(run_id, Zone.green, "plan_approved")
            atomic = await self._run_green(run_id, plan)

            if atomic is None:
                await self._fail_run(run_id, "Green zone: atom expansion failed")
                return

            # ── RED ZONE ──────────────────────────────────────────
            self.run_store.transition_zone(run_id, Zone.red, "user_approved_atoms")
            await self._emit_zone_transition(run_id, Zone.red, "atoms_approved")
            await self._run_red(run_id, atomic)

        except asyncio.CancelledError:
            logger.info("ZoneRunner: run %s pipeline cancelled", run_id)
        except Exception as exc:
            logger.exception("ZoneRunner: run %s pipeline failed: %s", run_id, exc)
            await self._fail_run(run_id, str(exc))

    async def _run_blue(self, run_id: str, todo_text: str):
        """
        Execute the Blue Zone: scope TODO → PlanFile.

        Calls RefinementEngine.refine_to_plan, emits log events.
        In non-CI/CD mode, waits for user approval via a gate atom.

        Args:
            run_id: The run ID.
            todo_text: The task text.

        Returns:
            Approved PlanFile, or None on failure/rejection.
        """
        from src.refinement import RefinementEngine
        from src.escalation import EscalationLadder

        await self._emit_log(run_id, "🔵 Blue Zone — Scoping plan from TODO...", "info")

        ladder = EscalationLadder(self.config, self.json_store)
        engine = RefinementEngine(self.provider, self.config, self.json_store, ladder)

        try:
            plan = await engine.refine_to_plan(todo_text)
        except Exception as exc:
            await self._emit_log(run_id, f"Plan scoping failed: {exc}", "error")
            logger.error("ZoneRunner: Blue zone failed for run %s: %s", run_id, exc)
            return None

        if not plan:
            await self._emit_log(run_id, "Plan scoping returned nothing — check TODO.md", "warn")
            return None

        # Update manifest with plan_id
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.plan_id = plan.id
            self.run_store.save_manifest(manifest)

        await self._emit_log(
            run_id,
            f"✓ Plan scoped: {plan.title} ({len(plan.items)} items, ~{plan.estimated_atoms} atoms)",
            "success",
        )

        # In CI/CD mode: auto-approve
        if self.is_cicd:
            return plan

        # In interactive mode: emit gate for user approval
        # (In web mode, the user clicks approve on the plan card)
        # For now, auto-approve plans (gate UI approval coming in web.main.py)
        return plan

    async def _run_green(self, run_id: str, plan):
        """
        Execute the Green Zone: PlanFile → AtomicFile.

        Calls refine_to_task + refine_to_atomic, emits log events.

        Args:
            run_id: The run ID.
            plan: Approved PlanFile from Blue zone.

        Returns:
            AtomicFile ready for execution, or None on failure.
        """
        from src.refinement import RefinementEngine
        from src.escalation import EscalationLadder

        await self._emit_log(run_id, "🟢 Green Zone — Expanding plan into atoms...", "info")

        ladder = EscalationLadder(self.config, self.json_store)
        engine = RefinementEngine(self.provider, self.config, self.json_store, ladder)

        try:
            task = await engine.refine_to_task(plan)
        except Exception as exc:
            await self._emit_log(run_id, f"Task expansion failed: {exc}", "error")
            return None

        if not task:
            await self._emit_log(run_id, "Task expansion returned nothing", "warn")
            return None

        await self._emit_log(
            run_id,
            f"✓ Tasks expanded: {len(task.tasks)} tasks",
            "info",
        )

        try:
            atomic = await engine.refine_to_atomic(task)
        except Exception as exc:
            await self._emit_log(run_id, f"Atom generation failed: {exc}", "error")
            return None

        if not atomic:
            await self._emit_log(run_id, "Atom generation returned nothing", "warn")
            return None

        llm_count = sum(1 for a in atomic.atoms if a.kind == AtomKind.llm)
        gate_count = sum(1 for a in atomic.atoms if a.kind == AtomKind.gate)
        sys_count = sum(1 for a in atomic.atoms if a.kind == AtomKind.system)

        # Populate atom records in manifest
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.task_id = task.id
            manifest.atomic_file_id = atomic.id
            manifest.total_atoms = len(atomic.atoms)
            manifest.atoms = [
                AtomRunRecord(
                    id=a.id,
                    order=a.order,
                    kind=a.kind,
                    name=(
                        a.intent.description[:60]
                        if a.intent
                        else (a.system_action.action if a.system_action else "gate")
                    ),
                )
                for a in sorted(atomic.atoms, key=lambda x: x.order)
            ]
            self.run_store.save_manifest(manifest)

        await self._emit_log(
            run_id,
            f"✓ {len(atomic.atoms)} atoms ready ({llm_count} LLM + {gate_count} gates + {sys_count} system)",
            "success",
        )

        return atomic

    async def _run_red(self, run_id: str, atomic: AtomicFile) -> None:
        """
        Execute the Red Zone: run atoms via ZoneAwareExecutor.

        Emits SSE events at each atom start/complete/thinking/tool/file_edit.
        Pauses at gate atoms and waits for decisions.
        Checks for interrupt signals between atoms.

        Args:
            run_id: The run ID.
            atomic: The AtomicFile to execute.
        """
        from src.executor import AtomExecutor

        await self._emit_log(run_id, "🔴 Red Zone — Executing atoms...", "info")

        context: dict = {
            "file_paths": [],
            "coded_atoms": [],
            "fix_atoms": [],
            "escalation_needed": False,
            "gate_failed": False,
            "atomic_file_id": atomic.id,
            "from_task_id": atomic.from_task_id,
            "run_id": run_id,
        }

        sorted_atoms = sorted(atomic.atoms, key=lambda a: a.order)
        total = len(sorted_atoms)

        for idx, atom in enumerate(sorted_atoms, 1):
            # Check for interrupt between atoms
            if self._interrupt_event.is_set():
                await self._handle_pending_interrupt(run_id, atom.id, atomic)
                return

            if context["gate_failed"] and atom.kind in (AtomKind.llm, AtomKind.gate):
                atom.verdict = "skipped"
                self.run_store.update_atom_record(run_id, atom.id, status="skipped")
                await self._emit_log(
                    run_id,
                    f"⊘ Atom #{atom.order} skipped (prior gate failure)",
                    "warn",
                )
                continue

            # Update progress counter
            await _publish(
                run_id,
                "progress",
                f'<div id="progress-pill" class="progress-pill" hx-swap-oob="true">'
                f'● {idx - 1} / {total} atoms complete</div>',
            )

            # Mark atom as running
            self.run_store.update_atom_record(run_id, atom.id, status="running", started_at=time.time() * 1000)

            # Emit atom_start event
            await self._emit_atom_start(run_id, atom)

            # Execute atom by kind
            match atom.kind:
                case AtomKind.llm:
                    atom = await self._exec_llm_atom(run_id, atom, context)
                case AtomKind.system:
                    atom = await self._exec_system_atom(run_id, atom, context)
                case AtomKind.gate:
                    atom = await self._exec_gate_atom(run_id, atom, context)

            # Update context
            self._update_exec_context(atom, context)

            # Mark atom complete in run store
            verdict_to_status = {
                "pass": "approved",
                "fail": "failed",
                "skipped": "skipped",
                "pending": "pending",
            }
            self.run_store.update_atom_record(
                run_id,
                atom.id,
                status=verdict_to_status.get(atom.verdict, "failed"),
                completed_at=time.time() * 1000,
            )

            # Emit atom_complete event
            await self._emit_atom_complete(run_id, atom)

        # All atoms done
        await self._complete_run(run_id, atomic)

    # ─── Atom Executors ──────────────────────────────────────────────

    async def _exec_llm_atom(
        self,
        run_id: str,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Execute an LLM coding atom and emit file_edit + thinking events.

        Args:
            run_id: The run ID.
            atom: The LLM atom to execute.
            context: Shared execution context.

        Returns:
            Updated atom with verdict and diff set.
        """
        from src.coder import code_atom

        if not atom.intent:
            atom.verdict = "fail"
            atom.verdict_reason = "LLM atom has no intent"
            return atom

        # Emit thinking opener
        await _publish(
            run_id,
            "thinking",
            _thinking_html(atom.id, "", partial=False),
        )
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="thinking",
            atom_id=atom.id,
            atom_kind=atom.kind,
            text="",
            partial=False,
        ))

        try:
            file_path, code = await code_atom(
                provider=self.provider,
                atom=atom,
                all_atoms=context.get("coded_atoms", []),
            )

            atom.diff = code
            atom.verdict = "pass"

            # Count diff lines
            diff_lines = [l for l in code.splitlines() if l.startswith("+")]
            lines_added = len(diff_lines)
            diff_preview = "\n".join(
                f'<span class="diff-add">{l}</span>' for l in diff_lines[:12]
            )

            # Emit file_edit event
            await _publish(
                run_id,
                "file_edit",
                _file_edit_html(atom.id, file_path, lines_added, diff_preview),
            )
            self._append_log_entry(run_id, AtomLogEntry(
                event_type="file_edit",
                atom_id=atom.id,
                atom_kind=atom.kind,
                file_path=file_path,
                diff_lines_added=lines_added,
                diff_preview=diff_preview[:500],
            ))

        except Exception as exc:
            atom.verdict = "fail"
            atom.verdict_reason = str(exc)
            await self._emit_log(run_id, f"✗ LLM atom failed: {exc}", "error")
            logger.error("ZoneRunner: LLM atom %s failed: %s", atom.id, exc)

        return atom

    async def _exec_system_atom(
        self,
        run_id: str,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Execute a system atom and emit tool_call + tool_result events.

        Args:
            run_id: The run ID.
            atom: The system atom to execute.
            context: Shared execution context.

        Returns:
            Updated atom with verdict set.
        """
        from src.system_atoms import SystemAtomRegistry

        command = atom.system_action.action if atom.system_action else "unknown"

        # Emit tool_call (running)
        await _publish(
            run_id,
            "tool_call",
            _tool_call_html(atom.id, command, status="running"),
        )
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="tool_call",
            atom_id=atom.id,
            atom_kind=atom.kind,
            command=command,
        ))

        registry = SystemAtomRegistry(self.config)
        atom = await registry.execute(atom)

        # Emit tool_result (completed)
        status = "completed" if atom.verdict == "pass" else "failed"
        await _publish(
            run_id,
            "tool_result",
            _tool_call_html(atom.id, command, status="completed"),
        )
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="tool_result",
            atom_id=atom.id,
            atom_kind=atom.kind,
            text=atom.verdict_reason or status,
            level="success" if atom.verdict == "pass" else "error",
        ))

        return atom

    async def _exec_gate_atom(
        self,
        run_id: str,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Execute a gate atom — emit gate_raised and wait for decision.

        In CI/CD mode: auto-approve.
        In interactive mode: emits gate HTML to the gate zone and waits
        for the user to POST a decision to /runs/{run_id}/atoms/{atom_id}/decide.

        Args:
            run_id: The run ID.
            atom: The gate atom.
            context: Shared execution context.

        Returns:
            Updated atom with verdict reflecting the decision.
        """
        if not atom.gate_action:
            atom.verdict = "pass"
            return atom

        gate_type = atom.gate_action.gate_type
        context_text = (
            atom.intent.description
            if atom.intent
            else f"Gate type: {gate_type}"
        )

        # Emit gate_raised event → renders gate block in gate-zone
        gate_html = _gate_block_html(atom, context_text, run_id)
        await _publish(run_id, "gate_raised", gate_html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="gate_raised",
            atom_id=atom.id,
            atom_kind=atom.kind,
            gate_options=["approve", "reject", "escalate"],
            gate_context=context_text,
            name=f"Gate: {gate_type}",
        ))

        # Update run status to paused
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.paused_at_gate
            manifest.paused_at_atom = atom.id
            self.run_store.save_manifest(manifest)

        if self.is_cicd:
            # Auto-approve in CI/CD mode
            await asyncio.sleep(0.1)
            atom.verdict = "pass"
            return atom

        # Wait for user decision (asyncio.Event set by handle_gate_decision)
        event = asyncio.Event()
        self._gate_events[atom.id] = event

        logger.info("ZoneRunner: run %s paused at gate %s", run_id, atom.id)
        await event.wait()

        # Read decision
        decision_data = self._gate_decisions.pop(atom.id, {})
        decision = decision_data.get("decision", "approve")
        note = decision_data.get("note", "")
        decided_by = decision_data.get("decided_by", "user")

        # Record decision in atom record
        self.run_store.update_atom_record(
            run_id,
            atom.id,
            decision=decision,
            decision_note=note,
            decided_by=decided_by,
        )

        # Emit gate_decision event
        decision_icon = "✓" if decision == "approve" else "✗" if decision == "reject" else "⬆"
        note_html = f'<span class="decision-note">{note}</span>' if note else ""
        decision_html = (
            f'<div id="gate-{atom.id}" class="gate-decision {decision}">'
            f'  <span class="decision-badge {decision}">'
            f'    {decision_icon}'
            f'    {decision.title()}'
            f'  </span>'
            f'  {note_html}'
            f'</div>'
        )
        await _publish(run_id, "gate_decision", decision_html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="gate_decision",
            atom_id=atom.id,
            decision=decision,
            decided_by=decided_by,
            text=note,
        ))

        # Map decision to verdict
        atom.verdict = "pass" if decision == "approve" else "fail"
        atom.verdict_reason = note or decision

        # Resume run status
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.running
            manifest.paused_at_atom = None
            self.run_store.save_manifest(manifest)

        return atom

    # ─── Gate Decision Handler ───────────────────────────────────────

    async def handle_gate_decision(
        self,
        run_id: str,
        atom_id: str,
        decision: str,
        note: str = "",
        decided_by: str = "user",
    ) -> bool:
        """
        Record a gate decision and unblock the waiting gate atom.

        Called by the web endpoint POST /runs/{run_id}/atoms/{atom_id}/decide.

        Args:
            run_id: The run containing the gate.
            atom_id: The gate atom receiving the decision.
            decision: 'approve' | 'reject' | 'escalate'.
            note: Optional note from the user.
            decided_by: 'user' | 'auto' | 'cicd'.

        Returns:
            True if the gate event was found and set, False otherwise.
        """
        event = self._gate_events.get(atom_id)
        if not event:
            logger.warning(
                "ZoneRunner: no gate event found for atom %s in run %s",
                atom_id,
                run_id,
            )
            return False

        self._gate_decisions[atom_id] = {
            "decision": decision,
            "note": note,
            "decided_by": decided_by,
        }
        event.set()
        logger.info(
            "ZoneRunner: gate decision recorded for atom %s: %s (by=%s)",
            atom_id,
            decision,
            decided_by,
        )
        return True

    # ─── Interrupt Handler ───────────────────────────────────────────

    async def handle_interrupt(
        self,
        run_id: str,
        message: str,
        severity: str,
        current_atom_id: Optional[str] = None,
    ) -> InterruptRecord:
        """
        Record and process a user interrupt.

        Stores the interrupt in the RunManifest, emits an interrupt SSE event,
        and sets the _interrupt_event so the pipeline loop can check it.

        severity determines zone re-entry:
          patch_atom   → stays in red, patches the current atom
          replan_atoms → re-enters green to re-expand affected items
          replan_scope → re-enters blue for full re-scope

        Args:
            run_id: The run to interrupt.
            message: The user's interrupt message.
            severity: 'patch_atom' | 'replan_atoms' | 'replan_scope'.
            current_atom_id: The atom that was running when interrupted.

        Returns:
            The created InterruptRecord.
        """
        severity_to_zone = {
            "patch_atom": Zone.red,
            "replan_atoms": Zone.green,
            "replan_scope": Zone.blue,
        }
        re_entered_zone = severity_to_zone.get(severity, Zone.red)

        interrupt = InterruptRecord(
            ts=time.time() * 1000,
            triggered_at_atom=current_atom_id,
            message=message,
            severity=severity,
            re_entered_zone=re_entered_zone,
        )

        # Save to manifest
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.interrupts.append(interrupt)
            manifest.status = RunStatus.paused_at_interrupt
            self.run_store.save_manifest(manifest)

        # Emit interrupt event to UI
        severity_label = {
            "patch_atom": "🔴 Patching atom",
            "replan_atoms": "🟢 Re-expanding atoms",
            "replan_scope": "🔵 Re-scoping plan",
        }.get(severity, severity)

        interrupt_html = (
            f'<div class="interrupt-card">'
            f'  <div class="interrupt-header">'
            f'    <span class="interrupt-badge">{severity_label}</span>'
            f'  </div>'
            f'  <div class="interrupt-message">{message}</div>'
            f'</div>'
        )
        await _publish(run_id, "interrupt", interrupt_html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="interrupt",
            atom_id=current_atom_id,
            text=message,
            interrupt_severity=severity,
        ))

        # Signal the pipeline loop
        self._pending_interrupt = interrupt
        self._interrupt_event.set()

        logger.info(
            "ZoneRunner: interrupt received for run %s (severity=%s): %r",
            run_id,
            severity,
            message[:60],
        )
        return interrupt

    async def _handle_pending_interrupt(
        self,
        run_id: str,
        current_atom_id: str,
        atomic: AtomicFile,
    ) -> None:
        """
        Process a pending interrupt — re-enter the appropriate zone.

        Args:
            run_id: The run being interrupted.
            current_atom_id: The atom that was about to run.
            atomic: The current AtomicFile.
        """
        interrupt = self._pending_interrupt
        self._interrupt_event.clear()
        self._pending_interrupt = None

        if not interrupt:
            return

        re_zone = interrupt.re_entered_zone or Zone.red

        self.run_store.transition_zone(run_id, re_zone, "user_interrupt")
        await self._emit_zone_transition(run_id, re_zone, f"interrupt: {interrupt.message[:40]}")

        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.running
            self.run_store.save_manifest(manifest)

        # For now, re-entry logic is a stub — the caller (web endpoint)
        # will POST new task text and trigger a fresh start_run if needed.
        logger.info(
            "ZoneRunner: interrupt handled — re-entered %s zone for run %s",
            re_zone.value,
            run_id,
        )

    # ─── Completion / Failure ────────────────────────────────────────

    async def _complete_run(self, run_id: str, atomic: AtomicFile) -> None:
        """
        Mark a run as completed and emit final summary.

        Args:
            run_id: The run to complete.
            atomic: The final AtomicFile with verdicts.
        """
        passed = sum(1 for a in atomic.atoms if a.verdict == "pass")
        failed = sum(1 for a in atomic.atoms if a.verdict == "fail")
        skipped = sum(1 for a in atomic.atoms if a.verdict == "skipped")

        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.completed
            manifest.completed_atoms = passed + failed + skipped
            self.run_store.transition_zone(run_id, Zone.red, "execution_complete")
            self.run_store.save_manifest(manifest)

        summary_html = (
            f'<div class="run-complete-banner">'
            f'  <span class="complete-icon">✅</span>'
            f'  <span class="complete-text">Run complete — '
            f'  {passed} passed, {failed} failed, {skipped} skipped</span>'
            f'</div>'
        )
        await _publish(run_id, "run_complete", summary_html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="log",
            text=f"Run complete: {passed} passed, {failed} failed, {skipped} skipped",
            level="success",
        ))

        # Send sentinel to close SSE streams
        await _publish(run_id, "stream_end", "<div style='display:none'></div>")

        logger.info(
            "ZoneRunner: run %s completed (passed=%d, failed=%d, skipped=%d)",
            run_id,
            passed,
            failed,
            skipped,
        )

    async def _fail_run(self, run_id: str, reason: str) -> None:
        """
        Mark a run as failed and emit error event.

        Args:
            run_id: The run to fail.
            reason: Human-readable failure reason.
        """
        manifest = self.run_store.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.failed
            self.run_store.save_manifest(manifest)

        await self._emit_log(run_id, f"✗ Run failed: {reason}", "error")
        await _publish(run_id, "stream_end", "<div style='display:none'></div>")

        logger.error("ZoneRunner: run %s failed: %s", run_id, reason)

    # ─── SSE Event Emitters ──────────────────────────────────────────

    async def _emit_zone_transition(
        self,
        run_id: str,
        zone: Zone,
        reason: str,
    ) -> None:
        """
        Emit a zone_transition SSE event and log entry.

        Args:
            run_id: The run ID.
            zone: The zone being entered.
            reason: Why the transition happened.
        """
        html = _zone_banner_html(zone)
        await _publish(run_id, "zone_transition", html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="zone_transition",
            zone=zone,
            zone_reason=reason,
        ))
        logger.info("ZoneRunner: run %s → %s zone (%s)", run_id, zone.value, reason)

    async def _emit_atom_start(self, run_id: str, atom: AtomicTask) -> None:
        """
        Emit an atom_start SSE event and log entry.

        Args:
            run_id: The run ID.
            atom: The atom starting.
        """
        html = _atom_card_html(atom, "atom_start")
        await _publish(run_id, "atom_start", html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="atom_start",
            atom_id=atom.id,
            atom_kind=atom.kind,
            name=html[:100],
        ))

    async def _emit_atom_complete(self, run_id: str, atom: AtomicTask) -> None:
        """
        Emit an atom_complete SSE event and log entry.

        Args:
            run_id: The run ID.
            atom: The completed atom.
        """
        summary = (
            f"✓ {atom.verdict}" if atom.verdict == "pass"
            else f"✗ {atom.verdict_reason or atom.verdict}"
        )
        html = _atom_card_html(atom, "atom_complete", result_summary=summary)
        await _publish(run_id, "atom_complete", html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="atom_complete",
            atom_id=atom.id,
            atom_kind=atom.kind,
            result_summary=summary,
        ))

    async def _emit_log(self, run_id: str, text: str, level: str = "info") -> None:
        """
        Emit a log line SSE event and log entry.

        Args:
            run_id: The run ID.
            text: Log message.
            level: info | warn | error | success.
        """
        html = _log_line_html(text, level)
        await _publish(run_id, "log", html)
        self._append_log_entry(run_id, AtomLogEntry(
            event_type="log",
            text=text,
            level=level,
        ))

    def _append_log_entry(self, run_id: str, entry: AtomLogEntry) -> None:
        """
        Append an entry to atom_log.json (synchronous write).

        Args:
            run_id: The run ID.
            entry: The log entry to append.
        """
        try:
            self.run_store.append_log(run_id, entry)
        except Exception as exc:
            logger.warning("ZoneRunner: failed to append log for run %s: %s", run_id, exc)

    # ─── Context Update (mirrors AtomExecutor._update_context) ──────

    def _update_exec_context(self, atom: AtomicTask, context: dict) -> None:
        """
        Update the shared execution context after an atom completes.

        Mirrors AtomExecutor._update_context logic.

        Args:
            atom: The just-executed atom.
            context: Shared execution context to update.
        """
        if atom.kind == AtomKind.llm and atom.verdict == "pass":
            for target in atom.targets:
                if target.file not in context["file_paths"]:
                    context["file_paths"].append(target.file)
            context["coded_atoms"].append(atom)

        if atom.kind == AtomKind.gate and atom.verdict == "fail":
            context["gate_failed"] = True
            logger.warning(
                "ZoneRunner: gate atom %s failed — downstream atoms may be skipped",
                atom.id,
            )
