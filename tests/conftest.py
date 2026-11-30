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
