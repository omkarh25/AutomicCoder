"""
Web UI for AutomicCoder - Session Runs Viewer.

This module provides a web-based interface for viewing session runs,
current execution progress, and managing atoms. Uses HTMX for
dynamic content loading with minimal JavaScript.

Endpoints return HTML fragments compatible with HTMX requests.
"""

import asyncio
import json
import logging
import os
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import load_config

logger = logging.getLogger(__name__)

# Create FastAPI app
app = FastAPI(title="AutomicCoder - Session Runs Viewer")

# Get base directory and setup templates
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

# Database path
DB_PATH = Path(__file__).parent.parent / "db" / "tasks.db"
ATOMICS_DIR = Path(__file__).parent.parent / "atoms"

# Session notes storage (in-memory for simplicity, could be DB-backed)
session_notes: dict[str, str] = {}


# ─── Database Helpers ───────────────────────────────────────────────────

async def get_db_connection():
    """Get async database connection."""
    db_path = str(DB_PATH)
    if not Path(db_path).parent.exists():
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    return conn


async def get_all_sessions() -> list[dict]:
    """Fetch all sessions from database."""
    conn = await get_db_connection()
    try:
        cursor = await conn.execute(
            "SELECT * FROM sessions ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def get_session(session_id: str) -> Optional[dict]:
    """Fetch a single session by ID."""
    conn = await get_db_connection()
    try:
        cursor = await conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def get_in_progress_session() -> Optional[dict]:
    """Get the currently in-progress session."""
    conn = await get_db_connection()
    try:
        cursor = await conn.execute(
            "SELECT * FROM sessions WHERE status = 'in_progress' ORDER BY created_at DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        return dict(row) if row else None
    finally:
        await conn.close()


async def get_atoms_for_session(session_id: str) -> list[dict]:
    """Fetch all atoms for a session."""
    conn = await get_db_connection()
    try:
        cursor = await conn.execute(
            "SELECT * FROM atomic_tasks WHERE session_id = ? ORDER BY order_idx",
            (session_id,)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def get_latest_atomic_file() -> Optional[dict]:
    """Get the latest active atomic file."""
    atoms_dir = ATOMICS_DIR
    if not atoms_dir.exists():
        return None
    
    # Find most recent atomic file
    atomic_files = list(atoms_dir.glob("atomic_*.json"))
    if not atomic_files:
        return None
    
    latest = max(atomic_files, key=lambda p: p.stat().st_mtime)
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
        return data
    except Exception as e:
        logger.error(f"Failed to read atomic file {latest}: {e}")
        return None


# ─── HTML Template Helpers ──────────────────────────────────────────────

def format_time_ago(dt_str: str) -> str:
    """Format datetime as relative time (e.g., '2h ago')."""
    if not dt_str:
        return "unknown"
    try:
        dt = datetime.fromisoformat(dt_str.replace('Z', '+00:00'))
        now = datetime.now(timezone.utc)
        diff = now - dt
        
        hours = diff.total_seconds() / 3600
        if hours < 1:
            minutes = diff.total_seconds() / 60
            return f"{int(minutes)}m ago"
        elif hours < 24:
            return f"{int(hours)}h ago"
        else:
            days = hours / 24
            return f"{int(days)}d ago"
    except Exception:
        return dt_str[:16] if dt_str else "unknown"


def get_status_class(status: str) -> str:
    """Get CSS class for status."""
    status_lower = status.lower() if status else ""
    if status_lower in ("success", "completed", "done", "pass"):
        return "success"
    elif status_lower in ("failed", "fail"):
        return "failed"
    elif status_lower == "in_progress":
        return "running"
    else:
        return "pending"


# ─── Main Page ───────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def main_page(request: Request):
    """Serve the main session viewer page."""
    session_id = "ses_8f3a91c"  # Default session ID for display
    return templates.TemplateResponse("index.html", {
        "request": request,
        "session_id": session_id,
    })


# ─── HTMX Tab Endpoints ─────────────────────────────────────────────────

@app.get("/tabs/past-runs", response_class=HTMLResponse)
async def tab_past_runs(request: Request):
    """Return HTML fragment for past runs tab."""
    sessions = await get_all_sessions()
    
    # Filter out in-progress sessions for past runs
    past_sessions = [s for s in sessions if s.get("status") != "in_progress"]
    
    html_parts = []
    
    if not past_sessions:
        html_parts.append("""
        <div style="text-align:center;padding:2rem;color:#8b949e;">
            No past runs yet. Start a session to see it here.
        </div>
        """)
    else:
        for session in past_sessions[:10]:  # Show last 10
            status_class = get_status_class(session.get("status", ""))
            time_ago = format_time_ago(session.get("created_at", ""))
            
            run_id = session.get("id", "unknown")[:8]
            mode = session.get("mode", "manual")
            provider = session.get("provider", "?")
            atoms_passed = session.get("atoms_passed", 0)
            atoms_failed = session.get("atoms_failed", 0)
            
            html_parts.append(f"""
            <div class="run-card">
                <div class="run-meta">
                    <span class="run-id">#{run_id} · {time_ago}</span>
                    <span class="run-name">{mode.title()} Run — {provider}</span>
                </div>
                <div style="display:flex;gap:10px;align-items:center">
                    <span class="run-status {status_class}">{session.get('status', 'unknown')}</span>
                    <button class="recreate-btn"
                            hx-post="/runs/{session['id']}/recreate"
                            hx-confirm="Recreate this run with the same config?"
                            hx-target="#tab-content"
                            hx-swap="innerHTML">
                        ↺ Recreate
                    </button>
                </div>
            </div>
            """)
    
    return HTMLResponse(content="".join(html_parts))


@app.get("/tabs/current-run", response_class=HTMLResponse)
async def tab_current_run(request: Request):
    """Return HTML fragment for current run tab with polling."""
    # Check for in-progress session
    session = await get_in_progress_session()
    
    # Also try to get the latest atomic file for demo
    atomic = await get_latest_atomic_file()
    
    if not session and not atomic:
        # Return demo/content for display purposes
        return HTMLResponse(content=get_demo_current_run())
    
    if session:
        atoms = await get_atoms_for_session(session["id"])
    elif atomic:
        atoms = atomic.get("atoms", [])
        session = {"id": atomic.get("id", "unknown"), "status": "in_progress"}
    else:
        atoms = []
    
    # Calculate progress
    total_atoms = len(atoms)
    done_atoms = sum(1 for a in atoms if a.get("verdict") in ("pass", "fail", "skipped"))
    progress_pct = int((done_atoms / total_atoms * 100)) if total_atoms > 0 else 0
    
    run_id = session.get("id", "unknown")[:8]
    
    # Build atom list HTML
    atom_items = []
    for i, atom in enumerate(atoms, 1):
        atom_id = atom.get("id", f"atm_{i:02d}")[:8]
        verdict = atom.get("verdict", "pending")
        
        # Get atom name from intent or action
        if atom.get("intent"):
            name = atom["intent"].get("description", f"Atom {i}")[:50]
        elif atom.get("system_action"):
            name = f"⚙️ {atom['system_action'].get('action', 'system')}"
        elif atom.get("gate_action"):
            name = f"🚪 {atom['gate_action'].get('gate_type', 'gate')}"
        else:
            name = f"Atom {i}"
        
        # Truncate name
        if len(name) > 40:
            name = name[:37] + "..."
        
        status_class = get_status_class(verdict)
        
        # Action buttons (enabled only for pending/gate atoms)
        actions_disabled = "disabled" if verdict != "pending" else ""
        
        atom_items.append(f"""
        <div class="atom-item">
            <span class="atom-name">{name}</span>
            <div style="display:flex;align-items:center">
                <span class="atom-status-badge {status_class}">{verdict}</span>
                <div class="atom-actions">
                    <button class="btn-approve" {actions_disabled} hx-post="/atoms/{atom_id}/approve" hx-swap="none">✓ Approve</button>
                    <button class="btn-reject" {actions_disabled} hx-post="/atoms/{atom_id}/reject" hx-swap="none">✗ Reject</button>
                    <button class="btn-escalate" {actions_disabled} hx-post="/atoms/{atom_id}/escalate" hx-swap="none">⬆ Escalate</button>
                </div>
            </div>
        </div>
        """)
    
    # Determine polling header
    poll_trigger = ""
    if session.get("status") == "in_progress":
        poll_trigger = '''hx-get="/tabs/current-run" hx-trigger="every 3s" hx-swap="outerHTML"'''
    
    html = f"""
    <div class="run-progress" {poll_trigger}>
        <div class="progress-header">
            <span>Run <strong>#{run_id}</strong> — Execution</span>
            <span class="htmx-indicator">↻ syncing…</span>
            <span style="font-size:0.85rem;color:#8b949e">Step {done_atoms} / {total_atoms}</span>
        </div>

        <div class="progress-bar-wrap">
            <div class="progress-bar" style="width: {progress_pct}%"></div>
        </div>

        <div class="atom-list">
            {"".join(atom_items)}
        </div>
    </div>
    """
    
    return HTMLResponse(content=html)


def get_demo_current_run() -> str:
    """Return demo content when no real session is running."""
    return """
    <div class="run-progress">
        <div class="progress-header">
            <span>Run <strong>#demo_01</strong> — Demo Run</span>
            <span class="htmx-indicator">↻ waiting for session…</span>
            <span style="font-size:0.85rem;color:#8b949e">No active session</span>
        </div>

        <div class="progress-bar-wrap">
            <div class="progress-bar" style="width: 0%"></div>
        </div>

        <div class="atom-list">
            <div class="atom-item">
                <span class="atom-name">🔗 Fetch source records</span>
                <div style="display:flex;align-items:center">
                    <span class="atom-status-badge done">done</span>
                    <div class="atom-actions">
                        <button class="btn-approve" disabled>✓ Approve</button>
                        <button class="btn-reject" disabled>✗ Reject</button>
                        <button class="btn-escalate" disabled>⬆ Escalate</button>
                    </div>
                </div>
            </div>

            <div class="atom-item">
                <span class="atom-name">🧹 Deduplicate entries</span>
                <div style="display:flex;align-items:center">
                    <span class="atom-status-badge running">running</span>
                    <div class="atom-actions">
                        <button class="btn-approve" disabled>✓ Approve</button>
                        <button class="btn-reject" disabled>✗ Reject</button>
                        <button class="btn-escalate" disabled>⬆ Escalate</button>
                    </div>
                </div>
            </div>

            <div class="atom-item">
                <span class="atom-name">📊 Aggregate metrics</span>
                <div style="display:flex;align-items:center">
                    <span class="atom-status-badge pending">pending</span>
                    <div class="atom-actions">
                        <button class="btn-approve" disabled>✓ Approve</button>
                        <button class="btn-reject" disabled>✗ Reject</button>
                        <button class="btn-escalate" disabled>⬆ Escalate</button>
                    </div>
                </div>
            </div>
        </div>
    </div>
    """


@app.get("/tabs/notes", response_class=HTMLResponse)
async def tab_notes(request: Request, session_id: str = "ses_8f3a91c"):
    """Return HTML fragment for notes tab."""
    notes = session_notes.get(session_id, "")
    
    html = f"""
    <form hx-post="/session/{session_id}/notes"
            hx-swap="none"
            hx-on:htmx-after-request="
                let el = document.getElementById('save-ok');
                el.style.display='inline';
                setTimeout(() => el.style.display='none', 2000);
            ">
        <textarea class="notes-area" name="notes" placeholder="Jot down observations, ideas, or flags for this session…">{notes}</textarea>
        <div class="notes-save-row">
            <span id="save-ok" class="save-indicator">✓ Saved</span>
            <button type="submit" class="save-btn">Save Notes</button>
        </div>
    </form>
    """
    
    return HTMLResponse(content=html)


# ─── Action Endpoints ───────────────────────────────────────────────────

@app.post("/runs/{session_id}/recreate", response_class=HTMLResponse)
async def recreate_run(session_id: str):
    """Recreate a past run (placeholder - returns message)."""
    logger.info(f"Recreate requested for session: {session_id}")
    return HTMLResponse(content="""
    <div style="padding:1rem;background:#1a4731;color:#3fb950;border-radius:8px;">
        ✓ Run recreation initiated. This feature will copy the original atomic file and start a new session.
    </div>
    """)


@app.post("/atoms/{atom_id}/approve", response_class=HTMLResponse)
async def approve_atom(atom_id: str):
    """Approve an atom (placeholder)."""
    logger.info(f"Approve requested for atom: {atom_id}")
    return HTMLResponse(content="")


@app.post("/atoms/{atom_id}/reject", response_class=HTMLResponse)
async def reject_atom(atom_id: str):
    """Reject an atom (placeholder)."""
    logger.info(f"Reject requested for atom: {atom_id}")
    return HTMLResponse(content="")


@app.post("/atoms/{atom_id}/escalate", response_class=HTMLResponse)
async def escalate_atom(atom_id: str):
    """Escalate an atom (placeholder)."""
    logger.info(f"Escalate requested for atom: {atom_id}")
    return HTMLResponse(content="")


@app.post("/session/{session_id}/notes", response_class=HTMLResponse)
async def save_notes(session_id: str, request: Request):
    """Save session notes."""
    form = await request.form()
    notes = form.get("notes", "")
    session_notes[session_id] = notes
    logger.info(f"Saved notes for session: {session_id}")
    return HTMLResponse(content="")


# ─── Server Startup ─────────────────────────────────────────────────────

def open_browser(url: str, delay: float = 1.0):
    """Open browser after a delay."""
    def _open():
        import time
        time.sleep(delay)
        webbrowser.open(url)
    
    thread = threading.Thread(target=_open, daemon=True)
    thread.start()


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser_flag: bool = True):
    """Run the web server."""
    url = f"http://{host}:{port}"
    
    if open_browser_flag:
        open_browser(url)
    
    logger.info(f"Starting AutomicCoder Web UI at {url}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
