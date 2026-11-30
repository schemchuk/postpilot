# 027. Several accounts per network

Status: PROPOSED (draft 2026-11-30, answers issue #76 from `schemchuk/hivewood` task T00; amends ADR 005
token providers, ADR 025 channel names and ADR 026 decisions 3 and 6)

## Context

Every network has exactly one account today. The video channels `youtube` (channel `shemchuk`) and
`tiktok` (`@volodymyr.shemchuk`) carry Volodymyr's own videos (S3) and the beekeeper factory's reels
(S4, ADR 024/025). Issue #76 asks for a second account per network so that a new project gets its own
audience: mixing unrelated niches in one channel confuses the recommendation algorithm and both audiences.

First case: the `hivewood` project wants the YouTube brand channel `@plitkivtsi` (same Google login as
`shemchuk`, the channel is picked on the OAuth consent screen) and the TikTok account `@plitkivtsi`.
Existing channels and the beekeeper project must keep working unchanged.

What the code assumes today:

- A token row is keyed by `provider`; the provider name equals the network (`youtube`, `tiktok`).
- `YouTubeChannel.name`/`token_provider` and `TikTokChannel.name`/`token_provider` are class constants;
  `jobs/tasks.py` builds one instance of each and reads one token per network.
- Channel names are matched literally in several places: `projects.CHANNEL_NAMES`, `store/repo.py`
  (`video_publications` for `{"youtube", "tiktok"}`), `store/project_items.py` (YouTube session recovery),
  `sources/project_release.py` (YouTube title line, TikTok row), Telegram renewal labels.
- ADR 026 fixes per-network values that are really per-account: the default YouTube title
  `Volodymyr Shemchuk · <date>`, category 28, the TikTok creator info and privacy options.

Facts that limit the design:

- One Google Cloud OAuth client can hold refresh tokens for several channels of one login; each brand
  channel gets its own token at consent. The `videos.insert` quota (100 calls per day) belongs to the
  Google Cloud project, so all YouTube accounts share it.
- One TikTok app can be authorised by several TikTok accounts; tokens are per account. The app is still
  unaudited: Direct Post works only for private accounts (`SELF_ONLY`), inbox drafts work for public ones
  (ADR 026 decision 5). About 15 posts per creator per day, counted per account.

## Decision

1. **An account is a channel.** Each extra account is its own channel named `<network>-<account>`, e.g.
   `youtube-plitkivtsi`, `tiktok-plitkivtsi`; `<account>` matches `[a-z0-9][a-z0-9-]{0,29}`. The existing
   `youtube` and `tiktok` stay the names of Volodymyr's own accounts, so no row, token or config changes
   for them and the beekeeper project. Video publications, idempotency, Retry/Skip (ADR 022), pausing
   (`PAUSED_CHANNELS`, ADR 020) and "one item per run per channel" all work per channel as today.

2. **Accounts are declared in `config/projects.toml`** next to the projects, so one file and one guard
   cover who may publish where:

   ```toml
   [accounts.youtube-plitkivtsi]
   network = "youtube"
   handle = "@plitkivtsi"
   default_title = "Плитківці · {date}"   # placeholder, Volodymyr decides
   category = 26                          # placeholder, Volodymyr decides

   [accounts.tiktok-plitkivtsi]
   network = "tiktok"
   handle = "@plitkivtsi"
   ```

   The loader rejects an account whose key does not start with its `network` and a project channel that is
   neither a built-in channel nor a declared account. `youtube` and `tiktok` are implicit accounts with
   today's values (default title `Volodymyr Shemchuk · {date}`, category 28).

3. **Who may use an account.** An extra account is used only by projects that list it in `channels`. It is
   never added to S1, S3 (own videos from `/work`) or any default channel set. A project may list
   `youtube-plitkivtsi` without `youtube`; the network's rules (titles, AI label, limits, TikTok modes)
   are the same for every account of that network.

4. **Tokens per account.** The token provider of an account is its channel name (`youtube-plitkivtsi`).
   All accounts of a network share the network's client ID and secret (one Google Cloud project, one
   TikTok app); only refresh tokens differ, stored encrypted in `tokens` as before.
   - Import: `postpilot youtube-import-token --account <name>` and `postpilot tiktok-import-token
     --account <name>`; without `--account` the command keeps its meaning for `youtube`/`tiktok`.
   - The local YouTube consent run (runbook) gets a step: pick the brand channel on the consent screen,
     then check with `channels.list?mine=true` that the token belongs to the declared `handle`; the import
     refuses a token whose channel handle differs. TikTok import checks `user/info` the same way.
   - `check-tokens` checks every declared account; alerts and `/renew` name the account
     (`TikTok @plitkivtsi`), and the signed OAuth state carries the account's provider name (the state
     format already allows `-`).

5. **Per-account values.** The default YouTube title and the category come from the account. TikTok
   creator info, privacy options and per-item TikTok settings are read and stored per (item, channel).
   `TIKTOK_MODE` stays global: in `direct` mode an unaudited app can post only to private accounts, so a
   public extra account stays in `draft` mode (inbox) like `tiktok` until the audit. The intake notice and
   the Telegram result lines name the account handle, so it is clear which channel got what.

6. **Network, not name.** Code that today compares a channel with `"youtube"` or `"tiktok"` asks the
   channel's network instead (one helper, `network_of(channel)`). The channel adapters take the account
   (name, token provider, per-account values) as constructor arguments; `jobs/tasks.py` builds one
   adapter per declared, unpaused account that has credentials.

7. **Shared limits.** The YouTube quota is shared by all YouTube accounts. A `quotaExceeded` on any
   YouTube account holds every YouTube account for the rest of the run (ADR 026 decision 8 already holds
   the item for the next run). TikTok limits are per account and need nothing new.

8. **Guard (ADR 025, T31).** `widenings()` also reports a new or changed account (`accounts.<name>: new
   account`, `accounts.<name>.network|handle: ...`), so adding an account needs the `projects-ok` label
   like adding a channel to a project.

## Consequences

- Any project can get its own YouTube or TikTok audience by one config entry plus one consent run by
  Volodymyr; no code change per account.
- Existing names, rows and tokens stay as they are; nothing migrates. The per-item TikTok settings table
  gets a `channel` column if it does not have one (one migration).
- All YouTube accounts share 100 uploads per day; at today's volume (at most a few per day) that is far.
- A second TikTok account needs the same public/private choice as the first until the audit.
- Adding the `hivewood` project itself (repo, kinds, approval, max per day) is a separate `projects.toml`
  change after this ADR, with Volodymyr's answers on approval (`tap` or `auto`) and its channels.

## Open questions for Volodymyr

1. YouTube `@plitkivtsi`: default title (used when the text has no fitting first line) and category
   (26 Howto & Style? 28 Science & Technology?).
2. TikTok `@plitkivtsi`: public (inbox drafts you finish in the app) or private (Direct Post) until the
   audit?
3. Should `hivewood` also go to LinkedIn, Threads, Instagram, Facebook (your accounts), or only to its own
   YouTube and TikTok?

## Proposed tasks (each one PR, after acceptance)

- T32a Accounts in `projects.toml`: parser, validation, `network_of()`, guard widenings; no behaviour
  change for existing channels.
- T32b YouTube per account: adapter and token manager take the account; per-account title and category;
  import with `--account` and handle check; `check-tokens`; shared quota hold.
- T32c TikTok per account: adapter, token manager, rotation, `/renew` per account, creator info and
  per-item settings per channel (migration), import with handle check.
- T32d Replace literal `youtube`/`tiktok` checks in stores, intake notice and Telegram labels by the
  network; intake notice names handles.
- T32e Runbook: consent for a brand channel and a second TikTok account; Volodymyr runs both consents for
  `@plitkivtsi`, then the `hivewood` project entry (separate PR, `projects-ok`).
