# Tasks: postpilot

Status: APPROVED by Volodymyr (2026-11-18).
`feat/<id>-<slug>`, one PR per task under about 400 non-test lines, CI green before merge.
Every task ships tests; no real network in CI. "Secret gate" = Volodymyr supplies a secret first;
Claude Code gives a step-by-step guide with a verified link at that moment (AGENTS.md).
Tasks touching workflows or secret handling need Volodymyr's explicit OK before merge.
Every task from T29c on has an `ADRs:` line naming the ADRs (and AGENTS.md hard constraints) it touches.
Each binding rule from them that the task's code reaches becomes its own Accept item with a test; a rule that
is not written into Accept is not checked in review. After each task series, an ADR audit task compares the
ADRs with the code (as T27e1 did for ADR 025).

## Phase 0: foundation

**T01 Skeleton + CI.** Package layout from docs/02-architecture.md, pyproject (ruff, mypy, pytest),
pre-commit with secret scan, GitHub Actions CI, README stub.
Accept: `pytest`, `ruff`, `mypy` green locally and in CI; a deliberately leaked fake key fails the scan.
Needs OK: workflow.

**T02 Store + models + state machine.** Postgres access, migrations, `Item`/`Variant`/`Publication`,
state transitions (ADR 004). Secret gate: `DATABASE_URL` (provider picked here, free tier limits checked).
Accept: illegal transitions raise; only APPROVED can enter PUBLISHING; migration up/down tested.

**T03 Publisher + fake channel + Channel protocol.** Idempotent fan-out, per-channel retry, contract
test suite for adapters.
Accept: rerun posts nothing twice; one failing channel does not block others; crash-after-send test.

## Phase 1: approval and operations

**T04 Telegram notifier + approval.** New bot, allowed-user filter, preview, buttons (approve, edit,
regenerate, skip), approval recorded. Secret gate: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
Accept: foreign user ignored; nothing publishes without approve; edit flow works (fake Bot API).

**T05 Token lifecycle (ADR 005).** `tokens/` TokenManager interface, encrypted `tokens` table,
`check-tokens` daily job, 7-day alerts, held-item release, silent refresh path, LinkedIn assisted renewal
(static callback page, code exchange via bot, `state` check), local fallback `auth linkedin --open`.
Secret gate: `TOKEN_ENCRYPTION_KEY`; guide to register the redirect URI in the LinkedIn app.
Accept: expiry math, refresh and failure paths tested with fakes; expired token holds items instead of
failing them; renewal releases them. Needs OK: workflow, secret handling. May be split in two PRs.

**T06 Failure alerts + job entry points.** `cli.py` commands and scheduled workflows with concurrency
groups; every failure produces a redacted Telegram alert. Needs OK: workflows.

## Phase 2: content

**T07 AI client + prompts + humanizer.** Single Claude module, German/Ukrainian prompts ported from
agent_prompts.py, fail-closed humanizer (S1 only). Accept: failing text never reaches the queue; tests
with a stubbed model.

**T08 GitHub source + series + repo-safety.** Weekly activity, project pick, no-repeat, series state,
safety gate (public, README, LICENSE; auto-fix off by default). Accept: gate tests per condition.

**T09 Short links + traffic snapshot.** Ported link tracker and daily snapshot. Secret gate:
short.io key (reuse of the old one needs Volodymyr's OK).

**T10 Telegram inbox (S2).** Poll with stored offset, UA text to item, DE translation, both shown in
preview, edit DE, publish right after approval. Accept: text unchanged apart from translation and limits.

## Phase 3: channels

**T11 LinkedIn channel (DE, UA).** Posts API client ported, length limits, held when token expired.
**T12 Threads channel (DE, short).** Secret gate: Meta developer app, Threads token (app review check).
**T13 HeyGen video.** v3 API, avatar of Volodymyr, DE voice, burned-in DE subtitles, AI label, monthly
cap, second approval. Secret gates: new `HEYGEN_API_KEY`, `HEYGEN_AVATAR_ID`, `HEYGEN_VOICE_ID`.
**T14 Instagram + Facebook Reels.** Separate credentials, container flow with polling, resumable upload.
Secret gates: IG and FB tokens. Accept: contract suite green; label present; no video without approval.
Split per ADR 014: **T14a** `video_publications` table (migration 0009), `publish-reels` job and
workflow, Facebook Page Reels channel, `facebook` token import and check (secret gate: Page token).
**T14b** Instagram Reels channel via Facebook Login for Business with resumable upload,
`instagram` token import and check (secret gate: IG token).

## Phase 4: extras and cutover

**T15 Comments + engagement.** IMAP notifications to AI reply drafts, engagement log, /stats.
Split per ADR 015 (scope: LinkedIn + Threads; IG/FB comments later): **T15a** migration 0010
`engagement_events`, Gmail IMAP source for LinkedIn notification emails, AI extraction + reply draft,
`poll-engagement` job and workflow, "Another variant" callback (secret gate: `IMAP_USER`,
`IMAP_PASSWORD`). **T15b** Threads replies via `/{media-id}/conversation`. **T15c** `/stats` and
the 90-day purge of comment text.
**T16 Fork/star watch + profile advisor.** Both ported per ADR 016: **T16a** fork/star watch as a
`poll-engagement` source (migration 0011 kinds `star`/`fork`, counts in `bot_state`, baseline without
events, Telegram message per event, `github.token` in the workflow). **T16b** profile advisor:
`/profile`, `/profile_add`, `/profile_clear`, `/advise` in `poll-telegram`, answer as a Markdown document.
**T19 Reliable trigger + one-click Threads replies** (ADR 017, inserted before T17 on 2026-11-20).
**T19a** external trigger: cron-job.org jobs call `workflow_dispatch` for every scheduled workflow,
fine-grained PAT (postpilot only, Actions read/write) stored only in cron-job.org, GitHub `schedule`
kept as fallback, no workflow change; runbook section; acceptance: for 1 hour every `poll-telegram`
and `poll-engagement` slot has a `workflow_dispatch` run (secret gate: PAT + cron-job.org account,
Volodymyr). **T19b** one-click Threads replies: migration 0012 reply columns, `eng:send:<id>`
callback in `poll-telegram` with SENDING claim, container ID stored before publish and status-based
recovery, edit by Telegram reply (verbatim), "Sent" + permalink, buttons removed; LinkedIn unchanged;
one summary line per source in `poll-engagement`. Acceptance: tests for duplicate press, crash after
publish, API/permission errors, edit-by-reply, LinkedIn unchanged; live: one real reply sent.
**T20 Weekly GitHub draft (S1 wiring)** (ADR 018, inserted before T17 on 2026-11-20: `draft-weekly`
was never implemented). **T20a** migration 0013 `weekly_drafts`, `draft-weekly` job (public repos via
`/users/{owner}/repos`, active series first, else `pick_project`; repo safety, DE+UA generation,
humanizer, tracked links, preview with source block, older S1 drafts -> SKIPPED), `draft-weekly.yml` +
cron-job.org job Wed 18:00 Europe/Berlin, `publish-due` records published S1 items (series part or
posted repo). Accept: tests for rerun in the same week, no activity, model skip (plain and in a series),
humanizer failure (no item, no row), link blocked vs allowed, short.io failure, expiry of the old draft,
recording once after publication; live: one manual dispatch produces a preview in Telegram.
**T20b** Regenerate for S1 from stored facts (failure keeps the old draft), `/series`,
`/series_start <repo> [parts]`, `/series_stop`, poll-telegram timeout 10 min. Accept: tests for
regenerate success/failure, series commands incl. invalid repo and an already active series.
T20b also fixes the first live run (ADR 018 amendment): count up to 100 commits per repo for
`pick_project` (prompt still gets at most 20 messages); generation prompts ask for plain paragraphs
without bullet lists or dashes; the failure alert names the failed step and language (no post text).
Live: temporary manual dispatch gives a preview in Telegram (Volodymyr presses Skip), workflow disabled
again afterwards.
**T17 Docs + portfolio.** README with architecture diagram, ADR index, demo, note that the LinkedIn app
is reused and why.
**T18a Take over the handmake series (ADR 018 amendment 2026-11-21).** Owner: Codex. Reviewer: Claude Code.
Migration 0014 `series_planned_parts`; `SeriesStore` reads the planned text for the current part;
`draft-weekly` uses a planned text as is (no AI, no humanizer; link gates, short links, length check
stay; source block says `planned text`); Regenerate on a planned part is refused and the preview resent;
CLI `postpilot series-import <file.json>` (series at a given part, published parts, planned parts, posted
repos, one transaction, refuses an active series). Accept: tests for a planned part (no model call,
texts unchanged except links), a series part without a planned text (generation as before), link blocked,
regenerate refused, import success, import with an active series, invalid import files; live: import on
Neon, draft on 2026-11-25 shows part 3 in Telegram.
**T18b Queued next series (ADR 018 amendment 2026-11-21, second).** Owner: Claude Code. Reviewer:
Volodymyr. Migration 0015 (`queued` status, one queued row); `SeriesStore.queue`, `get_queued`,
`cancel_queued`; promotion inside `record_part` (last part), `complete` and `stop`; Telegram
`/series_next <repo> [parts]`, `/series_next_cancel`, `/series` shows the queue. Accept: unit tests for
the commands, integration tests for promotion on each path and for the one-queued limit; live:
`/series_next postpilot 5` while handmake is active, `/series` shows it.
**T18c Run tracing (ADR 018 amendment 2026-11-21, second).** Owner: Claude Code. Reviewer: Volodymyr.
Trace lines in draft-weekly, publish-due (publisher claims, channel results, recording, series
transitions), poll-telegram (approval callbacks, state changes) and the job runner (start, end, duration,
error type, HTTP status). No text, tokens or query strings. Accept: tests that trace lines appear and
that no post text or secret is printed; live: logs of the 2026-11-25 draft and 2026-11-27 publication.
**T18 Cutover.** Run both agents side by side for two weeks, then disable and delete work_in_Linkedin
(Volodymyr confirms). Also delete social_bridge and "lumara" Projects if not yet done.
T18 is not before 2026-12-11 (end of the old agent's handmake series, ADR 018 amendment): copy the old
agent's posted repos into `posted_repos`, `/series_start postpilot 5`, enable `draft-weekly.yml` and
cron-job.org job 8906614 (first draft Wed 2026-12-16).
T18 owner: Claude Code alone (Volodymyr, 2026-11-20: Codex is not available by then). Claude Code
implements and checks; Volodymyr reviews and gives the OK before any merge (author never merges own work).
T18 DONE 2026-11-24 (no code left): posted repos imported and draft-weekly + cron enabled in T18a (2026-11-21); old agent stopped, deleted after backup, repo archived; social_bridge and empty Projects removed (2026-11-21); the two-week side-by-side run was dropped by Volodymyr to avoid duplicates. Remaining, Volodymyr's action: send `/series_start postpilot 5` in Telegram after part 5 of the handmake series (2026-12-11).
**T21 Own video via `/work` (ADR 019, source S3).** Owner: Codex. Reviewer: Claude Code.
**T21a** Intake + generation + preview: migration 0016 (`own_videos`: item_id, file_id, file_unique_id
unique, size, duration, width, height, ai flag; item source S3); poll-telegram handles a video/mp4
document with caption `/work [ai] [text]`, text replies (message or `.txt`) to the "Video received"
message, `Generate` button; 20 MB and duplicate refusals; one Claude call UA+DE + humanizer; preview
(video by file_id, texts, `AI label: yes|no`, target channels) with Approve/Edit/Regenerate/Skip;
`render-video` skips S3. Accept: tests for caption parsing (`/work`, `/work ai`, text, no text),
foreign sender ignored, over 20 MB, duplicate video, `.txt` reply, joined replies, generation and
humanizer failure (no item), regenerate, no S3 render; live: one test video gives a preview.
**T21b** LinkedIn video posts for S3: initializeUpload, 4 MB parts with ETags, finalizeUpload, poll
`AVAILABLE` (bounded, else pending for the next run), URN stored before the post, post with
`content.media.id`, AI text line only when flagged. Accept: tests for upload success, part failure retry,
`PROCESSING_FAILED`, rerun reuses stored URN, no duplicate post; live: one S3 post on LinkedIn.
**T21c** Reels + Threads for S3: IG/FB read bytes via Telegram `getFile`, ffmpeg fit to 1080x1920 (scale + pad,
no crop) when not 9:16 or below 540x960, outside 3-90 s skip Reels with a preview warning, label rules per ADR 019 decision 6, Threads shortened DE text. Accept:
tests for label/no label, skipped Reels, getFile failure; live: one S3 reel.

**T21d** HeyGen avatar video on LinkedIn (Volodymyr asked 2026-11-24; ADR 012 amendment 2026-11-24):
the HeyGen video preview gets a toggle `Also on LinkedIn: no|yes` (default no, Volodymyr's tap only,
changeable only while the render is READY, stored as `video_renders.linkedin`, migration 0017). With yes,
`publish-reels` publishes a second LinkedIn post per language (`linkedin-video` DE, `linkedin-ua-video` UA in
`video_publications`) with the approved render (bytes from `video_renders`, T21b upload path), text = label line
`KI-generierter Avatar / AI-generated avatar` + the approved variant text, marker `postpilot:<uuid>/<lang>/video`.
The text posts stay unchanged. Accept: tests for toggle default no, toggle on/off, toggle refused after
approve/reject and from another user, upload from a render, label always present, no video post when off,
rerun reuses the stored URN (no duplicate post), marker distinct from the text post;
live: one HeyGen video post on LinkedIn.

**T22 Pause UA LinkedIn (ADR 020).** Owner: Codex. Reviewer: Claude Code. Must be merged before the
publication on Fri 2026-11-27 09:00 UTC. New `channels/paused.py` with `PAUSED_CHANNELS`; `build_channels`
skips paused names; `_TEXT_TARGETS` and the publish-reels LinkedIn video channels drop paused names (own
videos are not held); Telegram previews (text, own video, HeyGen toggle) list only active channels and mark
the UA text `UA (not published: LinkedIn UA paused)`. Accept: tests that an approved S1/S2 item publishes
only `linkedin` + Threads and reaches PUBLISHED, an S3 item is not held on `linkedin-ua`, a render with
`Also on LinkedIn: yes` publishes only `linkedin-video`, an item with an old FAILED `linkedin-ua` row is not
retried, preview text; no workflow change; live: part 3 of handmake on 2026-11-27 appears on LinkedIn DE only.
T22 DONE 2026-11-25 (PR #48).

**T23 Telegram webhook inbox + soft S3 humanizer (ADR 021).** Owner: Codex. Reviewer: Claude Code.
Found in the live run of beekeeper reel 002 (2026-11-25): button presses expire before the 5-minute poll,
and the humanizer rejects Volodymyr's own interview wording.
**T23a** Soft humanizer gate for S3 (ADR 021 decision 5), no infra change, first because it unblocks reel 002:
reviewer prompt treats the interview as the author's wording and keeps `unsupported_facts` to unsupported
claims only; for S3, after 3 rounds with only the AI review failing, keep the lowest-score candidate and add
`Humanizer: not passed (score N), check the text` to the preview; hard rule failures still fail. S1 unchanged.
Accept: tests for S3 soft pass (AI review fails 3x, rules pass -> item + warning), S3 hard rule failure
(no item), S1 still strict, best-candidate choice; live: reel 002 reaches the preview.
T23a DONE 2026-11-25 (PR #49).
**T23b** Webhook receiver + inbox (ADR 021 decisions 1-4): migration `telegram_inbox`; receiver function on
the chosen host with secret check, allowed-user filter, insert, immediate `answerCallbackQuery`, dispatch;
poll-telegram drains the inbox instead of `getUpdates` (pre-check removed), 7-day purge; runbook steps for
`setWebhook`/`deleteWebhook` and the receiver's secrets; cron-job.org poll-telegram job to hourly.
Touches a workflow and secrets: Volodymyr's explicit OK before merge. Accept: tests for wrong secret (401),
foreign user (nothing stored), duplicate update_id, DB failure -> 500, callback answered, dispatch failure
still 200, inbox drained in order, failed row retried, processed rows purged after 7 days; live: three
button presses in a row each answered within seconds and handled by the next run.
T23b DONE 2026-11-25 (PR #51).

**T24 Reliability follow-ups after reel 002 and T23b.** Owner: Codex. Reviewer: Claude Code.
**T24a** Retry failed items from Telegram (ADR 022): failure message with per-channel errors and
`Retry`/`Skip` buttons when an item ends in FAILED (poll-telegram, publish-due, publish-reels);
`retry:<id>` FAILED -> PUBLISHING + publish in the same run, `skipfail:<id>` FAILED -> SKIPPED, duplicate
or stale press -> `Already handled`. No migration, no workflow change. Accept: tests for the message
(channels, errors cut to 300 chars, sent once per FAILED), retry publishes only failed channels and reaches
PUBLISHED, own video retry leaves Reels for publish-reels, second press, skip, Telegram send failure does not
fail the job; live: one forced or real failure retried from Telegram.
T24a DONE 2026-11-25 (PR #52).
**T24b** Logs and callback answers: when a channel fails, the job log line names item, channel and the
sanitized error text (not only `ChannelError`); the Reels alert uses the same text; handlers stop calling
`answerCallbackQuery` for inbox updates the receiver already answered (ADR 021 decision 2), user-facing
outcomes that matter are sent as messages. Accept: tests for the log line (no token in it), no second
answer for inbox callbacks; live: one job log shows a readable failure line.
T24b DONE 2026-11-25 (PR #53).

**T25 Guided own-video intake (ADR 023).** Owner: Codex. Reviewer: Claude Code.
**T25a** Guided `/work` with description: bare `/work` -> `Original`/`AI-generated`/`Cancel`; video step
without caption or reply; `Upload description`/`No description`/`Cancel`; text messages and `.txt` joined
without reply until `Done`, which generates right away; active intake takes plain texts before S2; 60-minute
expiry; new `/work` replaces an unfinished intake; caption fast path unchanged. `No description` button is
shown but answers `Coming soon` until T25b. Accept: tests for the full path (kind -> video -> text x2 -> Done
-> preview with AI label), Cancel at each step, expiry (late button, text goes to S2 again), second `/work`,
plain text during intake not created as S2, `Done` without text, fast path still works; live: one video
through the guided flow to the preview.
T25a DONE 2026-11-26 (PR #54).
**T25b** No-description items (ADR 023 decision 5): item without texts, no AI call, Reels-only targets
(IG + FB), empty caption plus AI label line when `ai`, preview with Approve/Skip only, refusal for videos
outside 3-90 s. Accept: tests for item and targets (no LinkedIn/Threads publications), caption with and
without label, preview buttons, duration refusal, Publisher and publish-reels handle empty text; live: one
original video without description posted to IG and FB Reels.
T25b DONE 2026-11-26 (PR #55).
**T26a** Factory intake (ADR 024 decisions 1-5, 9): source `factory`, migration `factory_reels`, workflow
`factory-intake` (workflow_dispatch, JSON input v1), `FACTORY_REPO` config, download of the release
`reel/<episode>` assets from the public repo, validation (contract, slug, release_at window, sizes,
3-90 s, UTF-8, Threads length), hashes stored, item APPROVED with `release_at`, core allows approval
without Telegram only for this source and entry point, intake notice. Repeat rules: same hashes ->
unchanged, changed before publish -> replaced, after publish -> refused. Touches a workflow: Volodymyr's
OK before merge. Accept: tests for each validation error, the three repeat cases, notice text, no Claude
call, other sources still need Approve; live: one test release dispatched, notice in Telegram, row in Neon.
**T26b** Scheduled publish of factory items (ADR 024 decisions 6, 8): `publish-reels` publishes items with
passed `release_at` to LinkedIn DE video, Threads, IG and FB Reels with the texts as written (+ AI label
line), re-downloads and checks hashes, Threads skip rule, no publish before `release_at`, idempotent
reruns, failures via ADR 022 Retry/Skip. Accept: tests for due/not-due, verbatim text per channel,
hash mismatch, deleted asset, rerun after partial publish; live: test reel 002 published at a set time.
**T26c** Covers (ADR 024 decision 7): LinkedIn `uploadThumbnail: true` + PNG upload, IG `cover_url` +
`thumb_offset=0`, FB Reels thumbnail upload if the Graph API supports it for Reels (check first, else
frame 0, write the finding into the ADR). Accept: tests for request payloads and the thumbnail upload
step; live: the cover visible on LinkedIn, IG and FB for one reel.

**T28a** YouTube token (ADR 026 decision 6): token provider `youtube`, command `youtube-import-token`
(reads `YOUTUBE_REFRESH_TOKEN` from the environment, stores it encrypted), access token fetched per run and
never stored, `check-tokens` refresh check with alert on failure, config `YOUTUBE_CLIENT_ID/SECRET`.
Secrets: Volodymyr sets the two client secrets in GitHub Secrets (command given at task start). Accept: tests
for import, refresh success and failure, no token in logs; live: import from `.env`, `check-tokens` green.
**T28b** YouTube channel (ADR 026 decisions 1-4, 8): video channel `youtube` for S3 (with and without a
description) and factory reels, title rules (first line, first sentence, default title, `title_de.txt`),
`<`/`>` replaced, description with AI label line, `categoryId=28`, `containsSyntheticMedia`, resumable upload
with the session URI in `remote_ref`, recovery (308 resume, 201 take id, 404 new session), quota errors held,
preview and intake notice list YouTube. HeyGen renders untouched. Accept: tests for each title case, payload,
each recovery branch, no second upload after a completed session, quota hold; live: one own video and one
factory reel as public Shorts.
**T28c** YouTube cover (ADR 026 decision 4): `thumbnails.set` with the factory cover after
`processingStatus=succeeded`, best effort with a warning. Accept: tests for the wait, success and failure
paths; live: cover visible on one factory Short (needs the channel's intermediate features).
**T29a** TikTok token and sandbox check (ADR 026 decisions 5-6): token provider `tiktok` with refresh-token
rotation written back, `tiktok-import-token`, `TIKTOK_ENV=sandbox|production`, `/renew` for provider `tiktok`
(signed state), `check-tokens` alert 30 days before the refresh expiry. Then one sandbox inbox upload
(`video.upload`) to the public account; record the result in ADR 026: works -> `draft` mode allowed, fails ->
`tiktok` stays in `PAUSED_CHANNELS`. Accept: tests for rotation, renewal, expiry alert; live: the sandbox check.
**T29b** TikTok channel, `draft` mode (ADR 026 decisions 1, 2, 5, 8): video channel `tiktok` for S3 and
factory reels, inbox upload (`FILE_UPLOAD`, chunking), `publish_id` saved before upload, recovery via
`status/fetch`, result line with the caption to copy, rate and spam errors held. Accept: tests for chunking,
each status branch, caption line; live: one own video and one factory reel in the TikTok inbox.
**T29c** TikTok `direct` mode (ADR 026 decisions 5, 7). Split 2026-11-27 into two PRs to stay under ~400
non-test lines; `TIKTOK_MODE=direct` stays rejected by config until T29c2 lands.
**T29c1** Direct Post backend. Owner Codex, reviewer Claude. Client calls `creator_info/query` (privacy
options, comment/duet/stitch disabled flags, max duration) and `video/init` (Direct Post, `FILE_UPLOAD`);
migration `tiktok_settings` (per item: privacy level, allow comment/duet/stitch, chosen_at) with store
functions; `TikTokChannel` direct path: caption = German text plus the AI label line when AI (over 2200
skips TikTok with a note), `is_aigc` from the item's AI flag, `video_cover_timestamp_ms=0`, brand toggles
false, the stored privacy and toggles; an item with no stored choice is not posted directly (factory reels
fall back to the inbox and the notice says so; other items are held); same `publish_id` idempotency and
recovery as `draft`. Accept: tests for creator_info parsing, the init payload (each field, `is_aigc` true for
every AI video), the 2200 skip, the no-choice fallback, recovery, migration up/down.
ADRs: 026 (decision 5); AGENTS.md AI label (`is_aigc = true` for every AI video in direct mode, tested).
**T29c2** Telegram TikTok row and enabling `direct`. Owner Codex, reviewer Claude. TikTok row in every
preview and factory intake notice that targets TikTok when `TIKTOK_MODE=direct`: privacy buttons from
`creator_info.privacy_level_options`, comment/duet/stitch toggles (disabled ones not offered), nothing
preselected, Approve refused until a privacy level is chosen, the choice saved per item; config accepts
`TIKTOK_MODE=direct`. Then Claude records the sandbox demo, replaces the placeholder video, Volodymyr submits
for review. Accept: tests for the row, defaults, the gate on Approve, callback handling, the factory notice
row; live: sandbox demo post (private), app submitted.
ADRs: 026 (decisions 5, 7).
**T27a** Project allowlist (ADR 025 decisions 2, 3, 6): `config/projects.toml` with the factory entry
(`beekeeper`, `reel`, LinkedIn DE, Threads, IG, FB, YouTube, TikTok, `auto`, `max_per_day = 2`), source
`project`, migration `project_items` with the `factory_reels` data copied, F3.3 rule in the core keyed on
`approval = "auto"`. Factory behaviour unchanged. Accept: tests for config parsing and validation, migration
up/down with data, the approval rule (auto vs tap vs unknown project); live: an existing factory item still
publishes.
**T27b** Manifest v2 intake (ADR 025 decisions 4-7): `manifest.json` schema, v1 asset names kept for the
factory, polling of enabled projects in the hourly run, workflow `project-intake` (`{"project": ...}`), `tap`
preview with Approve/Reject, `max_per_day`, `enabled = false`, idempotency per (project, id). Touches a
workflow: Volodymyr's OK before merge. Accept: tests for each manifest error, polling, both approval modes,
the day limit, the three repeat cases; live: one test release in a test repo found by polling.
**T27c** `post` kind, text (ADR 025 decision 4): text posts from a release to LinkedIn DE and Threads, text as
written, length checks. Accept: tests for intake and publish per channel; live: one test post.
**T27d** `post` kind, image (ADR 025 consequences): LinkedIn Images API upload, Threads `IMAGE` container.
Accept: tests for upload payloads and recovery; live: one image post on both.
**T27e1** Contract for other projects (ADR 025 decision 8). Owner Codex, reviewer Claude. Docs only, no code
or workflow change: `docs/publishing-contract.md` (tag rules, manifest v2 schema with every field and its
limits, assets per kind, approval and idempotency rules as seen from the project, rejection reasons, a ready
`gh release create` example for a reel and for a post, how to ask for a `config/projects.toml` entry) and the
short AGENTS.md block for other projects (ADR 025 decision 8 wording). Every limit in the doc matches the
code (`sources/project_release.py`, `projects.py`). Accept: doc reviewed by Volodymyr.

**T27e2** (DONE 2026-11-27, PR #73) Factory switched to v2, then `factory-intake` removed. Owner Codex, reviewer Claude. Starts only
after one factory release in v2 was published live (the factory session moves itself, postpilot only sends
the contract). Removes `factory-intake.yml`, the v1 source/channel code and v1 asset names, drops
`factory_reels` (migration). Touches a workflow: Volodymyr's OK before merge.
ADRs: 024, 025 (decisions 4-8); AGENTS.md AI label and idempotency (factory reels keep the label on every
channel after the v1 code is removed; a v2 re-release of a published v1 episode does not post twice; both tested).

**T27f** ADR 025 gaps found in T27e1 (ADR 025 T27f notes). Owner Codex, reviewer Claude. No workflow change.
(1) Reel text on Threads: with `ai: true` append `\n\nKI-generiertes Video / AI-generated video`, counted in
the 500-char limit, both for `post_threads.txt` and for the `post_de.txt` fallback (fallback only when text plus
label fit, else Threads skipped as today); v1 factory releases and v2 alike; intake notice and preview show it.
(2) Release scan: `per_page=100`, follow pages (newest first) until a release created more than 61 days ago, an
empty page, or 10 pages (then a warning in the log). (3) Reel caption limits: the 2200 check (text plus label)
applies only when `instagram` or `tiktok` is in the item's effective channels; otherwise `post_de.txt` plus label
must fit LinkedIn's 3000. Update `docs/publishing-contract.md` to match. Accept: tests for the Threads label
(file, fallback, fallback that no longer fits, `ai: false`), pagination stops (age, empty, cap), the 2200 rule
with and without IG/TikTok; contract text matches the code.

**T30** AI-label invariant + ADR audit for T26-T29 (lesson from T27f: three task reviews missed the Threads
reel label because it was not in their Accept). Owner Codex, reviewer Claude. No workflow change.
ADRs: 019, 024, 025, 026; AGENTS.md AI label.
(1) One parametrised test over every registered channel adapter (`channels/registry.py`) and every content kind
it accepts (HeyGen avatar, own video, factory reel, `post` image): with AI media the outgoing payload carries the
label (caption/text suffix, burned-in label or the platform flag such as YouTube `containsSyntheticMedia`, TikTok
`is_aigc`); a new adapter not listed in the test's channel/kind table fails the test. (2) Claude writes
`docs/adr-audit-2026-11.md`: each binding rule of ADR 019 and 024-026 with the code or test that enforces it, or
"gap"; gaps become tasks. Accept: test fails when the label is removed from any one adapter (checked by hand
once in review); audit table reviewed by Volodymyr.

**T31** (DONE 2026-11-27, PR #74) CI guard for widening `config/projects.toml` (audit gap G2, ADR 025 decision 2). Owner Codex, reviewer
Claude. Touches a workflow: Volodymyr's OK before merge.
ADRs: 025 (decision 2: a PR that adds a project with `approval = "auto"` or widens an existing one's `channels`,
`kinds` or `max_per_day` needs Volodymyr's explicit OK); AGENTS.md git rules.
(1) `scripts/check_projects_widening.py BASE_FILE HEAD_FILE` parses both versions with the same loader as
`projects.py` and prints one line per widening: new project with `approval = "auto"`, `tap` -> `auto`, a channel
or kind added, `max_per_day` raised, `enabled` false -> true on an `auto` project, `repo` changed. Narrowing,
a new `tap` project and unchanged files print nothing. Exit 1 on any widening, 0 otherwise; a missing base file
(new file) counts as all projects added. (2) New workflow `projects-guard.yml` (separate so label events do not rerun the full CI), `pull_request` only (types `opened`,
`synchronize`, `reopened`, `labeled`, `unlabeled`): when the PR touches `config/projects.toml`, run the script on
`origin/<base>` vs HEAD; on widening the job fails unless the PR has the label `projects-ok`. (3) AGENTS.md git
rules: only Volodymyr adds `projects-ok`; agents never add it. Known limit, written in the audit: agents use
Volodymyr's `gh` login, so the label is an audit trail and a hard stop for honest mistakes, not a security
boundary. Update `docs/adr-audit-2026-11.md` row 025-2b to `test` and close G2.
Accept: unit tests for every widening case above and for each non-widening case (narrowing, new `tap` project,
reorder of `channels`, whitespace/comment change, missing base); test that the script exits 1 and names the
project and field; CI job checked live once on a throwaway PR that adds a channel (fails without the label,
passes after Volodymyr adds it), PR closed unmerged.

**T32a** (DONE 2026-11-30, PR #80) Accounts in `config/projects.toml` (ADR 027 decisions 1-3, 8). Owner Claude, reviewer Claude (self-review).
ADRs: 027 (1: extra account = channel `<network>-<account>`, `youtube`/`tiktok` unchanged; 2: `[accounts.*]`
with `network`, `handle`, optional `default_title`, `category`, `ai_label`, key must start with its network;
3: an extra account only for projects that list it, never in S1/S3 sets; 8: a new or changed account is a
widening); 025 (decision 2).
(1) Parser and dataclass `Account`; implicit accounts `youtube`, `tiktok` with today's values. (2) Project
channels may name a declared account; unknown names still fail. (3) `network_of(channel)` helper.
(4) `widenings()` reports `accounts.<name>: new account` and changed `network`/`handle`.
Accept: tests for valid and invalid accounts (bad key, network mismatch, unknown project channel, duplicate),
implicit accounts, widenings incl. a new account; current `projects.toml` loads unchanged; no behaviour change.

**T32b** (DONE 2026-11-30, PR #83) YouTube per account (ADR 027 decisions 4-7). Owner Claude, reviewer Claude (self-review; Codex only if Volodymyr names it).
ADRs: 027 (4: token provider = channel name, shared client, import with `--account` refuses a token whose
`channels.list?mine=true` handle differs, `check-tokens` per account; 5: default title, category, AI label line
per account, text verbatim; 6: adapter takes the account, one adapter per declared unpaused account with a
token; 7: `quotaExceeded` on one holds all YouTube accounts for the run); 026 (decisions 3, 4, 8); T30 AI label
invariant.
Accept: tests: two YouTube adapters publish to their own tokens and default titles; `youtube` payload is
byte-identical to before; import refuses a foreign handle; quota hold spans accounts; AI label table (T30)
covers the account label; `youtube-plitkivtsi` not used by S3.
Notes from T32b: `network_of()` moved to `core/networks.py` (stores import it without a cycle; `projects`
re-exports it). Publication table and the intake "publishing has started" check already go by network;
the intake notice title line and Telegram labels stay for T32d. 429 and rate-limit reasons also hold every
YouTube account for the run (same quota project).

**T32c** (DONE 2026-11-30, PR #84) TikTok per account (ADR 027 decisions 4-6). Owner Claude, reviewer Claude (self-review; Codex only if Volodymyr names it).
ADRs: 027 (4: token per account, rotation per account, `/renew` names the account, signed state carries the
provider, import checks `user/info`; 5: AI label per account, creator info and per-item settings per (item,
channel), `TIKTOK_MODE` global); 026 (decision 5).
(1) Migration: `tiktok_settings` keyed by (item, channel) if it is not already. (2) Draft result lines and
renewal prompts name the handle.
Accept: tests: two TikTok accounts refresh and rotate independently; `/renew` for `tiktok-plitkivtsi` writes
only its token; migration up/down; `tiktok` behaviour unchanged.
Notes from T32c: migration 0027 adds `tiktok_settings.channel` (default `tiktok`, key (item, channel)); down
keeps only `tiktok` rows. The handle check on import and on `/renew` compares `user/info` `username`, which
needs the `user.info.profile` scope. Volodymyr added it to the TikTok app 2026-11-30 (sandbox applied,
production draft saved) and the consent URL asks for it since then; a token granted before still lacks it, so
until the next `/renew` the check falls back to printing the display name for Volodymyr to compare. The approval and intake TikTok choice buttons still serve only `tiktok`; an
extra account in `direct` mode has no stored choice, so project items go to its inbox (fallback, as today).
A declared extra TikTok account without a token alerts and gets a renewal prompt; Volodymyr's own `tiktok`
stays optional. Shared `account_caption()` in `video/label.py` swaps the AI label line for YouTube and TikTok.

**T32d** (DONE 2026-11-30, PR #86) Network, not name (ADR 027 decision 6). Owner Claude, reviewer Claude (self-review; Codex only if Volodymyr names it).
ADRs: 027 (6).
Replace literal `"youtube"`/`"tiktok"` checks (`store/repo.py`, `store/project_items.py`,
`sources/project_release.py`, Telegram labels) with `network_of()`; intake notice names each account handle.
Accept: grep test or review shows no literal channel check left outside the adapters and config; intake notice
test for a project with `youtube-plitkivtsi`.

Notes from T32d: the intake notice lists `channel (@handle)` for declared accounts and one title line per
YouTube account (`youtube` keeps "YouTube title:"). `tests/test_network_not_name.py` fails on a new literal
`"youtube"`/`"tiktok"` comparison outside channels/, tokens/, video/, projects.py and core/networks.py; four
kept on purpose name Volodymyr's own account (TikTok choice buttons, draft notice wording, paused check,
missing own TikTok token). The SQL "publishing has started" check already matched `youtube-%`.

**T32e** (accounts live 2026-11-30, PR #87; first hivewood release still to publish) Runbook and live accounts for `@plitkivtsi` (ADR 027 decision 4). Owner Claude; Volodymyr runs the
consents.
Runbook: brand channel consent (pick the channel on the consent screen), second TikTok account login, import
with `--account`, `check-tokens`. Then a separate PR adds `[accounts.*]` for `@plitkivtsi` and the `hivewood`
project (channels `youtube-plitkivtsi`, `tiktok-plitkivtsi`, approval `auto`: Volodymyr's OK 2026-11-30),
`projects-ok` by Volodymyr. Publishing contract doc: `post_de.txt` holds the text in any language.
Accept: `check-tokens` green for both accounts; first `hivewood` release published to its channels only.

Notes from T32e: tokens `youtube-plitkivtsi` and `tiktok-plitkivtsi` (sandbox, display name Плітківці,
refresh expiry 2027-11-30) in the database; `check-tokens` clean. YouTube import with `--account` fails: the
handle check needs `youtube.readonly` (403 with `youtube.upload` only); Volodymyr chose to store without the
check, so the channel is confirmed on the first upload. Tests now use a fixed projects file
(`tests/conftest.py`). Follow-up (Volodymyr 2026-11-30, "warning"): on a scope 403 the import stores
the token and prints "handle NOT checked"; other lookup failures and a foreign handle still refuse.

**T33a** (DONE 2026-11-30, PR #81) UA assets at intake (ADR 028 decisions 1, 3, 5). Owner Claude, reviewer Claude (self-review).
ADRs: 028 (1: `video_ua.mp4` + `post_ua.txt` both or neither, optional `cover_ua.png`, limits as DE; 3: no UA pair
-> FB/IG skipped with the reason in the notice, other channels not held; 5: verbatim); 025 (intake, fingerprints).
Accept: tests: release with the UA pair is taken in with per-channel files; one UA file alone rejects intake;
release without UA drops FB/IG only and says why; UA files hash-checked before publishing; no rewrite.

**T33b** (DONE 2026-11-30, PR #82) FB/IG publish the UA version (ADR 028 decisions 2, 4). Owner Claude, reviewer Claude (self-review).
Note from T33a: the 2,200 Instagram limit is still checked on `post_de.txt` when Instagram stays in the
targets; drop it there once FB/IG publish `post_ua.txt`. UA hashes are in `assets`, check them before upload.
ADRs: 028 (2: FB/IG take UA video, caption, cover; all other channels byte-identical to before; 4: UA label);
024 (cover as thumbnail); T30 AI-label invariant.
Accept: tests: FB and IG upload the UA video and caption with the UA label; LinkedIn DE, Threads, YouTube,
TikTok payloads unchanged; T30 table covers the UA label. Publishing contract updated; factory told via handoff.

**T34** TikTok draft notice gets an "Open TikTok" button (Volodymyr 2026-12-01). Owner Claude, reviewer Claude (self-review).
The Content Posting API inbox upload returns only a publish_id: TikTok gives no URL for one draft, it lives
in the app's inbox notification. The notice's first message carries a URL button `https://www.tiktok.com/`
(opens the TikTok app on the phone), so the draft is two taps away. Telegram buttons take only http(s)/tg URLs.
ADRs: 026 (draft mode, caption to copy unchanged); 027 decision 5 (notice names the account handle).
Accept: tests: the first message of every TikTok draft notice (short, split, no caption) has the button;
the text of every message is unchanged; later messages of a split notice have no button.

**T35a** (DONE 2026-12-04, PR #101) Edit releases at intake (ADR 029 decisions 1-3, 5, 7). Owner Claude, reviewer Claude (self-review).
`edit/<id>` releases with `target` and `title.txt` / `description.txt` / `cover.png` (at least one) are taken
in for projects whose kinds list `edit`; the target must be a reel of the same project with a YouTube
publication; stored as an edit item with the project's approval; tap preview shows the new values; rejected
releases get one notice. No YouTube call yet.
ADRs: 029 (1, 2, 3, 5, 7); 025 (manifest rules, rejections reported once, projects-guard for the `edit` kind).
Accept: tests: valid edit taken in; unknown target, target of another project, target without a YouTube
publication, no asset, oversize title / cover, unknown key rejected with a notice; `edit` without the kind
in projects.toml rejected; widening `kinds` with `edit` fails projects-guard without the label.

**T35b** (DONE 2026-12-04, PR #102) Apply edits on YouTube (ADR 029 decisions 4, 6). Owner Claude, reviewer Claude (self-review).
At `release_at` (auto) or after Approve (tap): `videos.list` (snippet) -> keep old title and description ->
`videos.update` part=snippet with the current categoryId -> `thumbnails.set` when a cover is given; result
notice old -> new with the link; failure -> Retry / Skip (ADR 022); quota held like uploads. Runbook and
publishing contract updated.
ADRs: 029 (4, 6); 026 (label line, containsSyntheticMedia); 022 (Retry / Skip).
Accept: tests on recorded YouTube answers: update payload carries the label line for ai reels and no
`status` part; old values stored; deleted video -> failure notice; 403 scope -> clear notice; T30 table
covers the edit payload.

**T36a** (DONE 2026-12-04) Reply releases at intake (ADR 030 decisions 1, 2, 4, 6). Owner Claude, reviewer Claude (self-review).
`reply/<id>` releases with `target`, `comment` and `reply.txt` are taken in for projects whose kinds list
`reply`; stored as a reply item with the project's approval; tap preview shows the comment id and the reply;
rejected releases get one notice. No YouTube call yet.
ADRs: 030 (1, 2, 4, 6); 025 (manifest rules, rejections reported once, projects-guard for the `reply` kind).
Accept: tests: valid reply taken in; unknown target, target of another project or without a YouTube
publication, empty or oversize reply, bad comment id, unknown key rejected with a notice; `reply` without
the kind rejected; widening `kinds` with `reply` fails projects-guard without the label.

**T36b** (DONE 2026-12-04) Post replies on YouTube (ADR 030 decisions 2, 3, 4, 5). Owner Claude, reviewer Claude (self-review).
At `release_at` (auto) or after Approve (tap): `commentThreads.list` -> checks -> `comments.insert`; notice
with comment, reply and link; Delete button (`comments.delete`); 20 a day per project; failure -> Retry /
Skip (ADR 022); quota held like uploads. Publishing contract and T30 table updated.
ADRs: 030 (2, 3, 4, 5); 022 (Retry / Skip).
Accept: tests on recorded YouTube answers: thread of another video, deleted comment, already answered
-> failure, nothing posted; payload is the reply text as written; 21st reply of a day waits; Delete
removes only a reply postpilot posted.

**T37** (asked by the producer, his word 2026-12-11) A GitHub blip holds a project reel instead of failing it. Owner Claude, reviewer Claude (self-review).
On 2026-12-11 one failed read of `reel/013-20261211` (17:39 UTC) failed the hivewood reel on all four
channels; the release was fine minutes later, but the item waited in FAILED for a Retry press.
`DownloadFailed` now keeps the HTTP status; a network error, 408, 429 or 5xx while reading a project
release or downloading its asset raises `ChannelHeld` (claim released, not cached, the next
publish-projects run reads GitHub again). 4xx such as a deleted release stays a failure as before.
ADRs: 025 (project releases), 022 (Retry / Skip stays for real failures), 013 (no double publication).
Accept: tests: 502/503/429/network on the release or the asset -> held, the next read publishes;
404/403 -> failure "is unavailable" as before.

**T38** (asked by the producer, his word 2026-12-11) A Retry on a project reel publishes it at once. Owner Claude, reviewer Claude (self-review).
On 2026-12-11 his Retry on hivewood `reel/013-20261211` reached poll-telegram within a minute (webhook),
but the reel waited for the hourly publish-projects. Now poll-telegram, after moving a project item
FAILED -> PUBLISHING, dispatches `publish-projects.yml` with the workflow's own `GITHUB_TOKEN`
(`permissions: actions: write` in poll-telegram, a workflow change: his OK before merge). A failed or
impossible dispatch only logs; the next scheduled run publishes, as before.
ADRs: 022 (Retry, amended: project reels no longer wait for the hourly run), 017 (dispatch), 013.
Accept: tests: a project Retry dispatches once and publishes nothing in poll-telegram; the dispatch
posts `{"ref":"main"}` to publish-projects.yml; no token, 403 or a network error never raises.

**T39** (Volodymyr 2026-12-12) A GitHub rate-limit 403 holds a project reel; failures name the HTTP status. Owner Claude, reviewer Claude (self-review).
On 2026-12-12 18:02 UTC one read of hivewood `reel/014-20261212` (published 17:14 UTC, unchanged) got a
non-transient GitHub answer and failed the reel on all four channels; the status was not logged, a manual
Retry at 18:54 published it. Now a 403 that GitHub marks as a rate limit (`x-ratelimit-remaining: 0` or
`retry-after`) is transient like 429 (T37): the reel is held for the next run. A plain 403 or 404 stays a
failure. Every release or asset failure names its status ("HTTP 404", "HTTP 403 rate limit", "network
error") in the channel error and the intake log.
ADRs: 025 (project releases), 022 (Retry / Skip stays for real failures), 013.
Accept: tests: rate-limit 403 (either header) on the release or the asset -> held, the next read publishes;
plain 403/404 -> failure "is unavailable (HTTP 403|404)".

**T40** (asked by the producer, his "так" 2026-12-15) DONE 2026-12-16 (branch feat/t40-long-youtube; live part open). A project release may be a long YouTube video, not a Short. Owner Claude, reviewer Claude (self-review).
Hivewood's Sunday episode (its T67-T68, spec F19) tells the week's whole story in 4-6 minutes, vertical
1080x1920. Today every release is checked against `REELS_MAX_DURATION` (90 s) and YouTube links it as
`/shorts/`, so it would be refused. A release declares `format: long` (default `short`, so every
project's release stays as it is); a long one goes to YouTube only (Facebook, Instagram and TikTok skip it
with a plain reason), up to 15 minutes, no `#Shorts`, its link `youtube.com/watch?v=`, chapters kept in the
description as the project wrote them, the AI label as for reels. Over 3 minutes YouTube never treats it
as a Short, so length alone settles it; between 90 s and 3 minutes `format: long` is refused (it would land
in Shorts).
ADRs: 025 (project releases), 013.
Accept: tests: a `format: long` release of 5 minutes publishes to YouTube only with a watch link; a
default release over 90 s is still refused; a long one of 2 minutes is refused with the reason; the other
channels name why they skip it. Live: Hivewood's first Sunday episode published.

**T41** (Volodymyr 2026-12-16; merged as "T40" in PR #115, renumbered: T40 was already the long video) DONE 2026-12-16. A TikTok upload stuck in processing fails with Retry instead of uploading again every hour. Owner Claude, reviewer Claude (self-review).
hivewood `reel/017-20261215` went to the @plitkivtsi inbox at 18:03 UTC; TikTok kept it in
`PROCESSING_UPLOAD`, no draft appeared, and every hourly publish-projects run took the upload as expired
(> 1 h) and uploaded the reel again, about 20 times in a day, each one stuck the same way. Now an upload
still processing after 1 h saves the ref `tiktok-upload-stuck` and fails the channel
(`ConfirmedPublicationFailure`: nothing was published), so Telegram shows Retry / Skip; a Retry sees the
stuck ref and uploads afresh once.
ADRs: 026 (TikTok upload and recovery), 022 (Retry / Skip), 013 (no double publication).
Accept: tests: processing (upload or download) past 1 h -> failure, ref `tiktok-upload-stuck`, no new
upload; a Retry with that ref uploads afresh; processing within 1 h stays pending; FAILED still uploads again.

**T42** (Volodymyr 2026-12-17, the producer's T44 rule for every neighbour bot). Every message that waits for him asks one clear question. Owner Claude, reviewer Claude (self-review).
His word: "коли боту будь-якому з суміжних проектів потребується дія від мене, нехай він чітко визначає
питання і дає варіанти відповідей, які його влаштують". Many postpilot messages had buttons but no question
("Publishing failed · ..." with Retry / Skip, the reply drafts, the TikTok inbox notice, the renewal link).
Now every Telegram message with buttons ends with the question as its last line, ending with "?", and its
buttons are all the answers that work. An answer that only closes the question ("Keep" a posted YouTube
reply, "Done" for a LinkedIn draft or a TikTok inbox post, "Skip" a Threads comment, "Not now" for a
renewal) is an `ack:<id>` button: it clears the buttons and changes nothing else. Long previews keep the
question and the buttons on their last part; a sent reply has no buttons left. `notify/ask.py` holds
`ask()`; `TelegramApi` logs a warning (and still sends) when a message with buttons has no question;
`Notifier.send_alert` with buttons refuses to send without a question. Bot texts stay in English (until T48).
ADRs: 022 (Retry / Skip), 029 (edit preview), 030 (reply preview), 026 (TikTok inbox), 013.
Accept: tests (`tests/notify/test_ask.py`): every preview (text, GitHub, own video, project release, edit,
reply), failure (publish, edit, reply), the video preview, the renewal prompt, the TikTok inbox notice, the
reply drafts and the own-video steps end with a "?" question and carry their answers as buttons, long ones
on the last part only; a vague question is refused; `ack` from him only clears the buttons, from anyone
else does nothing.

**T43** (asked by the producer for history-en, its N1, 2026-12-18). English accounts and the project `history-en`. Owner Claude, reviewer Claude (self-review).
History in English («Hearsay & Stone») publishes through postpilot: an English reel from the public repo
`schemchuk/hearsay-and-stone`, tapped by Volodymyr, at most one a day, Shorts and `format: long` for the
weekly video. An account may carry `lang = "en"` (ADR 028 amendment 2026-12-18): it publishes
`video.mp4` and `cover.png` with `post_en.txt` (and `title_en.txt` as its YouTube title), under its own
English `ai_label`. A reel needs `post_de.txt`, `post_en.txt` or both. Without `post_en.txt` the English
accounts are dropped from the reel and the intake notice says why; without `post_de.txt` every channel
that reads it is dropped the same way; nothing left rejects the release. Accounts `youtube-hearsay` (new
brand channel of the same Google account, not opened yet: no handle, no token; its items wait, its token
check stays quiet until the handle is set) and `tiktok-hearsay` (`@volodymyr.shemchuk`, its own token,
not imported yet). An account may have no handle; the token import then refuses. Migration 0032 adds
`project_items.post_en` and `title_en`.
ADRs: 028 amendment 2026-12-18 (English accounts), 027 (accounts, own AI label), 025 (projects, tap,
projects guard), 026 (YouTube, TikTok), T40 (long videos).
Accept: tests: an English release goes only to the `lang = "en"` accounts, with the English label in the
caption they post (`tests/sources/test_project_release.py`, `tests/jobs/test_factory_contract.py`); a
release without `post_en.txt` drops them with the reason, or is rejected when only they were left; an
English-only release drops the German channels with the reason; a Ukrainian account never takes the
English caption; `post_en.txt` limit counts the label for TikTok; a long English video goes to
`youtube-hearsay` only; the repo config loads `history-en` (tap, 1 a day, English accounts only); an
English-only reel is stored and read back (integration). His OK on the PR (new accounts: `projects-ok`).
Not yet: the handle and token of `youtube-hearsay` (after he opens the channel, history-en H1), the token
of `tiktok-hearsay`, the first English release (history-en T10). An `edit` release (ADR 029) for an
English account still reads the German files.

**T44** (found by history-en in its T10, 2026-12-20; his word: write it). An explicit `channels` list for a
project whose allowlist holds accounts. Owner Claude, reviewer Claude (self-review).
`reel/ep001` of history-en was rejected at intake on 2026-12-19 19:31 UTC with "channels contains an unknown
channel": its manifest named `"channels": ["youtube-hearsay"]`. `_channels`
(`src/postpilot/sources/project_release.py`) accepts only the logical names of `CHANNEL_NAMES` (`youtube`,
`tiktok`, ...) and then requires the name in `project.channels`, while history-en's allowlist holds the
account keys `youtube-hearsay` and `tiktok-hearsay` (T43). So for such a project no explicit list can pass:
an account key is unknown, a logical name is outside the allowlist. history-en now leaves `channels` out
(all project channels; a long reel keeps YouTube), which works but cannot pick one account, e.g. a Short
for YouTube only. Also: he did not notice the rejection and waited for the Approve buttons; the rejection
notice should be plain to him.
Fix: a manifest channel may be an account key of the project's allowlist (validated against `ACCOUNT_KEY`
and the allowlist) or a logical name whose accounts in the allowlist are taken (`youtube` -> every
`youtube-*` account of the project); unknown and duplicate names are still rejected. Publishing contract:
the channel table says that a project with accounts may name them.
Accept: tests in `tests/sources/test_project_release.py`: history-en with `["youtube-hearsay"]` is taken in
for that account only; `["youtube"]` takes every YouTube account of the project; `["tiktok-other"]` (not in
the allowlist) and an unknown name are rejected with the reason; a project without accounts behaves as
before; the rejection notice in Telegram names the release, the reason and that nothing waits for approval.
Contract updated.

**T45** (found by history-en, his word 2026-12-20: "зайобує шукати кнопку апрув по історії бота"). Releases
waiting for his Approve, at the bottom of the chat. Owner Claude, reviewer Claude (self-review).
history-en sends a week's releases at once (its `docs/schedule.md`: the long video and three Shorts on Saturday,
4 Approves a week), and other projects' previews and notices come between them, so he scrolls the bot's history
looking for the Approve buttons and cannot tell which he has already pressed.
Fix: a command `/pending` (also in the bot's command menu) sends, at the bottom of the chat, every release
still waiting for him (project reels, edits and replies in their approval state), oldest first: one line each
(project, tag, title, `release_at` in Kyiv time, channels) with its own Approve button, then one question line
"Approve?" (T42) and, when two or more wait, a button "Approve all N". A resent preview takes over
`preview_message_id`, so a press on the old message is refused as stale ("this preview was sent again
below"). Nothing waiting: "Nothing waits for your approval." After intake takes in two or more releases of one
project in a run, it sends the same list once instead of leaving him to find each preview.
Accept: tests: `/pending` lists only waiting releases, in order, with their buttons; "Approve all" approves
exactly those listed (a release approved or changed since is skipped and named); a press on the superseded
preview is refused; an empty list says so; intake with 3 new releases of history-en sends one list. Runbook:
the command.

**T46** (his word 2026-12-20, after "Ja" went out on LinkedIn and Threads on 2026-12-19). A
Telegram message with fewer than 5 words is an answer to the bot, not a post: it is not translated
or previewed, the bot answers "Not a post: ... Nothing was created.". Edits (Edit button) keep any
length. Owner: claude-code. Reviewer: none. ADRs: none.
Acceptance: "Yes", "Ja", "Так, давай" create no item and do not reach the model; 5 words do.
Tests: `tests/sources/test_telegram.py`.

**T47** (his word 2026-12-28: he could not tell from the bot where the day's videos went; he said "так"
to one Ukrainian message). One Ukrainian summary per project release. Owner: claude-code. Reviewer:
none. ADRs: none. His newer word overrides "bot texts stay in English" (T42, ADR 023) for this message only.
Before: `publish-reels` sent one English line per channel ("facebook-reels: published <url>") as each
channel finished, across several runs when one channel was retried.
Fix: for project releases those lines go; once every channel of a release is done (published, failed or
skipped) and at least one is out, the bot sends one message: `«title» (project, tag)`, then one line per
channel with its network and handle (`✅ Facebook: <url>`, `📥 TikTok @plitkivtsi: чернетка у вхідних
TikTok, виклади її в застосунку`, `❌ Instagram: не вийшло, ...`, `⏭ Threads: пропущено`). A channel
still publishing holds it to a later run. Sent once per number of channels out (`bot_state`
`summary:<item>:<n>`), so a retry that brings out more channels sends a new one. Nothing out: only the
failure notice with Retry / Skip, as before. The TikTok draft card (caption, Done) stays.
Accept: tests `tests/notify/test_summary.py`; `tests/integration/test_factory_publish.py`: one summary for
a due release and none on the next run, none when all failed, a second after a retry brings Instagram out.

**T48** (his word 2026-12-28: "зробити повідомлення бота українською"). Every text the bot writes to him
is Ukrainian. Owner: claude-code. Reviewer: none. ADRs: 023 (amended: bot texts in Ukrainian).
Covers: buttons, questions, callback answers, previews' headings, intake steps, project release, edit and
reply notices, publish results and failures, token, video and weekly alerts, the `/` command menu.
Stays as it is: his posts and captions, channel, account and file names, commands, error details that come
from a network or a project's validation (they name fields), logs and CLI output. Code reads callback data,
never button text; the one place that read a label (`Approve <tag>` in the `/pending` list) also takes the
old English label, so lists already in the chat keep working. Shared words (weekdays, intake status) live
in `notify/words.py`.
Accept: unit tests assert the Ukrainian texts; every question still ends with "?" (T42);
`postpilot set-bot-commands` run once after the merge so the menu is Ukrainian.

**T49** (his word 2026-12-29: videos of both projects, hivewood and history-en, land in TikTok drafts and he posts them by hand;
"подивись рішення хендмейку і давай зробимо в тебе так само"). TikTok videos publish themselves through
Buffer. Owner: claude-code. Reviewer: none. ADRs: 031 (new), 026 (caption, AI flag, cover, one item per run,
limits wait), 014 (idempotency), 005 (credential watch), 025 (approval unchanged), 027 (accounts).
Depends on his free Buffer account with `@plitkivtsi` (`tiktok-plitkivtsi`) and `@volodymyr.shemchuk`
(`tiktok-hearsay`) connected, and its API key. `tiktok` (own `/work` videos) is not listed and stays a draft.
Accept: a listed account is posted by Buffer and an unlisted one still gets the inbox draft; the caption
carries the account's AI label and TikTok's AI flag; a lost answer, a rerun or a crash never posts twice; a
post Buffer calls failed is sent again only by his Retry; an inbox draft from before the switch is not posted
again; no "finish it in the app" card and the summary says the video is out, with the link when known;
`check-tokens` alerts on a dead key or a disconnected account; the privacy page names Buffer. Live: the first
release after the switch is public on TikTok with its caption and nobody touches the phone.
Tests: `tests/contract/test_buffer_tiktok.py`, `test_ai_label_invariant.py`, `tests/jobs/test_reels.py`,
`tests/test_config.py`, `tests/notify/test_summary.py`, `tests/test_workflows.py`.

## Order
T01 -> T02 -> T03 -> T04 -> T05 -> T06 -> T07 -> T08 -> T10 -> T11 -> T12 -> T09 -> T13 -> T14 -> T15 -> T16 -> T19 -> T20 -> T17 -> T18a -> T18b -> T18c -> T21a -> T21b -> T21c -> T21d -> T18 -> T22 -> T23a -> T23b -> T24a -> T24b -> T25a -> T25b -> T26a -> T26b -> T26c (due before 2026-12-14) -> T28a -> T28b -> T28c -> T29a -> T29b -> T27a -> T27b -> T27c -> T27d -> T27e1 -> T27f -> T29c1 -> T29c2 -> T30 -> T27e2 -> T31 -> T32a -> T32b -> T32c -> T32d -> T33a -> T33b -> T32b -> T32c -> T32d -> T32e (Volodymyr 2026-11-30: T33 first, then back to T32b) -> T34 -> T35a -> T35b (asked by the producer, its ADR 014) -> T36a -> T36b (asked by the producer, its T27) -> T37 -> T38 (asked by the producer) -> T39 -> T40 (asked by the producer) -> T41 -> T42 -> T43 (asked by the producer) -> T44 (found by history-en) -> T45 (found by history-en) -> T46 -> T47 -> T48 -> T49.
First useful vertical slice after T11: Telegram text to approval to LinkedIn.
