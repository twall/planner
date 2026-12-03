import json
import shlex
import time
import uuid
from pathlib import Path

from planner.backends import get_backend
from planner.config import IGNORED_SESSIONS_PATH
from planner.db import add_task, list_tasks, update_task


def _resolve_cwd(raw: str | None) -> str | None:
    """Expand and validate a cwd path; return None if missing so launch falls back to home."""
    if not raw:
        return None
    p = Path(raw).expanduser()
    return str(p) if p.is_dir() else None


def load_ignored_sessions() -> set[str]:
    try:
        return set(json.loads(IGNORED_SESSIONS_PATH.read_text()))
    except Exception:
        return set()


def ignore_session(name: str) -> None:
    ignored = load_ignored_sessions()
    ignored.add(name)
    IGNORED_SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    IGNORED_SESSIONS_PATH.write_text(json.dumps(sorted(ignored), indent=2))

SESSION_NAME_PREFIX = "task"


def session_name_for(task_id: int, title: str | None = None, fixed_name: str | None = None) -> str:
    """Session name for a task. A fixed_name (permanent sessions, e.g. claude-remote-control)
    overrides the default task-{id} naming so the session keeps a stable, human address."""
    return fixed_name or f"{SESSION_NAME_PREFIX}-{task_id}"


def _claude_shell_cmd(shell_cmd: str, task: dict) -> str:
    # Remote Control only works on a claude.ai login, so it is tied to no_bedrock.
    if task.get("no_bedrock"):
        return f"unset CLAUDE_CODE_USE_BEDROCK; {shell_cmd} --remote-control"
    return shell_cmd


def _live_sessions() -> dict[str, dict]:
    backend = get_backend()
    try:
        sessions = backend.list_sessions()
        return {s.full_name: {"name": s.name, "full_name": s.full_name,
                              "attached": s.attached} for s in sessions}
    except Exception:
        return {}


def _session_label(task: dict) -> str:
    """Build a short, collision-proof session name label from task title + optional jira key.

    Claude Code dedupes --name across *all* live sessions on the machine and
    silently auto-renames on collision (see launch_session). Two tasks with
    the same title would otherwise get silently reassigned names, breaking
    SendMessage/ListAgents addressing for anyone who cached the pre-collision
    name. Suffixing the task id guarantees uniqueness without losing
    readability.
    """
    title = (task.get("title") or "").replace("\n", " ").replace("\r", " ").strip()
    jira_key = task.get("jira_key")
    label = f"{jira_key} {title}" if jira_key else title
    label = label[:55].strip()
    task_id = task.get("id")
    return f"{label} #{task_id}" if task_id is not None else label


def _rename_claude_session(backend, full_name: str, title: str, jira_key: str | None = None,
                            task_id: int | None = None) -> bool:
    """Send /rename <title> to set the Claude session name.

    Waits for the composer to be ready first — firing this blind can race
    the initial task-description injection from launch_session and land
    as unsubmitted garbage in front of it (or clobber it) instead of
    actually renaming anything.
    """
    if not _wait_for_claude_ready(backend, full_name):
        import logging
        logging.getLogger(__name__).warning(
            "_rename_claude_session: session %s never became ready; skipping rename", full_name
        )
        return False
    label = _session_label({"title": title, "jira_key": jira_key, "id": task_id})
    backend.send_input(full_name, f"/rename {label}")
    return True


def _send_commands(backend, full_name: str, text: str, auto_submit: bool = True) -> bool:
    """Populate prompt into the input buffer; submit only if auto_submit=True. Returns False if session never became ready.

    Wrapped in bracketed-paste markers (ESC[200~ ... ESC[201~) so embedded newlines land as
    literal newlines in the composer instead of each one submitting early, which is what
    happens if raw newlines are stuffed into screen/tmux directly.
    """
    prompt = text.strip()
    if not _wait_for_claude_ready(backend, full_name):
        import logging
        logging.getLogger(__name__).warning("Session %s never became ready; skipping prompt injection", full_name)
        return False
    backend.send_raw(full_name, f"\x1b[200~{prompt}\x1b[201~")
    if auto_submit:
        backend.send_raw(full_name, "\r")
    return True



def _dismiss_trust_dialog(backend, full_name: str, lines: list[str]) -> bool:
    """If claude's workspace-trust dialog is showing, select 'Yes, I trust this folder' and confirm.

    The dialog's own menu cursor ('❯ No, exit') starts with the same '❯' char
    _wait_for_claude_ready looks for, so it must be dismissed rather than
    mistaken for the real input prompt.
    """
    text = "\n".join(lines)
    if "trust this folder" not in text.lower() or "Enter to confirm" not in text:
        return False
    backend.send_raw(full_name, "\x1b[B")  # Down: "No, exit" -> "Yes, I trust this folder"
    time.sleep(0.15)
    backend.send_input(full_name, "")  # Enter
    return True


def _is_blocking_menu(lines: list[str]) -> bool:
    """True if an interactive picker/dialog is showing (not the real composer).

    Any modal or selection list (trust dialog, AskUserQuestion-style pickers,
    etc.) uses the same leading '❯' cursor glyph as the real composer prompt.
    Only the trust dialog has a universally safe default we can auto-answer
    (_dismiss_trust_dialog); anything else must not be mistaken for ready —
    stuffing text into a live decision menu could select the wrong option.
    """
    text = "\n".join(lines)
    return "Enter to select" in text or "Enter to confirm" in text


def _wait_for_claude_ready(backend, full_name: str, timeout: float = 60.0) -> bool:
    """Poll screen capture until claude's idle input prompt (❯) is visible. Returns True if ready."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lines = backend.capture(full_name)
        if _dismiss_trust_dialog(backend, full_name, lines):
            time.sleep(0.5)
            continue
        if _is_blocking_menu(lines):
            time.sleep(0.5)
            continue
        # Match only lines where ❯ or > appears as the prompt char (start of a non-indented line)
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("❯") or (stripped.startswith(">") and not stripped.startswith(">>")):
                return True
        time.sleep(0.5)
    return False




def _input_buffer_has_text(backend, full_name: str) -> bool:
    """Return True if the claude input line already has text typed (prompt already populated)."""
    lines = backend.capture(full_name)
    for line in reversed(lines):
        stripped = line.strip()
        if stripped.startswith("❯") or stripped.startswith(">"):
            after_prompt = stripped[1:].strip()
            return bool(after_prompt)
    return False


def launch_session(db_path: Path, task: dict, cwd: str | None = None,
                   cols: int = 220, rows: int = 50,
                   send_prompt: bool = True) -> tuple[str, bool]:
    """Launch a multiplexer session + claude for task.

    Returns (session full_name, prompt_sent). prompt_sent is True whenever
    no prompt injection was attempted or requested; False only if injection
    was attempted (prompt present, send_prompt/is_prompt set) but failed,
    e.g. because the session never became ready in time.
    """
    backend = get_backend()
    task_id = task["id"]
    fixed_name = task.get("fixed_name")
    name = session_name_for(task_id, task.get("title"), fixed_name)
    session_id = str(uuid.uuid4())
    label = _session_label(task)
    shell_cmd = f"exec claude --session-id {session_id}"
    if label:
        shell_cmd += f" --name {shlex.quote(label)}"
    shell_cmd = _claude_shell_cmd(shell_cmd, task)
    effective_launch_cwd = _resolve_cwd(cwd)
    _kill_stale_by_name(backend, name)
    backend.launch(name, shell_cmd, cwd=effective_launch_cwd, cols=cols, rows=rows)
    # full_name differs by backend: screen uses PID.name, tmux uses name
    # Resolve by looking up the just-created session
    full_name = _resolve_full_name(backend, name) or name
    update_kwargs: dict = dict(
        screen_session=full_name, claude_session_id=session_id,
        session_pid=backend.get_leaf_pid(full_name),
    )
    if effective_launch_cwd:
        update_kwargs["cwd"] = effective_launch_cwd
    update_task(db_path, task_id, **update_kwargs)
    is_prompt = task.get("is_prompt", 1)
    if is_prompt is None:
        is_prompt = 1
    prompt_sent = True
    if send_prompt and task.get("description") and bool(int(is_prompt)):
        # Don't block attach on this: the composer becoming ready can take
        # well past a minute (e.g. MCP server connect stalls), and the
        # parent process exits at attach anyway, so there's no in-process
        # way to keep waiting past that point. Seed it from a detached
        # subprocess that outlives us and keeps trying independently.
        import subprocess
        import sys
        try:
            subprocess.Popen(
                [sys.executable, "-m", "planner.inject_prompt", full_name, task["description"]],
                start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "launch_session: failed to dispatch background prompt injection for task %d", task_id
            )
            prompt_sent = False
    return full_name, prompt_sent


def _kill_stale_by_name(backend, name: str) -> None:
    """Kill any existing session(s) already registered under `name`.

    Screen allows multiple sessions to share one name, distinguished only by
    PID prefix — launching a new one does not replace or reap an old
    detached-but-alive session with the same name. Without this, a leftover
    zombie can outlive the new launch and later win _resolve_full_name's
    first-match lookup, so callers attach to the wrong (stale) conversation.
    """
    try:
        stale = [s for s in backend.list_sessions() if s.name == name]
    except Exception:
        return
    for s in stale:
        try:
            backend.kill(s.full_name)
        except Exception:
            pass


def _resolve_full_name(backend, name: str) -> str | None:
    """Find the full_name for a session by its short name (needed for screen's PID.name format).

    Picks the highest-PID (most recently created) match in case more than
    one session with this name is briefly live (e.g. a stale one not yet
    fully reaped) — a stable tiebreak against latching onto an old session.
    """
    try:
        matches = [s for s in backend.list_sessions() if s.name == name]
    except Exception:
        return None
    if not matches:
        return None

    def _pid(full_name: str) -> int:
        prefix = full_name.split(".", 1)[0]
        return int(prefix) if prefix.isdigit() else -1

    return max(matches, key=lambda s: _pid(s.full_name)).full_name


def _bare_name(screen_session: str) -> str:
    """Strip PID prefix from screen full_name (e.g. '1234.foo' → 'foo'). Idempotent."""
    if "." in screen_session:
        return screen_session.split(".", 1)[1]
    return screen_session


def _resume_one(db_path: Path, backend, t: dict) -> bool:
    """Launch+verify a single dead session's resume. Blocking; run off the main thread."""
    name = session_name_for(t["id"], fixed_name=t.get("fixed_name"))
    shell_cmd = _claude_shell_cmd(f"exec claude --resume {t['claude_session_id']}", t)
    launch_cwd = _resolve_cwd(t.get("cwd"))
    _kill_stale_by_name(backend, name)
    if not backend.launch(name, shell_cmd, cwd=launch_cwd):
        # The multiplexer itself failed to start (e.g. transient fork/pty
        # exhaustion) — the session id is not known to be bad, so leave the
        # task's claude_session_id/screen_session alone and retry on the next
        # startup instead of permanently discarding a resumable conversation.
        import logging
        logging.getLogger(__name__).warning(
            "resume_sessions: launch failed for %s; leaving task %d to retry later",
            name, t["id"]
        )
        return False
    # Poll up to 5s to confirm the session survived (--resume fails fast on stale IDs)
    deadline = time.monotonic() + 5.0
    full_name = None
    while time.monotonic() < deadline:
        full_name = _resolve_full_name(backend, name)
        if full_name:
            break
        time.sleep(0.3)
    if not full_name:
        import logging
        logging.getLogger(__name__).warning(
            "resume_sessions: session %s never became live; clearing stale ID for task %d",
            name, t["id"]
        )
        update_task(db_path, t["id"], claude_session_id=None, screen_session=None)
        return False
    # Verify it's still alive a moment later (fast failures exit before we can attach)
    time.sleep(1.0)
    still_live = _resolve_full_name(backend, name)
    if not still_live:
        import logging
        logging.getLogger(__name__).warning(
            "resume_sessions: session %s died after launch; clearing stale ID for task %d",
            name, t["id"]
        )
        update_task(db_path, t["id"], claude_session_id=None, screen_session=None)
        return False
    update_task(db_path, t["id"], screen_session=full_name,
                session_pid=backend.get_leaf_pid(full_name))
    return True


def resume_sessions(db_path: Path) -> int:
    """Recreate sessions for tasks with claude_session_id but no live session.

    Each dead session's resume (launch + poll + verify-sleep) blocks for up to
    ~6s; done in parallel via a thread pool instead of sequentially so N dead
    sessions cost ~6s total rather than ~6s * N.
    """
    backend = get_backend()
    live = _live_sessions()
    live_names = {s["name"] for s in live.values()}
    live_full_names = set(live.keys())
    tasks = list_tasks(db_path)
    to_resume = []
    for t in tasks:
        if not t.get("claude_session_id"):
            continue
        if t.get("source") == "builtin":
            continue
        if t.get("status") == "done":
            # A done task's claude_session_id is a leftover pointer, not a
            # session to revive — resuming it here is what produced duplicate
            # orphaned screen/claude processes on every planner restart.
            continue
        name = session_name_for(t["id"], fixed_name=t.get("fixed_name"))
        id_prefix = f"{SESSION_NAME_PREFIX}-{t['id']}"
        stored = t.get("screen_session") or ""
        stored_bare = _bare_name(stored) if stored else ""
        # Match by exact name, stored full/bare name, or any live session with same id prefix
        already_live = (
            name in live_names
            or stored in live_names
            or stored in live_full_names
            or stored_bare in live_names
            or any(n == id_prefix or n.startswith(id_prefix + "-") for n in live_names)
        )
        if already_live:
            # Update stored name if it changed (e.g. old slug format → id-only).
            # Always prefer the exact id-name match over a fallback match on
            # stored_bare/id_prefix: stored_bare is derived from whatever is
            # already in the DB, so if it's stale (points at a *different*
            # task's live session, e.g. from a prior cross-link bug), it must
            # not be allowed to out-rank the unambiguous exact match — doing
            # so previously caused the match to flip depending on dict
            # iteration order of live sessions across restarts.
            matching = next((s for s in live.values() if s["name"] == name), None)
            if matching is None:
                matching = next((s for s in live.values()
                                 if s["name"] == stored_bare
                                 or s["name"].startswith(id_prefix)), None)
            if matching and matching["full_name"] != stored:
                update_task(db_path, t["id"], screen_session=matching["full_name"])
            continue
        to_resume.append(t)
    if not to_resume:
        return 0
    # Cap concurrency low: each resume forks a screen daemon + a full claude
    # process, and launching too many at once can itself trip transient
    # fork/pty exhaustion ("Cannot allocate memory: screen") under load.
    def _safe_resume(t: dict) -> bool:
        try:
            return _resume_one(db_path, backend, t)
        except Exception:
            # Any unexpected error (e.g. a fork() EAGAIN that slipped past
            # backend.launch) must not propagate: pool.map() re-raises worker
            # exceptions on consumption, which would abort the whole startup
            # pass — surfaced to the user as "Startup Error [Errno 35]..."
            # instead of just skipping this one task to retry later.
            import logging
            logging.getLogger(__name__).exception(
                "resume_sessions: unexpected error resuming task %d", t["id"]
            )
            return False

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(2, len(to_resume))) as pool:
        results = list(pool.map(_safe_resume, to_resume))
    return sum(results)


def resume_session(db_path: Path, task: dict, cwd: str | None = None,
                   cols: int = 220, rows: int = 50) -> str:
    """Resume a dead session using stored claude_session_id. Returns full_name."""
    backend = get_backend()
    task_id = task["id"]
    session_id = task["claude_session_id"]
    effective_cwd = _resolve_cwd(cwd or task.get("cwd"))
    name = session_name_for(task_id, task.get("title"), task.get("fixed_name"))
    shell_cmd = _claude_shell_cmd(f"exec claude --resume {session_id}", task)
    _kill_stale_by_name(backend, name)
    backend.launch(name, shell_cmd, cwd=effective_cwd, cols=cols, rows=rows)
    time.sleep(2)  # wait for claude --resume to initialize before attach
    full_name = _resolve_full_name(backend, name) or name
    update_kwargs: dict = dict(screen_session=full_name, session_pid=backend.get_leaf_pid(full_name))
    if effective_cwd:
        update_kwargs["cwd"] = effective_cwd
    update_task(db_path, task_id, **update_kwargs)
    return full_name


def kill_session(screen_session: str, leaf_pid: str | None = None) -> None:
    get_backend().kill(screen_session, leaf_pid)


def send_input(screen_session: str, text: str) -> None:
    get_backend().send_input(screen_session, text)


def import_orphan_sessions(db_path: Path) -> int:
    """Import multiplexer sessions not linked to any task. Returns count added."""
    live = _live_sessions()
    tasks = list_tasks(db_path)
    linked_names = set()
    for t in tasks:
        if t.get("screen_session"):
            linked_names.add(t["screen_session"])
            if "." in t["screen_session"]:
                linked_names.add(t["screen_session"].split(".", 1)[1])

    ignored = load_ignored_sessions()
    task_by_id = {t["id"]: t for t in tasks}
    # Build bare-name → task map for stale PID detection
    bare_to_task = {}
    for t in tasks:
        if t.get("screen_session") and "." in t["screen_session"]:
            bare_to_task[t["screen_session"].split(".", 1)[1]] = t

    import os as _os
    own_sty = _os.environ.get("STY", "")

    # When multiple live sessions share a bare name (duplicate resumes of the
    # same task — the actual bug this is working around), pick the preferred
    # one. Must prefer whatever the DB already points to over an arbitrary
    # candidate: picking any other duplicate here reassigns screen_session
    # out from under the session actually in use, and _kill_stale_planner_screens
    # then kills that now-"untracked" live session right out from under the
    # user — this is what was producing "task did not complete" on sessions
    # that were still actively running.
    from collections import defaultdict
    bare_to_live: dict[str, list[str]] = defaultdict(list)
    for full_name in live:
        bare_to_live[live[full_name]["name"]].append(full_name)
    preferred_full: dict[str, str] = {}
    for bname, fns in bare_to_live.items():
        stored = bare_to_task.get(bname, {}).get("screen_session")
        if stored and stored in fns:
            preferred_full[bname] = stored
        else:
            preferred_full[bname] = _prefer_sty(fns)

    imported = 0
    for full_name, s in live.items():
        if full_name in linked_names:
            continue
        if s["name"] in linked_names:
            # Bare name already linked — update DB to preferred full_name for this bare name
            task = bare_to_task.get(s["name"])
            preferred = preferred_full.get(s["name"], full_name)
            if task and task.get("source") != "builtin" and task.get("screen_session") != preferred:
                update_task(db_path, task["id"], screen_session=preferred)
            continue
        if s["name"] in ignored or full_name in ignored:
            continue
        # Never create a task for the planner's own session
        if full_name == own_sty:
            continue
        # Try to relink a planner-owned session to its task by ID suffix
        relinked = _relink_by_id(db_path, s["name"], full_name, task_by_id)
        if relinked:
            continue
        # Skip planner-owned sessions (task-NNN) and the planner TUI session itself
        if s["name"].startswith(SESSION_NAME_PREFIX + "-") or s["name"] == "planner":
            continue
        add_task(db_path, source="screen", title=s["name"],
                 screen_session=full_name, horizon="this_week")
        imported += 1
    return imported


def _prefer_sty(candidates: list[str]) -> str:
    """From a list of full_names with the same bare name, prefer $STY if present."""
    import os
    own = os.environ.get("STY", "")
    if own and own in candidates:
        return own
    return candidates[0]


def _relink_by_id(db_path: Path, name: str, full_name: str,
                  task_by_id: dict) -> bool:
    """If session name is exactly task-{task_id} or task-{task_id}-slug, relink to task.

    Must anchor on the current SESSION_NAME_PREFIX ("task-") specifically — an
    unanchored search here previously matched trailing digits in *any* session
    name, including the retired "planner-NNN" scheme where NNN was never a
    task id. That let an unrelated live session steal another task's
    screen_session, orphaning the real owner (which then got killed as
    stale by _kill_stale_planner_screens on the next startup).
    """
    import re
    m = re.fullmatch(rf"{SESSION_NAME_PREFIX}-(\d+)(?:-.*)?", name)
    if not m:
        return False
    task_id = int(m.group(1))
    if task_id not in task_by_id:
        return False
    if task_by_id[task_id].get("source") == "builtin":
        return False
    update_task(db_path, task_id, screen_session=full_name,
                session_pid=get_backend().get_leaf_pid(full_name))
    return True


def run_recurring_via_session(db_path: Path, task_dict: dict, prompt: str,
                              auto_submit: bool = False) -> None:
    """Populate prompt into a recurring task's session (submit only if auto_submit=True)."""
    backend = get_backend()
    if task_dict.get("screen_session") and task_dict.get("claude_session_id"):
        live = _live_sessions()
        name = task_dict["screen_session"]
        if any(s["name"] == name or s["full_name"] == name for s in live.values()):
            if not _wait_for_claude_ready(backend, name, timeout=2.0):
                # Session busy — skip this run
                return
            if _input_buffer_has_text(backend, name):
                # Prompt already populated — leave it alone
                return
            _send_commands(backend, name, prompt, auto_submit=auto_submit)
            return
    full_name, _ = launch_session(db_path, task_dict, send_prompt=False)
    _send_commands(backend, full_name, prompt, auto_submit=auto_submit)
