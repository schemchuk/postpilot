# 031. TikTok through Buffer

Status: ACCEPTED (Volodymyr, 2026-12-29: "подивись рішення хендмейку і давай зробимо в тебе так само").
Amends ADR 026 decision 5 and its amendment 2026-12-21, ADR 027 decision 5 (TikTok notices).

## Context

TikTok refused our own app (ADR 026 amendment 2026-12-21), so every TikTok video lands in an inbox and
Volodymyr posts it by hand: the daily hivewood reel and the history-en Shorts. (The beekeeper factory is
retired since 2026-12-17.) He asked for videos that publish themselves, the way `handmake` does it since 2026-12-29 (its ADR 017).

## Options

1. Keep the inbox drafts. Free and direct, but a daily chore.
2. Submit our app again. Refused as personal use, and that has not changed.
3. **Buffer** (chosen). Its app is approved by TikTok. The free plan has the API: 3 channels, 1 key,
   2,000 requests per 30 days with two channels; one video takes about 10.

## Decision

1. **Which accounts.** `BUFFER_API_KEY` and `BUFFER_TIKTOK_CHANNELS`
   (`tiktok-plitkivtsi=<id>,tiktok-hearsay=<id>`). A listed account is posted by Buffer
   (`BufferTikTokChannel`); an account that is not listed, or a missing secret, means the inbox draft as
   before. Listed: `tiktok-plitkivtsi` (hivewood, `@plitkivtsi`) and `tiktok-hearsay` (history-en,
   `@volodymyr.shemchuk`, since 2026-12-18 the brand Hearsay & Stone). **Not listed: `tiktok`**, the channel
   of his own `/work` videos and of the factory. It is the same TikTok account as `tiktok-hearsay`, so a German
   video of his would go public on the English history channel; it stays a draft. The core and the
   publisher do not change (ADR 002).
2. **Public at once.** `createPost` with `automatic` and `shareNow`. Approval does not change (ADR 025):
   `auto` projects go out at release time, `tap` projects after his Approve. The TikTok
   privacy row belongs to `TIKTOK_MODE=direct`, which cannot be combined with Buffer.
3. **Same content rules as ADR 026.** The caption with the account's own AI label line, TikTok's AI flag
   (`isAiGenerated`) from the item, frame 0 as the cover. A caption over 2,200 characters (UTF-16 units,
   as Buffer counts) skips TikTok with a note; nothing is cut.
4. **Never twice** (ADR 014, ADR 026 decision 5). The ID of the uploaded video is saved before the post is
   created, the post's ID right after. A rerun with a post ID only reads its status; with a video ID it
   first asks Buffer for a post that carries that video. The match is by video, not by text, so two
   videos with the same caption both go out. An inbox draft from before the switch is never posted again.
5. **Failures.** Network errors, 5xx, rate and plan limits wait for the next run, at most 24 h for a post
   Buffer does not confirm. A post Buffer calls failed goes to Telegram with Retry / Skip and the words to
   look at TikTok first: Buffer has reported published posts as failed (2026-11-08, `handmake` ADR 017).
   Only his Retry sends it again.
6. **Result.** The remote ID is TikTok's public link when Buffer knows it, so the summary (T47) carries
   the link; otherwise it says that the video is out.
7. **The key** (ADR 005) is a static GitHub Secret, not a row in `tokens`: Buffer has no refresh flow for
   personal keys. `check-tokens` asks Buffer daily for each channel and alerts on a rejected key or a
   disconnected account. The key's expiry date is in the runbook.

## Consequences

- The Approve (or the project's release time) is the last human step before the video is public.
- A third party holds the right to post to these accounts and gets the videos shortly before they are
  public. The access is withdrawn in TikTok's settings. The privacy page names Buffer.
- The Buffer account is Volodymyr's own; `handmake` keeps its own account, key and channels.
- No TikTok sounds or stickers: those need the app.
- Way back: delete the secret `BUFFER_API_KEY` while no TikTok publication is in progress. The TikTok
  tokens stay stored and renewed for that.
