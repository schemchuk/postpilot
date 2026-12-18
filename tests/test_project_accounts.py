from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from postpilot.core.models import Item
from postpilot.core.publisher import Publisher
from postpilot.core.states import ItemState
from postpilot.projects import (
    IMPLICIT_ACCOUNTS,
    Account,
    Projects,
    ProjectsConfigError,
    network_of,
    widenings,
)
from postpilot.store.project_items import ProjectItem

ROOT = Path(__file__).resolve().parents[1]
YOUTUBE = """\
[accounts.youtube-plitkivtsi]
network = "youtube"
handle = "@plitkivtsi"
default_title = "Плітківці · {date}"
category = 23
ai_label = "Відео створено ШІ / AI-generated video"
"""
TIKTOK = """\
[accounts.tiktok-plitkivtsi]
network = "tiktok"
handle = "@plitkivtsi"
"""
PROJECT = """\
[projects.hivewood]
repo = "owner/hivewood"
kinds = ["reel"]
channels = ["youtube-plitkivtsi", "tiktok-plitkivtsi"]
"""


def load(tmp_path, text):
    path = tmp_path / "projects.toml"
    path.write_text(text)
    return Projects.load(path)


def test_accounts_and_project_channels(tmp_path):
    projects = load(tmp_path, YOUTUBE + TIKTOK + PROJECT)
    assert projects.account("youtube-plitkivtsi") == Account(
        "youtube-plitkivtsi",
        "youtube",
        "@plitkivtsi",
        "Плітківці · {date}",
        23,
        "Відео створено ШІ / AI-generated video",
    )
    assert projects.account("tiktok-plitkivtsi") == Account(
        "tiktok-plitkivtsi", "tiktok", "@plitkivtsi"
    )
    assert projects.get("hivewood").channels == (
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
    )
    assert projects.channel_names("youtube-plitkivtsi") == ("youtube-plitkivtsi",)
    assert projects.channel_names("instagram") == ("instagram-reels",)
    assert projects.channel_names("unknown") == ()
    assert [a.name for a in projects.accounts("youtube")] == [
        "youtube",
        "youtube-plitkivtsi",
    ]
    assert [a.name for a in projects.extra_accounts()] == [
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
    ]


def test_implicit_accounts_keep_todays_values():
    projects = Projects()
    assert projects.accounts() == IMPLICIT_ACCOUNTS
    youtube = projects.account("youtube")
    assert youtube.default_title == "Volodymyr Shemchuk · {date}"
    assert youtube.category == 28
    assert youtube.ai_label is None
    assert projects.account("tiktok") == Account("tiktok", "tiktok")
    assert projects.extra_accounts() == ()


def test_repo_config_loads():
    projects = Projects.load(ROOT / "config/projects.toml")
    assert [a.name for a in projects.extra_accounts()] == [
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
        "youtube-hearsay",
        "tiktok-hearsay",
    ]
    # T43: history-en, tapped, one a day, only its English accounts; the channel has no
    # handle until it is opened.
    history = projects.get("history-en")
    assert history.repo == "schemchuk/hearsay-and-stone" and history.kinds == ("reel",)
    assert (history.approval, history.max_per_day) == ("tap", 1)
    assert set(history.channels) == projects.en_channels()
    assert projects.account("youtube-hearsay").handle == "@HearsayStone"
    assert all(
        projects.account(name).ai_label == "AI-generated video"
        for name in projects.en_channels()
    )
    assert projects.get("hivewood").channels == (
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
        "instagram",
        "facebook",
    )
    assert projects.get("beekeeper").channels == (
        "linkedin-de",
        "threads",
        "instagram",
        "facebook",
        "youtube",
        "tiktok",
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
    )
    assert projects.ua_channels() == {
        "facebook",
        "instagram",
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
    }


@pytest.mark.parametrize(
    ("channel", "network"),
    [
        ("youtube", "youtube"),
        ("youtube-plitkivtsi", "youtube"),
        ("tiktok-a", "tiktok"),
        ("tiktok", "tiktok"),
        ("linkedin-de", "linkedin-de"),
        ("instagram-reels", "instagram-reels"),
        ("threads", "threads"),
    ],
)
def test_network_of(channel, network):
    assert network_of(channel) == network


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (
            YOUTUBE.replace("youtube-plitkivtsi]", "youtube]"),
            r"accounts\.youtube\.key:",
        ),
        (YOUTUBE.replace("youtube-plitkivtsi]", "youtube-Bad]"), r"\.key:"),
        (YOUTUBE.replace("youtube-plitkivtsi]", "insta-x]"), r"\.key:"),
        (
            YOUTUBE.replace('network = "youtube"', 'network = "tiktok"'),
            r"\.network: key",
        ),
        (YOUTUBE.replace('network = "youtube"', 'network = "vimeo"'), r"\.network:"),
        (YOUTUBE.replace('"@plitkivtsi"', '"plitkivtsi"'), r"\.handle:"),
        (YOUTUBE.replace("category = 23", "category = 0"), r"\.category:"),
        (YOUTUBE.replace("category = 23", 'category = "23"'), r"\.category:"),
        (YOUTUBE.replace("category = 23", "category = true"), r"\.category:"),
        (YOUTUBE.replace(" · {date}", ""), r"\.default_title: expected \{date\}"),
        (YOUTUBE.replace("Плітківці", "<b>"), r"\.default_title:"),
        (YOUTUBE.replace("Плітківці", "x" * 90), r"\.default_title:"),
        (
            YOUTUBE.replace('"Відео створено ШІ / AI-generated video"', '"  "'),
            r"\.ai_label:",
        ),
        (
            YOUTUBE.replace('"Відео створено ШІ / AI-generated video"', '"a\\nb"'),
            r"\.ai_label:",
        ),
        (YOUTUBE + "extra = 1\n", r"\.extra: unknown"),
        (TIKTOK + "category = 23\n", r"\.category: unknown"),
        (TIKTOK + 'default_title = "x {date}"\n', r"\.default_title: unknown"),
        (
            YOUTUBE + YOUTUBE.replace("youtube-plitkivtsi", "youtube-two"),
            r"youtube-two\.handle: duplicate",
        ),
        ("accounts = 1\n", "accounts must be a table"),
        ("[account.x]\n", "account: unknown section"),
        (YOUTUBE + PROJECT, r"projects\.hivewood\.channels:"),
    ],
)
def test_invalid_accounts(tmp_path, text, match):
    with pytest.raises(ProjectsConfigError, match=match):
        load(tmp_path, text)


def test_same_handle_on_two_networks_is_allowed(tmp_path):
    projects = load(tmp_path, YOUTUBE + TIKTOK)
    assert len(projects.extra_accounts()) == 2


def test_paused_account_channel_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "postpilot.projects.is_paused", lambda name: name == "tiktok-plitkivtsi"
    )
    with pytest.raises(ProjectsConfigError, match=r"projects\.hivewood\.channels:"):
        load(tmp_path, YOUTUBE + TIKTOK + PROJECT)


ACCOUNT = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi")


@pytest.mark.parametrize(
    ("base", "head", "changes"),
    [
        ((), (ACCOUNT,), ["accounts.youtube-plitkivtsi: new account"]),
        (
            (ACCOUNT,),
            (Account(ACCOUNT.name, "youtube", "@other"),),
            ["accounts.youtube-plitkivtsi.handle: @plitkivtsi -> @other"],
        ),
        ((ACCOUNT,), (Account(ACCOUNT.name, "youtube", "@PLITKIVTSI"),), []),
        (
            (ACCOUNT,),
            (Account(ACCOUNT.name, "youtube", "@plitkivtsi", "x {date}", 1, "AI"),),
            [],
        ),
        ((ACCOUNT,), (), []),
        ((ACCOUNT,), (ACCOUNT,), []),
    ],
)
def test_account_widenings(base, head, changes):
    assert widenings(Projects((), base), Projects((), head)) == changes


def test_project_account_channels_publish(tmp_path):
    # Accounts beside the implicit ones (ADR 027) are not in CHANNEL_NAMES.
    now = datetime(2026, 12, 1, 17, tzinfo=UTC)
    projects = load(tmp_path, YOUTUBE + TIKTOK + PROJECT + 'approval = "auto"\n')
    project = projects.get("hivewood")
    assert project is not None
    reel = ProjectItem(
        "clip", now, False, "text", "thread", {}, 10, project=project.key
    )
    item = Item(uuid4(), "project", ItemState.APPROVED, now, now, None, now)
    repo = Mock(
        get_item=Mock(return_value=item),
        transition=Mock(return_value=replace(item, state=ItemState.PUBLISHING)),
        get_variants=Mock(return_value=[]),
        list_publications=Mock(return_value=[]),
        finish_publishing=Mock(return_value=False),
    )
    channels = []
    for name in ("youtube-plitkivtsi", "tiktok-plitkivtsi", "youtube", "threads"):
        channel = Mock()
        channel.name = name
        channels.append(channel)
    publisher = Publisher(
        repo,
        [],
        projects=projects,
        project_channels=channels,
        project_item=lambda _: reel,
        project_published_today=Mock(return_value=0),
        now=lambda: now,
    )
    publisher._send = Mock(return_value="remote")
    assert set(publisher.publish_item(item.id).channels) == {
        "youtube-plitkivtsi",
        "tiktok-plitkivtsi",
    }


def test_lang_en_account_needs_an_english_ai_label(tmp_path):
    text = (
        TIKTOK.replace("tiktok-plitkivtsi", "tiktok-en").replace(
            '"@plitkivtsi"', '"@en"'
        )
        + 'lang = "en"\n'
    )
    with pytest.raises(ProjectsConfigError, match=r"\.ai_label: expected an English"):
        load(tmp_path, text)
    projects = load(tmp_path, text + 'ai_label = "AI-generated video"\n')
    assert projects.en_channels() == {"tiktok-en"}
    assert projects.ua_channels() == {"facebook", "instagram"}


def test_accounts_without_a_handle_do_not_clash(tmp_path):
    # T43: a channel not opened yet has no handle; two such accounts are allowed.
    no_handle = YOUTUBE.replace('handle = "@plitkivtsi"\n', "")
    projects = load(
        tmp_path, no_handle + no_handle.replace("youtube-plitkivtsi", "youtube-two")
    )
    assert projects.account("youtube-two").handle is None
