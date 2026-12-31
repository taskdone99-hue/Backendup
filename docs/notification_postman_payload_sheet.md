# Notification payload sheet

One section per event. **All ids, UIDs, names and tokens are test data.**

How these examples were made: each request was sent to this code running on a local MySQL
server. The responses, database rows and FCM messages are what the server produced. Only the
call to Google was replaced, so they show what is *sent* to Firebase, not that a phone received it.

The same requests are in `Backendup_Notifications_Postman_Collection.json`
(environment: `Backendup_Notifications_Postman_Environment.json`).

## Test accounts

| Name | Variable | Id here | Account |
|---|---|---|---|
| owner | `owner_token` | 1 | public, receives most notifications |
| actor | `actor_token` | 2 | follows the owner |
| third | `third_token` | 3 | the owner doesn't follow this one |
| private | `private_token` | 4 | private account |

## The FCM `data` payload

FCM allows only strings. Compatible with the example in the request, with these differences:

| Key | Meaning |
|---|---|
| `type` | The existing category (`like`, `comment`, `follow` ...). **Kept**, because released apps read it. New-story pushes still say `story` |
| `event` | Exactly what happened (`post_like`). This is what the example calls `type` |
| `screen` | Where to go |
| `target_type`, `target_id` | Existing keys. `target_id` is the UID for reels and long videos, the number for everything else |
| `target_uid` | Reels and long videos |
| `content_type`, `content_id`, `content_uid` | The post, reel, video or story it's about. Reels and long videos only have `content_uid` |
| `actor_id`, `actor_username`, `actor_avatar` | Left out when the chat hides its previews |
| `message` | The same text as in the list |
| `notification_id` | Open or mark it with this |
| `comment_id`, `parent_comment_id`, `conversation_id`, `message_id`, `audio_id`, `original_content_uid`, `source_story_id` | When they apply |

At most 3,800 bytes are sent (Firebase's limit is 4,096): long texts are cut, ids never.

## Overview

| Test | Event | `event` | `type` | Trigger | Recipient | `screen` |
|---|---|---|---|---|---|---|
| P1-01 | New follower | `new_follower` | `follow` | `POST /api/follow/{owner_id}` | owner | `profile` |
| P1-02 | Follow request received | `follow_request` | `follow_request` | `POST /api/follow/{private_id}` | private | `follow_requests` |
| P1-03 | Follow request accepted | `follow_accepted` | `follow` | `POST /api/follow-requests/{follow_request_id}/accept` | actor | `profile` |
| P1-04 | New post published by someone I follow | `new_post` | `other` | `POST /api/posts` | actor | `post_detail` |
| P1-05 | New Reel published by someone I follow | `new_reel` | `other` | `POST /api/reels` | actor | `reel_detail` |
| P1-06 | Someone liked my post | `post_like` | `like` | `POST /api/likes` | owner | `post_detail` |
| P1-07 | Someone liked my Reel | `reel_like` | `like` | `POST /api/likes` | owner | `reel_detail` |
| P1-08 | Someone commented on my post | `post_comment` | `comment` | `POST /api/posts/{post_id}/comments` | owner | `comments` |
| P1-09 | Someone commented on my Reel | `reel_comment` | `comment` | `POST /api/reels/uid/{reel_uid}/comments` | owner | `comments` |
| P1-10 | Someone replied to my comment | `comment_reply` | `comment` | `POST /api/comments/{comment_id}/reply` | actor | `comments` |
| P1-11 | Someone mentioned me in a post | `post_mention` | `mention` | `POST /api/posts` | actor | `post_detail` |
| P1-12 | Someone tagged me in a photo or post | `post_tag` | `tag` | `POST /api/posts/{post_id}/tags` | actor | `post_detail` |
| P1-13 | Someone shared my post | `post_share` | `share` | `POST /api/share/internal` | owner | `post_detail` |
| P1-14 | Someone shared my Reel | `reel_share` | `share` | `POST /api/share/internal` | owner | `reel_detail` |
| P1-15 | Someone mentioned me in a story | `story_mention` | `mention` | `POST /api/stories` | actor | `story_viewer` |
| P1-16 | Someone replied to my story | `story_reply` | `message` | `POST /api/stories/{story_id}/reply` | owner | `story_viewer` |
| P1-17 | Someone reacted to my story | `story_reaction` | `like` | `POST /api/stories/{story_id}/react` | owner | `story_viewer` |
| P1-18 | Someone sent me a personal message | `direct_message` | `message` | `POST /api/chat/conversations/{dm_id}/messages` | actor | `chat` |
| P1-19 | Someone sent a group message | `group_message` | `message` | `POST /api/chat/conversations/{group_id}/messages` | owner | `chat` |
| P1-20 | Someone mentioned me in a group chat | `group_mention` | `mention` | `POST /api/chat/conversations/{group_id}/messages` | owner | `chat` |
| P1-21 | Someone sent me a message request | `message_request` | `message` | `POST /api/chat/conversations/{request_dm_id}/messages` | owner | `message_requests` |
| P1-22 | Someone accepted my message request | `message_request_accepted` | `message` | `POST /api/chat/conversations/{request_dm_id}/accept` | third | `chat` |
| P2-01 | Someone saved my post | `post_save` | `other` | `POST /api/saved` | owner | `post_detail` |
| P2-02 | Someone shared or reposted my content | `post_share` | `share` | `POST /api/share/internal` | owner | `post_detail` |
| P2-03 | Someone remixed my Reel | `reel_remix` | `other` | `POST /api/reels/uid/{reel_uid}/audio-remix` | owner | `reel_detail` |
| P2-04 | Someone used my original Reel audio | `audio_used` | `other` | `POST /api/reels` | owner | `reel_detail` |
| P2-05 | Someone mentioned me in a Reel | `reel_mention` | `mention` | `PUT /api/reels/uid/{reel_uid}/metadata` | actor | `reel_detail` |
| P2-06 | Someone collaborated on my Reel | `collaboration_accepted` | `collaboration_accepted` | `POST /api/creator-collaborations/{collaboration_id}/accept` | owner | `collaboration_request` |
| P2-06b | Someone added me as a collaborator | `reel_collaborator` | `other` | `POST /api/reel-tools/uid/{reel_uid}/collaborators` | third | `reel_detail` |
| P2-07 | Someone voted in my poll (story) | `poll_vote` | `other` | `POST /api/stories/{story_id}/poll/vote` | owner | `story_viewer` |
| P2-07b | Someone voted in my poll (chat) | `poll_vote` | `other` | `POST /api/chat/messages/{poll_message_id}/poll/vote` | owner | `chat` |
| P2-08 | Someone replied to my poll | `poll_reply` | `message` | `POST /api/chat/conversations/{group_id}/messages` | owner | `chat` |
| P2-09 | Someone invited me to a group | `group_invite` | `other` | `POST /api/chat/conversations` | actor | `chat` |
| P2-11 | New activity in a group I joined | `group_activity` | `other` | `PATCH /api/chat/conversations/{walk_group_id}` | actor | `chat` |
| P2-12 | Someone replied to my video comment | `video_comment_reply` | `comment` | `POST /api/videos/uid/{video_uid}/comments/{video_comment_id}/reply` | actor | `comments` |
| P2-13 | Someone reacted to my content (comment) | `comment_like` | `like` | `POST /api/likes` | actor | `comments` |
| P2-13b | Someone reacted to my message | `message_reaction` | `like` | `POST /api/chat/messages/{poll_message_id}/react` | owner | `chat` |
| P2-14 | Someone shared my story | `story_reshare` | `share` | `POST /api/stories/{story_id}/reshare` | owner | `story_viewer` |

P2-10, "mentioned me in a group post", has no request: groups in this app are chats and have no posts. A mention in a group chat is P1-20.

---

## P1-01 New follower

- **Event:** `new_follower`
- **Endpoint:** `POST {{base_url}}/api/follow/{{owner_id}}`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** At most one per person in 24 hours, so unfollowing and following again isn't announced twice.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
```

**Request**

No body.

**Response** `200`

```json
{
  "message": "Now following test_owner",
  "following": true,
  "request_pending": false
}
```

**Database record** (`notifications`)

```json
{
  "id": 1,
  "user_id": 1,
  "actor_id": 2,
  "type": "follow",
  "message": "test_actor started following you",
  "target_type": "user",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:00:39",
  "event": "new_follower",
  "data": null,
  "dedupe_key": "new_follower:2:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor started following you",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "new_follower",
  "message": "test_actor started following you",
  "notification_id": "1",
  "screen": "profile",
  "target_id": "2",
  "target_type": "user",
  "type": "follow"
}
```

**Negative test:** You can't follow yourself

`POST /api/follow/{{actor_id}}` as **actor**

Expected: `400`, and no notification.

```json
{
  "message": "You can't follow yourself"
}
```

---

## P1-02 Follow request received

- **Event:** `follow_request`
- **Endpoint:** `POST {{base_url}}/api/follow/{{private_id}}`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** private

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
```

**Request**

No body.

**Response** `200`

```json
{
  "message": "Follow request sent to test_private",
  "following": false,
  "request_pending": true
}
```

**Database record** (`notifications`)

```json
{
  "id": 2,
  "user_id": 4,
  "actor_id": 2,
  "type": "follow_request",
  "message": "test_actor requested to follow you",
  "target_type": "follow_request",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:39",
  "event": "follow_request",
  "data": null,
  "dedupe_key": "follow_request:2:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor requested to follow you",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "follow_request",
  "message": "test_actor requested to follow you",
  "notification_id": "2",
  "screen": "follow_requests",
  "target_id": "1",
  "target_type": "follow_request",
  "type": "follow_request"
}
```

**Negative test:** No access token

`POST /api/follow/{{private_id}}` as **nobody (no token)**

Expected: `401`, and no notification.

```json
{
  "message": "Not authenticated"
}
```

---

## P1-03 Follow request accepted

- **Event:** `follow_accepted`
- **Endpoint:** `POST {{base_url}}/api/follow-requests/{{follow_request_id}}/accept`
- **Authentication:** Bearer access token of the **private**
- **Recipient:** actor

**Request headers**

```
Authorization: Bearer {{private_token}}
Accept: application/json
```

**Request**

No body.

**Response** `200`

```json
{
  "message": "Follow request accepted",
  "following": true,
  "request_pending": false
}
```

**Database record** (`notifications`)

```json
{
  "id": 3,
  "user_id": 2,
  "actor_id": 4,
  "type": "follow",
  "message": "test_private accepted your follow request",
  "target_type": "user",
  "target_id": 4,
  "is_read": false,
  "created_at": "2026-12-31 07:00:40",
  "event": "follow_accepted",
  "data": null,
  "dedupe_key": "follow_accepted:4:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_private accepted your follow request",
  "title": "test_private"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_private.jpg",
  "actor_id": "4",
  "actor_username": "test_private",
  "event": "follow_accepted",
  "message": "test_private accepted your follow request",
  "notification_id": "3",
  "screen": "profile",
  "target_id": "4",
  "target_type": "user",
  "type": "follow"
}
```

**Negative test:** Somebody else's request

`POST /api/follow-requests/{{follow_request_id}}/accept` as **third**

Expected: `403 or 404 or 409`, and no notification.

```json
{
  "message": "Follow request not found"
}
```

---

## P1-04 New post published by someone I follow

- **Event:** `new_post`
- **Endpoint:** `POST {{base_url}}/api/posts`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** Bulk: queued as a background job, sent to all followers in batches of 200.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.jpg |
| `caption` | `Sunset at Baga beach` |

**Response** `201`

```json
{
  "id": 1,
  "user_id": 1,
  "caption": "Sunset at Baga beach",
  "created_at": "2026-12-31T07:00:40Z"
}
```

Shortened: 27 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 4,
  "user_id": 2,
  "actor_id": 1,
  "type": "other",
  "message": "test_owner shared a new post",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:40",
  "event": "new_post",
  "data": {
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "new_post:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner shared a new post",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "new_post",
  "message": "test_owner shared a new post",
  "notification_id": "4",
  "screen": "post_detail",
  "target_id": "1",
  "target_type": "post",
  "type": "other"
}
```

**Negative test:** No media: nothing is published, nobody is notified

`POST /api/posts` as **owner**

`multipart/form-data`:

| Field | Value |
|---|---|
| `caption` | `no media` |

Expected: `400`, and no notification.

```json
{
  "message": "Attach at least one file via `file` (single) or `files` (multiple)"
}
```

---

## P1-05 New Reel published by someone I follow

- **Event:** `new_reel`
- **Endpoint:** `POST {{base_url}}/api/reels`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** Bulk background job. With `Prefer: respond-async` the answer is 202 and followers are told when processing has finished. A scheduled reel is announced at its time.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.mp4 |
| `title` | `Goa in 30 seconds` |
| `caption` | `Weekend reel` |

**Response** `201`

```json
{
  "video_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "upload_status": "PUBLISHED",
  "user_id": 1,
  "caption": "Weekend reel",
  "created_at": "2026-12-31T07:00:41Z",
  "title": "Goa in 30 seconds"
}
```

Shortened: 48 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 5,
  "user_id": 2,
  "actor_id": 1,
  "type": "other",
  "message": "test_owner shared a new reel",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:42",
  "event": "new_reel",
  "data": {
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "new_reel:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner shared a new reel",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "new_reel",
  "message": "test_owner shared a new reel",
  "notification_id": "5",
  "screen": "reel_detail",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "other"
}
```

**Negative test:** No video: nothing is published, nobody is notified

`POST /api/reels` as **owner**

`multipart/form-data`:

| Field | Value |
|---|---|
| `title` | `no video` |

Expected: `400`, and no notification.

```json
{
  "message": "file is required, or provide 2-10 clips"
}
```

---

## P1-06 Someone liked my post

- **Event:** `post_like`
- **Endpoint:** `POST {{base_url}}/api/likes`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped: "asha and 3 others liked your post" in one unread row.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "post",
  "target_id": {{post_id}}
}
```

**Response** `201`

```json
{
  "message": "Liked",
  "like": {
    "id": 1,
    "user_id": 2,
    "user": {
      "id": 2,
      "username": "test_actor",
      "full_name": "u2c6a53aa6",
      "avatar_url": "/static/avatars/test_actor.jpg",
      "is_following": false,
      "is_followed_by": false
    },
    "target_type": "post",
    "target_id": 1,
    "created_at": "2026-12-31T07:00:42Z"
  },
  "likes_count": 1
}
```

**Database record** (`notifications`)

```json
{
  "id": 6,
  "user_id": 1,
  "actor_id": 2,
  "type": "like",
  "message": "test_actor liked your post",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:42",
  "event": "post_like",
  "data": {
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "post_like:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor liked your post",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "post_like",
  "message": "test_actor liked your post",
  "notification_id": "6",
  "screen": "post_detail",
  "target_id": "1",
  "target_type": "post",
  "type": "like"
}
```

**Negative test:** Your own like is saved but never notified

`POST /api/likes` as **owner**

```json
{
  "target_type": "post",
  "target_id": {{post_id}}
}
```

Expected: `201`, and no notification.

```json
{
  "message": "Liked",
  "like": {
    "id": 2,
    "user_id": 1,
    "user": {
      "id": 1,
      "username": "test_owner",
      "full_name": "u8c66e7568",
      "avatar_url": "/static/avatars/test_owner.jpg",
      "is_following": false,
      "is_followed_by": false
    },
    "target_type": "post",
    "target_id": 1,
    "created_at": "2026-12-31T07:00:43Z"
  },
  "likes_count": 2
}
```

---

## P1-07 Someone liked my Reel

- **Event:** `reel_like`
- **Endpoint:** `POST {{base_url}}/api/likes`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "reel",
  "target_id": "{{reel_uid}}"
}
```

**Response** `201`

```json
{
  "message": "Liked",
  "like": {
    "id": 3,
    "user_id": 2,
    "user": {
      "id": 2,
      "username": "test_actor",
      "full_name": "u2c6a53aa6",
      "avatar_url": "/static/avatars/test_actor.jpg",
      "is_following": false,
      "is_followed_by": false
    },
    "target_type": "reel",
    "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "created_at": "2026-12-31T07:00:43Z"
  },
  "likes_count": 1
}
```

**Database record** (`notifications`)

```json
{
  "id": 7,
  "user_id": 1,
  "actor_id": 2,
  "type": "like",
  "message": "test_actor liked your reel",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:43",
  "event": "reel_like",
  "data": {
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "reel_like:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor liked your reel",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "reel_like",
  "message": "test_actor liked your reel",
  "notification_id": "7",
  "screen": "reel_detail",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "like"
}
```

**Negative test:** Reels are addressed by UID, not by a number

`POST /api/likes` as **actor**

```json
{
  "target_type": "reel",
  "target_id": 12
}
```

Expected: `422`, and no notification.

```json
{
  "message": "Use the reel's UID, not a numeric id"
}
```

---

## P1-08 Someone commented on my post

- **Event:** `post_comment`
- **Endpoint:** `POST {{base_url}}/api/posts/{{post_id}}/comments`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Beautiful colours!"
}
```

**Response** `201`

```json
{
  "id": 1,
  "post_id": 1,
  "reel_uid": null,
  "user_id": 2,
  "user": {
    "id": 2,
    "username": "test_actor",
    "full_name": "u2c6a53aa6",
    "avatar_url": "/static/avatars/test_actor.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "parent_id": null,
  "content": "Beautiful colours!",
  "media_url": null,
  "media_type": null,
  "created_at": "2026-12-31T07:00:44Z",
  "edited_at": null,
  "likes_count": 0,
  "replies_count": 0,
  "is_liked": false,
  "like_id": null
}
```

**Database record** (`notifications`)

```json
{
  "id": 8,
  "user_id": 1,
  "actor_id": 2,
  "type": "comment",
  "message": "test_actor commented on your post: Beautiful colours!",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:44",
  "event": "post_comment",
  "data": {
    "comment_id": "1",
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "comment:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor commented on your post: Beautiful colours!",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "comment_id": "1",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "post_comment",
  "message": "test_actor commented on your post: Beautiful colours!",
  "notification_id": "8",
  "screen": "comments",
  "target_id": "1",
  "target_type": "post",
  "type": "comment"
}
```

**Negative test:** Empty comment

`POST /api/posts/{{post_id}}/comments` as **actor**

```json
{
  "content": ""
}
```

Expected: `400`, and no notification.

```json
{
  "message": "String should have at least 1 character"
}
```

---

## P1-09 Someone commented on my Reel

- **Event:** `reel_comment`
- **Endpoint:** `POST {{base_url}}/api/reels/uid/{{reel_uid}}/comments`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Which beach is this?"
}
```

**Response** `201`

```json
{
  "id": 2,
  "post_id": null,
  "reel_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "user_id": 2,
  "user": {
    "id": 2,
    "username": "test_actor",
    "full_name": "u2c6a53aa6",
    "avatar_url": "/static/avatars/test_actor.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "parent_id": null,
  "content": "Which beach is this?",
  "media_url": null,
  "media_type": null,
  "created_at": "2026-12-31T07:00:44Z",
  "edited_at": null,
  "likes_count": 0,
  "replies_count": 0,
  "is_liked": false,
  "like_id": null
}
```

**Database record** (`notifications`)

```json
{
  "id": 9,
  "user_id": 1,
  "actor_id": 2,
  "type": "comment",
  "message": "test_actor commented on your reel: Which beach is this?",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:44",
  "event": "reel_comment",
  "data": {
    "comment_id": "2",
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "comment:2",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor commented on your reel: Which beach is this?",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "comment_id": "2",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "reel_comment",
  "message": "test_actor commented on your reel: Which beach is this?",
  "notification_id": "9",
  "screen": "comments",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "comment"
}
```

**Negative test:** Reel doesn't exist

`POST /api/reels/uid/00000000-0000-4000-8000-000000000000/comments` as **actor**

```json
{
  "content": "hi"
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Reel not found"
}
```

---

## P1-10 Someone replied to my comment

- **Event:** `comment_reply`
- **Endpoint:** `POST {{base_url}}/api/comments/{{comment_id}}/reply`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** The same event for replies on a reel: `POST /api/reels/uid/{reel_uid}/comments/{comment_id}/reply`.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Thank you!"
}
```

**Response** `201`

```json
{
  "id": 3,
  "post_id": 1,
  "reel_uid": null,
  "user_id": 1,
  "user": {
    "id": 1,
    "username": "test_owner",
    "full_name": "u8c66e7568",
    "avatar_url": "/static/avatars/test_owner.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "parent_id": 1,
  "content": "Thank you!",
  "media_url": null,
  "media_type": null,
  "created_at": "2026-12-31T07:00:45Z",
  "edited_at": null,
  "likes_count": 0,
  "replies_count": 0,
  "is_liked": false,
  "like_id": null
}
```

**Database record** (`notifications`)

```json
{
  "id": 10,
  "user_id": 2,
  "actor_id": 1,
  "type": "comment",
  "message": "test_owner replied to your comment: Thank you!",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:45",
  "event": "comment_reply",
  "data": {
    "comment_id": "3",
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post",
    "parent_comment_id": "1"
  },
  "dedupe_key": "comment:3",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner replied to your comment: Thank you!",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "comment_id": "3",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "comment_reply",
  "message": "test_owner replied to your comment: Thank you!",
  "notification_id": "10",
  "parent_comment_id": "1",
  "screen": "comments",
  "target_id": "1",
  "target_type": "post",
  "type": "comment"
}
```

**Negative test:** Comment doesn't exist

`POST /api/comments/999999999/reply` as **owner**

```json
{
  "content": "hi"
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Comment not found"
}
```

---

## P1-11 Someone mentioned me in a post

- **Event:** `post_mention`
- **Endpoint:** `POST {{base_url}}/api/posts`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** Sent when the post is published. The mentioned person doesn't also get `new_post`.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.jpg |
| `caption` | `Great trip with @{{actor_username}}` |

**Response** `201`

```json
{
  "id": 2,
  "user_id": 1,
  "caption": "Great trip with @test_actor",
  "created_at": "2026-12-31T07:00:45Z"
}
```

Shortened: 27 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 11,
  "user_id": 2,
  "actor_id": 1,
  "type": "mention",
  "message": "test_owner mentioned you in a post",
  "target_type": "post",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:00:45",
  "event": "post_mention",
  "data": {
    "content_id": "2",
    "content_uid": "30ed6d60-e3a8-4090-a549-3bc04b7e3c1b",
    "content_type": "post"
  },
  "dedupe_key": "post_mention:2",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner mentioned you in a post",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_id": "2",
  "content_type": "post",
  "content_uid": "30ed6d60-e3a8-4090-a549-3bc04b7e3c1b",
  "event": "post_mention",
  "message": "test_owner mentioned you in a post",
  "notification_id": "11",
  "screen": "post_detail",
  "target_id": "2",
  "target_type": "post",
  "type": "mention"
}
```

**Negative test:** Unknown username: the post is published, nobody is mentioned

`POST /api/posts` as **owner**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.jpg |
| `caption` | `Hello @no_such_user_999` |

Expected: `201`, and no notification.

```json
{
  "id": 3,
  "user_id": 1,
  "caption": "Hello @no_such_user_999",
  "created_at": "2026-12-31T07:00:46Z"
}
```

Shortened: 27 more fields, unchanged by this work.

---

## P1-12 Someone tagged me in a photo or post

- **Event:** `post_tag`
- **Endpoint:** `POST {{base_url}}/api/posts/{{post_id}}/tags`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** If the person approves tags manually the event is `post_tag_request` (type `tag_request`).

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "tags": [
    {
      "user_id": {{actor_id}},
      "x": 0.4,
      "y": 0.6
    }
  ]
}
```

**Response** `201`

```json
{
  "message": "Tagged",
  "tags": [
    {
      "id": 1,
      "user": {
        "id": 2,
        "username": "test_actor",
        "full_name": "u2c6a53aa6",
        "avatar_url": "/static/avatars/test_actor.jpg",
        "is_following": false,
        "is_followed_by": false
      },
      "x_position": null,
      "y_position": null,
      "tagged_at": "2026-12-31T07:00:46Z",
      "is_approved": true
    }
  ]
}
```

**Database record** (`notifications`)

```json
{
  "id": 13,
  "user_id": 2,
  "actor_id": 1,
  "type": "tag",
  "message": "test_owner tagged you in a post",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:46",
  "event": "post_tag",
  "data": {
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "post_tag:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner tagged you in a post",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "post_tag",
  "message": "test_owner tagged you in a post",
  "notification_id": "13",
  "screen": "post_detail",
  "target_id": "1",
  "target_type": "post",
  "type": "tag"
}
```

**Negative test:** Only the owner can tag people in their post

`POST /api/posts/{{post_id}}/tags` as **third**

```json
{
  "tags": [
    {
      "user_id": {{actor_id}}
    }
  ]
}
```

Expected: `403`, and no notification.

```json
{
  "message": "You can only edit your own posts"
}
```

---

## P1-13 Someone shared my post

- **Event:** `post_share`
- **Endpoint:** `POST {{base_url}}/api/share/internal`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped. The person it was sent to gets a message notification. An owner who receives it in that chat gets only the message.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "post",
  "target_id": {{post_id}},
  "recipient_ids": [
    {{third_id}}
  ]
}
```

**Response** `201`

```json
{
  "message": "Shared",
  "shares": [
    {
      "id": 1,
      "sender_id": 2,
      "recipient_id": 3,
      "content_type": "post",
      "content_id": 1,
      "message": null,
      "created_at": "2026-12-31T07:00:47Z"
    }
  ]
}
```

Shortened: 1 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 15,
  "user_id": 1,
  "actor_id": 2,
  "type": "share",
  "message": "test_actor shared your post",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:47",
  "event": "post_share",
  "data": {
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "post_share:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor shared your post",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "post_share",
  "message": "test_actor shared your post",
  "notification_id": "15",
  "screen": "post_detail",
  "target_id": "1",
  "target_type": "post",
  "type": "share"
}
```

**Negative test:** Post doesn't exist

`POST /api/share/internal` as **actor**

```json
{
  "target_type": "post",
  "target_id": 999999999,
  "recipient_ids": [
    {{third_id}}
  ]
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Post not found"
}
```

---

## P1-14 Someone shared my Reel

- **Event:** `reel_share`
- **Endpoint:** `POST {{base_url}}/api/share/internal`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "reel",
  "target_id": "{{reel_uid}}",
  "recipient_ids": [
    {{third_id}}
  ]
}
```

**Response** `201`

```json
{
  "message": "Shared",
  "shares": [
    {
      "id": 2,
      "sender_id": 2,
      "recipient_id": 3,
      "content_type": "reel",
      "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
      "message": null,
      "created_at": "2026-12-31T07:00:48Z"
    }
  ]
}
```

Shortened: 1 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 16,
  "user_id": 1,
  "actor_id": 2,
  "type": "share",
  "message": "test_actor shared your reel",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:48",
  "event": "reel_share",
  "data": {
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "reel_share:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor shared your reel",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "reel_share",
  "message": "test_actor shared your reel",
  "notification_id": "16",
  "screen": "reel_detail",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "share"
}
```

**Negative test:** No recipients

`POST /api/share/internal` as **actor**

```json
{
  "target_type": "reel",
  "target_id": "{{reel_uid}}"
}
```

Expected: `400`, and no notification.

```json
{
  "message": "At least one recipient or conversation is required"
}
```

---

## P1-15 Someone mentioned me in a story

- **Event:** `story_mention`
- **Endpoint:** `POST {{base_url}}/api/stories`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.jpg |
| `mention_user_ids` | `{{actor_id}}` |
| `poll_question` | `Beach or hills?` |
| `poll_option_1` | `Beach` |
| `poll_option_2` | `Hills` |

**Response** `201`

```json
{
  "id": 1,
  "user_id": 1,
  "caption": null,
  "created_at": "2026-12-31T07:00:48Z",
  "poll": {
    "id": 1,
    "question": "Beach or hills?",
    "options": [
      {
        "id": 1,
        "text": "Beach",
        "votes_count": 0
      },
      {
        "id": 2,
        "text": "Hills",
        "votes_count": 0
      }
    ],
    "total_votes": 0,
    "my_vote_option_id": null
  }
}
```

Shortened: 17 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 17,
  "user_id": 2,
  "actor_id": 1,
  "type": "mention",
  "message": "test_owner mentioned you in their story",
  "target_type": "story",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:48",
  "event": "story_mention",
  "data": {
    "story_id": "1"
  },
  "dedupe_key": "story_mention:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner mentioned you in their story",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "event": "story_mention",
  "message": "test_owner mentioned you in their story",
  "notification_id": "17",
  "screen": "story_viewer",
  "story_id": "1",
  "target_id": "1",
  "target_type": "story",
  "type": "story"
}
```

**Negative test:** Mentioned user doesn't exist: no story is posted

`POST /api/stories` as **owner**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.jpg |
| `mention_user_ids` | `999999999` |

Expected: `404`, and no notification.

```json
{
  "message": "One or more mentioned users not found"
}
```

---

## P1-16 Someone replied to my story

- **Event:** `story_reply`
- **Endpoint:** `POST {{base_url}}/api/stories/{{story_id}}/reply`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Beach, always!"
}
```

**Response** `201`

```json
{
  "id": 5,
  "conversation_id": 2,
  "sender_id": 2,
  "content": "Beach, always!",
  "message_type": "text",
  "sticker_id": null,
  "sticker": null,
  "media_url": null,
  "media_type": null,
  "forwarded_from_message_id": null,
  "reply_to_message_id": null,
  "reply_to": null,
  "reply_to_story_id": 1,
  "shared_story_id": null,
  "shared_story": null,
  "shared_reel_uid": null,
  "shared_reel": null,
  "shared_post_id": null,
  "shared_post": null,
  "shared_video_uid": null,
  "shared_video": null,
  "attachment": null,
  "poll": null,
  "is_auto_message": false,
  "edited_at": null,
  "expires_at": null,
  "is_deleted": false,
  "reactions": [],
  "options": [],
  "auto_reply": null,
  "status": "sent",
  "is_starred": false,
  "is_shot": false,
  "replays_used": 0,
  "replays_left": null,
  "is_replayed": false,
  "created_at": "2026-12-31T07:00:49Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 18,
  "user_id": 1,
  "actor_id": 2,
  "type": "message",
  "message": "test_actor replied to your story: Beach, always!",
  "target_type": "story",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:49",
  "event": "story_reply",
  "data": {
    "preview": "name_and_message",
    "is_group": "false",
    "story_id": "1",
    "message_id": "5",
    "conversation_id": "2"
  },
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor replied to your story: Beach, always!",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "2",
  "event": "story_reply",
  "is_group": "false",
  "message": "test_actor replied to your story: Beach, always!",
  "message_id": "5",
  "notification_id": "18",
  "preview": "name_and_message",
  "screen": "story_viewer",
  "show_on_lock_screen": "true",
  "sound": "default",
  "story_id": "1",
  "target_id": "1",
  "target_type": "story",
  "type": "story",
  "vibrate": "true"
}
```

**Negative test:** Story doesn't exist

`POST /api/stories/999999999/reply` as **actor**

```json
{
  "content": "hi"
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Story not found"
}
```

---

## P1-17 Someone reacted to my story

- **Event:** `story_reaction`
- **Endpoint:** `POST {{base_url}}/api/stories/{{story_id}}/react`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped per emoji.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "emoji": "🔥"
}
```

**Response** `200`

```json
{
  "id": 1,
  "user_id": 1,
  "caption": null,
  "created_at": "2026-12-31T07:00:48Z",
  "poll": {
    "id": 1,
    "question": "Beach or hills?",
    "options": [
      {
        "id": 1,
        "text": "Beach",
        "votes_count": 0
      },
      {
        "id": 2,
        "text": "Hills",
        "votes_count": 0
      }
    ],
    "total_votes": 0,
    "my_vote_option_id": null
  }
}
```

Shortened: 17 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 19,
  "user_id": 1,
  "actor_id": 2,
  "type": "like",
  "message": "test_actor reacted 🔥 to your story",
  "target_type": "story",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:49",
  "event": "story_reaction",
  "data": {
    "story_id": "1"
  },
  "dedupe_key": "story_reaction:1:f09f94a5:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor reacted 🔥 to your story",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "story_reaction",
  "message": "test_actor reacted 🔥 to your story",
  "notification_id": "19",
  "screen": "story_viewer",
  "story_id": "1",
  "target_id": "1",
  "target_type": "story",
  "type": "story"
}
```

**Negative test:** Empty emoji

`POST /api/stories/{{story_id}}/react` as **actor**

```json
{
  "emoji": ""
}
```

Expected: `400`, and no notification.

```json
{
  "message": "String should have at least 1 character"
}
```

---

## P1-18 Someone sent me a personal message

- **Event:** `direct_message`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{dm_id}}/messages`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** The saved text never contains the message; the push shows it unless the chat's lock-screen setting hides it.
- **First:** Open the chat with the actor (`POST /api/chat/conversations`)

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "See you at 5?"
}
```

**Response** `201`

```json
{
  "id": 6,
  "conversation_id": 2,
  "sender_id": 1,
  "content": "See you at 5?",
  "message_type": "text",
  "sticker_id": null,
  "sticker": null,
  "media_url": null,
  "media_type": null,
  "forwarded_from_message_id": null,
  "reply_to_message_id": null,
  "reply_to": null,
  "reply_to_story_id": null,
  "shared_story_id": null,
  "shared_story": null,
  "shared_reel_uid": null,
  "shared_reel": null,
  "shared_post_id": null,
  "shared_post": null,
  "shared_video_uid": null,
  "shared_video": null,
  "attachment": null,
  "poll": null,
  "is_auto_message": false,
  "edited_at": null,
  "expires_at": null,
  "is_deleted": false,
  "reactions": [],
  "options": [],
  "auto_reply": null,
  "status": "sent",
  "is_starred": false,
  "is_shot": false,
  "replays_used": 0,
  "replays_left": null,
  "is_replayed": false,
  "created_at": "2026-12-31T07:00:50Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 20,
  "user_id": 2,
  "actor_id": 1,
  "type": "message",
  "message": "test_owner sent you a message",
  "target_type": "conversation",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:00:50",
  "event": "direct_message",
  "data": {
    "preview": "name_and_message",
    "is_group": "false",
    "message_id": "6",
    "conversation_id": "2"
  },
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "See you at 5?",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "conversation_id": "2",
  "event": "direct_message",
  "is_group": "false",
  "message": "test_owner sent you a message",
  "message_id": "6",
  "notification_id": "20",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "2",
  "target_type": "conversation",
  "type": "message",
  "vibrate": "true"
}
```

**Negative test:** Not a member of this chat

`POST /api/chat/conversations/{{dm_id}}/messages` as **third**

```json
{
  "content": "hi"
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P1-19 Someone sent a group message

- **Event:** `group_message`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{group_id}}/messages`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **First:** Create a group (`POST /api/chat/conversations`)

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Who books the hotel?"
}
```

**Response** `201`

```json
{
  "id": 7,
  "conversation_id": 3,
  "sender_id": 2,
  "content": "Who books the hotel?",
  "message_type": "text",
  "sticker_id": null,
  "sticker": null,
  "media_url": null,
  "media_type": null,
  "forwarded_from_message_id": null,
  "reply_to_message_id": null,
  "reply_to": null,
  "reply_to_story_id": null,
  "shared_story_id": null,
  "shared_story": null,
  "shared_reel_uid": null,
  "shared_reel": null,
  "shared_post_id": null,
  "shared_post": null,
  "shared_video_uid": null,
  "shared_video": null,
  "attachment": null,
  "poll": null,
  "is_auto_message": false,
  "edited_at": null,
  "expires_at": null,
  "is_deleted": false,
  "reactions": [],
  "options": [],
  "auto_reply": null,
  "status": "sent",
  "is_starred": false,
  "is_shot": false,
  "replays_used": 0,
  "replays_left": null,
  "is_replayed": false,
  "created_at": "2026-12-31T07:00:51Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 23,
  "user_id": 1,
  "actor_id": 2,
  "type": "message",
  "message": "test_actor sent a message in Goa trip",
  "target_type": "conversation",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:00:51",
  "event": "group_message",
  "data": {
    "preview": "name_and_message",
    "is_group": "true",
    "message_id": "7",
    "conversation_id": "3"
  },
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor: Who books the hotel?",
  "title": "Goa trip"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "3",
  "event": "group_message",
  "is_group": "true",
  "message": "test_actor sent a message in Goa trip",
  "message_id": "7",
  "notification_id": "23",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "3",
  "target_type": "conversation",
  "type": "message",
  "vibrate": "true"
}
```

**Negative test:** Not a member of this group

`POST /api/chat/conversations/{{group_id}}/messages` as **private**

```json
{
  "content": "hi"
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P1-20 Someone mentioned me in a group chat

- **Event:** `group_mention`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{group_id}}/messages`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Replaces `group_message` for the mentioned person. With the Mentions category off they get `group_message`.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "@{{owner_username}} can you book it?"
}
```

**Response** `201`

```json
{
  "id": 8,
  "conversation_id": 3,
  "sender_id": 2,
  "content": "@test_owner can you book it?",
  "message_type": "text",
  "sticker_id": null,
  "sticker": null,
  "media_url": null,
  "media_type": null,
  "forwarded_from_message_id": null,
  "reply_to_message_id": null,
  "reply_to": null,
  "reply_to_story_id": null,
  "shared_story_id": null,
  "shared_story": null,
  "shared_reel_uid": null,
  "shared_reel": null,
  "shared_post_id": null,
  "shared_post": null,
  "shared_video_uid": null,
  "shared_video": null,
  "attachment": null,
  "poll": null,
  "is_auto_message": false,
  "edited_at": null,
  "expires_at": null,
  "is_deleted": false,
  "reactions": [],
  "options": [],
  "auto_reply": null,
  "status": "sent",
  "is_starred": false,
  "is_shot": false,
  "replays_used": 0,
  "replays_left": null,
  "is_replayed": false,
  "created_at": "2026-12-31T07:00:51Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 25,
  "user_id": 1,
  "actor_id": 2,
  "type": "mention",
  "message": "test_actor mentioned you in Goa trip",
  "target_type": "conversation",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:00:51",
  "event": "group_mention",
  "data": {
    "preview": "name_and_message",
    "is_group": "true",
    "message_id": "8",
    "conversation_id": "3"
  },
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor mentioned you: @test_owner can you book it?",
  "title": "Goa trip"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "3",
  "event": "group_mention",
  "is_group": "true",
  "message": "test_actor mentioned you in Goa trip",
  "message_id": "8",
  "notification_id": "25",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "3",
  "target_type": "conversation",
  "type": "mention",
  "vibrate": "true"
}
```

**Negative test:** Empty message

`POST /api/chat/conversations/{{group_id}}/messages` as **actor**

```json
{
  "content": ""
}
```

Expected: `400`, and no notification.

```json
{
  "message": "String should have at least 1 character"
}
```

---

## P1-21 Someone sent me a message request

- **Event:** `message_request`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{request_dm_id}}/messages`
- **Authentication:** Bearer access token of the **third**
- **Recipient:** owner
- **Note:** Once per request, however many messages it contains.
- **First:** Open a chat with someone who doesn't follow you (`POST /api/chat/conversations`)

**Request headers**

```
Authorization: Bearer {{third_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Hi, loved your reel"
}
```

**Response** `201`

```json
{
  "id": 10,
  "conversation_id": 4,
  "sender_id": 3,
  "content": "Hi, loved your reel",
  "message_type": "text",
  "sticker_id": null,
  "sticker": null,
  "media_url": null,
  "media_type": null,
  "forwarded_from_message_id": null,
  "reply_to_message_id": null,
  "reply_to": null,
  "reply_to_story_id": null,
  "shared_story_id": null,
  "shared_story": null,
  "shared_reel_uid": null,
  "shared_reel": null,
  "shared_post_id": null,
  "shared_post": null,
  "shared_video_uid": null,
  "shared_video": null,
  "attachment": null,
  "poll": null,
  "is_auto_message": false,
  "edited_at": null,
  "expires_at": null,
  "is_deleted": false,
  "reactions": [],
  "options": [],
  "auto_reply": null,
  "status": "sent",
  "is_starred": false,
  "is_shot": false,
  "replays_used": 0,
  "replays_left": null,
  "is_replayed": false,
  "created_at": "2026-12-31T07:00:52Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 27,
  "user_id": 1,
  "actor_id": 3,
  "type": "message",
  "message": "test_third sent you a message request",
  "target_type": "conversation",
  "target_id": 4,
  "is_read": false,
  "created_at": "2026-12-31 07:00:52",
  "event": "message_request",
  "data": {
    "preview": "name_and_message",
    "is_group": "false",
    "message_id": "10",
    "conversation_id": "4"
  },
  "dedupe_key": "message_request:4",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "Hi, loved your reel",
  "title": "test_third"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_third.jpg",
  "actor_id": "3",
  "actor_username": "test_third",
  "conversation_id": "4",
  "event": "message_request",
  "is_group": "false",
  "message": "test_third sent you a message request",
  "message_id": "10",
  "notification_id": "27",
  "preview": "name_and_message",
  "screen": "message_requests",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "4",
  "target_type": "conversation",
  "type": "message",
  "vibrate": "true"
}
```

**Negative test:** Nobody to write to

`POST /api/chat/conversations` as **third**

```json
{
  "participant_ids": []
}
```

Expected: `400`, and no notification.

```json
{
  "message": "List should have at least 1 item after validation, not 0"
}
```

---

## P1-22 Someone accepted my message request

- **Event:** `message_request_accepted`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{request_dm_id}}/accept`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** third

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
```

**Request**

No body.

**Response** `200`

```json
{
  "message": "Message request accepted",
  "conversation_id": 4
}
```

**Database record** (`notifications`)

```json
{
  "id": 28,
  "user_id": 3,
  "actor_id": 1,
  "type": "message",
  "message": "test_owner accepted your message request",
  "target_type": "conversation",
  "target_id": 4,
  "is_read": false,
  "created_at": "2026-12-31 07:00:53",
  "event": "message_request_accepted",
  "data": {
    "preview": "name_and_message",
    "is_group": "false",
    "conversation_id": "4"
  },
  "dedupe_key": "message_request_accepted:4:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner accepted your message request",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "conversation_id": "4",
  "event": "message_request_accepted",
  "is_group": "false",
  "message": "test_owner accepted your message request",
  "notification_id": "28",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "4",
  "target_type": "conversation",
  "type": "message",
  "vibrate": "true"
}
```

**Negative test:** Not your chat

`POST /api/chat/conversations/{{request_dm_id}}/accept` as **private**

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P2-01 Someone saved my post

- **Event:** `post_save`
- **Endpoint:** `POST {{base_url}}/api/saved`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped. `reel_save` and `video_save` work the same.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "post",
  "target_id": {{post_id}}
}
```

**Response** `201`

```json
{
  "message": "Post saved"
}
```

**Database record** (`notifications`)

```json
{
  "id": 29,
  "user_id": 1,
  "actor_id": 2,
  "type": "other",
  "message": "test_actor saved your post",
  "target_type": "post",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:53",
  "event": "post_save",
  "data": {
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "post_save:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor saved your post",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "post_save",
  "message": "test_actor saved your post",
  "notification_id": "29",
  "screen": "post_detail",
  "target_id": "1",
  "target_type": "post",
  "type": "other"
}
```

**Negative test:** Post doesn't exist

`POST /api/saved` as **actor**

```json
{
  "target_type": "post",
  "target_id": 999999999
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Post not found"
}
```

---

## P2-02 Someone shared or reposted my content

- **Event:** `post_share`
- **Endpoint:** `POST {{base_url}}/api/share/internal`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Shared into a group. The app has no repost button: resharing a story (P2-14) is the only repost there is.
- **First:** A group without the owner (`POST /api/chat/conversations`)

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "post",
  "target_id": {{mention_post_id}},
  "conversation_ids": [
    {{share_group_id}}
  ],
  "message": "Look at this"
}
```

**Response** `201`

```json
{
  "message": "Shared",
  "shares": [
    {
      "id": 3,
      "sender_id": 2,
      "recipient_id": 3,
      "content_type": "post",
      "content_id": 2,
      "message": "Look at this",
      "created_at": "2026-12-31T07:00:54Z"
    },
    {
      "id": 4,
      "sender_id": 2,
      "recipient_id": 4,
      "content_type": "post",
      "content_id": 2,
      "message": "Look at this",
      "created_at": "2026-12-31T07:00:54Z"
    }
  ]
}
```

Shortened: 1 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 34,
  "user_id": 1,
  "actor_id": 2,
  "type": "share",
  "message": "test_actor shared your post",
  "target_type": "post",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:00:54",
  "event": "post_share",
  "data": {
    "content_id": "2",
    "content_uid": "30ed6d60-e3a8-4090-a549-3bc04b7e3c1b",
    "content_type": "post"
  },
  "dedupe_key": "post_share:2:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor shared your post",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_id": "2",
  "content_type": "post",
  "content_uid": "30ed6d60-e3a8-4090-a549-3bc04b7e3c1b",
  "event": "post_share",
  "message": "test_actor shared your post",
  "notification_id": "34",
  "screen": "post_detail",
  "target_id": "2",
  "target_type": "post",
  "type": "share"
}
```

**Negative test:** Not a member of that group

`POST /api/share/internal` as **owner**

```json
{
  "target_type": "post",
  "target_id": {{mention_post_id}},
  "conversation_ids": [
    {{share_group_id}}
  ]
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P2-03 Someone remixed my Reel

- **Event:** `reel_remix`
- **Endpoint:** `POST {{base_url}}/api/reels/uid/{{reel_uid}}/audio-remix`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** One notification for a remix, although it also uses the original audio.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.mp4 |
| `title` | `My version` |

**Response** `201`

```json
{
  "video_uid": "ef664fda-c296-4dc1-9ff7-feced13914d9",
  "upload_status": "PUBLISHED",
  "user_id": 2,
  "caption": null,
  "created_at": "2026-12-31T07:00:55Z",
  "title": "My version"
}
```

Shortened: 48 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 35,
  "user_id": 1,
  "actor_id": 2,
  "type": "other",
  "message": "test_actor remixed your reel",
  "target_type": "reel",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:00:56",
  "event": "reel_remix",
  "data": {
    "content_uid": "ef664fda-c296-4dc1-9ff7-feced13914d9",
    "content_type": "reel",
    "original_content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "original_content_type": "reel"
  },
  "dedupe_key": "reel_remix:2",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor remixed your reel",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "content_type": "reel",
  "content_uid": "ef664fda-c296-4dc1-9ff7-feced13914d9",
  "event": "reel_remix",
  "message": "test_actor remixed your reel",
  "notification_id": "35",
  "original_content_type": "reel",
  "original_content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "screen": "reel_detail",
  "target_id": "ef664fda-c296-4dc1-9ff7-feced13914d9",
  "target_type": "reel",
  "target_uid": "ef664fda-c296-4dc1-9ff7-feced13914d9",
  "type": "other"
}
```

**Negative test:** Original reel doesn't exist

`POST /api/reels/uid/00000000-0000-4000-8000-000000000000/audio-remix` as **actor**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.mp4 |
| `title` | `x` |

Expected: `404`, and no notification.

```json
{
  "message": "Reel not found"
}
```

---

## P2-04 Someone used my original Reel audio

- **Event:** `audio_used`
- **Endpoint:** `POST {{base_url}}/api/reels`
- **Authentication:** Bearer access token of the **third**
- **Recipient:** owner
- **Note:** Grouped.
- **First:** The reel's original audio (`GET /api/reels/uid/{{reel_uid}}`)

**Request headers**

```
Authorization: Bearer {{third_token}}
Accept: application/json
Content-Type: multipart/form-data
```

**Request**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.mp4 |
| `title` | `Same song` |
| `audio_id` | `{{audio_id}}` |

**Response** `201`

```json
{
  "video_uid": "fb76053c-5f89-435a-8472-5f7e7833d7a0",
  "upload_status": "PUBLISHED",
  "user_id": 3,
  "caption": null,
  "created_at": "2026-12-31T07:00:56Z",
  "title": "Same song"
}
```

Shortened: 48 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 36,
  "user_id": 1,
  "actor_id": 3,
  "type": "other",
  "message": "test_third used your original audio",
  "target_type": "reel",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:00:57",
  "event": "audio_used",
  "data": {
    "audio_id": "1",
    "content_uid": "fb76053c-5f89-435a-8472-5f7e7833d7a0",
    "content_type": "reel",
    "original_content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "original_content_type": "reel"
  },
  "dedupe_key": "audio_used:1:1",
  "actor_count": 1,
  "actor_ids": [
    3
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_third used your original audio",
  "title": "test_third"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_third.jpg",
  "actor_id": "3",
  "actor_username": "test_third",
  "audio_id": "1",
  "content_type": "reel",
  "content_uid": "fb76053c-5f89-435a-8472-5f7e7833d7a0",
  "event": "audio_used",
  "message": "test_third used your original audio",
  "notification_id": "36",
  "original_content_type": "reel",
  "original_content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "screen": "reel_detail",
  "target_id": "fb76053c-5f89-435a-8472-5f7e7833d7a0",
  "target_type": "reel",
  "target_uid": "fb76053c-5f89-435a-8472-5f7e7833d7a0",
  "type": "other"
}
```

**Negative test:** Audio doesn't exist

`POST /api/reels` as **third**

`multipart/form-data`:

| Field | Value |
|---|---|
| `file` | (file) sample.mp4 |
| `title` | `x` |
| `audio_id` | `999999999` |

Expected: `404`, and no notification.

```json
{
  "message": "Audio not found"
}
```

---

## P2-05 Someone mentioned me in a Reel

- **Event:** `reel_mention`
- **Endpoint:** `PUT {{base_url}}/api/reels/uid/{{reel_uid}}/metadata`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** Also sent when a new reel is published with the mention in its caption.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "caption": "Weekend reel with @{{actor_username}}"
}
```

**Response** `200`

```json
{
  "video_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "upload_status": "PUBLISHED",
  "user_id": 1,
  "caption": "Weekend reel with @test_actor",
  "created_at": "2026-12-31T07:00:41Z",
  "title": "Goa in 30 seconds"
}
```

Shortened: 48 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 37,
  "user_id": 2,
  "actor_id": 1,
  "type": "mention",
  "message": "test_owner mentioned you in a reel",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:58",
  "event": "reel_mention",
  "data": {
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "reel_mention:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner mentioned you in a reel",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "reel_mention",
  "message": "test_owner mentioned you in a reel",
  "notification_id": "37",
  "screen": "reel_detail",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "mention"
}
```

**Negative test:** Not your reel

`PUT /api/reels/uid/{{reel_uid}}/metadata` as **actor**

```json
{
  "caption": "x"
}
```

Expected: `403`, and no notification.

```json
{
  "message": "You can only update your own reels"
}
```

---

## P2-06 Someone collaborated on my Reel

- **Event:** `collaboration_accepted`
- **Endpoint:** `POST {{base_url}}/api/creator-collaborations/{{collaboration_id}}/accept`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Existing notification types, reused: `collaboration_request`, `collaboration_accepted`, `collaboration_rejected`, `collaboration_cancelled` and the brand ones.
- **First:** Invite the actor to the reel (`POST /api/creator-collaborations`)

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
```

**Request**

No body.

**Response** `200`

```json
{
  "id": 1,
  "requester": {
    "id": 1,
    "username": "test_owner",
    "full_name": "u8c66e7568",
    "avatar_url": "/static/avatars/test_owner.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "partner": {
    "id": 2,
    "username": "test_actor",
    "full_name": "u2c6a53aa6",
    "avatar_url": "/static/avatars/test_actor.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "reel_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "message": "Let's do this one together",
  "proposed_revenue_share_percentage": null,
  "proposed_amount_cents": null,
  "watch_time_share_percentage": null,
  "watch_time_expires_at": null,
  "status": "accepted",
  "created_at": "2026-12-31T07:00:58Z",
  "responded_at": "2026-12-31T07:00:59Z"
}
```

**Database record** (`notifications`)

```json
{
  "id": 39,
  "user_id": 1,
  "actor_id": 2,
  "type": "collaboration_accepted",
  "message": "test_actor accepted your collaboration request",
  "target_type": "collab_request",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:58",
  "event": "collaboration_accepted",
  "data": null,
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor accepted your collaboration request",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "collaboration_accepted",
  "message": "test_actor accepted your collaboration request",
  "notification_id": "39",
  "screen": "collaboration_request",
  "target_id": "1",
  "target_type": "collab_request",
  "type": "collaboration_accepted"
}
```

**Negative test:** Not your invitation

`POST /api/creator-collaborations/{{collaboration_id}}/accept` as **third**

Expected: `403 or 404`, and no notification.

```json
{
  "message": "Only the invited partner can accept this request"
}
```

---

## P2-06b Someone added me as a collaborator

- **Event:** `reel_collaborator`
- **Endpoint:** `POST {{base_url}}/api/reel-tools/uid/{{reel_uid}}/collaborators`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** third

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "user_id": {{third_id}}
}
```

**Response** `201`

```json
{
  "message": "Collaborator added",
  "collaborators": [
    {
      "id": 1,
      "user": {
        "id": 2,
        "username": "test_actor",
        "full_name": "u2c6a53aa6",
        "avatar_url": "/static/avatars/test_actor.jpg",
        "is_following": false,
        "is_followed_by": false
      },
      "added_at": "2026-12-31T07:00:58Z"
    },
    {
      "id": 2,
      "user": {
        "id": 3,
        "username": "test_third",
        "full_name": "u1c60ece7c",
        "avatar_url": "/static/avatars/test_third.jpg",
        "is_following": false,
        "is_followed_by": false
      },
      "added_at": "2026-12-31T07:00:59Z"
    }
  ]
}
```

**Database record** (`notifications`)

```json
{
  "id": 40,
  "user_id": 3,
  "actor_id": 1,
  "type": "other",
  "message": "test_owner added you as a collaborator on a reel",
  "target_type": "reel",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:00:59",
  "event": "reel_collaborator",
  "data": {
    "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
    "content_type": "reel"
  },
  "dedupe_key": "reel_collaborator:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner added you as a collaborator on a reel",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "content_type": "reel",
  "content_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "event": "reel_collaborator",
  "message": "test_owner added you as a collaborator on a reel",
  "notification_id": "40",
  "screen": "reel_detail",
  "target_id": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "target_type": "reel",
  "target_uid": "d983f78a-8770-4fda-830a-a7ae6a93485d",
  "type": "other"
}
```

**Negative test:** You can't add yourself

`POST /api/reel-tools/uid/{{reel_uid}}/collaborators` as **owner**

```json
{
  "user_id": {{owner_id}}
}
```

Expected: `400`, and no notification.

```json
{
  "message": "The creator doesn't need to be added as a collaborator"
}
```

---

## P2-07 Someone voted in my poll (story)

- **Event:** `poll_vote`
- **Endpoint:** `POST {{base_url}}/api/stories/{{story_id}}/poll/vote`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** Grouped. Changing the vote isn't announced.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "option_id": {{story_option_id}}
}
```

**Response** `200`

```json
{
  "id": 1,
  "question": "Beach or hills?",
  "options": [
    {
      "id": 1,
      "text": "Beach",
      "votes_count": 1
    },
    {
      "id": 2,
      "text": "Hills",
      "votes_count": 0
    }
  ],
  "total_votes": 1,
  "my_vote_option_id": 1
}
```

**Database record** (`notifications`)

```json
{
  "id": 41,
  "user_id": 1,
  "actor_id": 2,
  "type": "other",
  "message": "test_actor voted in your poll",
  "target_type": "story",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:01:00",
  "event": "poll_vote",
  "data": {
    "poll_id": "1",
    "story_id": "1"
  },
  "dedupe_key": "poll_vote:story:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor voted in your poll",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "poll_vote",
  "message": "test_actor voted in your poll",
  "notification_id": "41",
  "poll_id": "1",
  "screen": "story_viewer",
  "story_id": "1",
  "target_id": "1",
  "target_type": "story",
  "type": "story"
}
```

**Negative test:** Option doesn't exist

`POST /api/stories/{{story_id}}/poll/vote` as **actor**

```json
{
  "option_id": 999999999
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Poll option not found"
}
```

---

## P2-07b Someone voted in my poll (chat)

- **Event:** `poll_vote`
- **Endpoint:** `POST {{base_url}}/api/chat/messages/{{poll_message_id}}/poll/vote`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **First:** Send a poll (`POST /api/chat/conversations/{{group_id}}/attachments/poll`)

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "option_ids": [
    {{chat_option_id}}
  ]
}
```

**Response** `200`

```json
{
  "id": 1,
  "message_id": 12,
  "conversation_id": 3,
  "creator_id": 1,
  "question": "Which weekend?",
  "allow_multiple_answers": false,
  "is_closed": false,
  "closed_at": null,
  "total_votes": 1,
  "voters_count": 1,
  "my_option_ids": [
    1
  ],
  "options": [
    {
      "id": 1,
      "text": "12 June",
      "votes_count": 1,
      "percent": 100.0,
      "voted_by_me": true,
      "voter_ids": [
        2
      ]
    },
    {
      "id": 2,
      "text": "19 June",
      "votes_count": 0,
      "percent": 0.0,
      "voted_by_me": false,
      "voter_ids": []
    }
  ],
  "created_at": "2026-12-31T07:01:00+00:00"
}
```

**Database record** (`notifications`)

```json
{
  "id": 44,
  "user_id": 1,
  "actor_id": 2,
  "type": "other",
  "message": "test_actor voted in your poll",
  "target_type": "conversation",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:01:00",
  "event": "poll_vote",
  "data": {
    "poll_id": "1",
    "preview": "name_and_message",
    "is_group": "true",
    "message_id": "12",
    "conversation_id": "3"
  },
  "dedupe_key": "poll_vote:chat:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor voted in your poll",
  "title": "Goa trip"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "3",
  "event": "poll_vote",
  "is_group": "true",
  "message": "test_actor voted in your poll",
  "message_id": "12",
  "notification_id": "44",
  "poll_id": "1",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "3",
  "target_type": "conversation",
  "type": "other",
  "vibrate": "true"
}
```

**Negative test:** Not a member of this group

`POST /api/chat/messages/{{poll_message_id}}/poll/vote` as **private**

```json
{
  "option_ids": [
    {{chat_option_id}}
  ]
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P2-08 Someone replied to my poll

- **Event:** `poll_reply`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations/{{group_id}}/messages`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner
- **Note:** A reply to a poll in a chat. A reply to a story with a poll is `story_reply`.

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "The 19th suits me",
  "reply_to_message_id": {{poll_message_id}}
}
```

**Response** `201`

```json
{
  "id": 13,
  "conversation_id": 3,
  "sender_id": 2,
  "content": "The 19th suits me",
  "poll": null,
  "status": "sent",
  "created_at": "2026-12-31T07:01:01Z"
}
```

Shortened: 30 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 45,
  "user_id": 1,
  "actor_id": 2,
  "type": "message",
  "message": "test_actor replied to your poll",
  "target_type": "conversation",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:01:01",
  "event": "poll_reply",
  "data": {
    "poll_id": "1",
    "preview": "name_and_message",
    "is_group": "true",
    "message_id": "13",
    "conversation_id": "3"
  },
  "dedupe_key": null,
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_actor replied to your poll: The 19th suits me",
  "title": "Goa trip"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "3",
  "event": "poll_reply",
  "is_group": "true",
  "message": "test_actor replied to your poll",
  "message_id": "13",
  "notification_id": "45",
  "poll_id": "1",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "3",
  "target_type": "conversation",
  "type": "message",
  "vibrate": "true"
}
```

**Negative test:** Message doesn't exist

`POST /api/chat/conversations/{{group_id}}/messages` as **actor**

```json
{
  "content": "x",
  "reply_to_message_id": 999999999
}
```

Expected: `400 or 404`, and no notification.

```json
{
  "message": "reply_to_message_id must refer to a message in this conversation"
}
```

---

## P2-09 Someone invited me to a group

- **Event:** `group_invite`
- **Endpoint:** `POST {{base_url}}/api/chat/conversations`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** People are added directly; the app has no invitation to accept.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "participant_ids": [
    {{actor_id}},
    {{third_id}}
  ],
  "title": "Photo walk"
}
```

**Response** `201`

```json
{
  "id": 6,
  "title": "Photo walk",
  "created_at": "2026-12-31T07:01:02Z",
  "status": "accepted"
}
```

Shortened: 23 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 47,
  "user_id": 2,
  "actor_id": 1,
  "type": "other",
  "message": "test_owner added you to Photo walk",
  "target_type": "conversation",
  "target_id": 6,
  "is_read": false,
  "created_at": "2026-12-31 07:01:02",
  "event": "group_invite",
  "data": {
    "preview": "name_and_message",
    "is_group": "true",
    "conversation_id": "6"
  },
  "dedupe_key": "group_invite:6:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "Added you to the group",
  "title": "Photo walk"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "conversation_id": "6",
  "event": "group_invite",
  "is_group": "true",
  "message": "test_owner added you to Photo walk",
  "notification_id": "47",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "6",
  "target_type": "conversation",
  "type": "other",
  "vibrate": "true"
}
```

**Negative test:** User doesn't exist

`POST /api/chat/conversations` as **owner**

```json
{
  "participant_ids": [
    999999999
  ],
  "title": "x"
}
```

Expected: `404`, and no notification.

```json
{
  "message": "User(s) not found: 999999999"
}
```

---

## P2-11 New activity in a group I joined

- **Event:** `group_activity`
- **Endpoint:** `PATCH {{base_url}}/api/chat/conversations/{{walk_group_id}}`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **Note:** Name, photo or members changed: at most one of each kind per hour.

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "title": "Photo walk Sunday"
}
```

**Response** `200`

```json
{
  "message": "Group updated"
}
```

Shortened: 1 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 49,
  "user_id": 2,
  "actor_id": 1,
  "type": "other",
  "message": "test_owner updated Photo walk Sunday",
  "target_type": "conversation",
  "target_id": 6,
  "is_read": false,
  "created_at": "2026-12-31 07:01:02",
  "event": "group_activity",
  "data": {
    "preview": "name_and_message",
    "is_group": "true",
    "conversation_id": "6"
  },
  "dedupe_key": "group_activity:6:info:1",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner updated Photo walk Sunday",
  "title": "Photo walk Sunday"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "conversation_id": "6",
  "event": "group_activity",
  "is_group": "true",
  "message": "test_owner updated Photo walk Sunday",
  "notification_id": "49",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "6",
  "target_type": "conversation",
  "type": "other",
  "vibrate": "true"
}
```

**Negative test:** Not a member

`PATCH /api/chat/conversations/{{walk_group_id}}` as **private**

```json
{
  "title": "x"
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P2-12 Someone replied to my video comment

- **Event:** `video_comment_reply`
- **Endpoint:** `POST {{base_url}}/api/videos/uid/{{video_uid}}/comments/{{video_comment_id}}/reply`
- **Authentication:** Bearer access token of the **owner**
- **Recipient:** actor
- **First:** Publish a long video (`POST /api/videos`); Comment on it (`POST /api/videos/uid/{{video_uid}}/comments`)

**Request headers**

```
Authorization: Bearer {{owner_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "content": "Thanks for watching!"
}
```

**Response** `201`

```json
{
  "id": 2,
  "user_id": 1,
  "parent_id": 1,
  "content": "Thanks for watching!",
  "media_url": null,
  "media_type": null,
  "created_at": "2026-12-31T07:01:03+00:00",
  "edited_at": null,
  "replies_count": 0,
  "video_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
  "user": {
    "id": 1,
    "username": "test_owner",
    "full_name": "u8c66e7568",
    "avatar_url": "/static/avatars/test_owner.jpg",
    "is_following": false,
    "is_followed_by": false
  }
}
```

**Database record** (`notifications`)

```json
{
  "id": 52,
  "user_id": 2,
  "actor_id": 1,
  "type": "comment",
  "message": "test_owner replied to your comment: Thanks for watching!",
  "target_type": "video",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:01:04",
  "event": "video_comment_reply",
  "data": {
    "comment_id": "2",
    "content_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
    "content_type": "video",
    "parent_comment_id": "1"
  },
  "dedupe_key": "video_comment:2",
  "actor_count": 1,
  "actor_ids": null
}
```

**FCM `notification`**

```json
{
  "body": "test_owner replied to your comment: Thanks for watching!",
  "title": "test_owner"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_owner.jpg",
  "actor_id": "1",
  "actor_username": "test_owner",
  "comment_id": "2",
  "content_type": "video",
  "content_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
  "event": "video_comment_reply",
  "message": "test_owner replied to your comment: Thanks for watching!",
  "notification_id": "52",
  "parent_comment_id": "1",
  "screen": "comments",
  "target_id": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
  "target_type": "video",
  "target_uid": "6c7d4a06-bc9e-4a21-9c06-a00013f199d1",
  "type": "comment"
}
```

**Negative test:** Comment doesn't exist

`POST /api/videos/uid/{{video_uid}}/comments/999999999/reply` as **owner**

```json
{
  "content": "x"
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Comment not found"
}
```

---

## P2-13 Someone reacted to my content (comment)

- **Event:** `comment_like`
- **Endpoint:** `POST {{base_url}}/api/likes`
- **Authentication:** Bearer access token of the **third**
- **Recipient:** actor
- **Note:** Posts and reels have likes (P1-06, P1-07), stories have emoji reactions (P1-17).

**Request headers**

```
Authorization: Bearer {{third_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "target_type": "comment",
  "target_id": {{comment_id}}
}
```

**Response** `201`

```json
{
  "message": "Liked",
  "like": {
    "id": 4,
    "user_id": 3,
    "user": {
      "id": 3,
      "username": "test_third",
      "full_name": "u1c60ece7c",
      "avatar_url": "/static/avatars/test_third.jpg",
      "is_following": false,
      "is_followed_by": false
    },
    "target_type": "comment",
    "target_id": 1,
    "created_at": "2026-12-31T07:01:04Z"
  },
  "likes_count": 1
}
```

**Database record** (`notifications`)

```json
{
  "id": 53,
  "user_id": 2,
  "actor_id": 3,
  "type": "like",
  "message": "test_third liked your comment",
  "target_type": "comment",
  "target_id": 1,
  "is_read": false,
  "created_at": "2026-12-31 07:01:04",
  "event": "comment_like",
  "data": {
    "comment_id": "1",
    "content_id": "1",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "content_type": "post"
  },
  "dedupe_key": "comment_like:1:1",
  "actor_count": 1,
  "actor_ids": [
    3
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_third liked your comment",
  "title": "test_third"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_third.jpg",
  "actor_id": "3",
  "actor_username": "test_third",
  "comment_id": "1",
  "content_id": "1",
  "content_type": "post",
  "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
  "event": "comment_like",
  "message": "test_third liked your comment",
  "notification_id": "53",
  "screen": "comments",
  "target_id": "1",
  "target_type": "comment",
  "type": "like"
}
```

**Negative test:** Comment doesn't exist

`POST /api/likes` as **third**

```json
{
  "target_type": "comment",
  "target_id": 999999999
}
```

Expected: `404`, and no notification.

```json
{
  "message": "Comment not found"
}
```

---

## P2-13b Someone reacted to my message

- **Event:** `message_reaction`
- **Endpoint:** `POST {{base_url}}/api/chat/messages/{{poll_message_id}}/react`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/json
```

**Request**

```json
{
  "emoji": "👍"
}
```

**Response** `200`

```json
{
  "id": 12,
  "conversation_id": 3,
  "sender_id": 1,
  "content": "Which weekend?",
  "poll": {
    "id": 1,
    "message_id": 12,
    "conversation_id": 3,
    "creator_id": 1,
    "question": "Which weekend?",
    "allow_multiple_answers": false,
    "is_closed": false,
    "closed_at": null,
    "total_votes": 1,
    "voters_count": 1,
    "my_option_ids": [
      1
    ],
    "options": [
      {
        "id": 1,
        "text": "12 June",
        "votes_count": 1,
        "percent": 100.0,
        "voted_by_me": true,
        "voter_ids": [
          2
        ]
      },
      {
        "id": 2,
        "text": "19 June",
        "votes_count": 0,
        "percent": 0.0,
        "voted_by_me": false,
        "voter_ids": []
      }
    ],
    "created_at": "2026-12-31T07:01:00Z"
  },
  "status": "sent",
  "created_at": "2026-12-31T07:01:00Z"
}
```

Shortened: 30 more fields, unchanged by this work.

**Database record** (`notifications`)

```json
{
  "id": 54,
  "user_id": 1,
  "actor_id": 2,
  "type": "like",
  "message": "test_actor reacted 👍 to your message",
  "target_type": "conversation",
  "target_id": 3,
  "is_read": false,
  "created_at": "2026-12-31 07:01:05",
  "event": "message_reaction",
  "data": {
    "preview": "name_and_message",
    "is_group": "true",
    "message_id": "12",
    "conversation_id": "3"
  },
  "dedupe_key": "message_reaction:12:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor reacted 👍 to your message",
  "title": "Goa trip"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "conversation_id": "3",
  "event": "message_reaction",
  "is_group": "true",
  "message": "test_actor reacted 👍 to your message",
  "message_id": "12",
  "notification_id": "54",
  "preview": "name_and_message",
  "screen": "chat",
  "show_on_lock_screen": "true",
  "sound": "default",
  "target_id": "3",
  "target_type": "conversation",
  "type": "like",
  "vibrate": "true"
}
```

**Negative test:** Not a member

`POST /api/chat/messages/{{poll_message_id}}/react` as **private**

```json
{
  "emoji": "👍"
}
```

Expected: `403 or 404`, and no notification.

```json
{
  "message": "You're not a participant in this conversation"
}
```

---

## P2-14 Someone shared my story

- **Event:** `story_reshare`
- **Endpoint:** `POST {{base_url}}/api/stories/{{story_id}}/reshare`
- **Authentication:** Bearer access token of the **actor**
- **Recipient:** owner

**Request headers**

```
Authorization: Bearer {{actor_token}}
Accept: application/json
Content-Type: application/x-www-form-urlencoded
```

**Request**

`application/x-www-form-urlencoded`:

| Field | Value |
|---|---|
| `caption` | `This!` |

**Response** `201`

```json
{
  "id": 2,
  "user_id": 2,
  "user": {
    "id": 2,
    "username": "test_actor",
    "full_name": "u2c6a53aa6",
    "avatar_url": "/static/avatars/test_actor.jpg",
    "is_following": false,
    "is_followed_by": false
  },
  "media_url": "/static/stories/d027bda1960e4f969b2b41806d81fc24.jpg",
  "media_type": "image",
  "caption": "This!",
  "created_at": "2026-12-31T07:01:06Z",
  "expires_at": "2027-01-01T07:01:06Z",
  "views_count": 0,
  "viewed_by_me": false,
  "reactions_count": 0,
  "my_reaction": null,
  "location": null,
  "mentions": [],
  "tags_count": 0,
  "tags": [],
  "poll": null,
  "question": null,
  "close_friends_only": false,
  "editor_state": null,
  "source_story_id": 1,
  "is_reshare": true
}
```

**Database record** (`notifications`)

```json
{
  "id": 55,
  "user_id": 1,
  "actor_id": 2,
  "type": "share",
  "message": "test_actor added your story to their story",
  "target_type": "story",
  "target_id": 2,
  "is_read": false,
  "created_at": "2026-12-31 07:01:06",
  "event": "story_reshare",
  "data": {
    "story_id": "2",
    "source_story_id": "1"
  },
  "dedupe_key": "story_reshare:1:1",
  "actor_count": 1,
  "actor_ids": [
    2
  ]
}
```

**FCM `notification`**

```json
{
  "body": "test_actor added your story to their story",
  "title": "test_actor"
}
```

**FCM `data`**

```json
{
  "actor_avatar": "/static/avatars/test_actor.jpg",
  "actor_id": "2",
  "actor_username": "test_actor",
  "event": "story_reshare",
  "message": "test_actor added your story to their story",
  "notification_id": "55",
  "screen": "story_viewer",
  "source_story_id": "1",
  "story_id": "2",
  "target_id": "2",
  "target_type": "story",
  "type": "story"
}
```

**Negative test:** Story doesn't exist

`POST /api/stories/999999999/reshare` as **actor**

`application/x-www-form-urlencoded`:

| Field | Value |
|---|---|
| `caption` | `x` |

Expected: `404`, and no notification.

```json
{
  "message": "Story not found"
}
```

---

## A complete FCM message

What is handed to Firebase for P1-08, for one device:

```json
{
  "android": {
    "notification": {
      "default_vibrate_timings": true,
      "sound": "default",
      "tag": "n8"
    },
    "priority": "high"
  },
  "apns": {
    "headers": {
      "apns-collapse-id": "n8",
      "apns-priority": "10",
      "apns-push-type": "alert"
    },
    "payload": {
      "aps": {
        "sound": "default"
      }
    }
  },
  "data": {
    "actor_avatar": "/static/avatars/test_actor.jpg",
    "actor_id": "2",
    "actor_username": "test_actor",
    "comment_id": "1",
    "content_id": "1",
    "content_type": "post",
    "content_uid": "2ee4bce3-d9f1-4f0f-94ae-7fba0c2caaa7",
    "event": "post_comment",
    "message": "test_actor commented on your post: Beautiful colours!",
    "notification_id": "8",
    "screen": "comments",
    "target_id": "1",
    "target_type": "post",
    "type": "comment"
  },
  "notification": {
    "body": "test_actor commented on your post: Beautiful colours!",
    "title": "test_actor"
  },
  "token": "<device token of the recipient>"
}
```

## Device, preference and list requests

| Request | Payload |
|---|---|
| `POST /api/notifications/device-token` | `{"token": "TEST-FCM-TOKEN-0001", "platform": "android"}` |
| `DELETE /api/notifications/device-token` | `{"token": "TEST-FCM-TOKEN-0001"}` |
| `PUT /api/notifications/preferences` | `{"likes_enabled": false, "posts_enabled": true}` |
| `GET /api/notifications?limit=20&offset=20` | none (page 2) |
| `PUT /api/notifications/101/read` | none |
| `GET /api/notifications/unread-count` | none; answers `{"unread_count": 24}` |

All responses: `notification_api_response_sheet.md`.
