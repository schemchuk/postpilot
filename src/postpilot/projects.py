import os
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from postpilot.channels.paused import is_paused
from postpilot.core.networks import ACCOUNT_NETWORKS, network_of
from postpilot.video.publications import LINKEDIN_VIDEO_CHANNELS

FACTORY_PROJECT = "beekeeper"
DEFAULT_PROJECTS_FILE = Path(__file__).resolve().parents[2] / "config/projects.toml"
POST_CHANNELS = frozenset({"linkedin-de", "threads"})
CHANNEL_NAMES = {
    "linkedin-de": tuple(
        name for name, lang in LINKEDIN_VIDEO_CHANNELS.items() if lang == "de"
    ),
    "threads": ("threads",),
    "instagram": ("instagram-reels",),
    "facebook": ("facebook-reels",),
    "youtube": ("youtube",),
    "tiktok": ("tiktok",),
}


ACCOUNT_KEY = re.compile(r"(youtube|tiktok)-[a-z0-9][a-z0-9-]{0,29}")
HANDLE = re.compile(r"@[A-Za-z0-9._]{1,30}")
DATE_PLACEHOLDER = "{date}"


class ProjectsConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Account:
    """One account of a network; its name is the channel and token provider (ADR 027)."""

    name: str
    network: str
    handle: str | None = None
    default_title: str | None = None
    category: int | None = None
    ai_label: str | None = None
    # "ua": the channel publishes a reel's Ukrainian files (video_ua.mp4, post_ua.txt,
    # cover_ua.png), as Facebook and Instagram do (ADR 028 amendment 2026-12-12).
    # "en": it publishes video.mp4 and cover.png with post_en.txt and title_en.txt, under
    # its own English AI label (ADR 028 amendment 2026-12-18, T43).
    lang: str | None = None


# Volodymyr's own accounts keep today's names and values (ADR 026, ADR 027 decision 2).
IMPLICIT_ACCOUNTS = (
    Account("youtube", "youtube", None, "Volodymyr Shemchuk · {date}", 28),
    Account("tiktok", "tiktok"),
)


@dataclass(frozen=True)
class Project:
    key: str
    repo: str
    kinds: tuple[str, ...]
    channels: tuple[str, ...]
    approval: str = "tap"
    max_per_day: int = 1
    enabled: bool = True


class Projects:
    def __init__(
        self, projects: tuple[Project, ...] = (), accounts: tuple[Account, ...] = ()
    ) -> None:
        self._projects = {project.key: project for project in projects}
        self._repos = {project.repo.lower(): project for project in projects}
        self._accounts = {
            account.name: account for account in (*IMPLICIT_ACCOUNTS, *accounts)
        }

    def account(self, name: str) -> Account | None:
        return self._accounts.get(name)

    def ua_channels(self) -> frozenset[str]:
        """Channels that publish a reel's Ukrainian files: Facebook, Instagram (ADR 028)
        and every account with ``lang = "ua"``."""
        return frozenset(
            {"facebook", "instagram"}
            | {account.name for account in self.accounts() if account.lang == "ua"}
        )

    def en_channels(self) -> frozenset[str]:
        """Accounts with ``lang = "en"``: they publish a reel's English caption (T43)."""
        return frozenset(
            account.name for account in self.accounts() if account.lang == "en"
        )

    def accounts(self, network: str | None = None) -> tuple[Account, ...]:
        """Implicit and declared accounts, optionally of one network."""
        return tuple(
            account
            for account in self._accounts.values()
            if network is None or account.network == network
        )

    def extra_accounts(self) -> tuple[Account, ...]:
        implicit = {account.name for account in IMPLICIT_ACCOUNTS}
        return tuple(
            account
            for account in self._accounts.values()
            if account.name not in implicit
        )

    def channel_names(self, logical: str) -> tuple[str, ...]:
        """Internal channel names of a project channel."""
        if logical in CHANNEL_NAMES:
            return CHANNEL_NAMES[logical]
        return (logical,) if logical in self._accounts else ()

    def get(self, key: str) -> Project | None:
        return self._projects.get(key)

    def by_repo(self, repo: str) -> Project | None:
        return self._repos.get(repo.lower())

    def __iter__(self) -> Iterator[Project]:
        return iter(self._projects.values())

    @classmethod
    def load(cls, path: Path | None = None) -> "Projects":
        if path is None:
            override = os.environ.get("PROJECTS_FILE")
            if override:
                path = Path(override)
            elif DEFAULT_PROJECTS_FILE.is_file():
                path = DEFAULT_PROJECTS_FILE
            else:
                # A non-editable installation runs the workflow from the checkout root.
                path = Path.cwd() / "config/projects.toml"
        try:
            with path.open("rb") as file:
                config = tomllib.load(file)
        except (OSError, ValueError) as error:
            raise ProjectsConfigError(f"{path}: {error}") from error
        for section in config.keys() - {"projects", "accounts"}:
            raise ProjectsConfigError(f"{section}: unknown section")
        account_entries = config.get("accounts", {})
        if not isinstance(account_entries, dict):
            raise ProjectsConfigError("accounts must be a table")
        accounts: list[Account] = []
        handles: set[tuple[str, str]] = set()
        for key, fields in account_entries.items():
            account = _parse_account(key, fields)
            handle = (account.network, (account.handle or "").lower())
            # A channel not opened yet has no handle (T43); its token import refuses.
            if account.handle is not None and handle in handles:
                raise ProjectsConfigError(f"accounts.{key}.handle: duplicate handle")
            handles.add(handle)
            accounts.append(account)
        entries = config.get("projects", {})
        if not isinstance(entries, dict):
            raise ProjectsConfigError("projects must be a table")
        account_channels = frozenset(
            account.name for account in accounts if not is_paused(account.name)
        )
        projects: list[Project] = []
        repos: set[str] = set()
        for key, fields in entries.items():
            project = _parse_project(key, fields, account_channels)
            repo = project.repo.lower()
            if repo in repos:
                raise ProjectsConfigError(f"projects.{key}.repo: duplicate repository")
            repos.add(repo)
            projects.append(project)
        return cls(tuple(projects), tuple(accounts))


def widenings(base: Projects, head: Projects) -> list[str]:
    """Describe policy widenings: accounts by name, then projects by key and field."""
    changes: list[str] = []
    for account in sorted(head.extra_accounts(), key=lambda entry: entry.name):
        previous_account = base.account(account.name)
        prefix = f"accounts.{account.name}"
        if previous_account is None:
            changes.append(f"{prefix}: new account")
            continue
        for field in ("network", "handle", "lang"):
            old, new = getattr(previous_account, field), getattr(account, field)
            if (old or "").lower() != (new or "").lower():
                changes.append(f"{prefix}.{field}: {old} -> {new}")
    for project in sorted(head, key=lambda entry: entry.key):
        previous = base.get(project.key)
        prefix = f"projects.{project.key}"
        if previous is None:
            if project.approval == "auto":
                changes.append(f"{prefix}.approval: new auto project")
            continue

        if previous.approval == "tap" and project.approval == "auto":
            changes.append(f"{prefix}.approval: tap -> auto")
        channels = sorted(set(project.channels) - set(previous.channels))
        if channels:
            changes.append(f"{prefix}.channels: added {', '.join(channels)}")
        if not previous.enabled and project.enabled and project.approval == "auto":
            changes.append(f"{prefix}.enabled: false -> true")
        kinds = sorted(set(project.kinds) - set(previous.kinds))
        if kinds:
            changes.append(f"{prefix}.kinds: added {', '.join(kinds)}")
        if project.max_per_day > previous.max_per_day:
            changes.append(
                f"{prefix}.max_per_day: {previous.max_per_day} -> {project.max_per_day}"
            )
        if project.repo.lower() != previous.repo.lower():
            changes.append(f"{prefix}.repo: {previous.repo} -> {project.repo}")
    return changes


def _parse_account(key: str, fields: object) -> Account:
    def error(field: str, message: str) -> ProjectsConfigError:
        return ProjectsConfigError(f"accounts.{key}.{field}: {message}")

    if not ACCOUNT_KEY.fullmatch(key):
        raise error("key", "expected <network>-<account>, network youtube or tiktok")
    if not isinstance(fields, dict):
        raise error("entry", "expected a table")
    network = fields.get("network")
    if network not in ACCOUNT_NETWORKS:
        raise error("network", f"expected one of {list(ACCOUNT_NETWORKS)}")
    if network != network_of(key):
        raise error("network", f"key must start with {network}-")
    allowed = {"network", "handle", "ai_label", "lang"}
    if network == "youtube":
        allowed |= {"default_title", "category"}
    for field in sorted(fields.keys() - allowed):
        raise error(field, "unknown field")
    handle = fields.get("handle")
    if handle is not None and (
        not isinstance(handle, str) or not HANDLE.fullmatch(handle)
    ):
        raise error("handle", "expected @ and up to 30 letters, digits, dots or _")

    def text(field: str, limit: int) -> str | None:
        value = fields.get(field)
        if value is None:
            return None
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.replace(DATE_PLACEHOLDER, "00.00.0000")) > limit
            or any(char in value for char in "<>\r\n")
        ):
            raise error(
                field, f"expected one line of at most {limit} characters without < >"
            )
        return value

    default_title = text("default_title", 100)
    if default_title is not None and DATE_PLACEHOLDER not in default_title:
        raise error("default_title", f"expected {DATE_PLACEHOLDER} in the title")
    category = fields.get("category")
    if category is not None and (type(category) is not int or not 1 <= category <= 44):
        raise error("category", "expected a YouTube category id from 1 to 44")
    lang = fields.get("lang")
    if lang is not None and lang not in ("ua", "en"):
        raise error("lang", 'expected "ua", "en" or no lang')
    ai_label = text("ai_label", 100)
    if lang == "en" and ai_label is None:
        # T43: an English account puts its own English AI label under post_en.txt.
        raise error("ai_label", 'expected an English AI label with lang = "en"')
    return Account(key, network, handle, default_title, category, ai_label, lang)


def _parse_project(
    key: str, fields: object, account_channels: frozenset[str] = frozenset()
) -> Project:
    def error(field: str, message: str) -> ProjectsConfigError:
        return ProjectsConfigError(f"projects.{key}.{field}: {message}")

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", key):
        raise error("key", "expected a lowercase slug of at most 40 characters")
    if not isinstance(fields, dict):
        raise error("entry", "expected a table")

    def choices(field: str, allowed: set[str]) -> tuple[str, ...]:
        value = fields.get(field)
        if (
            not isinstance(value, list)
            or not value
            or any(
                not isinstance(entry, str) or entry not in allowed for entry in value
            )
        ):
            raise error(field, f"expected a non-empty list from {sorted(allowed)}")
        if len(value) != len(set(value)):
            raise error(field, "duplicate values")
        return tuple(value)

    for field in fields.keys() - {
        "repo",
        "kinds",
        "channels",
        "approval",
        "max_per_day",
        "enabled",
    }:
        raise error(field, "unknown field")
    repo = fields.get("repo")
    if (
        not isinstance(repo, str)
        or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}", repo
        )
        or repo.partition("/")[2] in {".", ".."}
    ):
        raise error("repo", "expected a GitHub owner/name")
    kinds = choices(
        "kinds", {"reel", "post", "edit", "reply"}
    )  # edit: ADR 029, reply: ADR 030
    channels = choices(
        "channels",
        {
            logical
            for logical, names in CHANNEL_NAMES.items()
            if names and not any(map(is_paused, names))
        }
        | account_channels,
    )
    approval = fields.get("approval", "tap")
    if approval not in ("auto", "tap"):
        raise error("approval", "expected auto or tap")
    max_per_day = fields.get("max_per_day", 1)
    if type(max_per_day) is not int or max_per_day < 1:
        raise error("max_per_day", "expected an integer >= 1")
    enabled = fields.get("enabled", True)
    if not isinstance(enabled, bool):
        raise error("enabled", "expected a boolean")
    return Project(key, repo, kinds, channels, approval, max_per_day, enabled)
