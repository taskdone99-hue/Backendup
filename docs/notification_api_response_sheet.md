# Notification API response sheet

Examples are real responses of this code on a local test server. **All ids, names and tokens are test data.**

- Base URL: `{{base_url}}`
- Authentication: every endpoint needs `Authorization: Bearer <access token>`. Without a valid one: `401`.
- Errors: `{"message": "..."}`. Invalid input is `400`.
- Your own notifications only: somebody else's id answers `404`.

| Method | Endpoint | Purpose | Request | Response |
|---|---|---|---|---|
| GET | `/api/notifications` | List, newest first | `limit` 1-100 (20), `offset` (0) | `200` page with `total`, `unread_count`, `items` |
| GET | `/api/notifications/unread-count` | Badge number | none | `200` `{"unread_count": 3}` **(new)** |
| GET | `/api/notifications/{notification_id}` | Details | none | `200` notification **(new)** |
| PUT | `/api/notifications/{notification_id}/read` | Mark one as read | none | `200` message + notification |
| PUT | `/api/notifications/read-all` | Mark all as read | none | `200` message |
| DELETE | `/api/notifications/{notification_id}` | Delete one | none | `200` message |
| GET | `/api/notifications/{notification_id}/push-status` | What happened to its push | none | `200` status per device |
| GET | `/api/notifications/preferences` | Preferences | none | `200` 14 switches |
| PUT | `/api/notifications/preferences` | Change preferences | any of the switches | `200` 14 switches |
| POST | `/api/notifications/device-token` | Register a device | `token`, `platform` | `201` |
| DELETE | `/api/notifications/device-token` | Remove a device | `token` | `200` message |
| WS | `/api/notifications/ws?token=<access token>` | Live delivery | `{"type": "ping"}` | `connected`, `notification`, `pong` |

Existing endpoints and fields are unchanged. New fields are marked below.

## The notification object

| Field | Type | Meaning |
|---|---|---|
| `id` | int | |
| `type` | string | Existing category: `follow`, `follow_request`, `like`, `comment`, `mention`, `tag`, `tag_request`, `share`, `message`, `collaboration_*`, `brand_collaboration_*`, `moderation_warning`, `other` |
| `event` | string or null | **New.** What exactly happened, e.g. `post_like`. Null for older rows |
| `actor_id` | int or null | Who did it (the latest one when grouped) |
| `actor_username`, `actor_avatar_url` | string or null | **New.** Null when the chat hides who wrote |
| `actor_count` | int | **New.** People in a grouped notification, otherwise 1 |
| `message` | string | Text to show |
| `target_type`, `target_id`, `target_uid` | | What it's about. `target_uid` only for reels and long videos |
| `screen` | string | **New.** Where a tap leads |
| `data` | object or null | **New.** Ids the screen needs, e.g. `comment_id` |
| `is_read`, `created_at` | | |

`screen` values: `chat`, `collaboration_request`, `comments`, `follow_requests`, `message_requests`, `post_detail`, `profile`, `reel_detail`, `story_viewer` and a few more for other targets.

## List notifications

`GET /api/notifications?limit=2&offset=0`, page 1: `200`

```json
{
  "total": 24,
  "unread_count": 24,
  "limit": 2,
  "offset": 0,
  "items": [
    {
      "id": 55,
      "type": "share",
      "actor_id": 2,
      "message": "test_actor added your story to their story",
      "target_type": "story",
      "target_id": 2,
      "is_read": false,
      "created_at": "2026-12-31T07:01:06Z",
      "event": "story_reshare",
      "actor_username": "test_actor",
      "actor_avatar_url": "/static/avatars/test_actor.jpg",
      "actor_count": 1,
      "screen": "story_viewer",
      "data": {
        "story_id": "2",
        "source_story_id": "1"
      }
    },
    {
      "id": 54,
      "type": "like",
      "actor_id": 2,
      "message": "test_actor reacted 👍 to your message",
      "target_type": "conversation",
      "target_id": 3,
      "is_read": false,
      "created_at": "2026-12-31T07:01:05Z",
      "event": "message_reaction",
      "actor_username": "test_actor",
      "actor_avatar_url": "/static/avatars/test_actor.jpg",
      "actor_count": 1,
      "screen": "chat",
      "data": {
        "preview": "name_and_message",
        "is_group": "true",
        "message_id": "12",
        "conversation_id": "3"
      }
    }
  ]
}
```

`GET /api/notifications?limit=2&offset=2`, page 2: `200`

```json
{
  "total": 24,
  "unread_count": 24,
  "limit": 2,
  "offset": 2,
  "items": [
    {
      "id": 51,
      "type": "comment",
      "actor_id": 2,
      "message": "test_actor commented on your video: Great vlog",
      "target_type": "video",
      "target_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
      "is_read": false,
      "created_at": "2026-12-31T07:01:03Z",
      "event": "video_comment",
      "actor_username": "test_actor",
      "actor_avatar_url": "/static/avatars/test_actor.jpg",
      "actor_count": 1,
      "screen": "comments",
      "data": {
        "comment_id": "1",
        "content_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
        "content_type": "video"
      }
    },
    {
      "id": 45,
      "type": "message",
      "actor_id": 2,
      "message": "test_actor replied to your poll",
      "target_type": "conversation",
      "target_id": 3,
      "is_read": false,
      "created_at": "2026-12-31T07:01:01Z",
      "event": "poll_reply",
      "actor_username": "test_actor",
      "actor_avatar_url": "/static/avatars/test_actor.jpg",
      "actor_count": 1,
      "screen": "chat",
      "data": {
        "poll_id": "1",
        "preview": "name_and_message",
        "is_group": "true",
        "message_id": "13",
        "conversation_id": "3"
      }
    }
  ]
}
```

There is another page while `offset + limit < total`. A grouped notification moves to the top when somebody joins it, so drop ids you already have when loading more.

`limit=500`: `400`

```json
{
  "message": "Input should be less than or equal to 100"
}
```

No token: `401`

```json
{
  "message": "Not authenticated"
}
```


## Unread count (new)

`GET /api/notifications/unread-count`: `200`

```json
{
  "unread_count": 24
}
```

Errors: `401`.

## Notification details (new)

`GET /api/notifications/{notification_id}` doesn't mark it as read: `200`

```json
{
  "id": 55,
  "type": "share",
  "actor_id": 2,
  "message": "test_actor added your story to their story",
  "target_type": "story",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31T07:01:06Z",
  "event": "story_reshare",
  "actor_username": "test_actor",
  "actor_avatar_url": "/static/avatars/test_actor.jpg",
  "actor_count": 1,
  "screen": "story_viewer",
  "data": {
    "story_id": "2",
    "source_story_id": "1"
  }
}
```

Unknown id or somebody else's: `404`

```json
{
  "message": "Notification not found"
}
```

Not a number: `400`

```json
{
  "message": "Input should be a valid integer, unable to parse string as an integer"
}
```


## Mark one as read

`PUT /api/notifications/{notification_id}/read`, no body. Doing it twice is fine: `200`

```json
{
  "message": "Notification marked as read",
  "notification": {
    "id": 55,
    "type": "share",
    "actor_id": 2,
    "message": "test_actor added your story to their story",
    "target_type": "story",
    "target_id": 2,
    "is_read": true,
    "created_at": "2026-12-31T07:01:06Z",
    "event": "story_reshare",
    "actor_username": "test_actor",
    "actor_avatar_url": "/static/avatars/test_actor.jpg",
    "actor_count": 1,
    "screen": "story_viewer",
    "data": {
      "story_id": "2",
      "source_story_id": "1"
    }
  }
}
```

Unknown id: `404`

```json
{
  "message": "Notification not found"
}
```


## Mark all as read

`PUT /api/notifications/read-all`, no body: `200`

```json
{
  "message": "Marked 23 notification(s) as read"
}
```

Errors: `401`.

## Delete a notification

`DELETE /api/notifications/{notification_id}`: `200`

```json
{
  "message": "Notification deleted successfully"
}
```

Again, or somebody else's: `404`

```json
{
  "message": "Notification not found"
}
```


## Push status

`GET /api/notifications/{notification_id}/push-status`: `200`

```json
{
  "notification_id": 55,
  "status": "sent",
  "deliveries": [
    {
      "platform": "android",
      "status": "sent",
      "error_code": null,
      "attempts": 1,
      "next_attempt_at": null,
      "sent_at": "2026-12-31T07:01:06Z"
    }
  ]
}
```

`status` is `sent`, `pending`, `failed`, `skipped` or `no_device`. `sent` means Firebase accepted it. Firebase doesn't tell whether the phone showed it. Unknown id: `404`.

## Get preferences

`GET /api/notifications/preferences`. Everything is on until changed: `200`

```json
{
  "likes_enabled": true,
  "comments_enabled": true,
  "follows_enabled": true,
  "mentions_enabled": true,
  "messages_enabled": true,
  "collaboration_requests_enabled": true,
  "push_enabled": true,
  "stories_enabled": true,
  "posts_enabled": true,
  "shares_enabled": true,
  "groups_enabled": true,
  "polls_enabled": true,
  "remixes_enabled": true,
  "engagement_enabled": true
}
```


| Switch | Covers |
|---|---|
| `follows_enabled` | Followers, follow requests, accepted requests |
| `posts_enabled` | **New.** New posts and reels of people you follow |
| `likes_enabled`, `comments_enabled` | Likes and reactions; comments and replies |
| `mentions_enabled` | Mentions and tags |
| `shares_enabled` | **New.** Shares, story reshares |
| `stories_enabled` | Everything about stories. The switch of the kind (likes, mentions, polls ...) must be on too |
| `messages_enabled` | Direct messages, message requests, reactions to messages |
| `groups_enabled` | **New.** Group messages, invitations, group activity. A group mention needs `mentions_enabled` too, otherwise it arrives as a normal group message |
| `polls_enabled` | **New.** Poll votes and replies |
| `remixes_enabled` | **New.** Remixes, use of your original audio |
| `collaboration_requests_enabled` | Collaborations, being added as a collaborator |
| `engagement_enabled` | **New.** Saves |
| `push_enabled` | Push to phones for everything |

## Update preferences

`PUT /api/notifications/preferences`. Send only what changes:
```json
{
  "likes_enabled": false,
  "posts_enabled": true
}
```

`200`

```json
{
  "likes_enabled": false,
  "comments_enabled": true,
  "follows_enabled": true,
  "mentions_enabled": true,
  "messages_enabled": true,
  "collaboration_requests_enabled": true,
  "push_enabled": true,
  "stories_enabled": true,
  "posts_enabled": true,
  "shares_enabled": true,
  "groups_enabled": true,
  "polls_enabled": true,
  "remixes_enabled": true,
  "engagement_enabled": true
}
```

Not true or false (null is refused too): `400`

```json
{
  "message": "Input should be a valid boolean, unable to interpret input"
}
```


- A category that is off: new notifications of that kind are neither saved nor pushed, as before.
- `push_enabled` off: notifications are still saved and listed, nothing is pushed.
- Notifications already saved are never removed by a preference.

## Register a device

`POST /api/notifications/device-token`. `token` is the Firebase (FCM) token, `platform` is `android`, `ios` or `web`. Register every device; all of them get the push.
```json
{
  "token": "TEST-FCM-TOKEN-second-phone",
  "platform": "ios"
}
```

`201`

```json
{
  "message": "Device token registered",
  "token": "TEST-FCM-TOKEN-second-phone",
  "platform": "ios"
}
```

Empty token: `400`

```json
{
  "message": "String should have at least 1 character"
}
```

Expo or Apple (APNs) token: `400`

```json
{
  "message": "This is an Expo push token. Send the device's Firebase (FCM) token"
}
```

Unknown platform: `400`

```json
{
  "message": "Input should be 'ios', 'android' or 'web'"
}
```


A token already registered by another account moves to this one.

## Remove a device

`DELETE /api/notifications/device-token`, before logging out:
```json
{
  "token": "TEST-FCM-TOKEN-second-phone"
}
```

`200`

```json
{
  "message": "Device token removed"
}
```

An unknown token gives the same answer. No token: `400`

```json
{
  "message": "Field required"
}
```


## Live delivery (WebSocket)

`/api/notifications/ws?token=<access token>` sends `{"type": "notification", "notification": {...}}` with the object above. A grouped notification is sent again with the same `id`: replace the item. An invalid token closes the socket with code `4401`.
