# 028. Ukrainian factory reels on Facebook and Instagram

Status: ACCEPTED (Volodymyr, 2026-11-30; answers in interview round 5; amends ADR 024/025 release assets
and the publishing contract)

## Context

The beekeeper factory builds every episode in Ukrainian and German, but postpilot takes one video per release,
so only the German reel is handed over (`beekeeper-ai-integrator` `bible/schedule.md`). Volodymyr wants the
Ukrainian cartoon on his Facebook page and Instagram, the same accounts as today, instead of the German one.
Every other channel keeps the German reel. The factory's rule R1 (text as written, no AI rewrite) still holds.

## Options

1. Postpilot translates `post_de.txt` for FB/IG. Breaks R1 and leaves the German voice in the video.
2. The factory hands over a Ukrainian video and caption in the same release; postpilot routes them by channel.
3. A second release per language. Two items per episode, double counting against `max_per_day`, and the
   release pair has to be matched again.

## Decision (option 2)

1. A reel release may carry `video_ua.mp4` and `post_ua.txt`, and optionally `cover_ua.png`
   (otherwise `cover.png`). Limits as for `video.mp4`, `post_de.txt` (2,200 characters with the label) and
   `cover.png`. Both UA files or neither; one without the other rejects intake.
2. `instagram` and `facebook` publish the Ukrainian video, caption and cover when present. All other channels
   publish the German files unchanged.
3. Without the Ukrainian pair, `instagram` and `facebook` are skipped for that item; the Telegram intake notice
   names the reason. Other channels are not held.
4. The AI label under a Ukrainian caption is `Відео створено за допомогою ШІ / AI-generated video`
   (two newlines before it, counted in the limit). The German label is unchanged elsewhere.
5. Captions are posted verbatim, as with `post_de.txt` (R1).
6. Applies to every allowlisted project; projects without UA files simply lose FB/IG for that release.
   Today only `beekeeper` targets FB/IG.

## Consequences

- Publishing contract gets the three assets, the routing rule and the UA label; the factory is told
  (handoff to `beekeeper-ai-integrator`) before its next release so FB/IG are not skipped.
- Intake stores which video/caption/cover each channel uses; the hash check before publishing covers the UA files.
- The T30 AI-label invariant test gains the UA label for FB/IG.
- HeyGen is paused (round 5), so factory reels are the only video on FB/IG for now.

## Amendment 2026-12-12: Ukrainian accounts (Volodymyr)

His words: the Ukrainian version of the beekeeper cartoon goes out on every channel, the way the
«Плітківці» cartoons do, on the «Плітківці» channels.

1. An account (ADR 027) may carry `lang = "ua"`. Its channel publishes a reel's Ukrainian files as
   `instagram` and `facebook` do: `video_ua.mp4`, `post_ua.txt` and `cover_ua.png` (or `cover.png`).
   The caption ends with the default German label line, which the account swaps for its own
   `ai_label` (ADR 027 decision 2), so the label under a Ukrainian caption is the account's own.
2. `youtube-plitkivtsi` and `tiktok-plitkivtsi` carry `lang = "ua"`. Hivewood ships the same file
   as `video.mp4` and `video_ua.mp4` and the same text in both captions, so nothing changes for it.
3. `beekeeper` lists `youtube-plitkivtsi` and `tiktok-plitkivtsi`. Without the Ukrainian pair these
   channels are skipped like `instagram` and `facebook` (decision 3), never given the German reel.
4. A change of an account's `lang` is a policy widening: the projects guard asks for `projects-ok`.
5. Not covered yet: an `edit` release (ADR 029) for a Ukrainian account's video still reads the
   German title and caption files.

## Amendment 2026-12-18: English accounts (asked by the producer, T43)

The producer's history channel in English («Hearsay & Stone», its project `history-en`) publishes
through postpilot. Its reels are English only.

1. An account may carry `lang = "en"`. Its channel publishes `video.mp4` and `cover.png` with
   `post_en.txt`; a YouTube account takes `title_en.txt` as its title (the rules of `title_de.txt`).
   The caption ends with the default label line, which the account swaps for its own `ai_label`
   (ADR 027 decision 2). An English account must declare an English `ai_label`.
2. A reel carries `post_de.txt`, `post_en.txt` or both. Without `post_en.txt` the English accounts
   are dropped from that reel; without `post_de.txt` every channel that reads it is dropped (all but
   the English accounts, and the Ukrainian channels when the Ukrainian pair is there). The intake
   notice names the dropped channels and the missing file; a release with no channel left is rejected.
   An English account never gets the German or Ukrainian files, a Ukrainian one never the English.
3. `post_en.txt`: 5,000 bytes; 2,200 characters with the AI label when a TikTok English account is
   among the targets.
4. A channel not opened yet may be declared without a handle: its token import refuses until the
   handle is set (a widening, `projects-ok`), and the daily token check says nothing about it.
5. `history-en`: `schemchuk/hearsay-and-stone`, kind `reel` (Shorts and `format: long`), `tap`, one a
   day, channels `youtube-hearsay` and `tiktok-hearsay`.
6. Not covered yet: an `edit` release (ADR 029) for an English account's video reads the German files.
