"""
Web UI for AutomicCoder — Zone-aware run viewer with SSE streaming.

Endpoints:

  Layout (HTMX panels):
    GET  /                          — Main 3-panel page
    GET  /panels/past-runs          — Left panel: run history cards
    GET  /panels/current-run        — Center panel: active run (legacy polling)
    GET  /panels/notes              — Right panel: notes textarea
    POST /panels/notes              — Save notes

  SSE Streaming:
    GET  /runs/{run_id}/stream      — SSE event stream for live run
    GET  /runs/{run_id}/replay      — Static HTML replay of completed run
    GET  /runs/{run_id}/zone        — Zone indicator HTML fragment (hx-swap-oob)

  Run Actions:
    POST /run/start                 — Start a new run (todo_text + project_id)
    POST /runs/{run_id}/recreate    — Clone a past run, optionally from_atom_id
    POST /runs/{run_id}/interrupt   — Send interrupt (message + severity)
    POST /runs/{run_id}/star        — Toggle star flag
    DELETE /runs/{run_id}           — Soft-delete (archive) a run

  Gate Decisions:
    POST /runs/{run_id}/atoms/{atom_id}/decide — approve | reject | escalate

  Project Registry:
    GET  /projects/list             — List all registered projects (dropdown HTML)
    POST /projects/switch           — Switch active project
    POST /projects/register         — Register a new project directory
    DELETE /projects/{project_id}   — Remove a project from registry

Architecture:
  - RunStore: flat-file JSON per run (runs/{run_id}/)
  - SQLite: fast query mirror (sessions table)
  - ZoneRunner: per-run state machine + SSE publisher (stored in _active_runners)
  - ProjectRegistry: ~/.automicoder/projects.json
"""

import asyncio
import json
import logging
import os
import sys
import threading
import uuid
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, AsyncIterator

import aiosqlite
import uvicorn
from fastapi import FastAPI, Request, Form, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import load_config
from src.run_store import RunStore
from src.project_registry import ProjectRegistry
from src.schemas import RunStatus, Zone, RunManifest

logger = logging.getLogger(__name__)

# ─── App & Config ───────────────────────────────────────────────────────

app = FastAPI(title="AutomicCoder — Zone-aware Run Viewer")

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

DB_PATH = Path(__file__).parent.parent / "db" / "tasks.db"
RUNS_DIR = Path(__file__).parent.parent / "runs"
ARCHIVE_DIR = Path(__file__).parent.parent / "archive"

# Singletons
_run_store = RunStore(runs_dir=str(RUNS_DIR), archive_dir=str(ARCHIVE_DIR))
_project_registry = ProjectRegistry()

# Active ZoneRunner instances: run_id → ZoneRunner
_active_runners: dict[str, object] = {}

# In-memory notes (session-scoped)
_session_notes: dict[str, str] = {}


# ─── Database Helpers ────────────────────────────────────────────────────

async def _get_db():
    """Get async SQLite connection with Row factory."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(DB_PATH))
    conn.row_factory = aiosqlite.Row
    return conn


async def _get_all_sessions() -> list[dict]:
    """Fetch all sessions from SQLite, newest first."""
    conn = await _get_db()
    try:
        cursor = await conn.execute(
            "SELECT * FROM sessions ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    except Exception as exc:
        logger.warning("DB query failed (sessions): %s", exc)
        return []
    finally:
        await conn.close()


async def _get_active_session() -> Optional[dict]:
    """Get the currently in-progress session from SQLite."""
    conn = await _get_db()
    try:
        cursor = await conn.execute(
            "SELECT * FROM sessions WHERE status='in_progress' ORDER BY created_at DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        return dict(row) if row else None
    except Exception as exc:
        logger.warning("DB query failed (active session): %s", exc)
        return None
    finally:
        await conn.close()


async def _update_session_starred(session_id: str, starred: bool) -> None:
    """Mirror star toggle to SQLite."""
    conn = await _get_db()
    try:
        await conn.execute(
            "UPDATE sessions SET starred=? WHERE id=?",
            (1 if starred else 0, session_id),
        )
        await conn.commit()
    except Exception as exc:
        logger.warning("DB star update failed: %s", exc)
    finally:
        await conn.close()


async def _delete_session(session_id: str) -> None:
    """Soft-delete a session in SQLite."""
    conn = await _get_db()
    try:
        await conn.execute(
            "UPDATE sessions SET status='archived' WHERE id=?",
            (session_id,),
        )
        await conn.commit()
    except Exception as exc:
        logger.warning("DB delete failed: %s", exc)
    finally:
        await conn.close()


# ─── Formatting Helpers ──────────────────────────────────────────────────

def _time_ago(ts_ms: float) -> str:
    """Format a millisecond timestamp as relative time (e.g. '2h ago')."""
    if not ts_ms:
        return "unknown"
    diff = (datetime.now(timezone.utc).timestamp() * 1000) - ts_ms
    seconds = diff / 1000
    if seconds < 60:
        return f"{int(seconds)}s ago"
    elif seconds < 3600:
        return f"{int(seconds/60)}m ago"
    elif seconds < 86400:
        return f"{int(seconds/3600)}h ago"
    else:
        return f"{int(seconds/86400)}d ago"


def _time_label(ts_ms: float) -> str:
    """Format timestamp as HH:MM AM or date string."""
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        now = datetime.now(timezone.utc)
        if dt.date() == now.date():
            return dt.strftime("%-I:%M %p")
        return dt.strftime("%b %-d, %-I:%M %p")
    except Exception:
        return "unknown"


def _date_group(ts_ms: float) -> str:
    """Return 'TODAY', 'YESTERDAY', or 'OLDER' for grouping in the left panel."""
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        now = datetime.now(timezone.utc)
        delta = (now.date() - dt.date()).days
        if delta == 0:
            return "TODAY"
        elif delta == 1:
            return "YESTERDAY"
        else:
            return "OLDER"
    except Exception:
        return "OLDER"


def _status_dot(status: str) -> str:
    """Return CSS class for status dot."""
    if status in ("completed", "success"):
        return "success"
    elif status in ("failed", "fail"):
        return "failed"
    elif status == "running":
        return "running"
    elif status in ("paused_at_gate", "paused_at_interrupt"):
        return "paused"
    return "pending"


def _zone_badge(zone: str) -> str:
    """Return a zone badge HTML span."""
    zone_map = {
        "blue": "🔵",
        "green": "🟢",
        "red": "🔴",
    }
    return zone_map.get(zone, "⚪")


def _render_run_card(manifest: RunManifest) -> str:
    """
    Render a single run card HTML fragment for the left panel.

    Includes: status dot, title, timestamp, cost badge, star, delete.

    Args:
        manifest: The RunManifest to render.

    Returns:
        HTML string for the run card.
    """
    run_id = manifest.run_id
    status_cls = _status_dot(manifest.status.value)
    time_str = _time_label(manifest.created_at)
    todo_preview = (manifest.todo_text or "No task text")[:60]
    cost_str = f"${manifest.cost_usd:.4f}"
    zone_icon = _zone_badge(manifest.current_zone.value)
    star_cls = "starred" if manifest.starred else ""
    star_icon = "★" if manifest.starred else "☆"

    return f"""
<div class="run-card" id="run-card-{run_id}" data-run-id="{run_id}">
  <div class="run-card-top">
    <label class="run-checkbox">
      <input type="checkbox" class="bulk-select" value="{run_id}"/>
    </label>
    <div class="run-title"
         hx-get="/runs/{run_id}/replay"
         hx-target="#center-log"
         hx-swap="innerHTML"
         hx-push-url="false"
         style="cursor:pointer;flex:1;">
      <span class="status-dot {status_cls}"></span>
      {todo_preview}
    </div>
    <button class="star-btn {star_cls}"
            title="{'Unstar' if manifest.starred else 'Star'} this run"
            hx-post="/runs/{run_id}/star"
            hx-target="#run-card-{run_id}"
            hx-swap="outerHTML">
      {star_icon}
    </button>
  </div>
  <div class="run-card-meta">
    <span class="run-time">{zone_icon} {time_str}</span>
    <span class="cost-badge">{cost_str}</span>
    <div class="run-card-actions">
      <button class="recreate-btn"
              hx-post="/runs/{run_id}/recreate"
              hx-confirm="Recreate this run with the same config?"
              hx-target="#center-log"
              hx-swap="innerHTML"
              title="Recreate run">↺</button>
      <button class="delete-btn"
              hx-delete="/runs/{run_id}"
              hx-confirm="Delete this run?"
              hx-target="#run-card-{run_id}"
              hx-swap="outerHTML"
              title="Delete run">🗑</button>
    </div>
  </div>
</div>
"""


def _render_log_entry_html(entry) -> str:
    """
    Render a single AtomLogEntry as HTML for the center log stream.

    This is used for static replay of completed runs.

    Args:
        entry: AtomLogEntry to render.

    Returns:
        HTML string for the log entry.
    """
    from src.schemas import AtomLogEntry, AtomKind

    et = entry.event_type

    if et == "zone_transition":
        zone_classes = {"blue": "blue", "green": "green", "red": "red"}
        zone_val = entry.zone.value if entry.zone else "blue"
        cls = zone_classes.get(zone_val, "blue")
        labels = {"blue": "🔵 Scope", "green": "🟢 Expand", "red": "🔴 Atomize"}
        label = labels.get(zone_val, zone_val)
        return f'<div class="zone-banner {cls}"><span class="zone-label">{label}</span></div>'

    elif et in ("atom_start", "atom_complete"):
        kind_val = entry.atom_kind.value if entry.atom_kind else "llm"
        icons = {"llm": "🧠", "system": "⚙", "gate": "🔴"}
        labels = {"llm": "LLM", "system": "System", "gate": "Gate"}
        icon = icons.get(kind_val, "?")
        label = labels.get(kind_val, kind_val)
        status_cls = "running" if et == "atom_start" else "done"
        name = entry.name or f"Atom {entry.atom_id[:8] if entry.atom_id else '?'}"
        result = f'<div class="atom-result">{entry.result_summary}</div>' if entry.result_summary else ""
        return (
            f'<div class="atom-card {kind_val} {status_cls}">'
            f'  <div class="atom-header">'
            f'    <span class="atom-kind-badge {kind_val}">{icon} {label}</span>'
            f'    <span class="atom-name">{name[:80]}</span>'
            f'  </div>'
            f'  {result}'
            f'</div>'
        )

    elif et == "thinking":
        text = entry.text or ""
        return (
            f'<details class="thinking-block">'
            f'  <summary>Thinking ›</summary>'
            f'  <div class="thinking-text">{text}</div>'
            f'</details>'
        )

    elif et == "file_edit":
        fp = entry.file_path or "unknown"
        added = entry.diff_lines_added or 0
        preview = entry.diff_preview or ""
        return (
            f'<div class="file-edit-block">'
            f'  <div class="file-edit-header">'
            f'    <span class="edit-wants">✎ AutomicCoder edited this file:</span>'
            f'  </div>'
            f'  <div class="file-edit-meta">'
            f'    <span class="file-name">📄 {fp}</span>'
            f'    <span class="lines-badge">+{added}</span>'
            f'  </div>'
            f'  <pre class="diff-preview">{preview}</pre>'
            f'</div>'
        )

    elif et == "tool_call":
        cmd = entry.command or "unknown"
        return (
            f'<div class="tool-call-block">'
            f'  <div class="tool-header">'
            f'    <span class="tool-wants">⚙ AutomicCoder ran:</span>'
            f'    <span class="tool-status done">● Completed</span>'
            f'  </div>'
            f'  <pre class="tool-command">{cmd}</pre>'
            f'</div>'
        )

    elif et == "gate_raised":
        ctx = entry.gate_context or "Gate decision required"
        return (
            f'<div class="gate-block done">'
            f'  <div class="gate-label">🔴 Gate raised</div>'
            f'  <pre class="gate-preview">{ctx[:200]}</pre>'
            f'</div>'
        )

    elif et == "gate_decision":
        decision = entry.decision or "approve"
        icons_d = {"approve": "✓", "reject": "✗", "escalate": "⬆"}
        icon_d = icons_d.get(decision, "?")
        note = f"<span class='decision-note'>{entry.text}</span>" if entry.text else ""
        return (
            f'<div class="gate-decision {decision}">'
            f'  <span class="decision-badge {decision}">{icon_d} {decision.title()}</span>'
            f'  {note}'
            f'</div>'
        )

    elif et == "interrupt":
        sev = entry.interrupt_severity or "patch_atom"
        sev_labels = {
            "patch_atom": "🔴 Patched atom",
            "replan_atoms": "🟢 Re-expanded atoms",
            "replan_scope": "🔵 Re-scoped plan",
        }
        label = sev_labels.get(sev, sev)
        return (
            f'<div class="interrupt-card">'
            f'  <span class="interrupt-badge">{label}</span>'
            f'  <div class="interrupt-message">{entry.text or ""}</div>'
            f'</div>'
        )

    elif et == "log":
        level = entry.level or "info"
        text = entry.text or ""
        return f'<div class="log-line {level}">{text}</div>'

    return ""


# ─── Main Page ───────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def main_page(request: Request):
    """Serve the main 3-panel AutomicCoder UI."""
    # Try to find the most recent run_id for the center panel
    runs = _run_store.list_runs(limit=1)
    active_run_id = runs[0].run_id if runs else None

    # Get active project for topbar
    projects = _project_registry.list_projects()
    active_project = projects[0] if projects else None

    return templates.TemplateResponse("index.html", {
        "request": request,
        "active_run_id": active_run_id,
        "active_project": active_project,
    })


# ─── Left Panel: Past Runs ───────────────────────────────────────────────

@app.get("/panels/past-runs", response_class=HTMLResponse)
async def panel_past_runs(
    request: Request,
    q: str = Query(default="", description="Search filter"),
):
    """
    Return HTML fragment for the Past Runs left panel.

    Groups runs by TODAY / YESTERDAY / OLDER.
    Supports search via ?q= parameter (HTMX keyup trigger).
    Starred runs float to the top of each group.
    """
    runs = _run_store.list_runs(starred_first=True, limit=50, search=q or None)

    if not runs:
        return HTMLResponse(content="""
        <div class="empty-state">
          <div style="font-size:1.5rem;margin-bottom:8px;">📭</div>
          No past runs yet. Start a run from the center panel.
        </div>
        """)

    # Group by date
    groups: dict[str, list[RunManifest]] = {}
    for run in runs:
        group = _date_group(run.created_at)
        groups.setdefault(group, []).append(run)

    parts = []
    for group_label in ["TODAY", "YESTERDAY", "OLDER"]:
        group_runs = groups.get(group_label, [])
        if not group_runs:
            continue
        parts.append(f'<div class="run-group-label">{group_label}</div>')
        for manifest in group_runs:
            parts.append(_render_run_card(manifest))

    # Bulk action bar
    parts.append("""
    <div class="bulk-bar">
      <button class="bulk-btn" onclick="selectAllRuns()">Select All</button>
      <button class="bulk-btn" onclick="selectNoneRuns()">Select None</button>
    </div>
    """)

    return HTMLResponse(content="".join(parts))


# ─── Center Panel: Current Run ────────────────────────────────────────────

@app.get("/panels/current-run", response_class=HTMLResponse)
async def panel_current_run(request: Request):
    """
    Return HTML fragment for the center panel.

    If an active run exists, renders the run header + SSE-connected log stream.
    Otherwise returns the waiting/empty state.
    """
    runs = _run_store.list_runs(limit=1)

    if not runs:
        return HTMLResponse(content=_empty_center_panel())

    manifest = runs[0]
    run_id = manifest.run_id
    total = manifest.total_atoms
    done = manifest.completed_atoms
    progress_pct = int((done / total * 100)) if total > 0 else 0

    zone_cls = manifest.current_zone.value
    zone_labels = {"blue": "🔵 Scope", "green": "🟢 Expand", "red": "🔴 Atomize"}
    zone_label = zone_labels.get(zone_cls, zone_cls)

    status_text = f"● {done} / {total} atoms" if total > 0 else "● Starting..."
    cost_str = f"${manifest.cost_usd:.4f}"

    return HTMLResponse(content=f"""
<!-- Zone indicator (updated via SSE zone_transition events) -->
<div id="zone-indicator" class="zone-banner {zone_cls}">
  <span class="zone-dot {zone_cls}"></span>
  <span class="zone-label">{zone_label}</span>
  <span class="zone-subtitle">— {manifest.status.value.replace('_', ' ')}</span>
</div>

<!-- Run header -->
<div class="run-header">
  <div class="run-header-top">
    <span class="run-title-main">⚡ {manifest.run_id[:12]}</span>
    <span class="cost-badge">{cost_str}</span>
  </div>
  <div class="token-wrap">
    <div class="token-bar" style="width:{progress_pct}%"></div>
  </div>
  <div id="progress-pill" class="progress-pill">{status_text}</div>
</div>

<!-- Log stream — SSE connected -->
<div id="center-log" class="log-stream"
     hx-ext="sse"
     sse-connect="/runs/{run_id}/stream"
     sse-swap="log,atom_start,atom_complete,thinking,file_edit,tool_call,tool_result,interrupt,run_complete"
     hx-swap="beforeend">
</div>

<!-- Gate zone — gate_raised events render here via SSE -->
<div id="gate-zone" class="gate-zone"
     hx-ext="sse"
     sse-swap="gate_raised,gate_decision">
</div>

<!-- Interrupt bar -->
<div class="interrupt-bar">
  <div class="interrupt-severity-row">
    <label class="severity-option">
      <input type="radio" name="interrupt-severity" value="patch_atom" checked/>
      <span class="severity-pill red">🔴 Patch atom</span>
    </label>
    <label class="severity-option">
      <input type="radio" name="interrupt-severity" value="replan_atoms"/>
      <span class="severity-pill green">🟢 Re-expand</span>
    </label>
    <label class="severity-option">
      <input type="radio" name="interrupt-severity" value="replan_scope"/>
      <span class="severity-pill blue">🔵 Replan</span>
    </label>
  </div>
  <form hx-post="/runs/{run_id}/interrupt"
        hx-target="#center-log"
        hx-swap="beforeend"
        hx-on:htmx-after-request="this.reset()"
        class="interrupt-form">
    <input type="hidden" name="run_id" value="{run_id}"/>
    <input type="hidden" name="severity" id="interrupt-severity-val" value="patch_atom"/>
    <textarea name="message" rows="2"
              placeholder="Describe the correction or new direction…"></textarea>
    <button type="submit" class="interrupt-submit">⚡ Interrupt</button>
  </form>
</div>

<!-- Auto-approve bar -->
<div class="auto-approve-bar">
  <span>Auto-approve: Read (all), Edit (all), All Commands</span>
  <span>›</span>
</div>

<!-- Input bar (start new run) -->
<form class="input-bar"
      hx-post="/run/start"
      hx-target="#center-log"
      hx-swap="innerHTML"
      hx-on:htmx-after-request="this.reset()">
  <input type="text" name="todo_text" placeholder="Type new task here…" autocomplete="off"/>
  <button type="submit">➤</button>
</form>

<script>
  // Sync severity radio → hidden field
  document.querySelectorAll('[name="interrupt-severity"]').forEach(function(radio) {{
    radio.addEventListener('change', function() {{
      document.getElementById('interrupt-severity-val').value = this.value;
    }});
  }});
</script>
""")


def _empty_center_panel() -> str:
    """Return the empty center panel HTML when no runs exist."""
    return """
<div class="zone-banner blue">
  <span class="zone-dot blue"></span>
  <span class="zone-label">🔵 Ready</span>
  <span class="zone-subtitle">— Waiting for first run</span>
</div>

<div class="run-header">
  <div class="run-header-top">
    <span class="run-title-main">AutomicCoder</span>
    <span class="cost-badge">$0.00</span>
  </div>
  <div class="token-wrap"><div class="token-bar" style="width:0%"></div></div>
  <div id="progress-pill" class="progress-pill">● No active run</div>
</div>

<div id="center-log" class="log-stream">
  <div class="empty-state">
    <div style="font-size:2rem;margin-bottom:12px;">⚡</div>
    <div>Type a task below to start your first run.</div>
  </div>
</div>

<div id="gate-zone" class="gate-zone"></div>

<div class="auto-approve-bar">
  <span>Auto-approve: Read (all), Edit (all), All Commands</span>
  <span>›</span>
</div>

<form class="input-bar"
      hx-post="/run/start"
      hx-target="body"
      hx-swap="none"
      hx-on:htmx-after-request="htmx.trigger('#left-panel-body', 'refresh'); window.location.reload()">
  <input type="text" name="todo_text" placeholder="Type your task here…" autocomplete="off"/>
  <button type="submit">➤</button>
</form>
"""


# ─── Right Panel: Notes ───────────────────────────────────────────────────

@app.get("/panels/notes", response_class=HTMLResponse)
async def panel_notes(session_id: str = "default"):
    """Return HTML fragment for the Notes right panel."""
    notes = _session_notes.get(session_id, "")
    return HTMLResponse(content=f"""
<form style="flex:1;display:flex;flex-direction:column;"
      hx-post="/panels/notes?session_id={session_id}"
      hx-swap="none"
      hx-on:htmx-after-request="
        let el=document.getElementById('save-ok');
        el.classList.add('show');
        setTimeout(()=>el.classList.remove('show'),2000);">
  <textarea class="notes-area" name="notes"
            placeholder="Jot observations, ideas, flags…&#10;&#10;@ to mention a run or atom">{notes}</textarea>
  <div class="notes-footer">
    <span id="save-ok" class="save-indicator">✓ Saved</span>
    <button type="submit" class="save-btn">Save</button>
  </div>
</form>
""")


@app.post("/panels/notes", response_class=HTMLResponse)
async def save_notes(request: Request, session_id: str = "default"):
    """Save notes for a session."""
    form = await request.form()
    notes = form.get("notes", "")
    _session_notes[session_id] = str(notes)
    logger.info("Notes saved for session %s (%d chars)", session_id, len(str(notes)))
    return HTMLResponse(content="")


# ─── SSE Stream ───────────────────────────────────────────────────────────

@app.get("/runs/{run_id}/stream")
async def run_sse_stream(run_id: str):
    """
    Server-Sent Events stream for a live run.

    Backfills past events from atom_log.json first, then streams new events
    as they arrive via the ZoneRunner's asyncio queue.

    Consumed by HTMX hx-ext="sse" in the center panel:
      sse-connect="/runs/{run_id}/stream"
    """
    from src.zone_runner import subscribe_run

    async def event_generator():
        # Backfill: replay completed events from atom_log.json
        past_entries = _run_store.load_log(run_id)
        for entry in past_entries:
            html = _render_log_entry_html(entry)
            if html:
                yield f"event: {entry.event_type}\ndata: {html}\n\n"
        await asyncio.sleep(0)  # yield control before subscribing

        # Live stream
        async for sse_chunk in subscribe_run(run_id):
            yield sse_chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ─── Static Replay ────────────────────────────────────────────────────────

@app.get("/runs/{run_id}/replay", response_class=HTMLResponse)
async def replay_run(run_id: str):
    """
    Static HTML replay of a completed run.

    Reads atom_log.json and renders the full event history as static HTML.
    Used when clicking a past run card in the left panel.
    """
    manifest = _run_store.load_manifest(run_id)
    entries = _run_store.load_log(run_id)

    if not manifest:
        return HTMLResponse(content='<div class="log-line warn">Run not found.</div>')

    html_parts = [
        f'<div class="replay-header">'
        f'  <span class="replay-badge">📼 Replay</span>'
        f'  <span class="replay-run-id">{run_id}</span>'
        f'  <span class="replay-status {_status_dot(manifest.status.value)}">'
        f'    {manifest.status.value.replace("_"," ").title()}</span>'
        f'</div>'
    ]

    for entry in entries:
        html = _render_log_entry_html(entry)
        if html:
            html_parts.append(html)

    if not entries:
        html_parts.append('<div class="empty-state">No events recorded for this run.</div>')

    return HTMLResponse(content="".join(html_parts))


# ─── Zone Indicator ───────────────────────────────────────────────────────

@app.get("/runs/{run_id}/zone", response_class=HTMLResponse)
async def get_zone_indicator(run_id: str):
    """
    Return the zone indicator HTML fragment for OOB swap.

    Called via hx-trigger="sse:zone_transition" on the zone indicator div.
    """
    manifest = _run_store.load_manifest(run_id)
    if not manifest:
        return HTMLResponse(content="")

    zone = manifest.current_zone
    zone_labels = {"blue": "🔵 Scope", "green": "🟢 Expand", "red": "🔴 Atomize"}
    label = zone_labels.get(zone.value, zone.value)
    subtitle = manifest.status.value.replace("_", " ")

    return HTMLResponse(content=f"""
<div id="zone-indicator" class="zone-banner {zone.value}" hx-swap-oob="true">
  <span class="zone-dot {zone.value}"></span>
  <span class="zone-label">{label}</span>
  <span class="zone-subtitle">— {subtitle}</span>
</div>
""")


# ─── Start New Run ────────────────────────────────────────────────────────

@app.post("/run/start", response_class=HTMLResponse)
async def start_run(request: Request):
    """
    Start a new run from a task description.

    Creates a ZoneRunner, starts the Blue→Green→Red pipeline,
    and returns the SSE-connected center panel HTML.
    """
    from src.zone_runner import ZoneRunner
    from src.json_store import JSONStore

    form = await request.form()
    todo_text = str(form.get("todo_text", "")).strip()
    project_id = form.get("project_id", None)

    if not todo_text:
        return HTMLResponse(content='<div class="log-line warn">⚠ Please enter a task description.</div>')

    config = load_config()
    session_id = str(uuid.uuid4())

    # Create provider
    try:
        from src.providers.openai_compat import create_openai_provider
        settings = config.provider.openai_compat
        provider = create_openai_provider(
            base_url=settings.base_url or "https://api.minimax.io/v1",
            api_key_env=settings.api_key_env,
            model=settings.model,
            reasoning_split=settings.reasoning_split,
        )
    except Exception as exc:
        logger.error("Failed to create provider: %s", exc)
        return HTMLResponse(
            content=f'<div class="log-line error">✗ Provider init failed: {exc}</div>'
        )

    json_store = JSONStore(
        plans_dir=config.json_store.plans_dir,
        tasks_dir=config.json_store.tasks_dir,
        atoms_dir=config.json_store.atoms_dir,
        archive_dir=config.json_store.archive_dir,
    )

    runner = ZoneRunner(
        provider=provider,
        config=config,
        run_store=_run_store,
        json_store=json_store,
        is_cicd=False,
    )

    # Get current git HEAD for workspace snapshot
    workspace_snapshot = None
    try:
        import subprocess
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0:
            workspace_snapshot = result.stdout.strip()
    except Exception:
        pass

    manifest = await runner.start_run(
        session_id=session_id,
        todo_text=todo_text,
        project_id=str(project_id) if project_id else None,
        workspace_snapshot=workspace_snapshot,
    )

    # Store runner for gate decisions and interrupts
    _active_runners[manifest.run_id] = runner

    # Insert into SQLite
    conn = await _get_db()
    try:
        await conn.execute(
            """INSERT OR IGNORE INTO sessions
               (id, status, mode, provider, model, log_path, atoms_passed, atoms_failed, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                session_id, "in_progress", "web",
                provider.get_provider_name(), provider.get_model_name(),
                f"runs/{manifest.run_id}/atom_log.json",
                0, 0, datetime.now(timezone.utc).isoformat(),
            ),
        )
        await conn.commit()
    except Exception as exc:
        logger.warning("DB insert session failed: %s", exc)
    finally:
        await conn.close()

    logger.info("Started new run %s for todo: %r", manifest.run_id, todo_text[:60])

    # Return SSE-connected center panel
    run_id = manifest.run_id
    return HTMLResponse(content=f"""
<div id="zone-indicator" class="zone-banner blue" hx-swap-oob="true">
  <span class="zone-dot blue"></span>
  <span class="zone-label">🔵 Scope</span>
  <span class="zone-subtitle">— Building execution plan</span>
</div>
<div class="log-line info">⚡ Run {run_id[:12]} started: {todo_text[:60]}</div>
<div id="sse-mount"
     hx-ext="sse"
     sse-connect="/runs/{run_id}/stream"
     sse-swap="log,atom_start,atom_complete,thinking,file_edit,tool_call,tool_result,interrupt,run_complete"
     hx-swap="beforeend"
     hx-target="#center-log">
</div>
""")


# ─── Recreate Run ─────────────────────────────────────────────────────────

@app.post("/runs/{run_id}/recreate", response_class=HTMLResponse)
async def recreate_run(run_id: str, request: Request):
    """
    Clone a past run's config and start a fresh run.

    Optionally accepts from_atom_id in body to resume from a checkpoint.
    """
    form = await request.form()
    from_atom_id = form.get("from_atom_id", None)

    new_session_id = str(uuid.uuid4())
    new_manifest = _run_store.clone_run(
        source_run_id=run_id,
        new_session_id=new_session_id,
        from_atom_id=str(from_atom_id) if from_atom_id else None,
    )

    if not new_manifest:
        return HTMLResponse(
            content='<div class="log-line error">✗ Could not recreate run — source not found.</div>'
        )

    logger.info("Recreated run %s → %s", run_id, new_manifest.run_id)
    return HTMLResponse(content=f"""
<div class="log-line success">
  ✓ Recreating run {new_manifest.run_id[:12]} from {run_id[:12]}…
</div>
""")


# ─── Interrupt ────────────────────────────────────────────────────────────

@app.post("/runs/{run_id}/interrupt", response_class=HTMLResponse)
async def interrupt_run(run_id: str, request: Request):
    """
    Send a user interrupt to a running run.

    Expects form fields: message (str), severity (patch_atom|replan_atoms|replan_scope).
    """
    form = await request.form()
    message = str(form.get("message", "")).strip()
    severity = str(form.get("severity", "patch_atom"))

    if not message:
        return HTMLResponse(content='<div class="log-line warn">⚠ Interrupt message cannot be empty.</div>')

    runner = _active_runners.get(run_id)
    if not runner:
        return HTMLResponse(
            content='<div class="log-line warn">⚠ No active runner for this run.</div>'
        )

    from src.schemas import InterruptRecord
    interrupt = await runner.handle_interrupt(
        run_id=run_id,
        message=message,
        severity=severity,
    )

    severity_labels = {
        "patch_atom": "🔴 Patching atom",
        "replan_atoms": "🟢 Re-expanding atoms",
        "replan_scope": "🔵 Re-scoping plan",
    }
    label = severity_labels.get(severity, severity)

    logger.info("Interrupt sent to run %s (%s): %r", run_id, severity, message[:60])
    return HTMLResponse(content=f"""
<div class="interrupt-card">
  <div class="interrupt-header">
    <span class="interrupt-badge">{label}</span>
  </div>
  <div class="interrupt-message">{message}</div>
</div>
""")


# ─── Gate Decision ────────────────────────────────────────────────────────

@app.post("/runs/{run_id}/atoms/{atom_id}/decide", response_class=HTMLResponse)
async def gate_decide(run_id: str, atom_id: str, request: Request):
    """
    Record a gate decision for an atom.

    Expects form fields: decision (approve|reject|escalate), note (optional).
    """
    form = await request.form()
    decision = str(form.get("decision", "approve"))
    note = str(form.get("note", "")).strip()

    runner = _active_runners.get(run_id)
    if not runner:
        return HTMLResponse(
            content=f'<div class="gate-decision {decision}"><span class="decision-badge {decision}">✓ {decision.title()} (offline)</span></div>'
        )

    ok = await runner.handle_gate_decision(
        run_id=run_id,
        atom_id=atom_id,
        decision=decision,
        note=note,
        decided_by="user",
    )

    icons = {"approve": "✓", "reject": "✗", "escalate": "⬆"}
    icon = icons.get(decision, "?")
    note_html = f"<span class='decision-note'>{note}</span>" if note else ""

    logger.info("Gate decision for run %s / atom %s: %s", run_id, atom_id[:8], decision)
    return HTMLResponse(content=f"""
<div id="gate-{atom_id}" class="gate-decision {decision}">
  <span class="decision-badge {decision}">{icon} {decision.title()}</span>
  {note_html}
</div>
""")


# ─── Star / Delete ────────────────────────────────────────────────────────

@app.post("/runs/{run_id}/star", response_class=HTMLResponse)
async def star_run(run_id: str):
    """Toggle the starred flag on a run and return updated run card."""
    manifest = _run_store.load_manifest(run_id)
    if not manifest:
        return HTMLResponse(content="")

    new_starred = not manifest.starred
    _run_store.star_run(run_id, starred=new_starred)

    # Mirror to SQLite
    await _update_session_starred(manifest.session_id, new_starred)

    # Return updated card
    updated_manifest = _run_store.load_manifest(run_id)
    return HTMLResponse(content=_render_run_card(updated_manifest))


@app.delete("/runs/{run_id}", response_class=HTMLResponse)
async def delete_run(run_id: str):
    """Soft-delete (archive) a run and return empty HTML to remove the card."""
    manifest = _run_store.load_manifest(run_id)
    if manifest:
        await _delete_session(manifest.session_id)

    ok = _run_store.delete_run(run_id)
    logger.info("Deleted run %s (ok=%s)", run_id, ok)
    return HTMLResponse(content="")  # HTMX swaps this in place of the card


# ─── Project Registry ─────────────────────────────────────────────────────

@app.get("/projects/list", response_class=HTMLResponse)
async def list_projects():
    """Return dropdown HTML fragment of registered projects."""
    projects = _project_registry.list_projects()

    if not projects:
        return HTMLResponse(content="""
<div class="project-dropdown-empty">
  No projects registered.
  <button hx-post="/projects/register"
          hx-vals='{"cwd": "."}'>Register current dir</button>
</div>
""")

    items = []
    for p in projects:
        commit_short = p.last_seen_commit[:8] if p.last_seen_commit else "?"
        stack = " · ".join(p.tech_stack[:3]) if p.tech_stack else ""
        items.append(f"""
<li>
  <button class="project-option"
          hx-post="/projects/switch"
          hx-vals='{{"project_id": "{p.project_id}"}}'
          hx-target="#project-context-bar"
          hx-swap="outerHTML"
          onclick="document.getElementById('project-dropdown').classList.add('hidden')">
    <span class="proj-name">📁 {p.name}</span>
    <span class="proj-meta">
      <span class="commit-badge">⎇ {commit_short}</span>
      {f'<span class="stack-badges">{stack}</span>' if stack else ''}
    </span>
  </button>
</li>
""")

    return HTMLResponse(content=f"""
<ul class="project-list">
  {"".join(items)}
  <li class="project-list-footer">
    <button class="register-btn"
            onclick="let d=prompt('Project directory path:');
                     if(d)htmx.ajax('POST','/projects/register',
                       {{values:{{cwd:d}},target:'#project-context-bar',swap:'outerHTML'}})">
      + Register New Project
    </button>
  </li>
</ul>
""")


@app.post("/projects/switch", response_class=HTMLResponse)
async def switch_project(request: Request):
    """Switch the active project and return updated project context bar."""
    form = await request.form()
    project_id = str(form.get("project_id", ""))

    entry = _project_registry.switch_project(project_id)
    if not entry:
        return HTMLResponse(content='<div id="project-context-bar" class="project-bar">Project not found</div>')

    commit_short = entry.last_seen_commit[:8] if entry.last_seen_commit else "?"
    stack = " · ".join(entry.tech_stack[:3]) if entry.tech_stack else ""

    logger.info("Switched to project %s (%s)", entry.name, project_id)
    return HTMLResponse(content=f"""
<div id="project-context-bar" class="project-bar">
  <span class="project-name">📁 {entry.name}</span>
  <span class="commit-badge">⎇ {commit_short}</span>
  <span class="branch-badge">{entry.primary_branch}</span>
  {f'<span class="stack-badges">{stack}</span>' if stack else ''}
</div>
""")


@app.post("/projects/register", response_class=HTMLResponse)
async def register_project(request: Request):
    """Register a new project directory."""
    form = await request.form()
    cwd = str(form.get("cwd", "."))

    try:
        cwd_resolved = str(Path(cwd).resolve())
        entry = _project_registry.register_project(cwd_resolved)
        logger.info("Registered project %s at %s", entry.project_id, cwd_resolved)

        commit_short = entry.last_seen_commit[:8] if entry.last_seen_commit else "?"
        stack = " · ".join(entry.tech_stack[:3]) if entry.tech_stack else ""

        return HTMLResponse(content=f"""
<div id="project-context-bar" class="project-bar">
  <span class="project-name">📁 {entry.name}</span>
  <span class="commit-badge">⎇ {commit_short}</span>
  {f'<span class="stack-badges">{stack}</span>' if stack else ''}
</div>
""")
    except Exception as exc:
        logger.error("Register project failed: %s", exc)
        return HTMLResponse(
            content=f'<div id="project-context-bar" class="project-bar error">✗ {exc}</div>'
        )


@app.delete("/projects/{project_id}", response_class=HTMLResponse)
async def delete_project(project_id: str):
    """Remove a project from the registry."""
    ok = _project_registry.delete_project(project_id)
    logger.info("Deleted project %s (ok=%s)", project_id, ok)
    return HTMLResponse(content="")


# ─── Legacy Endpoints (backward compat) ──────────────────────────────────

@app.get("/tabs/past-runs", response_class=HTMLResponse)
async def tab_past_runs(request: Request):
    """Legacy tab endpoint — delegates to panel."""
    return await panel_past_runs(request)


@app.get("/tabs/current-run", response_class=HTMLResponse)
async def tab_current_run(request: Request):
    """Legacy tab endpoint — delegates to panel."""
    return await panel_current_run(request)


@app.post("/run/current/message", response_class=HTMLResponse)
async def current_run_message(request: Request):
    """Legacy message input — delegates to start_run."""
    return await start_run(request)


@app.post("/atoms/{atom_id}/approve", response_class=HTMLResponse)
async def approve_atom_legacy(atom_id: str):
    """Legacy approve endpoint."""
    return HTMLResponse(content="")


@app.post("/atoms/{atom_id}/reject", response_class=HTMLResponse)
async def reject_atom_legacy(atom_id: str):
    """Legacy reject endpoint."""
    return HTMLResponse(content="")


@app.post("/atoms/{atom_id}/escalate", response_class=HTMLResponse)
async def escalate_atom_legacy(atom_id: str):
    """Legacy escalate endpoint."""
    return HTMLResponse(content="")


# ─── Server Startup ───────────────────────────────────────────────────────

def open_browser(url: str, delay: float = 1.2):
    """Open browser after a short delay."""
    def _open():
        import time
        time.sleep(delay)
        webbrowser.open(url)
    threading.Thread(target=_open, daemon=True).start()


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser_flag: bool = True):
    """
    Start the AutomicCoder web server.

    Args:
        host: Bind host.
        port: Bind port.
        open_browser_flag: If True, open browser after startup.
    """
    url = f"http://{host}:{port}"
    if open_browser_flag:
        open_browser(url)
    logger.info("Starting AutomicCoder Web UI at %s", url)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
