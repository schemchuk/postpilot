import pytest

# Tests run against a fixed projects file, not the live config/projects.toml, so adding a
# project or account there does not change what the tests see.
BEEKEEPER_ONLY = """\
[projects.beekeeper]
repo = "schemchuk/beekeeper-ai-integrator"
kinds = ["reel"]
channels = ["linkedin-de", "threads", "instagram", "facebook", "youtube", "tiktok"]
approval = "auto"
max_per_day = 2
enabled = true
"""


@pytest.fixture(autouse=True)
def _fixed_projects_file(tmp_path_factory, monkeypatch):
    path = tmp_path_factory.getbasetemp() / "projects.toml"
    if not path.exists():
        path.write_text(BEEKEEPER_ONLY)
    monkeypatch.setenv("PROJECTS_FILE", str(path))


@pytest.fixture(autouse=True)
def _no_edit_apply(monkeypatch):
    """publish_reels tests mock the database for reels; edits (ADR 029) are tested on their own.

    A test that checks the wiring patches tasks.apply_due_edits itself.
    """
    from postpilot.jobs import tasks

    monkeypatch.setattr(tasks, "apply_due_edits", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def _no_reply_posting(monkeypatch):
    """publish_reels tests mock the database for reels; replies (ADR 030) are tested on their own.

    A test that checks the wiring patches tasks.post_due_replies itself.
    """
    from postpilot.jobs import tasks

    monkeypatch.setattr(tasks, "post_due_replies", lambda *args, **kwargs: None)
