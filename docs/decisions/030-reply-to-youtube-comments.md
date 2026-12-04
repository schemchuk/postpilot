# 030. Reply to YouTube comments from a project release

Status: ACCEPTED (Volodymyr, 2026-12-04; asked by the producer, its T27; H8 "так" 2026-12-04: replies may be
posted in his name, each only after his approval)

## Context

The producer (`../producer`) answers for the promotion of Volodymyr's projects (Hivewood, the
beekeeper factory); answering comments is part of it (producer spec F9, its T27). The words are
his: each project's own brain job drafts a reply in his voice and he approves every reply in the
project's bot, as with titles (ADR 029). Postpilot holds the tokens; since H7 both YouTube tokens
carry `youtube.force-ssl`, which allows `comments.insert`. Tokens never leave postpilot (ADR 025).

## Options

1. The producer or the project posts through the YouTube API itself. Copies write tokens out.
2. Volodymyr copies each approved reply into YouTube Studio. Routine work for him.
3. A project hands the approved reply over as a release, like an edit (ADR 029).

## Decision (option 3)

1. New kind `reply`. Tag `reply/<id>`, manifest v2 with `kind: "reply"` and two extra required
   keys: `target`, the tag of a reel of the same project that postpilot published on YouTube, and
   `comment`, the id of a top-level YouTube comment (comment thread) on that video.
2. One asset, `reply.txt`: the reply, 1-10,000 characters after trimming (YouTube's limit), used as
   written (R1). No AI label line: the reply is his speech, approved by him one by one; it is not a
   generated video or image (ADR 026 covers media). The label invariant (T30) gains a row saying so.
3. Only YouTube channels of the target reel. At posting, `commentThreads.list` reads the thread;
   the reply is posted (`comments.insert`, `snippet.parentId`) only when the thread belongs to the
   target's video on that channel, the comment still exists, and the channel has not answered in it
   since the release was made. Otherwise: a failure notice, nothing posted.
4. Approval as the project's: `auto` posts at `release_at`, `tap` waits for Approve. The project's
   `kinds` must list `reply` (a widening: `projects-ok`). Replies do not count against
   `max_per_day`; at most 20 replies per project per day (a reply flood looks like spam).
5. The notice shows the comment, the reply and a link to it (`watch?v=<video>&lc=<reply id>`); the
   reply id is kept. Undo: Delete in the notice (`comments.delete`, only a reply postpilot posted).
6. Intake rejects with a notice: unknown target, target of another project or without a YouTube
   publication, missing or empty `reply.txt`, `comment` not shaped like a YouTube id, unknown key.
   Quota: 1 unit to read the thread, 50 to post, 50 to delete.

## Consequences

- Publishing contract gains the `reply` kind; Hivewood and the factory learn it through the
  producer's T27.
- Tasks T36a (intake) and T36b (post on YouTube, Delete).
