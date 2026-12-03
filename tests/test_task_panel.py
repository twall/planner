from planner.widgets.task_panel import is_permanent


def test_builtin_is_permanent():
    assert is_permanent({"source": "builtin"})


def test_fixed_name_is_permanent():
    assert is_permanent({"source": "screen", "fixed_name": "claude-remote-control"})


def test_ordinary_task_not_permanent():
    assert not is_permanent({"source": "screen", "fixed_name": None})
