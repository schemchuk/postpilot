# Scheduled jobs

| Workflow | UTC schedule | Manual dispatch | Purpose |
| --- | --- | --- | --- |
| Poll Telegram | Webhook dispatch and hourly at :00 | `gh workflow run poll-telegram.yml` | Drain the Telegram inbox, process approvals and renewals, and retry held publications after renewal. |
| Check tokens | Daily at 07:00 | `gh workflow run check-tokens.yml` | Check or refresh tokens and send expiry alerts and renewal prompts. |
| Publish due | Friday at 09:00 | `gh workflow run publish-due.yml` | Publish approved items and resume unfinished publications when channels are configured. |

Scheduled database jobs require a database with the Postpilot migrations applied.
Use `gh run list --workflow <workflow-file>` to find a dispatched run. Job failures
send a redacted alert to the configured Telegram chat and fail the Actions run.
GitHub email delivery depends on the owner's Actions notification settings.

To rotate a credential, update its unquoted value in the gitignored `.env` from
the repository root. Replace `TELEGRAM_BOT_TOKEN` in the example with the
variable being rotated, then sync it and verify the secret name.

```sh
grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2- | tr -d '\n' | gh secret set TELEGRAM_BOT_TOKEN
gh secret list
```

Coordinate a token encryption key change with re-encryption of stored tokens
or renew those tokens with the new key. A key change also invalidates pending renewal links.

## Retry or skip a failed item

Open the Telegram **Publishing failed** message to see the errors for active
channels. After addressing the error, press **Retry**. The bot resumes publishing
in the same run and leaves any remaining own-video Reels for the next
`publish-projects` run. Channels that already published are preserved. If the item
fails again, use the buttons on the new failure message.

Press **Skip** to close the item and keep any posts already published. Both
buttons handle the state transition without a manual database update.

## Import and renew a Threads access token

Use the one-time import with a newly generated long-lived Threads access token.
From the repository root, pass the token from the unquoted `THREADS_ACCESS_TOKEN`
entry in your local `.env` to the process without echoing it:

```sh
THREADS_ACCESS_TOKEN="$(grep '^THREADS_ACCESS_TOKEN=' .env | cut -d= -f2-)" \
  postpilot threads-import-token
```

The command stores the token encrypted and records an expiry 60 days from import.
Remove the import-only entry from `.env` after success. Configure
`THREADS_APP_ID` and `THREADS_APP_SECRET` for the jobs that use Threads.
`THREADS_REDIRECT_URI` defaults to `LINKEDIN_REDIRECT_URI`. Register the effective
callback URI in the Threads app.

With Threads settings available to the job, `check-tokens` attempts refresh within
14 days of expiry. For assisted renewal, send `/renew threads` in Telegram, open
the authorization link, and send the command produced by the callback page.

## Facebook Page token

Use the Graph Page ID shown in `debug_token` under `granular_scopes[].target_ids`
for the Page permissions. The ID in a `profile.php` URL is a different ID.
For some New Pages Experience Pages, `me/accounts` returns `[]`.

From the repository root, import the unquoted `FACEBOOK_PAGE_ACCESS_TOKEN` entry
from your local `.env` without echoing it:

```sh
FACEBOOK_PAGE_ACCESS_TOKEN="$(grep '^FACEBOOK_PAGE_ACCESS_TOKEN=' .env | cut -d= -f2-)" \
  postpilot facebook-import-token
```

The command encrypts the Page token. Non-expiring Page tokens are stored with a
3650-day expiry placeholder. `check-tokens` validates the token with Meta and
alerts on missing or invalid tokens. Renewal is a manual re-import.

Set `FACEBOOK_PAGE_ID` in GitHub Secrets for both scheduled jobs:

```sh
grep '^FACEBOOK_PAGE_ID=' .env | cut -d= -f2- | tr -d '\n' | gh secret set FACEBOOK_PAGE_ID
gh secret list
```

Scheduled `publish-projects` runs skip FAILED channel publications. To include
them when selecting the oldest eligible render, run `postpilot publish-reels
--retry` or enable `retry` when dispatching the workflow manually. The job
checks any saved video ID before attempting to publish again.

## Instagram token

1. Open [Graph API Explorer](https://developers.facebook.com/tools/explorer/), select
   the `postpilot-2` app and generate a User Token with `instagram_basic`,
   `instagram_content_publish`, `pages_show_list`, `pages_read_engagement` and
   `business_management`.
2. Open the [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken/),
   inspect the token and choose **Extend Access Token**. Copy the long-lived User Token
   into the unquoted `INSTAGRAM_ACCESS_TOKEN` entry in the gitignored `.env`.
3. In Graph API Explorer, read the linked professional account ID from the Facebook
   Page's `instagram_business_account` field and set `INSTAGRAM_BUSINESS_ACCOUNT_ID`
   in `.env`.

From the repository root, import the token without echoing it and sync the account ID
for the scheduled jobs:

```sh
INSTAGRAM_ACCESS_TOKEN="$(grep '^INSTAGRAM_ACCESS_TOKEN=' .env | cut -d= -f2-)" \
  postpilot instagram-import-token
grep '^INSTAGRAM_BUSINESS_ACCOUNT_ID=' .env | cut -d= -f2- | tr -d '\n' | gh secret set INSTAGRAM_BUSINESS_ACCOUNT_ID
gh secret list
```

The import validates and encrypts the token. Its stored expiry is the earliest
nonzero value of `expires_at` and `data_access_expires_at`, or 60 days after import
if neither is set. The token checked at setup had `expires_at=0` and a data-access
expiry about 90 days out. Re-import a new long-lived token before data access
expires. `check-tokens` alerts within 14 days of the stored expiry.

Meta marks **API setup with Facebook login** as legacy. It continues to work and
receives no new features. The API quota verified at setup was 100 posts per 24 hours.

## Traffic snapshots

The `snapshot-traffic` workflow runs daily at 07:30 UTC and supports manual
dispatch. It reads repositories from `posted_repos` and refreshes cumulative
clicks for stored short links. Configure `SHORTIO_API_KEY` and `SHORTIO_DOMAIN`
for Short.io. Provide a GitHub token with push access to the tracked repositories
as the `GH_TRAFFIC_TOKEN` Actions secret or `GITHUB_TOKEN` for local runs.
The repository owner defaults to `schemchuk` and can be overridden locally with
`GITHUB_OWNER`.

GitHub views and clones use today's UTC row when available and otherwise use
the latest available row. Snapshots are stored under the UTC run date. Rerunning
the workflow on the same date overwrites that day's values. Individual failures
are logged, and a run with tracked targets and zero successful snapshots sends
a job failure alert.

### Avatar video

`postpilot render-video` checks the monthly cap and HeyGen wallet, then renders
at most one eligible German post. The Friday workflow runs at 10:00 UTC.
Approve or reject the labelled video in Telegram. Videos exceeding 50 MB stay
READY and trigger a text alert.

Use `postpilot render-video --retry` to retry the oldest eligible FAILED render
once after checking HeyGen for any charge or completed render from the previous
attempt. Investigate alerts for RENDERING rows before making any manual changes.

## Engagement monitoring

`poll-engagement` runs every ten minutes. Run it manually with
`gh workflow run poll-engagement.yml` or `postpilot poll-engagement`.
For LinkedIn, set the `IMAP_USER` and `IMAP_PASSWORD` GitHub Secrets to the mailbox address and Gmail app
password. The local command also supports an optional `IMAP_HOST` (default `imap.gmail.com`).
The first run and any mailbox UIDVALIDITY change skip existing notifications.
Threads replies are read for posts published in the last 14 days using the existing stored
Threads token with `threads_read_replies` and require no extra secret.

The GitHub watch polls public repositories for `GITHUB_OWNER` (default `schemchuk`).
On first sight, it records existing stars and forks without Telegram notifications.
Later polls fetch each list only when its count changes, up to ten pages per list.
Counts are stored as JSON in
the `github_watch` key of `bot_state`. To rebaseline on the next poll, run
`DELETE FROM bot_state WHERE key = 'github_watch';`. Existing engagement rows are retained.

Each run clears comment text, actor names and reply drafts older than 90 days before
polling sources, even when no source is configured. Event rows remain for counts.

Send `/stats` in Telegram to see 30-day engagement and publication counts, short-link
click totals and recent clicks, and the latest GitHub traffic snapshot. The
`poll-telegram` job answers this command.

### Releases waiting for approval (`/pending`, T45)

Send `/pending` to get every project release that still waits for an Approve (reels,
edits and replies of `tap` projects) as one message at the bottom of the chat, oldest
release time first: project, tag, title, release time in Kyiv time, channels. Each line has
**Approve** and **Reject**; with two or more there is **Approve all N**. The list takes
over those previews: a press on the old preview answers "This preview was sent again
below". A release changed or handled since the list was sent is skipped and named. A reel
for the own `tiktok` account whose privacy is not chosen yet is listed without buttons and
is approved on its preview. At most 20 releases are listed; send `/pending` again after
them. When `project-intake` takes in two or more previews of one project in a run, it
sends the same list once.

The command is in the bot's menu (the `/` button). Set the menu after a change to
`BOT_COMMANDS` in `src/postpilot/cli.py`: `uv run postpilot set-bot-commands`.

### Reply to comments from Telegram

Tap **Send** on a Threads comment to approve and publish the displayed reply.
After sending, the message shows the reply link (or the original post link) and
keeps the **Open post** button. Use Telegram **Reply** on the engagement message
to replace its draft with your own text. Threads replies fit up to 500 characters.
**Another variant** generates a fresh draft. Both edits are blocked while a reply
is sending or after it has been sent. LinkedIn replies are still copied manually.

**Send uncertain** means the bot could not confirm publication. Press **Send**
again after five minutes so the bot can check the saved container before retrying.
If Telegram reports that the token lacks `threads_manage_replies`, follow
[Import and renew a Threads access token](#import-and-renew-a-threads-access-token)
to re-authorize with `/renew threads`, grant `threads_manage_replies`, and send
the callback command in Telegram before retrying.

## Weekly GitHub draft

`draft-weekly` runs Wednesday at 18:00 Europe/Berlin via cron-job.org, with a Wednesday
17:00 UTC GitHub fallback. The job previews the German and Ukrainian variants in Telegram
for approval before Friday's publication.

- No eligible public project: Telegram reports “No weekly post this week: no new public
  project with commits.” If active projects were already posted, the message lists them
  and points to `/series`.
- Model skip: Telegram reports “No weekly post this week (<repo>): <reason>” and confirms
  the series ended when applicable.

Manual workflow dispatch generates a draft only when the current Berlin week has no
`weekly_drafts` row. If the saved draft is awaiting approval, dispatch resends its Telegram
preview from the stored variants. **Regenerate** uses the saved GitHub facts and sends a
new preview on success. If regeneration fails, Telegram reports the failed step and
resends the previous draft. If a poll is interrupted, the next poll that opens the
database restores the draft to approval and resends its preview.

Repository selection counts up to 100 commits per repository from the last seven days.
Generation sees up to 20 commit messages and the count, which also appears in the preview.

- `/series` shows the active series, its next part and the queued series, or lists previously posted repositories.
- `/series_start <repo> [parts]` starts a series about a public, unarchived, non-fork repository
  owned by `GITHUB_OWNER`. Use 2–10 parts or omit the number for an open-ended series.
- `/series_stop` stops the active series.
- `/series_next <repo> [parts]` queues one series behind the active one (same repo checks). It starts
  in the same transaction that ends the active series (last part published, skipped by the model, or
  `/series_stop`). `/series` shows it; `/series_next_cancel` removes it.

## Telegram webhook (ADR 021)

1. Import this repository as a Vercel project with `main` as the production branch and the repository
   root as the project root. The WSGI entry point is configured in `pyproject.toml`. The webhook URL is
   the root path of the production deployment, for example `https://<production-domain>/`.
   Telegram must be able to POST to that URL without Vercel authentication.
2. Set these Vercel environment variables for **Production** and deploy.

   | Variable | Value |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | Approval bot token |
   | `TELEGRAM_WEBHOOK_SECRET` | Random Telegram webhook secret, for example from `openssl rand -hex 32` |
   | `DATABASE_URL` | Postgres connection URL for the Actions database |
   | `TELEGRAM_CHAT_ID` | Allowed user's numeric private chat ID |
   | `GITHUB_DISPATCH_TOKEN` | Fine-grained PAT scoped to `postpilot` with Actions read/write |
   | `GITHUB_REPOSITORY` | Optional `owner/repo`, defaults to `schemchuk/postpilot` |

3. Dispatch `gh workflow run poll-telegram.yml` on the updated `main` and wait for success so the inbox
   migration is applied before registering the webhook. Edit the cron-job.org `poll-telegram` job
   (8905864) to run hourly at minute 00 UTC.
4. From the repository root, substitute the production domain below and run the commands. Keep the
   bot token and webhook secret as unquoted values in the local gitignored `.env`.
   The commands pass curl configuration on stdin to keep credentials out of curl's arguments.

   ```sh
   webhook_url='https://<production-domain>/'
   {
     printf 'url = "https://api.telegram.org/bot%s/setWebhook"\n' \
       "$(grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2-)"
     printf 'data-urlencode = "url=%s"\n' "$webhook_url"
     printf 'data-urlencode = "secret_token=%s"\n' \
       "$(grep '^TELEGRAM_WEBHOOK_SECRET=' .env | cut -d= -f2-)"
   } | curl --silent --show-error --fail --config - \
     --data-urlencode 'allowed_updates=["message","callback_query"]'

   printf 'url = "https://api.telegram.org/bot%s/getWebhookInfo"\n' \
     "$(grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2-)" |
     curl --silent --show-error --fail --config -
   ```

   Check that `ok` is true, `result.url` matches the production URL, and `allowed_updates` lists
   `message` and `callback_query`. Press three approval buttons and verify each receives
   `Received, working on it` and is handled by the next run.

For rollback, delete the webhook while retaining Telegram's pending updates.

```sh
printf 'url = "https://api.telegram.org/bot%s/deleteWebhook"\n' \
  "$(grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2-)" |
  curl --silent --show-error --fail --config - --data 'drop_pending_updates=false'
```

Run the inbox consumer on `main` until pending inbox rows are handled. Revert T23b to restore
`getUpdates`, then return the cron-job.org job to every five minutes.

## External schedule trigger (cron-job.org)

GitHub `schedule` is unreliable for this repository (ADR 017), so cron-job.org dispatches the
workflows. Each cron-job.org job: URL
`https://api.github.com/repos/schemchuk/postpilot/actions/workflows/<file>/dispatches`, method
POST, body `{"ref":"main"}`, headers `Authorization: Bearer <PAT>`,
`Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`,
`Content-Type: application/json`, `User-Agent: postpilot-cron` (without it GitHub answers 403), timezone UTC unless specified below, failure notifications on.

| Workflow file | Schedule (UTC unless specified) |
|---|---|
| poll-telegram.yml | hourly at :00 (`0 * * * *`) |
| poll-engagement.yml | every 30 minutes |
| publish-projects.yml | hourly at :00 (`0 * * * *`) |
| check-tokens.yml | daily 07:00 |
| snapshot-traffic.yml | daily 07:30 |
| draft-weekly.yml | Wednesday 18:00 Europe/Berlin (job timezone Europe/Berlin) |
| publish-due.yml | Friday 09:00 |
| render-video.yml | Friday 10:00 (PAUSED since 2026-11-30: workflow and cron job disabled) |

The jobs were created on 2026-11-20 through the cron-job.org REST API (https://docs.cron-job.org/rest-api.html):
API key `CRONJOB_API_KEY` in `.env` only (created in cron-job.org Settings -> API keys, no IP limit;
100 API requests a day). `GET /jobs` lists them; `GET /jobs/<id>` returns the headers including the
PAT, so never print that response. To change all jobs (e.g. a new PAT), read one job, edit its
`extendedData.headers` in memory and `PATCH /jobs/<id>` each job. Job IDs: poll-telegram 8905864,
poll-engagement 8905882, `publish-projects.yml` 8906005, check-tokens 8906007,
snapshot-traffic 8906009, publish-due 8906013, render-video 8906015.

Keep the intervals: the Neon free plan has 100 CU-hours a month and every database run keeps the
compute awake ~6 minutes (ADR 017 decision 5). Each `poll-telegram` run opens the database
to check the inbox and perform scheduled duties. Check Neon usage in the Neon console (Billing / Usage).

PAT `postpilot-cron-dispatch`: fine-grained, resource owner `schemchuk`, only repository `postpilot`,
Repository permissions Actions: Read and write, created 2026-11-20 without an expiry date (cannot be
changed afterwards; regenerate with an expiry if wanted). A 403 from GitHub means a missing
`User-Agent` header or a missing Actions permission. It is stored only in cron-job.org. Renewal: create a new PAT
the same way, replace the header in every cron-job.org job, delete the old PAT. Check with
`gh run list --workflow poll-telegram.yml -L 5` (hourly dispatches and dispatches from the webhook).

## LinkedIn profile advisor

- `/profile <text>` replaces the profile. `/profile_add <text>` appends on a new line.
  Use several messages if needed, up to 20,000 characters total.
- `/profile_clear` deletes the profile text from the database. It is stored as plain text
  in PostgreSQL in `bot_state` under `linkedin_profile`.
- `/advise` sends the stored profile and public GitHub repository data to Claude, then
  returns a dated Markdown file in Telegram. The advisor never edits LinkedIn or publishes
  drafts. Each poll processes approvals and attempts publishing before generating advice.
  If advice fails, the bot attempts to reply `Advice failed` and the job still exits 0
  unless another part of the poll fails.

## YouTube Shorts setup (connector)

One-time setup for the YouTube Shorts channel. The channel adapter follows its
own ADR and task. A vertical video up to 3 minutes is
classified as a Short by YouTube automatically; the API has no Shorts flag.

1. Channel: Google account that owns the YouTube channel `shemchuk`
   (https://www.youtube.com/account).
2. Intermediate features (custom thumbnails, needed for factory covers):
   YouTube Studio -> Settings -> Channel -> Feature eligibility ->
   "Intermediate features" -> verify by phone. Advanced features are not needed.
3. Google Cloud project `postpilot` under the same account
   (https://console.cloud.google.com/projectcreate, no organization).
4. Enable "YouTube Data API v3" in that project
   (https://console.cloud.google.com/apis/library/youtube.googleapis.com).
5. OAuth consent screen (Google Auth Platform): External, app name `postpilot`,
   scopes `youtube.upload` (covers `videos.insert` and `thumbnails.set`; for a
   Short set the thumbnail after processing has succeeded) and `youtube.force-ssl`
   (`videos.list` and `videos.update` for edit releases, ADR 029; `commentThreads.list`,
   `comments.list`, `comments.insert` and `comments.delete` for reply releases, ADR 030; both tokens
   re-consented with both scopes 2026-12-04). A token without `youtube.force-ssl`
   still uploads; an edit then fails with "token lacks the youtube.force-ssl scope":
   consent again with both scopes and import the token.
   Publish the app to "In production": in "Testing" refresh tokens expire after
   7 days. The app stays unverified; the owner clicks through the
   "unverified app" warning once. Google verification is not needed for one user;
   ignore the "Your app requires verification" banner. Publishing needs Branding:
   home page `https://schemchuk.github.io/postpilot/`, privacy policy
   `https://schemchuk.github.io/postpilot/privacy/` (both in `site/`), authorized
   domain `schemchuk.github.io`, no logo (a logo triggers verification).
6. OAuth client: type "Desktop app"; Volodymyr puts the client ID and secret in
   `.env` as `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`.
7. Refresh token: one local loopback consent run (PKCE, `access_type=offline`,
   `prompt=consent`), stored in `.env` as `YOUTUBE_REFRESH_TOKEN`. A repo command
   for re-consent comes with the channel task.
8. Run `postpilot youtube-import-token` with `YOUTUBE_REFRESH_TOKEN` exported in
   the environment to store it encrypted in the database. Repeat after re-consent;
   `check-tokens` checks refresh daily and alerts if consent must be renewed.

Done 2026-11-26: project `postpilot-515916`, client `postpilot-desktop`, app in
production, refresh token in `.env` (refresh checked). Intermediate channel
features (step 2) still to confirm. Not yet in GitHub Secrets.

Quota (checked 2026-11-26): `videos.insert` has its own bucket of 100 calls per
day; other calls share 10,000 units per day. Uploads from unverified API
projects are not restricted to private, so no YouTube API audit is needed; the
audit form (https://support.google.com/youtube/contact/yt_api_form) is only for
more quota. An edit release costs 1 unit to read the video, 50 for the update and
50 for a cover, per channel; on a quota error the edit waits for the next run.

Edit stuck or failed (ADR 029): `SELECT project, id, state, error, old_values FROM
project_edits ORDER BY updated_at DESC LIMIT 5;`. `old_values` holds each channel's
title and description before the edit (`applied` true once that channel is done).
`APPLYING` after a crashed run resumes by itself in the next run.

A reply release (ADR 030) costs 1 unit to read the thread, 1 a page of its replies
(read only when the thread has replies), 50 to post and 50 to delete. At most 20
replies a project per Berlin day; the rest wait for the next day.

Reply stuck or failed: `SELECT project, id, state, channel, reply_id, error FROM
project_replies ORDER BY updated_at DESC LIMIT 5;`. `POSTING` after a crashed run
resumes in the next run; it reads the thread first, so a reply that already reached
YouTube fails as "already answered" instead of being posted twice. Delete in the
posted notice queues `comments.delete` for the next `publish-projects` run.

## Extra accounts (ADR 027, done 2026-11-30 for `@plitkivtsi`)

YouTube brand channel: a local loopback consent (Desktop client from `.env`, PKCE,
`access_type=offline`, `prompt=consent select_account`, scopes `youtube.upload` and
`youtube.force-ssl`); on the consent
screen pick the brand channel, not `shemchuk`. `youtube-import-token --account <name>` checks the
handle with `channels.list?mine=true`, which `youtube.upload` alone does not allow (403
insufficientPermissions). On that 403 the command still stores the token (after a working refresh)
and prints "handle NOT checked": make sure the brand channel was picked on the consent screen; the
channel shows on the first upload (Volodymyr 2026-11-30). Any other lookup failure, or a different
handle when the scope allows the lookup, still refuses the token.

TikTok: the account must be a target user of sandbox `postpilot-test` (developer portal ->
Sandbox -> Sandbox settings -> Target users -> Add account). `@plitkivtsi` logs in by phone (the
old `@lumara48` account, no email). Consent URL from `TikTokTokenManager(..., "<account>",
"@handle").renewal_url(state)`; the callback page shows `/renew <code> <state>`; exchange the code
locally with `complete_renewal(code)` (the bot rejects an unsigned state), which checks the handle.

Then `[accounts.*]` and the project in `config/projects.toml` (PR with `projects-ok`) and
`postpilot check-tokens`.

Hearsay & Stone (T43, history-en): `youtube-hearsay` is the brand channel Hearsay & Stone
(`@HearsayStone`, `UCcMyG9WpkiXdGwqAjgrqF4Q`, opened 2026-12-18); its token comes from the consent above,
picking Hearsay & Stone, then `youtube-import-token --account youtube-hearsay`. `tiktok-hearsay` is
`@volodymyr.shemchuk` with its own token: consent as above for the account `tiktok-hearsay`,
logged in as `@volodymyr.shemchuk`. Until both tokens exist, history-en items wait (held).

## TikTok through Buffer (ADR 031)

Connected 2026-12-29. Videos for the accounts in `BUFFER_TIKTOK_CHANNELS` go public by themselves. Volodymyr's own free Buffer
account: https://publish.buffer.com. The free plan has 3 channels and 1 API key.

1. Connect an account: https://publish.buffer.com/settings/channels -> TikTok, logged in to TikTok as that
   account. Posting must be automatic, not by reminder.
2. Key: https://publish.buffer.com/settings/api, all scopes (`assets:write` is needed for uploads), the
   longest expiry. Put it into `.env` as `BUFFER_API_KEY`.
   Current key: created 2026-12-29 for 1 year, **expires 2027-12-29**. The free plan has one key, so renewing
   means replacing it: new key into `.env`, then step 4.
3. Channel IDs (prints no secret):

   ```sh
   python3 - <<'PY'
   import json, urllib.request
   key = next(l.split("=", 1)[1].strip() for l in open(".env") if l.startswith("BUFFER_API_KEY="))
   def ask(query):
       request = urllib.request.Request("https://api.buffer.com", json.dumps({"query": query}).encode(),
           {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "postpilot"})
       return json.load(urllib.request.urlopen(request))["data"]
   for org in ask("{ account { organizations { id } } }")["account"]["organizations"]:
       for c in ask('{ channels(input: {organizationId: "%s"}) { id service name externalLink isDisconnected } }'
                    % org["id"])["channels"]:
           print(c)
   PY
   ```

   Compare the name and link with the account before writing
   `BUFFER_TIKTOK_CHANNELS=tiktok-plitkivtsi=<id>,tiktok-hearsay=<id>` into `.env`. `tiktok-plitkivtsi` is
   `@plitkivtsi` (hivewood), `tiktok-hearsay` is `@volodymyr.shemchuk`, now Hearsay & Stone (history-en). Do
   not list `tiktok` (his own `/work` videos): it is the same account as `tiktok-hearsay`, and his videos
   would go public on the history channel.
4. Copy both to GitHub Secrets (used by `publish-projects` and `check-tokens`):

   ```sh
   for name in BUFFER_API_KEY BUFFER_TIKTOK_CHANNELS; do
     grep "^${name}=" .env | cut -d= -f2- | tr -d '\n' | gh secret set "$name"
   done
   ```

`check-tokens` alerts daily when the key is rejected or an account is disconnected. "Buffer reports the post
as error": look at TikTok first; Skip if the video is there, Retry if it is not. Back to inbox drafts:
`gh secret delete BUFFER_API_KEY` while no TikTok publication is in progress.

## TikTok setup (connector)

Account `@volodymyr.shemchuk` (created 2026-11-26, Google sign-in). Developer app
"Shemchuk Postpilot" (name `postpilot` was taken), individual owner, type Other,
category Productivity, icon `docs/img/postpilot-icon-1024.png`.

- URLs (verified by URL prefix `https://schemchuk.github.io/postpilot/`, signature
  file `site/tiktok*.txt`): website `/`, terms `/terms/`, privacy `/privacy/`.
- Products: Login Kit (Web redirect `https://schemchuk.github.io/postpilot/callback/`,
  the page shows `/renew <code> <state>`), Content Posting API with Direct Post on.
  Scopes `user.info.basic`, `video.publish`, `video.upload`. No pull_by_url domain;
  uploads use FILE_UPLOAD.
- Production: submitted 2026-12-02, NOT APPROVED 2026-12-21 (personal use; website
  not on an own domain). Not resubmitted: TikTok stays in `draft` mode (ADR 026
  amendment 2026-12-21). `.env`: `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`.
- Sandbox `postpilot-test` (cloned from the draft), target user
  `volodymyr.shemchuk`. `.env`: `TIKTOK_SANDBOX_CLIENT_KEY`,
  `TIKTOK_SANDBOX_CLIENT_SECRET`, `TIKTOK_SANDBOX_REFRESH_TOKEN` (365 days; access
  token 24 h). Checked 2026-11-26: all three scopes granted, `creator_info/query` ok;
  Direct Post test (FILE_UPLOAD, one chunk, `SELF_ONLY`) reached `PUBLISH_COMPLETE`
  after the account was switched to private (public account: 403
  `unaudited_client_can_only_post_to_private_accounts`).

Limits from the docs (2026-11-26): unaudited clients post only `SELF_ONLY` and the
account must be private at posting time; audited review rejects apps "for private or
personal use", so approval is uncertain. Draft upload (`video.upload`) lands in the
TikTok inbox, caption and cover are set in the app, at most 5 pending shares per
24 h. Direct Post supports `is_aigc` and `video_cover_timestamp_ms`; about 15 posts
per day per creator. UX rules for review: no preselected privacy, comment, duet or
stitch settings.

### TikTok tokens

1. Set `TIKTOK_ENV=sandbox` in `.env` and fill in the three `TIKTOK_SANDBOX_*`
   values listed above. Run `postpilot tiktok-import-token` from the repository
   root. It exchanges the supplied refresh token once and stores the returned
   refresh token encrypted in the database. The command prints the account's
   `open_id`, scopes and refresh expiry date. Remove the import-only refresh
   token from `.env` after a successful import.
2. For assisted renewal, send `/renew tiktok` to the bot, open the Login Kit
   link, and send the `/renew <code> <state>` command shown on the callback
   page. The daily `check-tokens` job also offers renewal when the refresh
   expiry is within 30 days or a refresh fails.
3. To switch to production, set `TIKTOK_ENV=production` locally and in GitHub
   Secrets with the production `TIKTOK_CLIENT_KEY` and `TIKTOK_CLIENT_SECRET`
   configured. The database holds one TikTok grant. Import with
   `TIKTOK_REFRESH_TOKEN` or renew via Telegram to replace the sandbox grant.
   Use the same environment for local commands and both cloud jobs.

From the repo root, copy the configured sandbox settings to GitHub Secrets
for both `check-tokens` and `poll-telegram`:

```sh
for name in TIKTOK_ENV TIKTOK_SANDBOX_CLIENT_KEY TIKTOK_SANDBOX_CLIENT_SECRET; do
  grep "^${name}=" .env | cut -d= -f2- | tr -d '\n' | gh secret set "$name"
done
gh secret list
```

For production use the same command with `TIKTOK_ENV TIKTOK_CLIENT_KEY
TIKTOK_CLIENT_SECRET` in the loop.

To check inbox delivery, run `postpilot tiktok-sandbox-check /path/to/video.mp4`
with sandbox credentials and a stored sandbox grant. The command uploads once
and prints the last status and failure reason. `SEND_TO_USER_INBOX` means the
video can be opened in the TikTok app.

### Scan a project release

The `publish-projects` workflow scans enabled projects every 15 minutes. To scan one
project sooner, open **Actions → project-intake → Run workflow** and enter its key
from `config/projects.toml`. The dispatch scans the configured public repository
for `reel/*` and `post/*` releases with `manifest.json`.

An automatic intake notice shows whether a reel was added, replaced or unchanged.
For tap approval, review the cover and channel texts, then select **Approve** to
schedule the reel or **Reject** to skip it. If the release time has passed, an
approved reel can publish on the next run. **Already handled** means the item has
already been acted on or the button belongs to an older preview.

A **rejected** notice explains a validation error or refused replacement. It is
sent once for each distinct fingerprint of the release. A **daily limit** notice
means the item remains approved and waits until the next Berlin day. Disabled
projects are held and reported once per Berlin day. If the project configuration
is invalid, project publishing is held while own-video reels continue.
