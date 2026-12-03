import time
from pathlib import Path
from textual.app import ComposeResult
from textual.message import Message
from textual.widgets import Static
from textual.widget import Widget
from planner.db import list_tasks, update_task, LOCKED_TITLE_SOURCES
from planner.config import DB_PATH
from planner.screen_monitor import SessionState

SPINNER_FRAMES = "⣾⣽⣻⢿⡿⣟⣯⣷"

HORIZON_CYCLE = ["today", "this_week"]


def is_permanent(t: dict) -> bool:
    return t["source"] == "builtin" or bool(t.get("fixed_name"))

SOURCE_TAG = {
    "jira": "JIRA",
    "freeform": "·",
    "slack": "SLACK",
    "git": "BB",
    "bitbucket": "BB",
    "sentry": "SENTRY",
}


class TaskPanel(Widget):
    can_focus = False

    class TaskAction(Message):
        def __init__(self, task_id: int, action: str):
            super().__init__()
            self.task_id = task_id
            self.action = action

    class TaskSelected(Message):
        def __init__(self, task: dict | None):
            super().__init__()
            self.task = task

    class DeleteRequested(Message):
        def __init__(self, task: dict):
            super().__init__()
            self.task = task

    DEFAULT_CSS = """
    TaskPanel {
        height: 1fr;
        overflow-y: auto;
    }
    """

    def __init__(self, db_path: Path = DB_PATH):
        super().__init__()
        self.border_title = "Horizon"
        self._db_path = db_path
        self._tasks: list[dict] = []
        self._selected_id: int | None = None
        self._desired_id: int | None = None  # sticky restore target; cleared on explicit user nav
        self._session_states: dict[str, SessionState] = {}
        self._show_done: bool = False

    def on_mount(self) -> None:
        # Redraw at ~4fps to animate spinners for ACTIVE sessions
        self.set_interval(0.25, self._maybe_spin)

    def _maybe_spin(self) -> None:
        if any(s.state == "ACTIVE" for s in self._session_states.values()):
            self._render_tasks()

    def update_sessions(self, sessions: list[SessionState]) -> None:
        self._session_states = {}
        for s in sessions:
            self._session_states[s.name] = s
            self._session_states[s.full_name] = s
        self._tasks = self._sort_tasks(self._tasks)
        self._render_tasks()

    def _cursor_idx(self) -> int:
        """Resolve selected ID to current list index; fall back to 0."""
        for i, t in enumerate(self._tasks):
            if t["id"] == self._selected_id:
                return i
        return 0

    def compose(self) -> ComposeResult:
        yield Static(id="task-list-content")

    def toggle_show_done(self) -> None:
        self._show_done = not self._show_done
        self.border_title = "Horizon  [dim](showing done)[/dim]" if self._show_done else "Horizon"
        self.refresh_tasks()

    def _status_rank(self, t: dict) -> int:
        """Sort key within a group: awaiting input, working, idle, no session, done."""
        sess = self._session_states.get(t.get("screen_session") or "")
        if sess:
            if sess.state in ("NEEDS INPUT", "NEEDS PERMISSION"):
                return 0
            if sess.state == "ACTIVE":
                return 1
            return 2  # IDLE, ATTACHED, etc.
        if t.get("status") == "done":
            return 4
        return 3  # no session, open

    def _sort_tasks(self, tasks: list[dict]) -> list[dict]:
        """Re-sort tasks: by horizon, then status rank within horizon, then priority."""
        return sorted(tasks, key=lambda t: (
            1 if is_permanent(t) else 0,
            {"today": 0, "this_week": 1}.get(t["horizon"], 2),
            self._status_rank(t),
            t["priority"],
        ))

    def refresh_tasks(self) -> None:
        prev_ids = [t["id"] for t in self._tasks]
        all_tasks = list_tasks(self._db_path)
        if self._show_done:
            # Show done disposable tasks alongside open ones
            filtered = [t for t in all_tasks
                        if t["status"] != "done" or t.get("disposable")]
        else:
            filtered = [t for t in all_tasks if t["status"] != "done"]
        self._tasks = self._sort_tasks(filtered)
        task_ids = {t["id"] for t in self._tasks}
        before = self._selected_id
        if not self._tasks:
            self._selected_id = None
        elif self._desired_id is not None and self._desired_id in task_ids:
            # Restore saved selection — task is now visible
            self._selected_id = self._desired_id
            self._desired_id = None
        elif self._selected_id not in task_ids:
            # Selected task gone (or never set) — move to neighbour by prior position
            old_idx = prev_ids.index(self._selected_id) if self._selected_id in prev_ids else 0
            clamped = min(old_idx, len(self._tasks) - 1)
            self._selected_id = self._tasks[clamped]["id"]
        # else: _selected_id still valid, keep it
        self._render_tasks()

    def select_by_id(self, task_id: int) -> None:
        self._desired_id = None  # explicit select clears restore target
        ids = {t["id"] for t in self._tasks}
        if task_id in ids:
            self._selected_id = task_id
            self._render_tasks()
            self._emit_selected()

    def _emit_selected(self) -> None:
        self.post_message(self.TaskSelected(self._selected_task()))

    def _render_tasks(self) -> None:
        from planner.widgets.session_panel import STATE_COLORS
        cursor_idx = self._cursor_idx()
        lines = []
        cursor_line = 0

        builtins = [t for t in self._tasks if is_permanent(t)]
        normal   = [t for t in self._tasks if not is_permanent(t)]

        current_horizon = None
        for i, t in enumerate(self._tasks):
            if is_permanent(t):
                continue
            if t["horizon"] != current_horizon:
                current_horizon = t["horizon"]
                heading = {"today": "TODAY", "this_week": "THIS WEEK"}.get(
                    current_horizon, current_horizon.upper()
                )
                lines.append(f"\n[bold]{heading}[/bold]")
            lines.append(self._render_row(t, i == cursor_idx))
            if i == cursor_idx:
                cursor_line = len(lines) - 1

        if builtins:
            lines.append("\n[bold]PERMANENT[/bold]")
            for i, t in enumerate(builtins, start=len(self._tasks) - len(builtins)):
                lines.append(self._render_row(t, i == cursor_idx))
                if i == cursor_idx:
                    cursor_line = len(lines) - 1

        content = "\n".join(lines) if lines else "[dim]No tasks.[/dim]"
        self.query_one("#task-list-content", Static).update(content)
        self._scroll_to_cursor(self._visual_row(lines, cursor_line))
        self._emit_selected()

    _SCROLL_MARGIN = 3

    def _scroll_to_cursor(self, cursor_row: int) -> None:
        """Scroll only when cursor enters the margin zone near top or bottom."""
        viewport_h = max(self.size.height, 1)
        current_y = self.scroll_y
        top_margin = current_y + self._SCROLL_MARGIN
        bottom_margin = current_y + viewport_h - self._SCROLL_MARGIN - 1
        if cursor_row < top_margin:
            self.scroll_to(y=cursor_row - self._SCROLL_MARGIN, animate=False)
        elif cursor_row > bottom_margin:
            self.scroll_to(y=cursor_row - viewport_h + self._SCROLL_MARGIN + 1, animate=False)

    def _visual_row(self, lines: list[str], target_idx: int) -> int:
        """Convert line-list index to visual row, accounting for text wrapping.

        Uses Rich's own word-wrap to count rows — a naive char-count division
        (len // width) undercounts whenever word-wrap breaks a line early,
        which desyncs scroll targeting from the actual rendered position.

        Wraps at the Static child's own width, not the panel's — the vertical
        scrollbar eats columns from the content region, so self.size.width is
        wider than what the Static actually wraps against.
        """
        from rich.text import Text
        width = max(self.query_one("#task-list-content", Static).size.width, 1)
        console = self.app.console
        row = 0
        for i, line in enumerate(lines):
            if i == target_idx:
                return row
            text = Text.from_markup(line)
            wrapped = console.render_lines(text, console.options.update(width=width))
            row += max(1, len(wrapped))
        return row

    def _render_row(self, t: dict, is_cursor: bool) -> str:
        from planner.widgets.session_panel import STATE_COLORS
        tag = SOURCE_TAG.get(t["source"], t["source"].upper())
        cursor = "▶ " if is_cursor else "  "
        jira = f"\\[{t['jira_key']}] " if t.get("jira_key") else f"\\[{tag}] "
        sess = self._session_states.get(t.get("screen_session") or "")
        idle_suffix = ""
        if sess:
            if sess.state == "ACTIVE":
                frame = SPINNER_FRAMES[int(time.time() * 4) % len(SPINNER_FRAMES)]
                badge = f"[green]{frame}[/green] "
            elif sess.state == "IDLE":
                # White bullet = finished within the last hour, awaiting review.
                # Fades to dim after that — stale, lower priority to re-check.
                color = "white" if sess.idle_seconds < 3600 else "dim"
                badge = f"[{color}]●[/{color}] "
                idle_suffix = "  [dim]done[/dim]"
            else:
                color = STATE_COLORS.get(sess.state, "white")
                badge = f"[{color}]●[/{color}] "
        else:
            # No session yet — not yet active, no dot.
            badge = "  "
        title = t["title"]
        if t.get("status") == "done":
            title = f"[dim strike]{title}[/dim strike]"
        return f"{cursor}{badge}{jira}{title}{idle_suffix}"

    def action_move_cursor_down(self) -> None:
        if not self._tasks:
            return
        self._desired_id = None
        idx = self._cursor_idx()
        self._selected_id = self._tasks[(idx + 1) % len(self._tasks)]["id"]
        self._render_tasks()

    def action_move_cursor_up(self) -> None:
        if not self._tasks:
            return
        self._desired_id = None
        idx = self._cursor_idx()
        self._selected_id = self._tasks[(idx - 1) % len(self._tasks)]["id"]
        self._render_tasks()

    def _selected_task(self) -> dict | None:
        idx = self._cursor_idx()
        return self._tasks[idx] if self._tasks else None

    LOCKED_SOURCES = LOCKED_TITLE_SOURCES

    def action_move_task_up(self) -> None:
        self._swap_with_neighbour(-1)

    def action_move_task_down(self) -> None:
        self._swap_with_neighbour(1)

    def _swap_with_neighbour(self, direction: int) -> None:
        if not self._tasks:
            return
        idx = self._cursor_idx()
        neighbour_idx = idx + direction
        if neighbour_idx < 0 or neighbour_idx >= len(self._tasks):
            return
        a = self._tasks[idx]
        b = self._tasks[neighbour_idx]
        # Swap priorities; if crossing horizon boundary, adopt neighbour's horizon
        a_pri, b_pri = a["priority"], b["priority"]
        a_horizon, b_horizon = a["horizon"], b["horizon"]
        kwargs_a: dict = {"priority": b_pri}
        kwargs_b: dict = {"priority": a_pri}
        if a_horizon != b_horizon:
            kwargs_a["horizon"] = b_horizon
            kwargs_b["horizon"] = a_horizon
        update_task(self._db_path, a["id"], **kwargs_a)
        update_task(self._db_path, b["id"], **kwargs_b)
        self.refresh_tasks()
        self.select_by_id(a["id"])

    def action_mark_done(self) -> None:
        t = self._selected_task()
        if not t:
            return
        if t.get("source") in self.LOCKED_SOURCES:
            self.notify(f"Built-in session '{t['title']}' cannot be deleted.", severity="warning")
            return
        # If a live session exists, ask the app to confirm before killing
        if t.get("screen_session"):
            self.post_message(self.DeleteRequested(t))
            return
        update_task(self._db_path, t["id"], status="done", screen_session=None,
                    claude_session_id=None)
        self.refresh_tasks()

    def do_delete(self, task: dict) -> None:
        from planner.session_manager import kill_session
        if task.get("screen_session"):
            kill_session(task["screen_session"], task.get("session_pid"))
        update_task(self._db_path, task["id"], status="done", screen_session=None,
                    claude_session_id=None)
        self.refresh_tasks()

    def action_move_horizon(self) -> None:
        t = self._selected_task()
        if t:
            idx = HORIZON_CYCLE.index(t["horizon"]) if t["horizon"] in HORIZON_CYCLE else 0
            new_horizon = HORIZON_CYCLE[(idx + 1) % len(HORIZON_CYCLE)]
            update_task(self._db_path, t["id"], horizon=new_horizon)
            self.refresh_tasks()
