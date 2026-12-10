import asyncio
import concurrent.futures
import datetime
import json
import os
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, ListItem, ListView, LoadingIndicator, Static, TextArea

from planner.config import DB_PATH, PLANNER_ROOT, SCREEN_POLL_INTERVAL, MESSAGE_QUEUE_PATH
from planner.state import save_state, load_state
from planner.db import init_db, list_tasks, update_task
from planner.jira import JiraClient
from planner.scheduler import Scheduler, load_jira_sync_interval
from planner.settings import Settings, load_settings, save_settings
from planner.screen_monitor import ScreenMonitor
from planner.widgets.briefing_panel import BriefingPanel
from planner.widgets.status_bar import StatusBar
from planner.widgets.task_detail_panel import RightPane
from planner.widgets.task_edit_pane import TaskEditPane
from planner.widgets.task_panel import TaskPanel


def _drain_message_queue(idle_session_names: set[str], tasks_by_id: dict) -> list[dict]:
    """Deliver queued messages whose target session is now idle. Returns undelivered entries."""
    if not MESSAGE_QUEUE_PATH.exists():
        return []
    try:
        entries = json.loads(MESSAGE_QUEUE_PATH.read_text())
    except Exception:
        return []
    if not entries:
        MESSAGE_QUEUE_PATH.unlink(missing_ok=True)
        return []

    remaining = []
    from planner.backends import get_backend
    from planner.session_manager import _live_sessions, _send_commands, launch_session, resume_session
    backend = get_backend()

    for entry in entries:
        target = tasks_by_id.get(entry.get("target_task_id"))
        if not target:
            remaining.append(entry)
            continue
        screen_session = target.get("screen_session")
        # Deliver only when target session is confirmed idle
        bare = screen_session.split(".", 1)[1] if screen_session and "." in screen_session else screen_session
        if not screen_session or (bare not in idle_session_names and screen_session not in idle_session_names):
            # Not idle yet — keep queued; launch session if not running
            live = _live_sessions()
            is_live = screen_session and any(
                s["name"] == screen_session or s["full_name"] == screen_session
                for s in live.values()
            )
            if not is_live:
                if target.get("claude_session_id"):
                    resume_session(Path(DB_PATH), target)
                else:
                    launch_session(Path(DB_PATH), target, send_prompt=False)
            remaining.append(entry)
            continue

        msg = entry.get("message", "")
        if msg:
            prefix = "/btw "
            _send_commands(backend, screen_session, prefix + msg, auto_submit=entry.get("submit", True))

    if remaining:
        MESSAGE_QUEUE_PATH.write_text(json.dumps(remaining, indent=2))
    else:
        MESSAGE_QUEUE_PATH.unlink(missing_ok=True)
    return remaining


_SKILLS_SRC = Path(__file__).parent.parent / "skills"
_COMMANDS_DIR = Path.home() / ".claude" / "commands"
_INBOX_PATH = Path.home() / ".planner" / "inbox.json"

_BUILTIN_TASKS = [
    {
        "key": "improve-planner",
        "source": "builtin",
        "title": "Improve Planner",
        "description": (
            "Improve the planner application. Make local code changes, "
            "run tests, commit, and submit PRs or report issues on GitHub."
        ),
        "cwd": str(PLANNER_ROOT),
        "horizon": "backlog",
        "priority": 5,
    },
    {
        "key": "organize-sessions",
        "source": "builtin",
        "title": "Organize Sessions",
        "description": (
            "Review all current planner sessions. "
            "Reclassify horizons (today/this_week/backlog), adjust priorities (1=urgent, 5=low), "
            "and rename titles for clarity. "
            "Use the /planner-organize skill to propose and apply changes interactively."
        ),
        "cwd": None,
        "horizon": "backlog",
        "priority": 5,
    },
]


def _purge_stale_planner_session_tasks(db_path: Path) -> None:
    """Remove tasks imported as orphans that match the old 'planner-{id}' naming scheme."""
    import re
    from planner.db import list_tasks, update_task
    for t in list_tasks(db_path):
        if t.get("source") == "screen" and re.fullmatch(r"planner-\d+", t.get("title", "")):
            update_task(db_path, t["id"], status="done")


def _kill_stale_planner_screens() -> None:
    """Kill detached planner-managed screen sessions not tracked in the DB."""
    import re
    import os
    from planner.backends import get_backend
    from planner.db import list_tasks
    current_sty = os.environ.get("STY", "")
    current_name = current_sty.split(".", 1)[1] if "." in current_sty else current_sty
    try:
        live = {t["screen_session"] for t in list_tasks(DB_PATH) if t.get("screen_session")}
        backend = get_backend()
        sessions = backend.list_sessions()
    except Exception:
        return
    for s in sessions:
        if s.attached or s.full_name == current_sty or s.name == current_name:
            continue
        is_planner = re.fullmatch(r"planner-\d+", s.name)
        is_task = re.fullmatch(r"task-\d+(-.*)?", s.name)
        if (is_planner or is_task) and s.full_name not in live:
            try:
                backend.kill(s.full_name)
            except Exception:
                # Don't let one failed kill abort the rest of the sweep —
                # that let genuine stale duplicates pile up indefinitely.
                import logging
                logging.getLogger(__name__).warning(
                    "_kill_stale_planner_screens: failed to kill %s", s.full_name
                )


def _install_skills() -> None:
    """Symlink planner skills into ~/.claude/commands/ on first run."""
    _COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    for skill_file in _SKILLS_SRC.glob("*.md"):
        link = _COMMANDS_DIR / skill_file.name
        if not link.exists():
            link.symlink_to(skill_file.resolve())


_HOOKS_SRC_DIR = Path(__file__).parent.parent / "hooks"
_CLAUDE_HOOKS_DIR = Path.home() / ".claude" / "hooks"
_CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
# event -> hook command this installer owns. Appended as its own matcher entry
# so existing unrelated hooks for the same event are never touched.
_HOOK_CMD = str(_CLAUDE_HOOKS_DIR / "planner-state-notify.sh")
# matcher: "" means "match all" for most events, but SessionEnd matches on
# the *end reason* (clear/resume/logout/prompt_input_exit/other) — an empty
# or missing matcher there matches nothing, so the hook silently never fired.
_REQUIRED_HOOKS = {
    "Notification": (_HOOK_CMD, ""),
    "PreToolUse": (_HOOK_CMD, ""),
    "Stop": (_HOOK_CMD, ""),
    "SessionEnd": (_HOOK_CMD, "clear|resume|logout|prompt_input_exit|other"),
}


def _install_hooks() -> None:
    """Install planner's Claude Code state-notify hook and wire it into
    ~/.claude/settings.json so session tracking works without manual setup.

    Idempotent — safe to run on every startup. Source of truth is
    planner/../hooks/planner-state-notify.sh; never hand-edit the installed
    copy under ~/.claude/hooks/.
    """
    try:
        _CLAUDE_HOOKS_DIR.mkdir(parents=True, exist_ok=True)
        src = (_HOOKS_SRC_DIR / "planner-state-notify.sh").resolve()
        dest = _CLAUDE_HOOKS_DIR / "planner-state-notify.sh"
        if not (dest.is_symlink() and dest.resolve() == src):
            if dest.exists() or dest.is_symlink():
                dest.unlink()
            dest.symlink_to(src)

        if not _CLAUDE_SETTINGS_PATH.exists():
            return  # don't create global settings from scratch
        settings = json.loads(_CLAUDE_SETTINGS_PATH.read_text())
        hooks = settings.setdefault("hooks", {})
        changed = False
        for event, (command, matcher) in _REQUIRED_HOOKS.items():
            entries = hooks.setdefault(event, [])
            # Drop any prior installs of this hook under a different command
            # string (e.g. the old unexpanded "~/..." form, which Claude
            # Code's hook runner never resolves — it silently never fires)
            # or a different matcher (e.g. SessionEnd's old "" matcher, which
            # matches no end-reason and so also never fires).
            for entry in entries:
                before = entry.get("hooks", [])
                after = [
                    h for h in before
                    if not (h.get("command", "").endswith("planner-state-notify.sh")
                            and (h.get("command") != command or entry.get("matcher") != matcher))
                ]
                if after != before:
                    entry["hooks"] = after
                    changed = True
            entries[:] = [e for e in entries if e.get("hooks")]
            already = any(
                h.get("command") == command
                for entry in entries
                for h in entry.get("hooks", [])
                if entry.get("matcher") == matcher
            )
            if not already:
                entries.append({"matcher": matcher, "hooks": [{"type": "command", "command": command}]})
                changed = True
        if changed:
            _CLAUDE_SETTINGS_PATH.write_text(json.dumps(settings, indent=2) + "\n")
    except Exception:
        import logging
        logging.getLogger(__name__).exception("_install_hooks: failed to install state-notify hook")


def _ingest_inbox(db_path: Path) -> int:
    """Import queued tasks from ~/.planner/inbox.json. Returns count ingested."""
    if not _INBOX_PATH.exists():
        return 0
    try:
        entries = json.loads(_INBOX_PATH.read_text())
    except Exception:
        return 0
    if not isinstance(entries, list) or not entries:
        _INBOX_PATH.unlink(missing_ok=True)
        return 0
    from planner.db import add_task
    count = 0
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("title"):
            continue
        add_task(
            db_path,
            source="claude",
            title=entry["title"],
            description=entry.get("description"),
            horizon=entry.get("horizon", "this_week"),
            priority=entry.get("priority", 3),
            is_prompt=entry.get("is_prompt", True),
        )
        count += 1
    _INBOX_PATH.unlink(missing_ok=True)
    return count


KEYMAP_TEXT = """\
 ↑ / ↓    Move session cursor (also J / K)
 enter    Attach to session (content pane) / edit session (edit pane)
 ctrl+s   Start session for selected item (edit pane)

 c        Right pane: Content / session output
 t        Right pane: Edit metadata
 n        New session
 d        Delete session (and kill session if any)
 D        Toggle show completed disposable sessions
 m        Move session horizon (today → this week)
 M        Merge session into another (hand off analysis, mark source done)
 x        Reconnect session (kill + resume, reloads hooks/settings)
 u        Restart all idle sessions showing "Restart to update"
 U        Upgrade planner + restart idle sessions needing update
 j        Sync JIRA
 b        Re-run PR review
 s        Re-run Slack digest
 R        Re-run all recurring tasks
 T        Change theme
 h / ?    Show this help
 q        Quit
"""


class KeymapModal(ModalScreen):
    CSS = """
    KeymapModal {
        align: center middle;
    }
    #keymap-box {
        width: 60;
        height: auto;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    """
    BINDINGS = [("escape", "dismiss", "Close"), ("q", "dismiss", "Close"),
                ("h", "dismiss", "Close"), ("?", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        with Static(id="keymap-box"):
            yield Label("[bold]Keybindings[/bold]\n")
            yield Label(KEYMAP_TEXT)


class ShellCommandModal(ModalScreen[str | None]):
    CSS = """
    ShellCommandModal {
        align: center middle;
    }
    #shell-box {
        width: 80;
        height: auto;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #shell-box Input {
        margin-top: 1;
    }
    """
    BINDINGS = [("escape", "dismiss", "Cancel")]

    def compose(self) -> ComposeResult:
        with Static(id="shell-box"):
            yield Label("[bold]Shell command[/bold]  [dim](esc to cancel)[/dim]")
            yield Input(placeholder="command…", id="shell-input")

    def on_mount(self) -> None:
        self.query_one("#shell-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        cmd = event.value.strip()
        self.dismiss(cmd if cmd else None)


class AddTaskModal(ModalScreen[str | None]):
    CSS = """
    AddTaskModal {
        align: center middle;
    }
    #add-task-box {
        width: 60;
        height: auto;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #add-task-box Input {
        margin-top: 1;
    }
    """
    BINDINGS = [("escape", "dismiss", "Cancel")]

    def compose(self) -> ComposeResult:
        with Static(id="add-task-box"):
            yield Label("[bold]New Session[/bold]  [dim](esc to cancel · /task also works in any Claude session)[/dim]")
            yield Input(placeholder="Session title…", id="task-title-input")

    def on_mount(self) -> None:
        self.query_one("#task-title-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        title = event.value.strip()
        self.dismiss(title if title else None)



def _decode_project_dirs() -> list[Path]:
    """Decode ~/.claude/projects/ dir names back to filesystem paths, newest first."""
    projects_root = Path.home() / ".claude" / "projects"
    if not projects_root.exists():
        return []
    results = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: -p.stat().st_mtime):
        if not entry.is_dir():
            continue
        # Encoding: leading slash → leading hyphen, each '/' → '-'
        # e.g. -Users-twall-plex-rd → /Users/twall/plex/rd
        name = entry.name
        if name.startswith("-"):
            decoded = Path("/" + name[1:].replace("-", "/"))
        else:
            decoded = Path(name.replace("-", "/"))
        if decoded.exists():
            results.append(decoded)
    return results


class ProjectPickerModal(ModalScreen[str | None]):
    """Pick a working directory for the new Claude session."""

    CSS = """
    ProjectPickerModal {
        align: center middle;
    }
    #picker-box {
        width: 70;
        height: auto;
        max-height: 80%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #picker-list {
        height: auto;
        max-height: 20;
        margin-top: 1;
    }
    #picker-input {
        margin-top: 1;
        display: none;
    }
    #picker-input.visible {
        display: block;
    }
    """

    BINDINGS = [("escape", "dismiss", "Cancel")]

    def __init__(self, projects: list[Path]):
        super().__init__()
        self._projects = projects
        self._other_mode = False

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-box"):
            yield Label("[bold]Choose working directory[/bold]  [dim]↑↓ navigate · enter select · esc cancel[/dim]")
            items = [ListItem(Label(str(p)), id=f"proj-{i}") for i, p in enumerate(self._projects)]
            items.append(ListItem(Label("[dim]Other…[/dim]"), id="proj-other"))
            yield ListView(*items, id="picker-list")
            yield Input(placeholder="Path…", id="picker-input")

    def on_mount(self) -> None:
        self.query_one(ListView).focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.item.id == "proj-other":
            self._other_mode = True
            inp = self.query_one("#picker-input", Input)
            inp.add_class("visible")
            inp.focus()
        else:
            idx = int(event.item.id.split("-", 1)[1])
            self.dismiss(str(self._projects[idx]))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        path = event.value.strip()
        self.dismiss(path if path else None)


class MergeTaskModal(ModalScreen[int | None]):
    """Pick a target task to merge the current task into."""

    CSS = """
    MergeTaskModal {
        align: center middle;
    }
    #merge-box {
        width: 80;
        height: auto;
        max-height: 80%;
        border: solid $accent;
        padding: 1 2;
        background: $surface;
    }
    #merge-list {
        height: auto;
        max-height: 24;
        margin-top: 1;
    }
    """

    BINDINGS = [("escape", "dismiss", "Cancel")]

    def __init__(self, tasks: list[dict]):
        super().__init__()
        self._tasks = tasks

    def compose(self) -> ComposeResult:
        with Vertical(id="merge-box"):
            yield Label("[bold]Merge into…[/bold]  [dim]↑↓ navigate · enter select · esc cancel[/dim]")
            items = []
            for t in self._tasks:
                label = t["title"]
                if t.get("jira_key"):
                    label = f"{t['jira_key']}: {label}"
                horizon = t.get("horizon", "")
                badge = {"today": "[green]today[/green]", "this_week": "[yellow]week[/yellow]"}.get(horizon, "[dim]backlog[/dim]")
                items.append(ListItem(Label(f"{badge} #{t['id']} {label}"), id=f"merge-{t['id']}"))
            yield ListView(*items, id="merge-list")

    def on_mount(self) -> None:
        self.query_one(ListView).focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        task_id = int(event.item.id.split("-", 1)[1])
        self.dismiss(task_id)


class ConfirmDeleteModal(ModalScreen[bool]):
    """Confirm killing a live session before deleting a task."""

    CSS = """
    ConfirmDeleteModal {
        align: center middle;
    }
    #confirm-box {
        width: 60;
        height: auto;
        border: solid $error;
        padding: 1 2;
        background: $surface;
    }
    #confirm-buttons {
        margin-top: 1;
        height: 3;
    }
    #confirm-buttons Button {
        margin-right: 1;
    }
    """

    BINDINGS = [("escape", "dismiss_false", "Cancel"), ("y", "dismiss_true", "Yes")]

    def __init__(self, task_title: str):
        super().__init__()
        self._title = task_title

    def compose(self) -> ComposeResult:
        with Static(id="confirm-box"):
            yield Label(f"[bold red]Kill session and delete?[/bold red]\n\n{self._title}")
            with Horizontal(id="confirm-buttons"):
                yield Button("Yes, delete (y)", id="btn-yes", variant="error")
                yield Button("Cancel (esc)", id="btn-cancel")

    def action_dismiss_false(self) -> None:
        self.dismiss(False)

    def action_dismiss_true(self) -> None:
        self.dismiss(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "btn-yes")


class PlannerApp(App):
    ENABLE_COMMAND_PALETTE = False

    CSS = """
    Input:focus {
        border: tall green;
    }
    #main-row {
        height: 1fr;
    }
    TaskPanel {
        width: 35;
        border: solid $panel;
        height: 100%;
    }
    RightPane {
        width: 1fr;
        border: solid $panel;
        height: 100%;
    }
    BriefingPanel {
        height: 5;
    }
    #loading {
        height: 1;
        display: none;
    }
    #loading.visible {
        display: block;
    }
    """

    BINDINGS = [
        Binding("up", "cursor_up", "Up", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("shift+up", "move_task_up", "Move up", show=False),
        Binding("shift+down", "move_task_down", "Move down", show=False),

        Binding("n", "new_task", "New task"),
        Binding("d", "mark_done", "Delete"),
        Binding("m", "move_horizon", "Move horizon"),
        Binding("M", "merge_task", "Merge"),
        Binding("j", "sync_jira", "Sync JIRA"),
        Binding("b", "run_bitbucket", "PRs"),
        Binding("s", "run_slack", "Slack digest"),
        Binding("R", "run_all", "Run all"),
        Binding("r", "rerun_task", "Re-run"),
        Binding("x", "reconnect_session", "Reconnect", show=False),
        Binding("i", "ignore_session", "Ignore session", show=True),
        Binding("shift+enter", "accept_permission", "Accept", show=False),
        Binding("u", "restart_idle_session", "Restart idle", show=False),
        Binding("U", "upgrade", "Upgrade", show=False),
        Binding("q", "quit", "Quit"),
        Binding("T", "change_theme", "Theme", show=False),
        Binding("h", "show_help", "Help", show=False),
        Binding("?", "show_help", "Help", show=False),
        Binding("J", "cursor_down", "Down", show=False),
        Binding("K", "cursor_up", "Up", show=False),
        Binding("D", "toggle_done", "Show done", show=False),
        Binding("exclamation_mark", "shell_command", "Shell", show=False),
    ]

    def __init__(self):
        super().__init__()
        self._settings: Settings = load_settings()
        self._monitor = ScreenMonitor(
            poll_interval=self._settings.screen_poll_interval,
            idle_threshold=self._settings.screen_idle_threshold,
        )
        self._scheduler = Scheduler(DB_PATH)
        self._jira_client: JiraClient | None = self._make_jira_client()
        self._apply_theme(self._settings.theme)

    def _apply_theme(self, theme: str) -> None:
        if theme == "auto":
            colorfgbg = os.environ.get("COLORFGBG", "")
            if colorfgbg:
                try:
                    bg = int(colorfgbg.split(";")[-1])
                    self.dark = bg < 8
                except ValueError:
                    pass
        else:
            self.theme = theme

    def watch_theme(self, theme: str) -> None:
        if self._settings.theme != "auto":
            self._settings.theme = theme
            save_settings(self._settings)

    def _make_jira_client(self) -> JiraClient | None:
        token = os.environ.get("JIRA_API_TOKEN")
        cloud_id = os.environ.get("JIRA_CLOUD_ID", "")
        if not token or not cloud_id:
            return None
        return JiraClient(token=token, cloud_id=cloud_id)

    def compose(self) -> ComposeResult:
        yield StatusBar()
        with Horizontal(id="main-row"):
            yield TaskPanel(DB_PATH)
            yield RightPane()
        yield BriefingPanel()
        yield LoadingIndicator(id="loading")
        yield Footer()

    def on_mount(self) -> None:
        import signal
        init_db(DB_PATH)
        self._monitor.start()
        # Render immediately from whatever's already cached/in the DB — the
        # monitor seeds its session states from the on-disk cache at
        # construction, and TaskPanel.refresh_tasks() reads the DB directly.
        # Without this, the panel sat at its blank/default state for however
        # long _startup_inner's DB-sync and subprocess-heavy steps took
        # before its first update_sessions()/refresh_tasks() call, even
        # though a perfectly good cached state was sitting there unused.
        panel = self.query_one(TaskPanel)
        panel.update_sessions(self._monitor.get_sessions())
        panel.refresh_tasks()
        self._apply_keymap()
        self.set_interval(self._settings.screen_poll_interval, self._refresh_sessions)
        self.set_interval(load_jira_sync_interval(), self.action_sync_jira)
        self.set_interval(10, self._check_recurring)
        self.set_interval(86400, self._run_update_check)
        self.call_after_refresh(self._startup)
        if self._jira_client:
            self.call_after_refresh(self.action_sync_jira)
        # Clean exit on SIGHUP (screen/tmux detach) so state is saved
        signal.signal(signal.SIGHUP, lambda *_: self.call_from_thread(self._clean_exit))

    def _apply_keymap(self) -> None:
        from planner.settings import DEFAULT_KEYMAP
        action_descriptions = {
            "attach_session": ("Attach", True),

            "new_task": ("New session", True),
            "mark_done": ("Delete", True),
            "move_horizon": ("Move horizon", True),
            "sync_jira": ("Sync JIRA", True),
            "run_bitbucket": ("PRs", True),
            "run_slack": ("Slack digest", True),
            "run_all": ("Run all", True),
            "reconnect_session": ("Reconnect", False),
            "show_help": ("Help", False),
            "quit": ("Quit", True),
            "cursor_down": ("Down", False),
            "cursor_up": ("Up", False),
        }
        for action, key in self._settings.keymap.items():
            default_key = DEFAULT_KEYMAP.get(action)
            if default_key and key != default_key and action in action_descriptions:
                desc, show = action_descriptions[action]
                self.bind(key, action, description=desc, show=show)

    async def _startup(self) -> None:
        try:
            await self._startup_inner()
        except Exception as e:
            self.notify(f"Startup error: {e}", severity="error", timeout=10)

    async def _startup_inner(self) -> None:
        import time
        import logging
        _log = logging.getLogger(__name__)
        _t0 = time.perf_counter()
        _last = [_t0]

        def _mark(label: str) -> None:
            now = time.perf_counter()
            _log.info("startup: %s took %.3fs (elapsed %.3fs)", label, now - _last[0], now - _t0)
            _last[0] = now

        from planner.db import add_task, list_tasks
        from planner.session_manager import import_orphan_sessions, resume_sessions
        _install_skills()
        _mark("_install_skills")
        _install_hooks()
        _mark("_install_hooks")
        ingested = _ingest_inbox(DB_PATH)
        _mark("_ingest_inbox")
        if ingested:
            self.call_after_refresh(self.notify, f"Imported {ingested} session(s) from inbox")
        self.run_worker(self._check_for_update, thread=True, name="update-check")
        # Ensure each recurring task config has an open DB task entry (restore if done)
        from planner.db import _conn
        with _conn(DB_PATH) as conn:
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()]
        _mark("load all_rows")
        for bt in _BUILTIN_TASKS:
            key = bt["key"]
            matches = [t for t in all_rows if t["source"] == "builtin"
                       and (t.get("jira_key") == key or t.get("title") == bt["title"])]
            # Deduplicate: keep lowest id, mark rest done
            for dup in sorted(matches, key=lambda t: t["id"])[1:]:
                update_task(DB_PATH, dup["id"], status="done")
            match = matches[0] if matches else None
            if match is None:
                add_task(DB_PATH, source="builtin", title=bt["title"],
                         description=bt["description"], cwd=bt["cwd"],
                         horizon=bt["horizon"], priority=bt["priority"],
                         jira_key=key)
            else:
                # Backfill key and reopen if closed
                updates = {}
                if not match.get("jira_key"):
                    updates["jira_key"] = key
                if match["status"] == "done":
                    updates["status"] = "open"
                if updates:
                    update_task(DB_PATH, match["id"], **updates)
        _mark("builtin tasks sync")
        for rt in self._scheduler.load_tasks():
            match = next((t for t in all_rows
                          if t["title"] == rt.label or t["source"] == rt.name), None)
            if match is None:
                add_task(DB_PATH, source=rt.name, title=rt.label,
                         description=rt.prompt, horizon="today", priority=2)
            elif match["status"] == "done":
                update_task(DB_PATH, match["id"], status="open")
        _mark("recurring tasks sync")
        from planner.scheduler import import_tasks_to_db
        import_tasks_to_db(DB_PATH)
        _mark("import_tasks_to_db")
        import_orphan_sessions(DB_PATH)
        _mark("import_orphan_sessions")
        _purge_stale_planner_session_tasks(DB_PATH)
        _mark("_purge_stale_planner_session_tasks")
        _kill_stale_planner_screens()
        _mark("_kill_stale_planner_screens")
        # Resuming dead sessions is the slow part (each is a real `claude`
        # process launch, ~6s+) and isn't needed to show the UI — kick it off
        # in the background instead of blocking startup on it. Whatever's
        # already live renders immediately below; _wake_and_poll runs again
        # once resume_sessions finishes to pick up newly-resumed ones.
        self.run_worker(lambda: resume_sessions(DB_PATH), thread=True, name="resume-sessions")
        # Load state and tasks after import_orphan_sessions so PIDs are current.
        ui = load_state()
        self._wake_and_poll()
        _mark("wake+poll (pre-resume)")
        panel = self.query_one(TaskPanel)
        panel.update_sessions(self._monitor.get_sessions())
        if ui.get("selected_task_id"):
            panel._desired_id = ui["selected_task_id"]
        panel.refresh_tasks()
        _mark("panel render")
        self.query_one("#loading").add_class("visible")
        self.run_worker(self._scheduler.run_all_due, thread=True, name="startup")
        _log.info("startup: _startup_inner total %.3fs", time.perf_counter() - _t0)

    def _wake_and_poll(self) -> None:
        """Wake sessions with active conversations and eagerly poll so their
        state is current before the panel renders/refreshes."""
        from planner.db import list_tasks as _list_tasks
        for _t in _list_tasks(DB_PATH):
            if _t.get("screen_session") and _t.get("claude_session_id"):
                self._monitor.wake(_t["screen_session"])
        self._monitor._poll()

    def on_worker_state_changed(self, event) -> None:
        from textual.worker import WorkerState
        if event.state in (WorkerState.SUCCESS, WorkerState.ERROR, WorkerState.CANCELLED):
            self.query_one("#loading").remove_class("visible")
        if event.state == WorkerState.ERROR:
            self.notify(f"Background task failed: {event.worker.error}", severity="error", timeout=15)
        if event.state == WorkerState.SUCCESS:
            if event.worker.name == "resume-sessions":
                self._wake_and_poll()
            self.query_one(TaskPanel).refresh_tasks()
            self._update_briefing()

    def _update_briefing(self) -> None:
        from planner.db import get_last_run
        summaries = []
        for task_name, label in [("slack", "Slack"), ("git", "PRs"), ("sentry", "Sentry")]:
            last = get_last_run(DB_PATH, task_name)
            if last:
                summaries.append(f"{label}: last run {last}")
        self.query_one(BriefingPanel).update(summaries)

    def _get_session_for_task(self, task: dict):
        if not task or not task.get("screen_session"):
            return None
        from planner.session_manager import _bare_name
        stored = task["screen_session"]
        stored_bare = _bare_name(stored)
        sessions = self._monitor.get_sessions()
        return next(
            (s for s in sessions if s.name == stored
             or s.full_name == stored or s.name == stored_bare), None
        )

    def _refresh_sessions(self) -> None:
        sessions = self._monitor.get_sessions()
        panel = self.query_one(TaskPanel)
        panel.update_sessions(sessions)
        # Re-read tasks from DB so screen_session fields stay current (e.g. after
        # import_orphan_sessions updates a stale PID mid-run).
        panel.refresh_tasks()

        # Drain pending messages for sessions that are now idle
        if MESSAGE_QUEUE_PATH.exists():
            idle_names = {s.name for s in sessions if s.state == "IDLE"}
            idle_names |= {s.full_name for s in sessions if s.state == "IDLE"}
            all_tasks = list_tasks(DB_PATH)
            tasks_by_id = {t["id"]: t for t in all_tasks}
            self.run_worker(
                lambda: _drain_message_queue(idle_names, tasks_by_id),
                thread=True, name="drain-queue",
            )

        selected = panel._selected_task()
        if selected:
            from planner.session_manager import _bare_name
            ss = selected.get("screen_session")
            session = next(
                (s for s in sessions if s.name == ss or s.full_name == ss
                 or s.name == _bare_name(ss)), None
            ) if ss else None
            self.query_one(RightPane).set_task(selected, session)

    def _run_update_check(self) -> None:
        self.run_worker(self._check_for_update, thread=True, name="update-check")

    def _check_for_update(self) -> None:
        from planner.updater import check_for_update
        outdated, _local, remote = check_for_update()
        if outdated and remote:
            self.call_from_thread(self.query_one(StatusBar).set_update_available, remote)

    def action_upgrade(self) -> None:
        if isinstance(self.focused, (Input, TextArea)):
            return
        sb = self.query_one(StatusBar)
        if not sb.update_available:
            return
        from planner.updater import do_upgrade

        async def _run() -> None:
            import asyncio
            loop = asyncio.get_event_loop()
            self.notify("Upgrading…", timeout=60)
            success, output = await loop.run_in_executor(None, do_upgrade)
            if success:
                targets, _ = self._banner_targets()
                if targets:
                    self.notify(f"Restarting {len(targets)} session(s)…", timeout=10)
                    await loop.run_in_executor(None, self._restart_sessions, targets)
                self.notify("Upgraded! Restarting…", severity="information", timeout=3)
                self._snapshot()
                self.call_later(self.exit, result="__restart__")
            else:
                self.notify(f"Upgrade failed: {output[:120]}", severity="error", timeout=15)

        self.run_worker(_run)

    def _check_recurring(self) -> None:
        now = datetime.datetime.now()
        if now.hour >= 8:
            due = [t for t in self._scheduler.load_tasks() if self._scheduler.should_run_today(t.name)]
            if due:
                self.run_worker(self._scheduler.run_all_due, thread=True)

    def action_sync_jira(self) -> None:
        if not self._jira_client:
            self.notify("JIRA_API_TOKEN not set", severity="warning")
            return
        self.run_worker(self._do_jira_sync, thread=True)

    def _do_jira_sync(self) -> None:
        from planner.db import upsert_jira_task
        try:
            issues = self._jira_client.fetch_assigned_issues(self._settings.jira_projects)
            for issue in issues:
                upsert_jira_task(DB_PATH, **issue)
            self.call_from_thread(self.notify, f"Synced {len(issues)} JIRA issues")
            self.call_from_thread(self.query_one(TaskPanel).refresh_tasks)
            self.call_from_thread(self.query_one(StatusBar).set_sync_status, "JIRA", 0)
        except Exception as e:
            self.call_from_thread(self.notify, f"JIRA sync failed: {e}", severity="error")

    def _run_task_by_id(self, task_id: int) -> None:
        from planner.db import list_tasks
        db_task = next((t for t in list_tasks(DB_PATH) if t["id"] == task_id), None)
        if db_task is None:
            self.notify(f"Task #{task_id} not found", severity="warning")
            return
        source = db_task.get("source")
        sched_task = next((t for t in self._scheduler.load_tasks() if t.name == source), None)
        if sched_task is None:
            self.notify(f"No recurring config for source '{source}'", severity="warning")
            return
        screen_session = db_task.get("screen_session")

        def _run_and_wake():
            self._scheduler.run_task(sched_task)
            if screen_session:
                self._monitor.wake(screen_session)

        self.run_worker(_run_and_wake, thread=True)
        self.notify(f"Running {db_task.get('title') or source}...")
        self.query_one(TaskPanel).select_by_id(task_id)

    def _run_by_source(self, source: str) -> None:
        """Look up the DB task for a recurring source and run it by ID."""
        from planner.db import list_tasks
        db_task = next((t for t in list_tasks(DB_PATH) if t.get("source") == source), None)
        if db_task is None:
            self.notify(f"No task with source '{source}'", severity="warning")
            return
        self._run_task_by_id(db_task["id"])

    def action_run_slack(self) -> None:
        self._run_by_source("slack")

    def action_run_bitbucket(self) -> None:
        self._run_by_source("git")

    def action_run_all(self) -> None:
        self.run_worker(self._scheduler.run_all_due, thread=True)
        self.notify("Running all recurring sessions...")

    def action_attach_session(self) -> None:
        self._handle_enter()

    def action_rerun_task(self) -> None:
        """Re-populate prompt for the selected recurring task (clear + load prompt, no auto-submit)."""
        from planner.scheduler import RECURRING_SOURCES
        task = self.query_one(TaskPanel)._selected_task()
        if not task or task.get("source") not in RECURRING_SOURCES:
            return
        self._run_task_by_id(task["id"])

    def action_reconnect_session(self) -> None:
        """Kill and resume the selected task's session to pick up latest hook/settings config."""
        self._reconnect_selected(idle_only=False)

    def _banner_targets(self) -> tuple[list[dict], int]:
        """Return (idle tasks showing "Restart to update", count of busy ones skipped)."""
        import re
        banner = re.compile(r"Update installed.*Restart to update", re.IGNORECASE)
        targets: list[dict] = []
        skipped = 0
        for task in list_tasks(DB_PATH):
            if not task.get("claude_session_id") or task.get("status") == "done":
                continue
            live = self._get_session_for_task(task)
            if not live or not any(banner.search(l) for l in live.last_lines):
                continue
            if live.state != "IDLE":
                skipped += 1
                continue
            targets.append(task)
        return targets, skipped

    def _restart_sessions(self, targets: list[dict]) -> None:
        """Kill + resume each task's session. Blocking; call from a worker thread."""
        from planner.session_manager import kill_session, resume_session
        for task in targets:
            if task.get("screen_session"):
                kill_session(task["screen_session"], task.get("session_pid"))
            full_name = resume_session(DB_PATH, task)
            self.call_from_thread(self._monitor.wake, full_name)
        self.call_from_thread(self.query_one(TaskPanel).refresh_tasks)

    def action_restart_idle_session(self) -> None:
        """Restart every IDLE session showing Claude Code's "Restart to update" banner."""
        if isinstance(self.focused, (Input, TextArea)):
            return
        targets, skipped = self._banner_targets()
        if not targets:
            msg = "No idle sessions need restart"
            if skipped:
                msg = f"{skipped} session(s) need restart but are not idle"
            self.notify(msg)
            return

        def _do_restart() -> None:
            self._restart_sessions(targets)
            tail = f" ({skipped} busy, skipped)" if skipped else ""
            self.call_from_thread(self.notify, f"Restarted {len(targets)} session(s){tail}")

        self.run_worker(_do_restart, thread=True)
        self.notify(f"Restarting {len(targets)} session(s)…")

    def _reconnect_selected(self, idle_only: bool) -> None:
        task = self.query_one(TaskPanel)._selected_task()
        if not task or not task.get("claude_session_id"):
            self.notify("No resumable session for this task.", severity="warning")
            return
        session = task.get("screen_session")
        if idle_only:
            live = self._get_session_for_task(task)
            if not live or live.state != "IDLE":
                state = live.state if live else "not running"
                self.notify(f"Session not idle ({state}) — not restarted.", severity="warning")
                return

        def _do_reconnect() -> None:
            from planner.session_manager import kill_session, resume_session
            if session:
                kill_session(session, task.get("session_pid"))
            full_name = resume_session(DB_PATH, task)
            self.call_from_thread(self._monitor.wake, full_name)
            self.call_from_thread(self.query_one(TaskPanel).refresh_tasks)
            self.call_from_thread(self.notify, f"Reconnected: {task['title']}")

        self.run_worker(_do_reconnect, thread=True)
        self.notify(f"Reconnecting {task['title']}…")

    def on_task_panel_task_selected(self, event: TaskPanel.TaskSelected) -> None:
        task = event.task
        session = self._get_session_for_task(task)
        self.query_one(RightPane).set_task(task, session)

    def on_task_panel_delete_requested(self, event: TaskPanel.DeleteRequested) -> None:
        task = event.task
        def _confirmed(yes: bool) -> None:
            if yes:
                self.query_one(TaskPanel).do_delete(task)
        self.push_screen(ConfirmDeleteModal(task["title"]), _confirmed)

    def on_task_edit_pane_task_saved(self, event: TaskEditPane.TaskSaved) -> None:
        self.query_one(TaskPanel).refresh_tasks()
        from planner.scheduler import export_tasks_from_db
        export_tasks_from_db(DB_PATH)
        self.notify("Saved")
        tasks = list_tasks(DB_PATH)
        task = next((t for t in tasks if t["id"] == event.task_id), None)
        if task and task.get("screen_session") and task.get("title"):
            from planner.session_manager import _rename_claude_session, _session_label
            live = self._get_session_for_task(task)
            if live and live.name != _session_label(task):
                from planner.backends import get_backend
                _rename_claude_session(get_backend(), task["screen_session"], task["title"],
                                        task.get("jira_key"), task_id=task["id"])

    def on_task_edit_pane_edit_cancelled(self, event: TaskEditPane.EditCancelled) -> None:
        pass  # stay in task pane; hint already updated by TaskEditPane

    def on_task_edit_pane_session_action(self, event: TaskEditPane.SessionAction) -> None:
        tasks = list_tasks(DB_PATH)
        task = next((t for t in tasks if t["id"] == event.task_id), None)
        if not task:
            return
        if event.action == "start":
            self._prompt_start_session(task)

    def action_pane_content(self) -> None:
        self.query_one(RightPane).set_mode("content")

    def action_pane_task(self) -> None:
        self.query_one(RightPane).set_mode("task")


    def action_show_help(self) -> None:
        self.push_screen(KeymapModal())

    def action_ignore_session(self) -> None:
        task = self.query_one(TaskPanel)._selected_task()
        if not task or task.get("source") in ("jira", "builtin"):
            return
        from planner.session_manager import ignore_session, kill_session
        name = task.get("screen_session", "")
        short = name.split(".", 1)[1] if "." in name else name
        if short:
            ignore_session(short)
        if name:
            kill_session(name, task.get("session_pid"))
        update_task(DB_PATH, task["id"], status="done", screen_session=None,
                    claude_session_id=None)
        self.query_one(TaskPanel).refresh_tasks()
        self.notify(f"Ignored '{short}' — won't be imported again.")

    def action_accept_permission(self) -> None:
        task = self.query_one(TaskPanel)._selected_task()
        if not task or not task.get("screen_session"):
            return
        sess = self._get_session_for_task(task)
        if not sess:
            return
        from planner.session_manager import send_input
        send_input(sess.full_name, "\r")

    def action_mark_done(self) -> None:
        self.query_one(TaskPanel).action_mark_done()

    def action_toggle_done(self) -> None:
        self.query_one(TaskPanel).toggle_show_done()

    def action_move_horizon(self) -> None:
        self.query_one(TaskPanel).action_move_horizon()

    def action_merge_task(self) -> None:
        source = self.query_one(TaskPanel)._selected_task()
        if not source:
            return
        all_tasks = list_tasks(DB_PATH, status="open")
        candidates = [t for t in all_tasks if t["id"] != source["id"]]
        if not candidates:
            self.notify("No other open tasks to merge into.", severity="warning")
            return

        def _on_target(target_id: int | None) -> None:
            if target_id is None:
                return
            target = next((t for t in candidates if t["id"] == target_id), None)
            if not target:
                return

            from planner.session_manager import _live_sessions, _send_commands
            from planner.backends import get_backend

            source_title = source.get("title", f"task {source['id']}")
            source_session = source.get("screen_session")
            target_session = target.get("screen_session")
            live = _live_sessions()

            def _is_live(name: str | None) -> bool:
                return bool(name and any(
                    s["name"] == name or s["full_name"] == name for s in live.values()
                ))

            def _do_merge() -> None:
                backend = get_backend()
                if _is_live(source_session):
                    # Source is active — ask it to hand off to the target
                    if _is_live(target_session):
                        msg = (f"Please summarize your analysis and send it to task "
                               f"'{target['title']}' (id {target['id']}) using: "
                               f"python3 -m planner.cli send-message --to {target['id']} "
                               f"--message \"<your summary>\" --submit")
                    else:
                        msg = (f"Please summarize your findings. The target task "
                               f"'{target['title']}' (id {target['id']}) has no active session; "
                               f"update its description using: "
                               f"python3 -m planner.cli update {target['id']} --desc \"<summary>\"")
                    _send_commands(backend, source_session, msg, auto_submit=True)
                else:
                    # No active source session — inject a note into the target's input buffer
                    note = f"Include '{source_title}' in this analysis."
                    if _is_live(target_session):
                        _send_commands(backend, target_session, note, auto_submit=False)
                    else:
                        # Neither session live — append to target description
                        existing = (target.get("description") or "").strip()
                        new_desc = f"{existing}\n\n{note}".strip() if existing else note
                        update_task(DB_PATH, target["id"], description=new_desc)

                # Mark source done regardless
                if source_session:
                    from planner.session_manager import kill_session
                    kill_session(source_session, source.get("session_pid"))
                update_task(DB_PATH, source["id"],
                            status="done", screen_session=None, claude_session_id=None)
                self.call_from_thread(self.query_one(TaskPanel).refresh_tasks)
                self.call_from_thread(
                    self.notify,
                    f"Merged '{source_title}' → '{target['title']}'"
                )

            self.run_worker(_do_merge, thread=True)

        self.push_screen(MergeTaskModal(candidates), _on_target)

    def action_new_task(self) -> None:
        from planner.db import add_task

        def _on_title(title: str | None) -> None:
            if not title:
                return
            task_id = add_task(DB_PATH, source="freeform", title=title,
                               horizon=self._settings.default_task_horizon, priority=3)
            panel = self.query_one(TaskPanel)
            panel.refresh_tasks()
            panel.select_by_id(task_id)
            self.notify(f"Added: {title}")

        self.push_screen(AddTaskModal(), _on_title)

    def action_shell_command(self) -> None:
        def _on_cmd(cmd: str | None) -> None:
            if not cmd:
                return
            import subprocess
            try:
                result = subprocess.run(
                    cmd, shell=True, capture_output=True, text=True, timeout=30,
                    env={**os.environ, "TERM": "xterm-256color"},
                )
                output = (result.stdout + result.stderr).strip()
                if output:
                    self.notify(output[:400], title=f"$ {cmd[:40]}", timeout=10)
                else:
                    self.notify(f"(exit {result.returncode})", title=f"$ {cmd[:40]}", timeout=5)
            except subprocess.TimeoutExpired:
                self.notify("Timed out after 30s", title=f"$ {cmd[:40]}", severity="error")
            except Exception as e:
                self.notify(str(e), title="Shell error", severity="error")

        self.push_screen(ShellCommandModal(), _on_cmd)

    def action_cursor_down(self) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        self.query_one(TaskPanel).action_move_cursor_down()

    def action_cursor_up(self) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        self.query_one(TaskPanel).action_move_cursor_up()

    def action_move_task_up(self) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        self.query_one(TaskPanel).action_move_task_up()

    def action_move_task_down(self) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        self.query_one(TaskPanel).action_move_task_down()

    def on_key(self, event) -> None:
        if isinstance(self.focused, (Input,)):
            return
        from textual.widgets import TextArea
        if isinstance(self.focused, TextArea):
            return
        # Digit keys 1-9: send choice + \r to session if awaiting permission
        if len(event.key) == 1 and event.key.isdigit() and event.key != "0":
            task = self.query_one(TaskPanel)._selected_task()
            if not task or not task.get("screen_session"):
                return
            sess = self._get_session_for_task(task)
            if sess and sess.state == "NEEDS PERMISSION":
                from planner.session_manager import send_input
                send_input(sess.full_name, event.key + "\r")
                event.stop()

    def key_enter(self, event) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        event.stop()
        self._handle_enter()

    def key_left(self, event) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        event.stop()
        self.action_pane_content()

    def key_right(self, event) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        event.stop()
        self.action_pane_task()

    def key_ctrl_s(self, event) -> None:
        from textual.widgets import TextArea
        if isinstance(self.focused, (Input, TextArea)):
            return
        right = self.query_one(RightPane)
        if right._mode != "task":
            return
        ep = right.query_one(TaskEditPane)
        if ep.editing or not ep._current_task:
            return
        btn = ep.query_one("#btn-start")
        if not btn.display:
            return
        event.stop()
        self._prompt_start_session(ep._current_task)

    def _prompt_start_session(self, task: dict) -> None:
        try:
            term_cols = os.get_terminal_size().columns
            term_rows = os.get_terminal_size().lines
        except OSError:
            term_cols, term_rows = 220, 50
        cols = max(80, term_cols - 39)
        rows = max(24, term_rows - 4)

        from planner.scheduler import RECURRING_SOURCES
        is_resume = bool(task.get("claude_session_id"))
        is_recurring = task.get("source") in RECURRING_SOURCES

        def _launch(cwd: str | None) -> None:
            if cwd is None:
                return
            cwd = str(Path(cwd).expanduser()) if cwd else None
            from planner.db import update_task
            if task.get("horizon") != "today":
                update_task(DB_PATH, task["id"], horizon="today")
                task["horizon"] = "today"
            from planner.session_manager import launch_session, resume_session
            from planner.backends import get_backend

            async def _do_launch_and_attach() -> None:
                try:
                    await _do_launch_and_attach_inner()
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).exception(
                        "Launch failed for task %s", task.get("id")
                    )
                    self.query_one("#loading").remove_class("visible")
                    self.notify(f"Launch failed: {e}", severity="error", timeout=10)

            async def _do_launch_and_attach_inner() -> None:
                import asyncio, time as _time
                loop = asyncio.get_event_loop()
                if is_resume:
                    fn = lambda: resume_session(DB_PATH, task, cwd=cwd, cols=cols, rows=rows)
                else:
                    fn = lambda: launch_session(DB_PATH, task, cwd=cwd, cols=cols, rows=rows)
                result = await loop.run_in_executor(None, fn)
                full_name, prompt_sent = result if isinstance(result, tuple) else (result, True)
                if full_name and not prompt_sent:
                    self.notify(
                        f"Could not dispatch prompt seeding for {task['title']} — type it manually",
                        severity="warning",
                    )
                    # Give the toast time to actually be seen — attach (self.exit) tears
                    # down the TUI moments later otherwise, and it's gone unread.
                    await asyncio.sleep(6)
                if full_name:
                    # Verify the session is still alive — resume may fail if session ID is stale
                    def _wait_for_live(name: str, timeout: float = 8.0) -> bool:
                        import time
                        backend = get_backend()
                        deadline = time.monotonic() + timeout
                        while time.monotonic() < deadline:
                            if any(s.full_name == name or s.name == name
                                   for s in backend.list_sessions()):
                                # Seen once — re-check after 1s to catch fast-exit (e.g. stale --resume)
                                time.sleep(1.0)
                                return any(s.full_name == name or s.name == name
                                           for s in backend.list_sessions())
                            time.sleep(0.3)
                        return False
                    alive = await loop.run_in_executor(None, _wait_for_live, full_name)
                    if not alive and is_resume:
                        # Stale claude_session_id — clear it and fall back to fresh session
                        update_task(DB_PATH, task["id"], claude_session_id=None, screen_session=None)
                        task["claude_session_id"] = None
                        task["screen_session"] = None
                        self.notify("Resume failed (stale session ID) — starting fresh…")
                        full_name, prompt_sent = await loop.run_in_executor(
                            None, lambda: launch_session(DB_PATH, task, cwd=cwd, cols=cols, rows=rows)
                        )
                        if full_name and not prompt_sent:
                            self.notify(
                                f"Could not dispatch prompt seeding for {task['title']} — type it manually",
                                severity="warning",
                            )
                            await asyncio.sleep(6)
                        alive = full_name and await loop.run_in_executor(None, _wait_for_live, full_name)
                    if not alive:
                        self.query_one("#loading").remove_class("visible")
                        self.notify(
                            f"Session failed to start — check cwd or claude install",
                            severity="error",
                        )
                        return
                    self._snapshot()
                    self._monitor.stop()
                    self.query_one("#loading").remove_class("visible")
                    self.exit(result=get_backend().attach_cmd(full_name))

            self.query_one("#loading").add_class("visible")
            self.run_worker(_do_launch_and_attach)
            verb = "Resuming" if is_resume else "Starting"
            self.notify(
                f"{verb} session for {task['title']}…",
                timeout=8,
            )

        saved_cwd = task.get("cwd")
        if saved_cwd:
            _launch(saved_cwd)
        else:
            projects = _decode_project_dirs()
            self.push_screen(ProjectPickerModal(projects), _launch)

    def _clean_exit(self) -> None:
        self._snapshot()
        self._monitor.stop()
        self.exit()

    def _snapshot(self) -> None:
        task = self.query_one(TaskPanel)._selected_task()
        save_state(task["id"] if task else None)
        from planner.state import save_session_states
        save_session_states(self._monitor.get_sessions())

    def _handle_enter(self) -> None:
        from planner.scheduler import RECURRING_SOURCES
        right = self.query_one(RightPane)
        if right._mode == "content":
            task = self.query_one(TaskPanel)._selected_task()
            if task:
                # Re-read from the DB: the panel's cached row can be stale if a
                # background worker (resume_sessions, a recurring run) updated
                # screen_session/claude_session_id since the last refresh —
                # resuming on the stale id attaches the wrong conversation.
                from planner.db import get_task
                fresh = get_task(DB_PATH, task["id"])
                if fresh:
                    task = fresh
                # jira tasks are externally managed — no local session to start
                launchable = task.get("source") != "jira"
                if task.get("screen_session"):
                    live_session = self._get_session_for_task(task)
                    if not live_session:
                        # Dead session — resume or start fresh
                        if launchable:
                            self._prompt_start_session(task)
                    else:
                        from planner.backends import get_backend
                        backend = get_backend()
                        self._snapshot()
                        self._monitor.stop()
                        self.exit(result=backend.attach_cmd(live_session.full_name))
                elif launchable:
                    self._prompt_start_session(task)
        elif right._mode == "task":
            ep = right.query_one(TaskEditPane)
            if not ep.editing:
                ep.enter_edit()


class _DaemonThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
    """ThreadPoolExecutor whose worker threads are daemon threads.

    Prevents interpreter hang on exit when a background task (e.g. a
    long-running subprocess via run_in_executor) is still in flight after
    the Textual event loop has stopped.
    """
    def _adjust_thread_count(self):
        super()._adjust_thread_count()
        for t in self._threads:
            t.daemon = True


_LOCK_PATH = Path.home() / ".planner" / "planner.lock"
_lock_fh = None  # kept open for process lifetime; GC'ing it would release the flock


def _acquire_single_instance_lock() -> bool:
    """Exclusive-lock a pidfile so only one planner.app runs at a time.

    Without this, launching planner from a plain terminal (the /planner
    skill's non-screen/tmux path) starts a brand-new process every time with
    no check for an already-running instance. Two instances independently
    polling and resuming the same tasks.db + screen sessions race each
    other — duplicate `claude --resume <id>` sessions get spawned for tasks
    that already have a live session, which is what was piling up stale
    screen daemons and eventually exhausting fork/pty resources.
    """
    import fcntl
    global _lock_fh
    _LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    _lock_fh = open(_LOCK_PATH, "a+")
    try:
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _lock_fh.close()
        _lock_fh = None
        return False
    _lock_fh.seek(0)
    _lock_fh.truncate()
    _lock_fh.write(str(os.getpid()))
    _lock_fh.flush()
    return True


def main():
    import sys
    import logging
    from planner.config import LOG_PATH
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(LOG_PATH),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not _acquire_single_instance_lock():
        existing_pid = ""
        try:
            existing_pid = _LOCK_PATH.read_text().strip()
        except Exception:
            pass
        print(
            f"planner is already running (pid {existing_pid or '?'}) — "
            "attach to its session instead of starting a second instance.",
            file=sys.stderr,
        )
        sys.exit(1)
    result_file = sys.argv[1] if len(sys.argv) > 1 else None
    app = PlannerApp()
    # Use daemon threads in the default executor so pending background tasks
    # don't block interpreter shutdown after the Textual loop exits.
    _executor = _DaemonThreadPoolExecutor(max_workers=4, thread_name_prefix="planner")
    loop = asyncio.new_event_loop()
    loop.set_default_executor(_executor)
    asyncio.set_event_loop(loop)
    try:
        result = app.run()
    except KeyboardInterrupt:
        result = None
    if result and result_file:
        with open(result_file, "w") as f:
            f.write(result)
    elif result:
        print(result)


if __name__ == "__main__":
    main()
