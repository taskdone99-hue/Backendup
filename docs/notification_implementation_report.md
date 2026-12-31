# Notification implementation report

Priority 1 and Priority 2 push notifications, built on the existing `notifications` table,
`push_deliveries` queue and Firebase (FCM) service. No second table or service was added.

**Status:** done on a local copy. Not committed, pushed or deployed.
**Not proven yet:** delivery to a real phone. No Firebase credentials were available, so Google's side was mocked.

## What works now

- All 22 Priority 1 events work, and 13 of the 14 Priority 2 events. Two of those 13 are limited by what the app has (repost, story polls) and one isn't possible, see [Missing or limited](#missing-or-limited).
- Every event is saved in the database first and then pushed to all registered devices.
- Two new endpoints: unread count and notification details. Six new preference switches.
- Existing endpoints, fields, ids and `type` values are unchanged. New fields were added next to them.

## Priority 1

| # | Event | `event` | `type` | Before |
|---|---|---|---|---|
| 1 | New follower | `new_follower` | `follow` | existed, now without duplicates |
| 2 | Follow request received | `follow_request` | `follow_request` | existed, now without duplicates |
| 3 | Follow request accepted | `follow_accepted` | `follow` | existed |
| 4 | New post by someone I follow | `new_post` | `other` | **new** |
| 5 | New Reel by someone I follow | `new_reel` | `other` | **new** |
| 6 | Liked my post | `post_like` | `like` | **new** |
| 7 | Liked my Reel | `reel_like` | `like` | **new** |
| 8 | Commented on my post | `post_comment` | `comment` | **new** |
| 9 | Commented on my Reel | `reel_comment` | `comment` | **new** |
| 10 | Replied to my comment | `comment_reply` | `comment` | **new** |
| 11 | Mentioned me in a post | `post_mention` | `mention` | reworked: also after edits, only people who can open it |
| 12 | Tagged me in a photo or post | `post_tag`, `post_tag_request` | `tag`, `tag_request` | existed |
| 13 | Shared my post | `post_share` | `share` | **new** |
| 14 | Shared my Reel | `reel_share` | `share` | **new** |
| 15 | Mentioned me in a story | `story_mention` | `mention` | existed, now only people who can see it |
| 16 | Replied to my story | `story_reply`, `story_question_answer` | `message` | existed |
| 17 | Reacted to my story | `story_reaction` | `like` | existed, now grouped per emoji |
| 18 | Personal message | `direct_message` | `message` | existed |
| 19 | Group message | `group_message` | `message` | existed, own switch now |
| 20 | Mentioned me in a group chat | `group_mention` | `mention` | **new** |
| 21 | Message request | `message_request` | `message` | **new** as an event, once per request |
| 22 | Message request accepted | `message_request_accepted` | `message` | **new** |

## Priority 2

| # | Event | `event` | `type` | Before |
|---|---|---|---|---|
| 1 | Saved my post | `post_save` (also `reel_save`, `video_save`) | `other` | **new** |
| 2 | Shared or reposted my content | `post_share`, `reel_share`, `video_share`, `story_reshare` | `share` | **new**; there is no repost button |
| 3 | Remixed my Reel | `reel_remix` | `other` | **new** |
| 4 | Used my original audio | `audio_used` | `other` | **new** |
| 5 | Mentioned me in a Reel | `reel_mention` | `mention` | reworked like posts |
| 6 | Collaborated on my Reel | `collaboration_accepted`, `reel_collaborator` | `collaboration_accepted`, `other` | first existed, second **new** |
| 7 | Voted in my poll | `poll_vote` | `other` | **new**, story and chat polls |
| 8 | Replied to my poll | `poll_reply` | `message` | **new**, chat polls |
| 9 | Invited me to a group | `group_invite` | `other` | **new** |
| 10 | Mentioned me in a group post | none | | not possible, see below |
| 11 | New activity in my group | `group_activity` | `other` | **new**: name, photo, members |
| 12 | Replied to my video comment | `video_comment_reply` | `comment` | **new** |
| 13 | Reacted to my content | `comment_like`, `message_reaction`, `video_like` | `like` | **new** |
| 14 | Shared my story | `story_reshare`, `story_share` | `share` | **new** |

Existing types that were reused: `follow`, `follow_request`, `like`, `comment`, `mention`, `tag`, `tag_request`,
`share`, `message`, `other`, `collaboration_*`, `brand_collaboration_*`. No type was added.
The "X added a new story" push and mentions in comments (`comment_mention`) work as before.

## Missing or limited

| Event | Why |
|---|---|
| Mentioned me in a group post (P2-10) | Groups are chats and have no posts. Mentions in the group chat are covered by `group_mention` |
| Repost (part of P2-2) | There is no repost for posts or reels. In-app sharing and story reshares are covered |
| Replied to my poll in a story (part of P2-8) | A story has replies, not poll replies. It arrives as `story_reply` |
| Share links | Copying a link tells nobody: the server can't know whether it was shared |
| @mentions in comments on long videos | The app has no mentions there. Comments, replies and likes are covered |
| New long video by someone I follow | Not requested, so not sent. It is one more call to the same job |

## Decisions you may want to change

- **A category that is off** saves nothing and pushes nothing. That is how the existing switches worked. Only `push_enabled` keeps saving without a push. Nothing already saved is deleted.
- **One notification per action.** A reply that also mentions you, a remix that also uses your audio, or a new post that also tags you is one notification, not two.
- **Existing users who switched off Messages** also get Groups switched off once, because group messages used to follow that switch.
- **Making a private reel public later** isn't announced to followers.
- **Tags in a draft:** a request to approve a tag is sent right away, everything else when the reel is published.

## How it works

| Requirement | Solution |
|---|---|
| No duplicates | Unique index on recipient + `dedupe_key`. Retries, double taps and like/unlike/like end in one row |
| No spam | Likes, saves, shares, votes and the like from different people share one unread row ("asha and 3 others liked your post"). The push is repeated for the first three people, then at most every 10 minutes. The phone replaces the old one |
| Followers | A background job in batches of 200 with a fixed number of queries per batch. It can be interrupted and continued without telling anyone twice |
| Requests don't wait | With the background worker (the default) the request only stores the push. The worker sends it |
| FCM failures | Existing queue: temporary errors are retried, dead tokens are removed, the saved notification stays |
| Errors | A failing notification is logged and never fails the like, comment, post or message |
| Permissions | Blocked, restricted and muted people, private accounts, close friends, drafts, scheduled, deleted and hidden content are checked again right before sending |
| Hidden chat previews | Neither text nor sender is in the push or the list |
| Payload size | At most 3,800 bytes: long texts are cut, ids never |

## Database changes

All additive, applied at startup by the existing `app/schema_sync.py`, or by hand:

```bash
python -m app.schema_sync
```

| Table | Change |
|---|---|
| `notifications` | `event`, `data`, `dedupe_key`, `actor_count`, `actor_ids`; unique index `uq_notifications_user_dedupe (user_id, dedupe_key)` |
| `notification_preferences` | `posts_enabled`, `shares_enabled`, `groups_enabled`, `polls_enabled`, `remixes_enabled`, `engagement_enabled`, all on by default |
| `notification_preferences` | Once: `groups_enabled = 0` where `messages_enabled = 0` |

Building the index on a large `notifications` table takes a while: run the command at a quiet time before the new version starts.

## APIs

| Endpoint | Change |
|---|---|
| `GET /api/notifications/unread-count` | new |
| `GET /api/notifications/{notification_id}` | new |
| `GET /api/notifications` and the WebSocket | items also have `event`, `actor_username`, `actor_avatar_url`, `actor_count`, `screen`, `data` |
| `GET`, `PUT /api/notifications/preferences` | six more switches |

An item of `GET /api/notifications`:

```json
{
  "id": 101, "type": "like", "event": "post_like",
  "actor_id": 12, "actor_username": "test_user", "actor_avatar_url": "/static/avatars/test.jpg", "actor_count": 4,
  "message": "test_user and 3 others liked your post",
  "target_type": "post", "target_id": 45, "target_uid": null, "screen": "post_detail",
  "data": {"content_type": "post", "content_id": "45", "content_uid": "test_post_uid"},
  "is_read": false, "created_at": "2026-12-31T06:54:48Z"
}
```

All responses: `notification_api_response_sheet.md`. All request payloads: `notification_postman_payload_sheet.md`.

## Files

| File | Change |
|---|---|
| `app/services/notification_events.py` | new: one function per event, with its permission checks |
| `app/services/notification_service.py` | saving, grouping, preferences, follower broadcasts |
| `app/services/push_service.py` | payload limit, bulk preparation |
| `app/services/media_jobs.py` | background jobs for followers and pushes |
| `app/services/tag_service.py`, `comment_automation_service.py` | use the events |
| `app/models.py`, `app/schemas.py`, `app/schema_sync.py` | columns, fields, migration |
| `app/routers/notification_routes.py` | two endpoints |
| 15 other files in `app/routers/` | one call each where the action happens |
| `test/test_notification_events.py` | new tests |
| `test_smoke.py` | the exact list of notification fields it checks now has the six new ones |

## Tests

Complete suite: 6,013 passed, 1 failed (font rendering, failed before this work too), 2 skipped (Windows only).
58 of these are new notification tests. Postman run: 155 requests, 277 checks, 0 failed.
All with **mocked** Firebase. Real delivery: **not tested**. Details: `notification_test_report.md`.

## Before going live

1. Set `FIREBASE_CREDENTIALS_JSON` or `FIREBASE_SERVICE_ACCOUNT_FILE` (or `GOOGLE_APPLICATION_CREDENTIALS`) on the server. Without it notifications are saved but not pushed.
2. Keep `MEDIA_WORKER_THREADS` above 0 on at least one server: follower notifications are sent by that worker.
3. Test one Android and one iPhone against staging. For iPhones the APNs key must be uploaded in the Firebase console.
4. App: open screens by `screen` + ids, and replace an item when the WebSocket sends the same `id` again.
