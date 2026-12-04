# 029. Edit published YouTube videos from a project release

Status: PROPOSED (2026-12-04; asked by the producer, its ADR 014; needs Volodymyr's "так")

## Context

The producer (`../producer`) answers for the promotion of Volodymyr's projects (Hivewood, the
beekeeper factory). Title, description and cover are its main levers, and they matter most for
videos already out. Postpilot holds the publishing tokens and can only upload. Since H7
(2026-12-04) both YouTube tokens (`youtube`, `youtube-plitkivtsi`) carry `youtube.force-ssl`
besides `youtube.upload`, so `videos.update` and `thumbnails.set` are allowed. Tokens never
leave postpilot (ADR 025).

## Options

1. The producer calls the YouTube API itself. Copies write tokens out of postpilot.
2. Volodymyr edits in YouTube Studio by hand. Routine work for him.
3. A project hands an edit over the same way it hands a reel: a public GitHub release that
   postpilot already scans.

## Decision (option 3)

1. New kind `edit`. Tag `edit/<id>`, manifest v2 with `kind: "edit"` and one extra required key
   `target`: the tag of a reel of the same project (`reel/<id>`) that postpilot published.
   Postpilot edits only videos it published itself, found through that reel's publications;
   a raw YouTube video id is not accepted.
2. Assets, at least one: `title.txt` (YouTube title, 1-100 characters after trimming),
   `description.txt` (the caption, limits as `post_de.txt` for YouTube), `cover.png` (limits as
   the reel cover, at most 2,097,152 bytes for YouTube). Missing ones stay as they are. Text is
   used as written (R1); channel escaping as for uploads.
3. Only YouTube channels (`youtube`, `youtube-<account>`) of the target reel. Other networks are
   out of scope until a project asks.
4. The AI label stays: a description of a reel with `ai: true` gets the account's label line
   as at upload; `status.containsSyntheticMedia` is never touched (only `snippet` is updated,
   with the current `categoryId` read first).
5. Approval as the project's: `auto` applies at `release_at`, `tap` waits for Approve. The
   project's `kinds` must list `edit` (a widening: `projects-ok`). Edits do not count against
   `max_per_day`.
6. Before the update postpilot reads the video's current title and description and keeps them
   with the edit; the Telegram notice shows old -> new and a link. Undo is a second edit release.
7. An edit whose target is unknown, unpublished on YouTube, deleted or not on this project's
   channels is rejected at intake with a notice. Quota: 50 units per update, 50 per thumbnail.

## Consequences

- Publishing contract gains the `edit` kind; Hivewood and the factory learn it through the
  producer's T25 (`producer his edit`).
- Runbook: YouTube consent scopes are `youtube.upload` + `youtube.force-ssl`.
- T30 AI-label invariant table gains the edit payload.
- Tasks T35a (intake) and T35b (apply on YouTube).
