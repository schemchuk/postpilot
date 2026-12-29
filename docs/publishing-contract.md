# Publish through postpilot

Give postpilot a public GitHub release in your project's own repository. Postpilot
reads the release, applies the project's approval policy and publishes to Volodymyr's
accounts. Ask Volodymyr before the project's first release. Never handle social tokens.

## Register your project

Open a PR in postpilot to add an entry to `config/projects.toml`. Give Volodymyr
the public repository's `owner/name`, proposed project key, kinds, channels,
approval mode and daily limit. Get his OK before your first release. Adding an
`auto` project or widening an existing project's kinds, channels or daily limit
requires his explicit OK on the PR.

```toml
[projects.example]
repo = "owner/public-repo"
kinds = ["reel", "post"]
channels = ["linkedin-de", "threads"]
approval = "tap"
max_per_day = 1
enabled = true
```

The key must match `[a-z0-9][a-z0-9-]{0,39}` in full. Use a unique repository
(repository names are compared case-insensitively). Both lists must be non-empty
and contain distinct values. Use the kinds and channel names below. The last three
settings default to `tap`, `1` and `true`, respectively. A disabled project
stops intake and holds pending publication.

## Tag and manifest

Use a regular published release (neither draft nor prerelease). Tag it
`<kind>/<id>`, with kind `reel` or `post` as allowed by your project entry
(kind `edit` changes a published video, see "Edit a published YouTube video";
kind `reply` answers a comment, see "Reply to a YouTube comment").
The ID must be 1–80 characters and match `[a-z0-9]+(?:-[a-z0-9]+)*` in full.
Use lowercase ASCII letters and digits in groups separated by single hyphens.
IDs are unique per project across both kinds.

Attach `manifest.json` as a UTF-8 JSON object of at most 16,000 bytes. Use
exactly the keys below. Duplicate keys and unknown keys are rejected.

| Field | Required | Type and rules |
| --- | --- | --- |
| `v` | Yes | Integer `2`. |
| `kind` | Yes | String `"reel"` or `"post"`. Must match the tag prefix and be allowed for the project. |
| `id` | Yes | String. Must match the tag suffix and follow the ID rules above. |
| `release_at` | Yes | ISO 8601 datetime string with uppercase `T` and an explicit UTC offset. Use `Z` or an offset like `+01:00`. The parser also accepts signed hour-only and compact offsets. |
| `ai` | Yes | JSON boolean `true` or `false`. Set it to `true` for AI-generated media. |
| `channels` | No | Non-empty array of distinct channel name strings. Each must be allowed by the project and supported for the kind. If omitted, all project channels supported for the kind are selected. A project whose allowlist holds accounts may name them (see the channel table below). |
| `format` | No | Reel only. `"short"` (the default) or `"long"`: a YouTube video, not a Short. See "Long videos on YouTube" below. |

Required fields have no defaults. At intake, `release_at` may be up to 6 hours
in the past or 60 days ahead, inclusive. The window is measured against the
intake run's clock. Telegram shows the scheduled time in Berlin time.

| Kind | Channel names |
| --- | --- |
| `reel` | `linkedin-de`, `threads`, `instagram`, `facebook`, `youtube`, `tiktok` |
| `post` | `linkedin-de`, `threads` |

A project whose allowlist holds accounts (ADR 027), such as `youtube-hearsay`,
may name an account key of its allowlist in a reel's `channels`: the reel goes
to that account only. A logical name the allowlist does not hold takes every
account of that network in the allowlist (`youtube` takes each `youtube-*`
account); a logical name the allowlist holds stays that one channel. An account
outside the allowlist, an unknown name and a channel named twice (also through
a logical name) reject the release with the reason.

Paused channels are unavailable. LinkedIn UA is paused. Instagram and Facebook
publish Reels in Ukrainian (see below). YouTube publishes Shorts, or a regular video for `"format": "long"`. TikTok publishes
through Buffer (ADR 031); an account without a Buffer channel gets a draft in its
TikTok inbox for manual completion.

## Release assets

Attach files with these exact names. Limits are inclusive and byte limits apply
to both the reported asset size and downloaded bytes, unless noted.

| Asset | Reel | Post | Intake limits |
| --- | --- | --- | --- |
| `manifest.json` | Required | Required | 16,000 bytes. See schema above. |
| `post_de.txt` | Required (or `post_en.txt`) | Required | 12,000 bytes. Reel: 2,200 characters when targeting TikTok, otherwise 3,000 characters. Both limits include any AI video label. Post: 3,000 characters with any AI image label. |
| `post_threads.txt` | Optional | Optional | 2,000 bytes and 500 characters, including any AI video or image label. |
| `video.mp4` | Required | — | 100,000,000 bytes (500,000,000 with `"format": "long"`). Must have a video stream and an MP4 duration that ffprobe can read. Duration must be 3–90 seconds; with `"format": "long"` over 180 and at most 900. |
| `cover.png` | Required | — | 10,000,000 bytes. Must start with the PNG signature. Used as the preview and as a thumbnail where supported. |
| `video_ua.mp4` | Optional, with `post_ua.txt` | — | Ukrainian video for Instagram and Facebook. Limits as `video.mp4`. |
| `post_ua.txt` | Optional, with `video_ua.mp4` | — | Ukrainian caption for Instagram and Facebook. 8,800 bytes and 2,200 characters, including any AI video label. |
| `cover_ua.png` | Optional | — | Ukrainian cover for Instagram and Facebook; without it they use `cover.png`. Limits as `cover.png`. |
| `image.png` or `image.jpg` | — | Optional | One image at most. 8,000,000 bytes. Must start with the matching PNG or JPEG signature. |
| `title_de.txt` | Optional | — | YouTube title override. Use UTF-8, at most 16,000 bytes and at most 100 characters after trimming. |
| `post_en.txt` | Optional (required without `post_de.txt`) | — | English caption for the accounts with `lang = "en"` (T43). 5,000 bytes; 2,200 characters including any AI video label when an English TikTok account is a target. |
| `title_en.txt` | Optional | — | YouTube title of the English accounts, with the rules of `title_de.txt`. |

Both caption files must be UTF-8, contain non-whitespace text and have no NUL
characters. Whitespace and newlines count toward the limits. Postpilot does no
rewriting, shortening or truncation of captions. LinkedIn and YouTube apply
their channel-specific escaping. If `post_threads.txt` is absent, Threads uses
`post_de.txt` if it fits its 500-character limit with any applicable label.
Otherwise Threads is skipped and the Telegram intake notice gives the reason.
An invalid `post_threads.txt` rejects intake even if Threads is outside the
selected channels. For reels, the effective channels come from the manifest
when specified and from the project allowlist otherwise. For v1 factory
reels, they come from the factory project configuration.

### Long videos on YouTube

A reel with `"format": "long"` (T40) is a regular YouTube video, for example a
weekly episode of a few minutes. It goes to the YouTube channels only: the
other selected channels (Facebook, Instagram, TikTok, LinkedIn, Threads) are
dropped from it and the Telegram intake notice names them with the reason. A
long release with no YouTube channel left is rejected. `video.mp4` and
`video_ua.mp4` must last over 180 and at most 900 seconds (15 minutes): up to
3 minutes YouTube makes a vertical video a Short, so a long release of 3
minutes or less is rejected. Each may be up to 500,000,000 bytes. YouTube adds
no `#Shorts`, keeps the description as written (chapters such as `0:00 Intro`
lines included) with the AI label as for reels, and the result line links
`https://www.youtube.com/watch?v=...`. Without `format`, a reel over 90
seconds is still rejected.

### Ukrainian reels on Instagram and Facebook

Instagram and Facebook publish `video_ua.mp4`, `post_ua.txt` and `cover_ua.png`
(or `cover.png`), and so does every account with `lang = "ua"` (today
`youtube-plitkivtsi` and `tiktok-plitkivtsi`, ADR 028 amendment 2026-12-12; under
their captions the account's own AI label). Every other channel publishes the German files. Attach
`video_ua.mp4` and `post_ua.txt` together; one without the other rejects intake.
Without them, Instagram, Facebook and the `lang = "ua"` accounts are dropped from that reel and the
Telegram intake notice says why; the other channels go ahead. If only those
channels were left, intake rejects the release. `post_ua.txt` is posted as
written, like `post_de.txt`.

### English reels (T43)

Every account with `lang = "en"` (today `youtube-hearsay` and `tiktok-hearsay`, the
project `history-en`, ADR 028 amendment 2026-12-18) publishes `video.mp4` and
`cover.png` with `post_en.txt`, and on YouTube `title_en.txt` as the title (without
it, the first line or sentence of `post_en.txt`). Under the caption goes the
account's own English AI label (`AI-generated video`). A reel needs `post_de.txt`,
`post_en.txt` or both. Without `post_en.txt` the English accounts are dropped from
that reel; without `post_de.txt` every other channel is dropped (Instagram,
Facebook and the `lang = "ua"` accounts stay when the Ukrainian pair is there).
The Telegram intake notice names the dropped channels and the missing file; if
no channel is left, intake rejects the release. `post_en.txt` is posted as written.

For YouTube, a title override reported as over 16,000 bytes, invalid UTF-8,
a NUL, an empty trimmed title or a title over 100 characters leads to the
default title. Without an override, YouTube tries the first line and then the
first sentence of the caption, up to 100 characters. At publication, the
YouTube description must fit 5,000 UTF-8 bytes after channel escaping and
any AI label. An oversized description fails that channel. A cover over
2,097,152 bytes skips the YouTube thumbnail upload.

### AI labels

- For a reel with `ai: true`, postpilot appends two newlines and
  `KI-generiertes Video / AI-generated video` to the LinkedIn and YouTube
  captions, the TikTok caption, and the Threads text,
  including the German caption fallback. The two newlines and label take 43
  characters, leaving 2,157 or 2,957 in `post_de.txt` depending on the reel's
  channels, and 457 for Threads. Instagram and Facebook get two newlines and
  `Відео створено за допомогою ШІ / AI-generated video` under `post_ua.txt`
  (53 characters, leaving 2,147). An existing exact suffix on
  Threads text is used as-is. YouTube also sets its synthetic media flag.
- For a post with an image and `ai: true`, postpilot appends two newlines and
  `KI-generiertes Bild / AI-generated image` to LinkedIn and Threads text.
  This uses 42 characters, leaving 2,958 for `post_de.txt` and 458 for the
  Threads text, including when Threads uses the German caption as fallback.
- Text-only posts get no AI label. Setting `ai: false` adds no label.

## Intake and approval

`publish-reels` is scheduled every 15 minutes. Before publishing due items, each run scans GitHub
releases for every enabled project in newest-first order, requesting 100 per
page. The scan stops at the
first release whose `created_at` is more than 61 days old, an empty page, or
after 10 pages. Reaching the page cap logs a warning.
Allow for GitHub Actions scheduling delays. Polling requires no postpilot
credential in your project. With existing permission to dispatch Actions in
postpilot, you can request an earlier scan of a single project:

```sh
gh workflow run project-intake.yml --repo schemchuk/postpilot -f project=example
```

Use your project key for `project`. The dispatch scans releases, takes no
content and does not publish. Telegram is where Volodymyr sees the result.
A successful dispatch alone does not confirm that a release was accepted.

- `tap`: Volodymyr gets a Telegram preview with the selected text, any
  cover or image, AI label status, scheduled time and Approve/Reject buttons.
  The item waits for approval, even after its scheduled time. Once approved,
  it is eligible in a publishing run at or after `release_at`. Reject skips it.
- `auto`: Get approval in your project before handing over the release.
  Postpilot takes the item in as approved and sends a Telegram notice without
  approval buttons. For reels targeting Threads, the notice includes the
  Threads text when available, including any AI label. The item becomes
  eligible at `release_at` if the project still allows auto approval.

`max_per_day` is a per-project integer of at least 1. It counts items across
both kinds by their first successful channel publication on a Berlin calendar
day. An item counts once. When the limit is reached, another approved item
waits until the next Berlin day. Telegram reports the hold once per item per day.

## Repeat, replace or fix a release

Keep the same ID for the same item. Postpilot skips release asset metadata it has
already processed. Re-uploading the same content with the same effective
manifest values leaves the item unchanged if the release still passes intake
validation, including the time window. Postpilot compares SHA-256 and size
for recognized content assets and compares the parsed schedule, AI flag,
title and stored channel selection. For reels, omitting `channels` follows
the current project allowlist, so switching between omission and an explicit
list can count as a change.

To fix an item, update the assets on the same release. A valid change can
replace the item until publishing starts. A replacement in `tap` mode needs
a new approval on the new preview. Replacement is refused after a channel has
published or has an active publishing claim, or YouTube has a stored upload
reference. A published item cannot be replaced. A skipped item is refused if it reaches
validation again. Reusing the ID
with a different kind or approval mode is refused.

Keep the release and its assets available during publishing. Postpilot checks
the SHA-256 of assets it downloads again. It rechecks post text and image
assets, and checks reel media when it fetches it. Reel captions are taken from
intake. A missing release or required asset, or a hash mismatch on a new upload
path, can fail publication and produce a Telegram Retry/Skip prompt.

## Edit a published YouTube video

Kind `edit` (ADR 029) gives a video postpilot already published on YouTube a new
title, description or cover. Your project entry must list `edit` in `kinds`
(a widening: Volodymyr's OK on the PR). Only YouTube channels are edited;
other networks keep what they published.

Tag `edit/<id>` (ID rules as above, unique among the project's edits). The
manifest has exactly these keys:

| Field | Required | Type and rules |
| --- | --- | --- |
| `v` | Yes | Integer `2`. |
| `kind` | Yes | String `"edit"`. |
| `id` | Yes | String, the tag suffix. |
| `release_at` | Yes | As for reels. The edit is applied in the first run at or after it. |
| `ai` | Yes | JSON boolean; must match the target reel's `ai`. |
| `target` | Yes | Tag of a reel of the same project, `reel/<id>`, published on YouTube by postpilot. A YouTube video ID is not accepted. |

Attach at least one of these assets; a missing one leaves that part as it is:

| Asset | Limits |
| --- | --- |
| `title.txt` | UTF-8, 1-100 characters after trimming. |
| `description.txt` | UTF-8, at most 5,000 bytes on YouTube including the AI label line. Used as written. |
| `cover.png` | PNG, at most 2,097,152 bytes. |

The edit goes to every YouTube channel of the project where the target reel was
published. Approval follows the project: `tap` shows a preview with
Approve/Reject, `auto` sends a notice. Edits do not count against `max_per_day`.

When the edit is applied, postpilot reads the video's current title and
description, keeps them, then updates only the video's snippet (title,
description; category, tags and language stay as read) and sets the cover.
A description of an `ai: true` reel gets the account's AI label line again,
and YouTube's altered-content flag is never changed. Telegram shows old and new
values with the video link. To undo, release a second edit with the old values.

An edit can be replaced on the same release until it starts applying. A failure
(video deleted, token scope missing, cover changed since intake) sends Telegram
Retry/Skip; Retry runs it again in the next run and does not repeat channels that
already succeeded. When the YouTube quota is used up, the edit waits for a later run.

## Reply to a YouTube comment

Kind `reply` (ADR 030) posts Volodymyr's approved reply under a top-level
comment on a video postpilot published on YouTube. Your project entry must list
`reply` in `kinds` (a widening: Volodymyr's OK on the PR). The words are his:
your project's own brain job writes the reply and he approves it; postpilot
uses it as written.

Tag `reply/<id>` (ID rules as above, unique among the project's replies). The
manifest has exactly these keys:

| Field | Required | Type and rules |
| --- | --- | --- |
| `v` | Yes | Integer `2`. |
| `kind` | Yes | String `"reply"`. |
| `id` | Yes | String, the tag suffix. |
| `release_at` | Yes | As for reels. The reply is posted in the first run at or after it. |
| `ai` | Yes | JSON boolean; it adds no label: a reply is his speech, not generated media. |
| `target` | Yes | Tag of a reel of the same project, `reel/<id>`, published on YouTube by postpilot. |
| `comment` | Yes | ID of the top-level comment (comment thread) on that video, 10-100 characters of `A-Z a-z 0-9 _ -`. A reply's own ID (with a dot) is not accepted. |

Attach one asset:

| Asset | Limits |
| --- | --- |
| `reply.txt` | UTF-8, 1-10,000 characters after trimming. Used as written, no AI label line. |

Approval follows the project: `tap` shows the comment ID, a link to it and the
reply with Approve/Reject; `auto` sends a notice. Replies do not count against
`max_per_day`. A reply can be replaced on the same release until it is posted.

At `release_at` (auto) or after Approve (tap) postpilot reads the comment
thread and posts the reply only when the thread is on the target reel's video on
one of the project's YouTube channels, the comment still exists and that channel
has not answered in it since the release was taken in. Otherwise Telegram
reports the failure with Retry/Skip and nothing is posted. At most 20 replies a
project per Berlin day are posted; the rest wait for the next day. When the
YouTube quota is used up, the reply waits for a later run.

The posted notice shows the comment, the reply and a link to it
(`watch?v=<video>&lc=<reply id>`). Delete in that notice removes the reply from
YouTube in the next run; only a reply postpilot posted can be deleted.

## What intake rejects

For a release it inspects, intake rejects an invalid manifest, tag mismatch,
invalid ID or release time, invalid channel choice, or a post with no allowed
channels. It also rejects missing required assets, both post images together,
invalid asset sizes or download URLs, disallowed redirects or more than five
redirects, invalid captions or media, and refused replacements.

Telegram reports `Project <key> <tag> rejected: <reason>`. Postpilot records
the rejection once per project, tag and asset metadata fingerprint. Fix and
re-upload the affected asset to get another scan. HTTP download failures are
logged and retried on later scans. They do not record a permanent rejection.

Unregistered and disabled projects are outside polling. Drafts, prereleases,
tags with unrelated or disallowed prefixes, and releases without
`manifest.json` are skipped. Malformed GitHub release or asset metadata,
including duplicate asset names, is logged and skipped. These skips do not
send a release rejection to Telegram.

## Create a release

Run these examples from the source repository with GitHub CLI access to create
releases. Prepare the named content files first. Each example writes its own
`manifest.json` with a release time one hour ahead in UTC. The examples use
the channels in the sample allowlist. Set `ai` to match your media.

### Reel

```sh
release_at=$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds"))')
cat > manifest.json <<EOF_MANIFEST
{"v":2,"kind":"reel","id":"demo-walkthrough","release_at":"$release_at","ai":true,"channels":["linkedin-de","threads"]}
EOF_MANIFEST
gh release create reel/demo-walkthrough manifest.json video.mp4 cover.png post_de.txt \
  --title "Demo walkthrough" --notes "Postpilot reel"
```

### Post with an image

```sh
release_at=$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds"))')
cat > manifest.json <<EOF_MANIFEST
{"v":2,"kind":"post","id":"demo-update","release_at":"$release_at","ai":false,"channels":["linkedin-de","threads"]}
EOF_MANIFEST
gh release create post/demo-update manifest.json post_de.txt image.png \
  --title "Demo update" --notes "Postpilot image post"
```

## Block for your AGENTS.md

```markdown
To publish, build a release per the [postpilot contract](https://github.com/schemchuk/postpilot/blob/main/docs/publishing-contract.md); never handle social tokens; ask Volodymyr before the first release of a project.
```
