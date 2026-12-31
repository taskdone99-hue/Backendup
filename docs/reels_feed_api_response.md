# Reels feeds: response

Every feed and list of reels names a reel by **`reel_uid`**. `video_uid` is only the UID of a long video.
The numeric reel id is never returned.

## Endpoints

| Method | Endpoint | Where the reels are |
|---|---|---|
| GET | `/api/reels/feed` | `items[]` |
| GET | `/api/reels/home` | `items[]` |
| GET | `/api/reels/trending` | `items[]` |
| GET | `/api/reels/uid/{reel_uid}/remixes` | `items[]` |
| GET | `/api/videos/uid/{reel_uid}/remixes` (old address, with a reel's UID) | `items[]` |
| GET | `/api/audio/{audio_id}/reels` | `items[]` |
| GET | `/api/users/{user_id}/reels` | `items[]` |
| GET | `/api/users/{user_id}/saved/reels` | `items[]` |
| GET | `/api/saved`, `/api/saved/collections/{collection_id}` | `items[].reel` |
| GET | `/api/users/{user_id}/tagged` | `items[].reel` |
| GET | `/api/explore/search` | `reels.items[]` |
| GET | `/api/locations/{location_id}/reels` | `items[]` |

## What changed

| Before | Now |
|---|---|
| `video_uid` | `reel_uid` (same value) |
| `remix_of.video_uid` | `remix_of.reel_uid` (same value) |

Nothing else changed. **This breaks app versions that read `video_uid` from these lists.**
Open a reel with `GET /api/reels/uid/{reel_uid}`.

Not changed: answers about one reel (`POST /api/reels`, `GET /api/reels/uid/{reel_uid}`, its settings, remix info and audio details) still say `video_uid`.

## `GET /api/reels/feed`

- Access token: optional
- `limit` 1 to 50 (default 10), `offset` (default 0)
- `200` as below, `400` `{"message": "..."}` for a bad `limit` or `offset`

Real response from a local test server (test data; the second reel is left out here):

```json
{
  "total": 2,
  "limit": 20,
  "offset": 0,
  "items": [
    {
      "reel_uid": "40810f22-bedb-4dc8-b19f-d37cf4b73aff",
      "upload_status": "PUBLISHED",
      "upload_progress": 100,
      "user_id": 2,
      "caption": "Goa remix",
      "video_url": "/static/reels/r_0bc36e58179b42e5a1bdcf1abbf92ea8.mp4",
      "thumbnail_url": "/static/thumbnails/9d29ec65de5d4d0c81dadd959c6828fb.jpg",
      "created_at": "2026-12-31T07:36:22Z",
      "editor_state": null,
      "source": "gallery",
      "title": "Goa remix",
      "hashtags": [],
      "remixed_from_uid": "2b5dfcd9-d6ca-42e3-bfbc-58b3dcc88490",
      "remix_of": {
        "title": "Goa sunset",
        "caption": "Goa sunset #goa",
        "thumbnail_url": "/static/thumbnails/2c028cba0b8a4009b9d0acf4ad1217b7.jpg",
        "user": {
          "id": 1,
          "username": "test_owner",
          "full_name": "Test Owner",
          "avatar_url": null,
          "is_following": false,
          "is_followed_by": false
        },
        "reel_uid": "2b5dfcd9-d6ca-42e3-bfbc-58b3dcc88490"
      },
      "user": {
        "id": 2,
        "username": "test_remixer",
        "full_name": "Test Remixer",
        "avatar_url": null,
        "is_following": false,
        "is_followed_by": false
      },
      "likes_count": 1,
      "comments_count": 0,
      "share_count": 0,
      "share_count_hidden": false,
      "saved_count": 0,
      "save_count_hidden": false,
      "is_liked": true,
      "like_id": 2,
      "is_saved": true,
      "location_name": null,
      "location_latitude": null,
      "location_longitude": null,
      "location": null,
      "collaborators": [],
      "tags_count": 1,
      "tags": [
        {
          "id": 1,
          "username": "test_owner",
          "full_name": "Test Owner",
          "avatar_url": null,
          "is_following": false,
          "is_followed_by": false
        }
      ],
      "audio": {
        "id": 1,
        "title": "Goa sunset",
        "artist": null,
        "audio_url": "/static/audio_original/f567e1b2ffb3403382aab85c8605c0dd.m4a",
        "audio_source": "original"
      },
      "audio_source": "original",
      "language": null,
      "ai_generated": false,
      "comments_enabled": true,
      "hide_like_count": false,
      "hide_comments": false,
      "audience": "everyone",
      "age_restriction": null,
      "remixing_enabled": true,
      "remix_speed": 1.0,
      "remix_filter": "natural",
      "audio_start_seconds": 0.0,
      "remix_seconds": 4.0,
      "remix_max_duration_seconds": 4,
      "plays_count": null,
      "is_original_audio": false,
      "downloads_enabled": true,
      "visibility": "public",
      "schedule_enabled": false,
      "scheduled_at": null,
      "like_count_hidden": false,
      "comments_hidden": false
    }
  ]
}
```

## Postman

`Backendup_Reels_Feed_Postman_Collection.json` checks all lists above except saved collections (covered by `test/test_reel_feed_uid.py`). Set `base_url`, `access_token` and the ids of a test account.
