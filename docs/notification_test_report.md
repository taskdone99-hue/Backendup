# Notification test report

## Results

| Check | Result | Firebase |
|---|---|---|
| Complete regression suite | **6,013 passed, 1 failed, 2 skipped** (failure known, see below) | mocked |
| of these, new notification tests | 58 passed, 0 failed | mocked |
| Postman collection run with Newman on a local server (MySQL), four new accounts | 155 requests, 277 checks, 0 failed | mocked |
| All 38 event requests: response, saved row, FCM message, negative case | 38 of 38 | mocked |
| Simultaneous requests on MySQL | passed, no server errors | mocked |
| Upgrade of a MySQL database made by the previous version | passed; the second run changes nothing | not used |
| API comparison with the previous version | 2 endpoints added, only optional fields added, nothing removed or changed | not used |
| Python compilation | passed | not used |
| **Delivery to a real phone through Firebase** | **NOT TESTED** | no credentials available |

**Mocked** means: messages are built by the real Firebase SDK, but the call to Google is replaced.
It proves who gets which message, not that Google accepts it or a phone shows it.

### The failure and the skipped tests

- `test_video_render_pipeline.py::test_text_background_box_is_solid_and_timed[Inter-Regular.otf]` compares pixels of a rendered font. It failed the same way before this work and has nothing to do with notifications.
- The 2 skipped tests only run on Windows.

### Changed existing test

`test_smoke.py` checks the exact list of fields in a WebSocket notification. The six new fields were added to that list. No other existing test was changed or skipped.

## The 14 required checks

All in `test/test_notification_events.py`, plus the existing push tests in `test/test_mentions_extra.py`.

| # | Check | Tests |
|---|---|---|
| 1 | Correct recipient | every event test (`check()`) |
| 2 | Nobody else | every event test: no other user has a row for the event |
| 3 | Not the actor | every event test; own likes, saves, comments and votes |
| 4 | Switched-off preference | `test_a_switched_off_category_blocks_only_new_ones` (7 categories), `test_push_off_keeps_the_notification`, `test_new_reel_reaches_nobody_when[posts_off]` |
| 5 | Saved correctly | every event test: actor, type, text, target, unread |
| 6 | Several devices | every event for the owner, who has two phones |
| 7 | No duplicates | repeated follow, like, save, share, vote; job run twice; `test_two_requests_at_once_make_one_row` |
| 8 | Invalid ids | follow, like, save, poll vote, details; 38 negative requests in Postman |
| 9 | Deleted or unpublished content | `test_new_reel_reaches_nobody_when`, drafts, scheduled and still processing reels |
| 10 | Private accounts | `test_private_account_mention_only_reaches_who_can_open_it`, follow requests |
| 11 | Background failures and retries | `test_fan_out_uses_a_fixed_number_of_queries_and_survives_a_crash`, `test_temporary_failure_is_retried_and_dead_tokens_removed` |
| 12 | Invalid tokens removed | same |
| 13 | Existing messages, stories, collaborations | all existing tests, plus new ones for each |
| 14 | Pagination and unread count | `test_pagination_unread_count_and_details` |

Also tested: a broken notification never breaks a like, comment, message or save; hidden chat previews;
restricted people; the payload limit; the database upgrade; the number of queries of the list.

## On MySQL with simultaneous requests

| Situation | Result |
|---|---|
| 24 likes at once from 12 people | one row that counts 12 people |
| 12 follows at once | 12 rows, none twice |
| 5 story reactions at once with 3 emojis | 3 rows |
| New post, 12 followers | 11 `new_post`, and one `post_mention` for the person mentioned |
| Firebase answers after 0.3 s | the comment request doesn't wait for it |

Two problems were found by these tests and fixed: names could get lost when many people liked at once, and
a push could log an error when two people joined the same notification at the same moment.

## Run it again

New tests only:

```bash
python -m pytest test/test_notification_events.py
```

Everything:

```bash
python -m pytest test test_smoke.py
```

Postman, with your own test files in the current folder and the tokens in the environment file:

```bash
npx newman run docs/Backendup_Notifications_Postman_Collection.json -e docs/Backendup_Notifications_Postman_Environment.json
```

## Test with real Firebase

1. Put the Firebase credentials on **staging** and start it.
2. Log in on an Android phone and an iPhone with the app.
3. Like a post of that account from another account.
4. `GET /api/notifications/{id}/push-status` must say `sent`, and both phones must show the notification, also with the app closed.
5. Tap it: the app must open the screen named in `screen`.

## Still open

- Real delivery, sound and tap behaviour on phones.
- The app has to use `screen` and the ids; only the server was changed.
- How long building the unique index takes on the production table (size unknown here).
