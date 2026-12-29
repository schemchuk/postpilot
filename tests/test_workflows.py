import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
SCHEDULES = {
    "draft-weekly": "0 17 * * 3",
    "poll-engagement": "*/10 * * * *",
    "poll-telegram": "0 * * * *",
    "check-tokens": "0 7 * * *",
    "snapshot-traffic": "30 7 * * *",
    "publish-due": "0 9 * * 5",
    "render-video": "0 10 * * 5",
    "publish-projects": "*/15 * * * *",
}


def is_checkout_token(node, key):
    # actions/checkout takes its token only as an input, not from env.
    return (
        key == "with"
        and isinstance(node.get("uses"), str)
        and node["uses"].startswith("actions/checkout@")
        and isinstance(node[key], dict)
        and set(node[key]) & {"token"}
    )


def check_secret_placement(node, in_env=False):
    if isinstance(node, dict):
        for key, value in node.items():
            if is_checkout_token(node, key):
                for name, entry in value.items():
                    check_secret_placement(entry, in_env or name == "token")
                continue
            check_secret_placement(key, in_env)
            check_secret_placement(
                value, in_env or (key == "env" and isinstance(value, dict))
            )
    elif isinstance(node, list):
        for value in node:
            check_secret_placement(value, in_env)
    elif isinstance(node, str) and not in_env:
        assert not re.search(r"\bsecrets\s*(?:\.|\[)", node, re.IGNORECASE)


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")))
def test_workflow_common_safety(path):
    workflow = yaml.safe_load(path.read_text())
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "pull_request_target" not in triggers
    check_secret_placement(workflow)


@pytest.mark.parametrize("name,cron", SCHEDULES.items())
def test_scheduled_workflow(name, cron):
    workflow = yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    dispatch = (
        {
            "inputs": {
                "retry": {
                    "description": (
                        "Retry one FAILED render (once per item)"
                        if name == "render-video"
                        else "Include FAILED publications when selecting one render"
                    ),
                    "type": "boolean",
                    "default": False,
                }
            }
        }
        if name in {"render-video", "publish-projects"}
        else None
    )
    assert triggers == {"schedule": [{"cron": cron}], "workflow_dispatch": dispatch}
    # T38: only poll-telegram may start another workflow (a Retry starts publish-projects)
    expected = {"contents": "read"}
    if name == "poll-telegram":
        expected["actions"] = "write"
    assert workflow["permissions"] == expected
    assert workflow["concurrency"] == {"group": name, "cancel-in-progress": False}
    for job in workflow["jobs"].values():
        assert "permissions" not in job
        assert job["timeout-minutes"] > 0
        if name == "poll-engagement":
            assert job["timeout-minutes"] == 5
        if name == "poll-telegram":
            assert job["timeout-minutes"] == 10
        assert {"uses": "actions/checkout@v4"} in job["steps"]
        assert {
            "uses": "actions/setup-python@v5",
            "with": {"python-version": "3.12"},
        } in job["steps"]
        assert any(
            step.get("run") == "python -m pip install ." for step in job["steps"]
        )
        command_name = "publish-reels" if name == "publish-projects" else name
        expected_run = f"postpilot {command_name}"
        if dispatch is not None:
            expected_run += " ${{ inputs.retry && '--retry' || '' }}"
        command = next(step for step in job["steps"] if step.get("run") == expected_run)
        expected = {
            "DATABASE_URL",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "TOKEN_ENCRYPTION_KEY",
        }
        linkedin_credentials = {
            "LINKEDIN_CLIENT_ID",
            "LINKEDIN_CLIENT_SECRET",
            "LINKEDIN_REDIRECT_URI",
            "LINKEDIN_SCOPES",
        }
        channel_credentials = linkedin_credentials | {
            "THREADS_APP_ID",
            "THREADS_APP_SECRET",
        }
        if name == "snapshot-traffic":
            expected.update({"SHORTIO_API_KEY", "SHORTIO_DOMAIN", "GITHUB_TOKEN"})
        elif name == "draft-weekly":
            assert job["timeout-minutes"] == 15
            expected.update(
                {
                    "ANTHROPIC_API_KEY",
                    "SHORTIO_API_KEY",
                    "SHORTIO_DOMAIN",
                    "GITHUB_TOKEN",
                    "GITHUB_OWNER",
                }
            )
        elif name == "publish-projects":
            assert job["timeout-minutes"] == 15
            expected.update(
                linkedin_credentials
                | {
                    "FACEBOOK_PAGE_ID",
                    "INSTAGRAM_BUSINESS_ACCOUNT_ID",
                    "YOUTUBE_CLIENT_ID",
                    "YOUTUBE_CLIENT_SECRET",
                }
            )
        elif name == "render-video":
            assert job["timeout-minutes"] == 25
            assert any(
                "apt-get install -y ffmpeg fonts-dejavu-core" in step.get("run", "")
                for step in job["steps"][: job["steps"].index(command)]
            )
            expected.update(
                {
                    "HEYGEN_API_KEY",
                    "HEYGEN_AVATAR_ID",
                    "HEYGEN_VOICE_ID",
                    "VIDEO_MONTHLY_CAP",
                    "ANTHROPIC_API_KEY",
                }
            )
        elif name == "poll-engagement":
            expected.update(
                {
                    "ANTHROPIC_API_KEY",
                    "IMAP_USER",
                    "IMAP_PASSWORD",
                    "GITHUB_TOKEN",
                    "GITHUB_OWNER",
                }
            )
        else:
            expected.update(channel_credentials)
        if name == "publish-projects":
            expected.update({"TIKTOK_MODE", "GITHUB_TOKEN"})
        if name == "poll-telegram":
            expected.add("TIKTOK_MODE")
        if name in {"check-tokens", "publish-projects"}:
            expected.update({"BUFFER_API_KEY", "BUFFER_TIKTOK_CHANNELS"})
        if name in {"check-tokens", "poll-telegram", "publish-projects"}:
            expected.update(
                {
                    "TIKTOK_ENV",
                    "TIKTOK_CLIENT_KEY",
                    "TIKTOK_CLIENT_SECRET",
                    "TIKTOK_SANDBOX_CLIENT_KEY",
                    "TIKTOK_SANDBOX_CLIENT_SECRET",
                }
            )
        if name == "check-tokens":
            expected.update(
                {
                    "FACEBOOK_PAGE_ID",
                    "INSTAGRAM_BUSINESS_ACCOUNT_ID",
                    "YOUTUBE_CLIENT_ID",
                    "YOUTUBE_CLIENT_SECRET",
                }
            )
        if name == "poll-telegram":
            expected.update({"ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GITHUB_OWNER"})
            expected.update({"SHORTIO_API_KEY", "SHORTIO_DOMAIN"})
        assert set(command["env"]) == expected
        for variable, value in command["env"].items():
            if name in {
                "draft-weekly",
                "poll-engagement",
                "poll-telegram",
                "publish-projects",
            } and variable in {
                "GITHUB_TOKEN",
                "GITHUB_OWNER",
            }:
                assert (
                    value
                    == {
                        "GITHUB_TOKEN": "${{ github.token }}",
                        "GITHUB_OWNER": "schemchuk",
                    }[variable]
                )
                continue
            if variable == "TIKTOK_ENV":
                assert value == "${{ secrets.TIKTOK_ENV || 'sandbox' }}"
                continue
            if variable == "TIKTOK_MODE":
                assert value == "${{ secrets.TIKTOK_MODE || 'draft' }}"
                continue
            secret = "GH_TRAFFIC_TOKEN" if variable == "GITHUB_TOKEN" else variable
            assert value == "${{ secrets." + secret + " }}"


def test_project_intake_dispatch():
    workflow = yaml.safe_load((WORKFLOWS / "project-intake.yml").read_text())
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"project"}
    assert inputs["project"]["type"] == "string" and inputs["project"]["required"]
    assert workflow["permissions"] == {"contents": "read"}
    publish = yaml.safe_load((WORKFLOWS / "publish-projects.yml").read_text())
    assert publish["name"] == "publish-projects"
    assert (
        workflow["concurrency"]
        == publish["concurrency"]
        == {
            "group": "publish-projects",
            "cancel-in-progress": False,
        }
    )
    commands = [step for step in workflow["jobs"]["run"]["steps"] if "run" in step]
    assert [step["run"] for step in commands] == [
        "sudo apt-get update && sudo apt-get install -y ffmpeg",
        "python -m pip install .",
        "postpilot project-intake",
    ]
    assert commands[-1]["env"] == {
        "PROJECT_KEY": "${{ inputs.project }}",
        "GITHUB_TOKEN": "${{ github.token }}",
        **{
            name: "${{ secrets." + name + " }}"
            for name in ["DATABASE_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
        },
    }


def test_projects_guard():
    workflow = yaml.safe_load((WORKFLOWS / "projects-guard.yml").read_text())
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert triggers == {
        "pull_request": {
            "types": ["opened", "synchronize", "reopened", "labeled", "unlabeled"]
        }
    }
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert "permissions" not in job
        assert all("${{" not in step.get("run", "") for step in job["steps"])

    steps = workflow["jobs"]["check"]["steps"]
    assert {"uses": "actions/checkout@v4", "with": {"fetch-depth": 0}} in steps
    assert {
        "uses": "actions/setup-python@v5",
        "with": {"python-version": "3.12"},
    } in steps
    assert {"run": "python -m pip install ."} in steps
    command = next(
        step for step in steps if "check_projects_widening.py" in step.get("run", "")
    )
    assert command["env"] == {
        "BASE_REF": "${{ github.base_ref }}",
        "HAS_OK": "${{ contains(github.event.pull_request.labels.*.name, 'projects-ok') }}",
    }
    assert "$BASE_REF" in command["run"]
    assert "$HAS_OK" in command["run"]
    assert "Volodymyr must review" in command["run"]
    assert "projects-ok" in command["run"]


def test_secret_only_in_checkout_token():
    check_secret_placement(
        {"uses": "actions/checkout@v4", "with": {"token": "${{ secrets.X }}"}}
    )
    for step in (
        {"uses": "actions/checkout@v4", "with": {"path": "${{ secrets.X }}"}},
        {"uses": "other/action@v1", "with": {"token": "${{ secrets.X }}"}},
        {"run": "echo ${{ secrets.X }}"},
    ):
        with pytest.raises(AssertionError):
            check_secret_placement(step)
