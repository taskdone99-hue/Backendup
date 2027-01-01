# Uploads, home feed video and profile pictures

What the app can rely on. URLs, sign-in and existing fields are unchanged.

## When is an upload finished?

| Upload call | Poll | Finished when | Failed when |
|---|---|---|---|
| `POST /api/posts`, `/api/reels`, `/api/videos` (normal) | nothing | the 201 answer: it is live | any 4xx |
| the same with `Prefer: respond-async` (202; reels and long videos) | `GET /api/media/jobs/{upload_id}` | `status` = `completed` | `status` = `failed`, reason in `error` |
| `POST /api/uploads` (background upload) | `GET /api/uploads/{upload_id}` | `status` = `READY` | `FAILED` or `REJECTED`, reason in `error.message` |
| `/api/reels/initiate` or `/api/videos/initiate`, then `PUT .../upload` (draft) | `GET .../{uid}/status` | see below | `processing.status` = `failed`, reason in `processing.error` |

**Draft uploads stay `PROCESSING` until the app goes on.** When
`processing.status` is `completed` the server has nothing left to do:

1. `POST /api/reels/{uid}/complete` -> `upload_status` = `READY`
2. `POST /api/reels/{uid}/publish` -> `upload_status` = `PUBLISHED`

Only then is the Reel live. An app that waits for `PUBLISHED` without these two
calls waits forever.

**Changed:** `GET .../status` now also sends `processing` when the file was
handled inside the upload request (before, only for background processing):

```json
{
  "reel_uid": "9f0c...", "upload_status": "PROCESSING", "upload_progress": 100,
  "video_url": "http://HOST/static/reels/a.mp4", "thumbnail_url": "http://HOST/static/video_thumbnails/a.jpg",
  "processing": {"upload_id": null, "status": "completed", "progress": 100, "attempts": 1, "error": null, "status_url": null}
}
```

If the server restarts while it works on a video, the work starts again by
itself within about three minutes. Keep polling; don't upload again.

## Videos

A file that can't be played is refused (400, `The video file is incomplete or
damaged. Please upload it again`) and not published. Draft uploads report it
as before.

## Profile and group pictures

`POST /api/users/{id}/avatar`, `POST /api/chat/conversations/{id}/avatar`

- JPEG, PNG, GIF and WebP, up to 50 MB and 64 megapixels. The labels
  `image/jpg`, `image/*` and `application/octet-stream` are accepted too; the
  file itself decides.
- Anything else, for example HEIC, or a picture that is cut off: 400, and the
  old picture stays. Convert HEIC to JPEG in the app.

## Checks on the server

```bash
python -m app.media_worker --check-uploads   # stuck uploads, broken profile pictures, address of stored links
python -m app.media_worker --check-videos    # published videos phones can't play
```

Both only read.
