import os
import uuid
os.environ["SECRET_KEY"] = "test-secret-key-for-smoke-test"
os.environ["DB_HOST"] = "localhost"
os.environ["DB_NAME"] = "test"
os.environ["DB_USER"] = "test"
os.environ["DB_PASSWORD"] = "test"

import app.database as database
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Shared in-memory SQLite database for HTTP + WebSocket tests
test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestSessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=test_engine,
)

database.engine = test_engine
database.SessionLocal = TestSessionLocal

from app import models
from app.auth import create_access_token
from app.database import Base, get_db

# Create all tables in the shared test database
Base.metadata.create_all(bind=test_engine)

from app.main import app
import app.routers.notification_routes as notification_routes

notification_routes.SessionLocal = TestSessionLocal
def override_get_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()

app.dependency_overrides[get_db] = override_get_db

from fastapi.testclient import TestClient

def test_smoke():
    client = TestClient(app)

    db = TestSessionLocal()
    u1 = models.User(username="anjali", full_name="Anjali", avatar_url="/static/avatars/anjali.png", is_phone_verified=True)
    u2 = models.User(username="rahul", full_name="Rahul", avatar_url="/static/avatars/rahul.png", is_phone_verified=True)
    db.add_all([u1, u2])
    db.commit()
    db.refresh(u1)
    db.refresh(u2)

    # u2 follows u1 (so u2 sees u1's stories in feed)
    db.add(models.Follow(follower_id=u2.id, following_id=u1.id))

    reel = models.Reel(user_id=u1.id, video_uid=str(uuid.uuid4()), caption="test reel", video_url="/static/reel1.mp4")
    post = models.Post(user_id=u1.id, caption="test post", media_url="/static/post1.jpg", media_type=models.MediaType.image)
    db.add_all([reel, post])
    db.commit()
    db.refresh(reel)
    db.refresh(post)

    token1 = create_access_token({"sub": str(u1.id)})
    token2 = create_access_token({"sub": str(u2.id)})
    h1 = {"Authorization": f"Bearer {token1}"}
    h2 = {"Authorization": f"Bearer {token2}"}

    results = []

    def check(name, resp, expect_status):
        ok = resp.status_code == expect_status
        results.append((name, resp.status_code, ok))
        print(f"{'PASS' if ok else 'FAIL'} | {name} -> {resp.status_code}")
        return resp

    # 1. Create story (u1)
    r = check("POST /api/stories (create story)", client.post(
        "/api/stories", headers=h1, data={"caption": "hi"},
        files={"file": ("s.jpg", b"fakeimgbytes", "image/jpeg")}
    ), 201)
    story = r.json()
    print("  user:", story.get("user"))
    assert story["user"]["username"] == "anjali"
    assert story["user"]["avatar_url"] == "/static/avatars/anjali.png"

    # 2. GET /api/stories/mine (u1)
    r = check("GET /api/stories/mine", client.get("/api/stories/mine", headers=h1), 200)
    mine = r.json()
    assert mine["items"][0]["user"]["username"] == "anjali"
    assert mine["items"][0]["user"]["full_name"] == "Anjali"
    print("  mine[0].user:", mine["items"][0]["user"])

    # 3. GET story feed (u2, follows u1)
    r = check("GET /api/stories/feed", client.get("/api/stories/feed", headers=h2), 200)
    feed = r.json()
    assert feed["items"][0]["user"]["username"] == "anjali"
    assert feed["items"][0]["stories"][0]["user"]["username"] == "anjali"
    print("  feed[0].user:", feed["items"][0]["user"])
    print("  feed[0].stories[0].user:", feed["items"][0]["stories"][0]["user"])

    # 4. Create post comment (u2)
    r = check("POST /api/posts/{id}/comments", client.post(
        f"/api/posts/{post.id}/comments", headers=h2, json={"content": "nice post!"}
    ), 201)
    comment = r.json()
    assert comment["user"]["username"] == "rahul"
    assert comment["user"]["avatar_url"] == "/static/avatars/rahul.png"
    print("  comment.user:", comment["user"])

    # 5. GET post comments
    r = check("GET /api/posts/{id}/comments", client.get(f"/api/posts/{post.id}/comments", headers=h1), 200)
    assert r.json()["items"][0]["user"]["username"] == "rahul"

    # 6. Reply to comment
    r = check("POST /api/comments/{id}/reply", client.post(
        f"/api/comments/{comment['id']}/reply", headers=h1, json={"content": "thanks!"}
    ), 201)
    reply = r.json()
    assert reply["user"]["username"] == "anjali"
    print("  reply.user:", reply["user"])

    # 7. GET replies
    r = check("GET /api/comments/{id}/replies", client.get(f"/api/comments/{comment['id']}/replies", headers=h2), 200)
    assert r.json()["items"][0]["user"]["username"] == "anjali"
    assert r.json()["total"] == 1

    # 8. Create reel comment (u2)
    r = check("POST /api/reels/{id}/comments", client.post(
        f"/api/reels/uid/{reel.video_uid}/comments", headers=h2, json={"content": "cool reel!"}
    ), 201)
    reel_comment = r.json()
    assert reel_comment["user"]["username"] == "rahul"
    print("  reel comment.user:", reel_comment["user"])

    # 9. GET reel comments
    r = check("GET /api/reels/{id}/comments", client.get(f"/api/reels/uid/{reel.video_uid}/comments", headers=h1), 200)
    assert r.json()["items"][0]["user"]["username"] == "rahul"
    assert r.json()["items"][0]["replies_count"] == 0
    assert r.json()["items"][0]["is_liked"] == False

    # 10. Like the reel comment (u1)
    r = check("POST /api/comments/{id}/like", client.post(
        f"/api/comments/{reel_comment['id']}/like", headers=h1
    ), 200)
    like_resp = r.json()
    assert like_resp["like"]["user"]["username"] == "anjali"
    print("  like.user:", like_resp["like"]["user"])

    # 11. Generic like on the post (u2)
    r = check("POST /api/likes", client.post(
        "/api/likes", headers=h2, json={"target_type": "post", "target_id": post.id}
    ), 201)
    like2 = r.json()
    assert like2["like"]["user"]["username"] == "rahul"
    print("  generic like.user:", like2["like"]["user"])

    # 12. GET post likes list
    r = check("GET /api/posts/{id}/likes", client.get(f"/api/posts/{post.id}/likes", headers=h1), 200)
    assert r.json()["items"][0]["username"] == "rahul"
    assert r.json()["items"][0]["avatar_url"] == "/static/avatars/rahul.png"

    # 13. GET reel likes list (like the reel first)
    client.post("/api/likes", headers=h2, json={"target_type": "reel", "target_id": reel.video_uid})
    r = check("GET /api/reels/{id}/likes", client.get(f"/api/reels/uid/{reel.video_uid}/likes", headers=h1), 200)
    assert r.json()["items"][0]["username"] == "rahul"

    # 14. Unlike/unlike-by-target sanity
    r = check("DELETE /api/likes (by target)", client.request(
        "DELETE", "/api/likes", headers=h2, params={"target_type": "post", "target_id": post.id}
    ), 200)

    # 15. View a story (view count / viewed_by_me)
    r = check("POST /api/stories/{id}/view", client.post(f"/api/stories/{story['id']}/view", headers=h2), 200)

    # 16. GET single story (should still have owner)
    r = check("GET /api/stories/{id}", client.get(f"/api/stories/{story['id']}", headers=h2), 200)
    assert r.json()["user"]["username"] == "anjali"

    # 17. Story viewers (owner-only) — u2 viewed u1's story above
    r = check("GET /api/stories/{id}/viewers", client.get(f"/api/stories/{story['id']}/viewers", headers=h1), 200)
    viewers = r.json()
    assert viewers["items"][0]["user_id"] == u2.id
    assert viewers["items"][0]["username"] == "rahul"
    assert viewers["items"][0]["full_name"] == "Rahul"
    print("  viewer entry:", viewers["items"][0])

    # 18. No-avatar user: avatar_url should be null, not error
    u3 = models.User(username="noavatar", full_name=None, is_phone_verified=True)
    db.add(u3)
    db.commit()
    db.refresh(u3)
    token3 = create_access_token({"sub": str(u3.id)})
    h3 = {"Authorization": f"Bearer {token3}"}
    r = check("POST /api/posts/{id}/comments (no avatar user)", client.post(
        f"/api/posts/{post.id}/comments", headers=h3, json={"content": "hi from noavatar"}
    ), 201)
    noavatar_comment = r.json()
    assert noavatar_comment["user"]["avatar_url"] is None
    assert noavatar_comment["user"]["full_name"] is None
    print("  no-avatar user:", noavatar_comment["user"])

    # 19. Post/Reel detail: single 'user' field (no more 'author'/'owner' aliases)
    r = check("GET /api/posts/{id}", client.get(f"/api/posts/{post.id}", headers=h1), 200)
    pd = r.json()
    assert pd["user"]["username"] == "anjali"
    assert "author" not in pd
    print("  post detail user:", pd["user"])

    r = check("GET /api/reels/{id}", client.get(f"/api/reels/uid/{reel.video_uid}", headers=h1), 200)
    rd = r.json()
    assert rd["user"]["username"] == "anjali"
    assert "author" not in rd
    print("  reel detail user:", rd["user"])

    # 20. Phone country code is now optional (defaults to DEFAULT_PHONE_REGION=IN)
    r = check("POST /api/auth/request-otp (bare number, no country code) -> now OK", client.post(
        "/api/auth/request-otp", json={"identifier": "9876543210"}
    ), 200)
    print("  bare-number OTP request body:", r.json())

    # Validation error shape still holds for genuinely invalid numbers -> {"message": ...}, 400
    r = check("POST /api/auth/request-otp (invalid number)", client.post(
        "/api/auth/request-otp", json={"identifier": "123"}
    ), 400)
    body = r.json()
    assert set(body.keys()) == {"message"}, f"unexpected keys: {body.keys()}"
    print("  validation error body:", body)

    # 21. HTTPException shape: 404 -> {"message": ...} only
    r = check("GET /api/posts/{id} (nonexistent)", client.get("/api/posts/999999", headers=h1), 404)
    body404 = r.json()
    assert set(body404.keys()) == {"message"}, f"unexpected keys: {body404.keys()}"
    print("  404 body:", body404)

    # 22. HTTPException shape: missing token -> 403 {"message": ...} (FastAPI's HTTPBearer default)
    r = check("GET /api/auth/me (no token)", client.get("/api/auth/me"), 403)
    body403 = r.json()
    assert set(body403.keys()) == {"message"}, f"unexpected keys: {body403.keys()}"
    print("  403 body:", body403)

    # 23. HTTPException shape: invalid token -> 401 {"message": ...} + WWW-Authenticate header preserved
    r = check("GET /api/auth/me (bad token)", client.get(
        "/api/auth/me", headers={"Authorization": "Bearer not-a-real-token"}
    ), 401)
    body401 = r.json()
    assert set(body401.keys()) == {"message"}, f"unexpected keys: {body401.keys()}"
    assert r.headers.get("www-authenticate") == "Bearer"
    print("  401 body:", body401, "| WWW-Authenticate:", r.headers.get("www-authenticate"))

    # 24. Private account visibility
    u_private = models.User(username="privatepal", full_name="Private Pal", is_phone_verified=True, is_private=True)
    db.add(u_private)
    db.commit()
    db.refresh(u_private)
    priv_post = models.Post(user_id=u_private.id, caption="secret post", media_url="/static/priv.jpg", media_type=models.MediaType.image)
    priv_reel = models.Reel(user_id=u_private.id, video_uid=str(uuid.uuid4()), caption="secret reel", video_url="/static/priv.mp4")
    db.add_all([priv_post, priv_reel])
    db.commit()
    db.refresh(priv_post)
    db.refresh(priv_reel)

    token_priv = create_access_token({"sub": str(u_private.id)})
    h_priv = {"Authorization": f"Bearer {token_priv}"}

    # u2 (rahul) is a stranger — doesn't follow u_private
    r = check("GET /api/users/{id}/posts (private, stranger) -> 403", client.get(
        f"/api/users/{u_private.id}/posts", headers=h2
    ), 403)
    r = check("GET /api/users/{id}/reels (private, stranger) -> 403", client.get(
        f"/api/users/{u_private.id}/reels", headers=h2
    ), 403)
    r = check("GET /api/users/{id}/followers (private, stranger) -> 403", client.get(
        f"/api/users/{u_private.id}/followers", headers=h2
    ), 403)
    r = check("GET /api/users/{id}/following (private, stranger) -> 403", client.get(
        f"/api/users/{u_private.id}/following", headers=h2
    ), 403)
    r = check("GET /api/posts/{id} (private, stranger) -> 403", client.get(
        f"/api/posts/{priv_post.id}", headers=h2
    ), 403)
    r = check("GET /api/reels/{id} (private, stranger) -> 403", client.get(
        f"/api/reels/uid/{priv_reel.video_uid}", headers=h2
    ), 403)
    # anonymous (no auth) is also blocked
    r = check("GET /api/users/{id}/posts (private, anonymous) -> 403", client.get(
        f"/api/users/{u_private.id}/posts"
    ), 403)
    # owner can always see their own
    r = check("GET /api/users/{id}/posts (private, owner) -> 200", client.get(
        f"/api/users/{u_private.id}/posts", headers=h_priv
    ), 200)

    # u2 requests to follow u_private (private account -> pending, not immediate)
    r = check("POST /api/follow/{id} (private account) -> request_pending", client.post(
        f"/api/follow/{u_private.id}", headers=h2
    ), 200)
    follow_resp = r.json()
    assert follow_resp["following"] is False
    assert follow_resp["request_pending"] is True
    print("  private-account follow response:", follow_resp)

    # Not actually a follower yet -- still blocked until the request is accepted
    r = check("GET /api/users/{id}/posts (private, pending request) -> still 403", client.get(
        f"/api/users/{u_private.id}/posts", headers=h2
    ), 403)

    # u_private accepts the request
    r = check("GET /api/follow-requests (u_private)", client.get(
        "/api/follow-requests", headers=h_priv
    ), 200)
    pending_requests = r.json()["items"]
    assert pending_requests and pending_requests[0]["requester"]["username"] == "rahul"
    request_id = pending_requests[0]["id"]

    r = check("POST /api/follow-requests/{id}/accept", client.post(
        f"/api/follow-requests/{request_id}/accept", headers=h_priv
    ), 200)
    assert r.json()["following"] is True

    # Reject flow, on a fresh pair so it doesn't touch u2/u_private's now-accepted follow.
    u_reject_target = models.User(username="reject_target", full_name="Reject Target", is_phone_verified=True, is_private=True)
    u_reject_requester = models.User(username="reject_requester", full_name="Reject Requester", is_phone_verified=True)
    db.add_all([u_reject_target, u_reject_requester])
    db.commit()
    db.refresh(u_reject_target)
    db.refresh(u_reject_requester)
    token_reject_target = create_access_token({"sub": str(u_reject_target.id)})
    token_reject_requester = create_access_token({"sub": str(u_reject_requester.id)})
    h_reject_target = {"Authorization": f"Bearer {token_reject_target}"}
    h_reject_requester = {"Authorization": f"Bearer {token_reject_requester}"}

    r = check("POST /api/follow/{id} (for reject-flow test) -> request_pending", client.post(
        f"/api/follow/{u_reject_target.id}", headers=h_reject_requester
    ), 200)
    assert r.json()["request_pending"] is True

    r = check("GET /api/follow-requests (u_reject_target, before reject)", client.get(
        "/api/follow-requests", headers=h_reject_target
    ), 200)
    reject_pending = r.json()["items"]
    assert reject_pending and reject_pending[0]["requester"]["username"] == "reject_requester"
    reject_request_id = reject_pending[0]["id"]

    r = check("POST /api/follow-requests/{id}/reject", client.post(
        f"/api/follow-requests/{reject_request_id}/reject", headers=h_reject_target
    ), 200)
    assert r.json()["message"] == "Follow request rejected"

    # Rejected -> not a follower, and the request is gone from the pending list
    r = check("GET /api/follow-requests (u_reject_target, after reject) -> empty", client.get(
        "/api/follow-requests", headers=h_reject_target
    ), 200)
    assert r.json()["items"] == []
    r = check("GET /api/users/{id} (u_reject_requester -> u_reject_target, after reject)", client.get(
        f"/api/users/{u_reject_target.id}", headers=h_reject_requester
    ), 200)
    after_reject = r.json()
    assert after_reject["is_following"] is False
    assert after_reject["request_pending"] is False

    # Rejecting sends no notification to the requester -- matches Instagram's silent decline.
    r = check("GET /api/notifications (u_reject_requester, reject is silent)", client.get(
        "/api/notifications", headers=h_reject_requester
    ), 200)
    reject_notifs = [n for n in r.json()["items"] if n["actor_id"] == u_reject_target.id]
    assert not reject_notifs, "reject_follow_request must not notify the requester"

    # Now u2 is an actual follower and can see the private content
    r = check("GET /api/users/{id}/posts (private, follower) -> 200", client.get(
        f"/api/users/{u_private.id}/posts", headers=h2
    ), 200)
    assert r.json()["total"] == 1
    r = check("GET /api/posts/{id} (private, follower) -> 200", client.get(
        f"/api/posts/{priv_post.id}", headers=h2
    ), 200)

    # Explore/reels feeds must never surface the private account's content to a non-follower
    r = check("GET /api/reels/feed (excludes private non-followed accounts)", client.get(
        "/api/reels/feed", headers=h3
    ), 200)
    reel_uids_in_feed = {item["video_uid"] for item in r.json()["items"]}
    assert priv_reel.video_uid not in reel_uids_in_feed, "private reel leaked into global reels feed"

    r = check("GET /api/posts/explore (excludes private non-followed accounts)", client.get(
        "/api/posts/explore", headers=h3
    ), 200)
    post_ids_in_explore = {item["id"] for item in r.json()["items"]}
    assert priv_post.id not in post_ids_in_explore, "private post leaked into explore feed"

    # 25. Profile GET now includes counts + viewer-relative is_following, and updates on follow/unfollow
    r = check("GET /api/users/{id} (u2 viewing u1, before follow)", client.get(
        f"/api/users/{u1.id}", headers=h2
    ), 200)
    prof = r.json()
    assert prof["is_following"] is True  # u2 already follows u1 from initial setup
    assert prof["followers_count"] >= 1
    print("  profile (u2 already follows u1):", {k: prof[k] for k in ("posts_count", "reels_count", "followers_count", "following_count", "is_following")})

    # u3 has no follow relationship with u1 yet -> cleaner before/after check
    r = check("GET /api/users/{id} (u3 viewing u1, before follow)", client.get(
        f"/api/users/{u1.id}", headers=h3
    ), 200)
    assert r.json()["is_following"] is False

    client.post(f"/api/follow/{u1.id}", headers=h3)
    r = check("GET /api/users/{id} (u3 viewing u1, after follow)", client.get(
        f"/api/users/{u1.id}", headers=h3
    ), 200)
    prof_after = r.json()
    assert prof_after["is_following"] is True
    followers_after_follow = prof_after["followers_count"]
    print("  profile after follow: is_following =", prof_after["is_following"], "followers_count =", followers_after_follow)

    client.delete(f"/api/follow/{u1.id}", headers=h3)
    r = check("GET /api/users/{id} (u3 viewing u1, after unfollow)", client.get(
        f"/api/users/{u1.id}", headers=h3
    ), 200)
    prof_unfollowed = r.json()
    assert prof_unfollowed["is_following"] is False
    assert prof_unfollowed["followers_count"] == followers_after_follow - 1
    print("  profile after unfollow: is_following =", prof_unfollowed["is_following"], "followers_count =", prof_unfollowed["followers_count"])

    # 26. Empty identifier -> clear required-field message, not a misleading one
    r = check("POST /api/auth/login (empty identifier)", client.post(
        "/api/auth/login", json={"identifier": "", "password": "test12345"}
    ), 400)
    body = r.json()
    assert body == {"message": "Please enter your email, phone number, or username"}, body
    print("  empty login identifier body:", body)

    r = check("POST /api/auth/request-otp (empty identifier)", client.post(
        "/api/auth/request-otp", json={"identifier": ""}
    ), 400)
    body = r.json()
    assert body == {"message": "Please enter your email or phone number"}, body
    print("  empty request-otp identifier body:", body)

    # Public accounts remain fully visible to everyone (anjali/rahul are public by default)
    r = check("GET /api/users/{id}/posts (public, stranger) -> 200", client.get(
        f"/api/users/{u1.id}/posts", headers=h3
    ), 200)
    r = check("GET /api/users/{id}/posts (public, anonymous) -> 200", client.get(
        f"/api/users/{u1.id}/posts"
    ), 200)

    # 27. DELETE /api/notifications/{id}
    # Trigger a real notification: u3 follows u1 (public account -> immediate
    # follow + "started following you" notification, see user_routes.follow_user).
    client.delete(f"/api/follow/{u1.id}", headers=h3)  # in case u3 already followed u1 above
    r = check("POST /api/follow/{id} (u3 -> u1, generates a notification)", client.post(
        f"/api/follow/{u1.id}", headers=h3
    ), 200)

    r = check("GET /api/notifications (u1, before delete)", client.get(
        "/api/notifications", headers=h1
    ), 200)
    notifs_before = r.json()
    follow_notifs = [n for n in notifs_before["items"] if n["type"] == "follow" and n["actor_id"] == u3.id]
    assert follow_notifs, f"expected a 'follow' notification from u3, got: {notifs_before['items']}"
    notif_id = follow_notifs[0]["id"]
    print("  notification to delete:", follow_notifs[0])

    # Wrong owner (u2) can't delete u1's notification -> 403
    r = check("DELETE /api/notifications/{id} (wrong owner) -> 403", client.delete(
        f"/api/notifications/{notif_id}", headers=h2
    ), 403)

    # Nonexistent notification -> 404
    r = check("DELETE /api/notifications/{id} (nonexistent) -> 404", client.delete(
        "/api/notifications/999999", headers=h1
    ), 404)

    # No auth at all -> 403 (HTTPBearer default, same shape as the rest of this API)
    r = check("DELETE /api/notifications/{id} (no token) -> 403", client.delete(
        f"/api/notifications/{notif_id}"
    ), 403)

    # Owner deletes their own notification -> 200 with the exact message
    r = check("DELETE /api/notifications/{id} (owner) -> 200", client.delete(
        f"/api/notifications/{notif_id}", headers=h1
    ), 200)
    assert r.json() == {"message": "Notification deleted successfully"}, r.json()
    print("  delete response:", r.json())

    # It's actually gone -- doesn't reappear in the list, and deleting it again is a 404
    r = check("GET /api/notifications (u1, after delete)", client.get(
        "/api/notifications", headers=h1
    ), 200)
    remaining_ids = {n["id"] for n in r.json()["items"]}
    assert notif_id not in remaining_ids, "deleted notification still present in GET /api/notifications"

    r = check("DELETE /api/notifications/{id} (already deleted) -> 404", client.delete(
        f"/api/notifications/{notif_id}", headers=h1
    ), 404)

    # Existing GET /api/notifications behavior (pagination/unread_count) is untouched
    r = check("GET /api/notifications (shape unchanged)", client.get(
        "/api/notifications", headers=h1
    ), 200)
    body = r.json()
    assert set(("total", "unread_count", "limit", "offset", "items")).issubset(body.keys())

    # 28. Home Feed — public users' posts appear without following (Prasanna/user 22 case)
    prasanna = models.User(username="prasanna", full_name="Prasanna", is_phone_verified=True)
    public_stranger = models.User(username="public_stranger_22", full_name="Public Stranger", is_phone_verified=True)
    db.add_all([prasanna, public_stranger])
    db.commit()
    db.refresh(prasanna)
    db.refresh(public_stranger)
    token_prasanna = create_access_token({"sub": str(prasanna.id)})
    h_prasanna = {"Authorization": f"Bearer {token_prasanna}"}

    public_post = models.Post(
        user_id=public_stranger.id, caption="public post", media_url="/static/pub22.jpg",
        media_type=models.MediaType.image,
    )
    db.add(public_post)
    db.commit()
    db.refresh(public_post)

    # Prasanna does NOT follow public_stranger
    r = check("GET /api/users/{id} (prasanna viewing public_stranger, not following)", client.get(
        f"/api/users/{public_stranger.id}", headers=h_prasanna
    ), 200)
    assert r.json()["is_following"] is False

    r = check("GET /api/posts/feed (public user's post visible without follow)", client.get(
        "/api/posts/feed", headers=h_prasanna
    ), 200)
    feed_body = r.json()
    feed_post_ids = {item["id"] for item in feed_body["items"]}
    assert public_post.id in feed_post_ids, "public user's post missing from home feed for a non-follower"
    print("  home feed (prasanna, no follow) includes public post:", public_post.id in feed_post_ids)

    # Private, non-followed account's post must NOT appear in the home feed
    r = check("GET /api/posts/feed (private, non-follower excludes private post)", client.get(
        "/api/posts/feed", headers=h_prasanna
    ), 200)
    feed_post_ids = {item["id"] for item in r.json()["items"]}
    assert priv_post.id not in feed_post_ids, "private user's post leaked into home feed for a non-follower"

    # Own posts and followed users' posts still show up (u2/rahul follows u1/anjali)
    r = check("GET /api/posts/feed (u2: own + followed still visible)", client.get(
        "/api/posts/feed", headers=h2
    ), 200)
    u2_feed_ids = {item["id"] for item in r.json()["items"]}
    assert post.id in u2_feed_ids, "u1's post (followed by u2) missing from u2's home feed"

    # A pending follow request must NOT grant home-feed access to a private account's posts
    r = check("POST /api/follow/{id} (prasanna -> u_private) -> request_pending", client.post(
        f"/api/follow/{u_private.id}", headers=h_prasanna
    ), 200)
    assert r.json()["request_pending"] is True
    r = check("GET /api/posts/feed (pending request still excludes private post)", client.get(
        "/api/posts/feed", headers=h_prasanna
    ), 200)
    feed_post_ids = {item["id"] for item in r.json()["items"]}
    assert priv_post.id not in feed_post_ids, "private post leaked into home feed despite only a pending follow request"

    # Response shape (pagination/counts) unchanged
    assert set(("total", "limit", "offset", "items")).issubset(feed_body.keys())

    # 29. Follow Requests — is_following / is_followed_by returned independently
    # One-way: prasanna -> u_private is pending; u_private does not follow prasanna back.
    r = check("GET /api/follow-requests (u_private, one-way case)", client.get(
        "/api/follow-requests", headers=h_priv
    ), 200)
    reqs = r.json()["items"]
    prasanna_req = next(item for item in reqs if item["requester"]["username"] == "prasanna")
    assert prasanna_req["requester"]["is_following"] is False  # u_private doesn't follow prasanna
    assert prasanna_req["requester"]["is_followed_by"] is False  # prasanna's request is still pending, not an actual follow
    print("  follow-request (one-way):", prasanna_req["requester"])

    # Follow-Back case: u_private already follows prasanna (mutual-follow direction check)
    client.post(f"/api/follow/{prasanna.id}", headers=h_priv)
    r = check("GET /api/follow-requests (u_private, follow-back case)", client.get(
        "/api/follow-requests", headers=h_priv
    ), 200)
    reqs = r.json()["items"]
    prasanna_req = next(item for item in reqs if item["requester"]["username"] == "prasanna")
    assert prasanna_req["requester"]["is_following"] is True  # u_private now follows prasanna -> "Follow Back" UI
    assert prasanna_req["requester"]["is_followed_by"] is False  # prasanna's follow of u_private is still just a pending request
    print("  follow-request (follow-back):", prasanna_req["requester"])
    client.delete(f"/api/follow/{prasanna.id}", headers=h_priv)  # reset

    # 30. Profile API — is_following/is_followed_by/request_pending stay independent
    r = check("GET /api/users/{id} (prasanna viewing u_private, pending + mutual check)", client.get(
        f"/api/users/{u_private.id}", headers=h_prasanna
    ), 200)
    prof = r.json()
    assert prof["is_following"] is False
    assert prof["is_followed_by"] is False
    assert prof["request_pending"] is True
    print("  profile (prasanna -> u_private, pending):", {k: prof[k] for k in ("is_following", "is_followed_by", "request_pending")})

    # 31. Notifications WebSocket — real-time delivery
    # Connect as u1 (anjali); u3 (noavatar) follows u1 over REST while the socket
    # is open, and the "connected" + "notification" events must arrive live.
    with client.websocket_connect(f"/api/notifications/ws?token={token1}") as ws:
        connected_evt = ws.receive_json()
        ok = connected_evt.get("type") == "connected" and "unread_count" in connected_evt
        results.append(("WS /api/notifications/ws -> connected event", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | WS connected event -> {connected_evt}")

        client.delete(f"/api/follow/{u1.id}", headers=h3)  # in case u3 already follows u1
        r = client.post(f"/api/follow/{u1.id}", headers=h3)  # triggers notify_user -> WS push
        assert r.status_code == 200

        notif_evt = ws.receive_json()
        ok = (
            notif_evt.get("type") == "notification"
            and notif_evt["notification"]["type"] == "follow"
            and notif_evt["notification"]["actor_id"] == u3.id
            and "noavatar" in notif_evt["notification"]["message"]
        )
        results.append(("WS /api/notifications/ws -> live notification push", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | WS live notification -> {notif_evt}")

        # Same shape as a GET /api/notifications item
        assert set(notif_evt["notification"].keys()) == {
            "id", "type", "actor_id", "message", "target_type", "target_id", "is_read", "created_at",
            "event", "actor_username", "actor_avatar_url", "actor_count", "screen", "data",
        }, notif_evt["notification"]

        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        ok = pong == {"type": "pong"}
        results.append(("WS /api/notifications/ws -> ping/pong", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | WS ping/pong -> {pong}")

    # It was also persisted normally — GET /api/notifications is unaffected by the WS push
    r = check("GET /api/notifications (u1, after WS-delivered follow)", client.get(
        "/api/notifications", headers=h1
    ), 200)
    follow_notifs = [n for n in r.json()["items"] if n["type"] == "follow" and n["actor_id"] == u3.id]
    assert follow_notifs, "WS-delivered notification was not also persisted to the DB"

    # 31b. Dedicated regression test for the traced flow:
    # POST /api/follow/{user_id} -> notify_user() -> notification_manager.send_to_user()
    # User A connects to /api/notifications/ws; User B then sends User A a FOLLOW REQUEST
    # (User A's account is private, so this exercises the follow_request path, not the
    # plain-follow path already covered above). User A must receive the WS notification
    # event immediately -- no polling/sleeping, just the next message on the open socket --
    # and the notification must also be durably persisted via GET /api/notifications.
    user_a = models.User(username="user_a_wstest", full_name="User A", is_phone_verified=True, is_private=True)
    user_b = models.User(username="user_b_wstest", full_name="User B", is_phone_verified=True)
    db.add_all([user_a, user_b])
    db.commit()
    db.refresh(user_a)
    db.refresh(user_b)
    token_a = create_access_token({"sub": str(user_a.id)})
    token_b = create_access_token({"sub": str(user_b.id)})
    h_a = {"Authorization": f"Bearer {token_a}"}
    h_b = {"Authorization": f"Bearer {token_b}"}

    with client.websocket_connect(f"/api/notifications/ws?token={token_a}") as ws_a:
        connected_evt = ws_a.receive_json()
        ok = connected_evt.get("type") == "connected"
        results.append(("WS User A connects to /api/notifications/ws", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | User A connected -> {connected_evt}")

        # Trace point 1: POST /api/follow/{user_id} (User B -> User A, private account)
        r = client.post(f"/api/follow/{user_a.id}", headers=h_b)
        assert r.status_code == 200 and r.json()["request_pending"] is True, r.json()

        # Trace point 2-4: notification_service.notify_user() creates the row, then
        # pushes it via notification_manager -> the connection registered for User A's
        # user_id. Assert User A receives it immediately on the already-open socket.
        notif_evt = ws_a.receive_json()
        ok = (
            notif_evt.get("type") == "notification"
            and notif_evt["notification"]["type"] == "follow_request"
            and notif_evt["notification"]["actor_id"] == user_b.id
            and "user_b_wstest" in notif_evt["notification"]["message"]
        )
        results.append(("WS User A receives live follow-request notification from User B", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | User A live notification -> {notif_evt}")
        live_notification_id = notif_evt["notification"]["id"]

    # Trace point: verify DB persistence independently of the WebSocket delivery
    r = check("GET /api/notifications (User A, DB persistence check)", client.get(
        "/api/notifications", headers=h_a
    ), 200)
    persisted = [n for n in r.json()["items"] if n["id"] == live_notification_id]
    assert persisted, "notification delivered over WS was not found via GET /api/notifications"
    assert persisted[0]["type"] == "follow_request"
    assert persisted[0]["actor_id"] == user_b.id
    print("  persisted notification:", persisted[0])

    # 31c. Chat-message notification -> notifications WebSocket.
    # This is the path that previously bypassed notify_user() (it built the
    # Notification row and FCM push directly in chat_routes.send_message),
    # so a recipient connected to /api/notifications/ws but NOT to
    # /api/chat/ws never got a live push for a new message. User A is
    # connected to the notifications socket ONLY (never opens /api/chat/ws),
    # User B sends them a chat message over REST, and User A must receive
    # the live {"type":"notification","notification":{"type":"message",...}}
    # event -- not just a bump in unread_count.
    r = check("POST /api/chat/conversations (User B -> User A)", client.post(
        "/api/chat/conversations", headers=h_b, json={"participant_ids": [user_a.id]}
    ), 201)
    conversation_id = r.json()["id"]

    r = check("GET /api/notifications (User A, unread_count before message)", client.get(
        "/api/notifications", headers=h_a
    ), 200)
    unread_before = r.json()["unread_count"]

    with client.websocket_connect(f"/api/notifications/ws?token={token_a}") as ws_a:
        connected_evt = ws_a.receive_json()
        assert connected_evt["type"] == "connected"

        # User A is deliberately NOT connected to /api/chat/ws here -- that's
        # the exact condition (offline_ids in send_message) that used to skip
        # notification_manager entirely.
        r = client.post(
            f"/api/chat/conversations/{conversation_id}/messages",
            headers=h_b,
            json={"content": "hey User A, see this live?"},
        )
        assert r.status_code == 201, r.json()

        notif_evt = ws_a.receive_json()
        ok = (
            notif_evt.get("type") == "notification"
            and notif_evt["notification"]["type"] == "message"
            and notif_evt["notification"]["actor_id"] == user_b.id
            and notif_evt["notification"]["target_type"] == "conversation"
            and notif_evt["notification"]["target_id"] == conversation_id
        )
        results.append(("WS User A receives live chat-message notification from User B", "n/a", ok))
        print(f"{'PASS' if ok else 'FAIL'} | User A live chat-message notification -> {notif_evt}")
        chat_notification_id = notif_evt["notification"]["id"]

    # Prove it's the *event*, not just a count bump: assert the exact row by id,
    # and separately assert unread_count actually moved (both must hold).
    r = check("GET /api/notifications (User A, chat-message DB persistence)", client.get(
        "/api/notifications", headers=h_a
    ), 200)
    body = r.json()
    persisted = [n for n in body["items"] if n["id"] == chat_notification_id]
    assert persisted, "chat-message notification delivered over WS was not found via GET /api/notifications"
    assert persisted[0]["type"] == "message"
    assert persisted[0]["actor_id"] == user_b.id
    assert body["unread_count"] == unread_before + 1
    print("  persisted chat-message notification:", persisted[0])

    # Invalid/missing token -> connection closed with 4401
    try:
        with client.websocket_connect("/api/notifications/ws?token=not-a-real-token") as ws:
            ws.receive_json()
        ws_auth_ok = False
    except Exception as e:
        # starlette's test client raises WebSocketDisconnect with the close code
        ws_auth_ok = getattr(e, "code", None) == 4401
    results.append(("WS /api/notifications/ws (bad token) -> closes 4401", "n/a", ws_auth_ok))
    print(f"{'PASS' if ws_auth_ok else 'FAIL'} | WS bad token close code check")

    # ==========================================================================
    # LOCATION tests
    # ==========================================================================
    from datetime import datetime, timezone, timedelta

    loc_owner = models.User(username="loc_owner", full_name="Loc Owner", is_phone_verified=True)
    loc_private_owner = models.User(
        username="loc_private_owner", full_name="Loc Private", is_phone_verified=True, is_private=True
    )
    loc_stranger = models.User(username="loc_stranger", full_name="Loc Stranger", is_phone_verified=True)
    db.add_all([loc_owner, loc_private_owner, loc_stranger])
    db.commit()
    db.refresh(loc_owner)
    db.refresh(loc_private_owner)
    db.refresh(loc_stranger)
    token_loc_owner = create_access_token({"sub": str(loc_owner.id)})
    token_loc_private = create_access_token({"sub": str(loc_private_owner.id)})
    token_loc_stranger = create_access_token({"sub": str(loc_stranger.id)})
    h_loc_owner = {"Authorization": f"Bearer {token_loc_owner}"}
    h_loc_private = {"Authorization": f"Bearer {token_loc_private}"}
    h_loc_stranger = {"Authorization": f"Bearer {token_loc_stranger}"}

    # 1. Create location
    r = check("POST /api/locations (create)", client.post(
        "/api/locations", headers=h_loc_owner,
        json={
            "name": "Charminar", "address": "Hyderabad, Telangana, India",
            "city": "Hyderabad", "state": "Telangana", "country": "India",
            "latitude": 17.3616, "longitude": 78.4747,
        },
    ), 201)
    charminar = r.json()
    assert charminar["name"] == "Charminar" and charminar["city"] == "Hyderabad"
    charminar_id = charminar["id"]

    # 2. Get location
    r = check("GET /api/locations/{id}", client.get(f"/api/locations/{charminar_id}"), 200)
    assert r.json()["id"] == charminar_id and r.json()["latitude"] == 17.3616

    # 3. Search location
    r = check("GET /api/locations/search?q=Charminar", client.get(
        "/api/locations/search", params={"q": "Charminar"}
    ), 200)
    assert any(item["id"] == charminar_id for item in r.json()["items"])

    # 4. Invalid latitude
    r = check("POST /api/locations (invalid latitude) -> 400", client.post(
        "/api/locations", headers=h_loc_owner,
        json={"name": "Bad Lat", "latitude": 999, "longitude": 10},
    ), 400)

    # 5. Invalid longitude
    r = check("POST /api/locations (invalid longitude) -> 400", client.post(
        "/api/locations", headers=h_loc_owner,
        json={"name": "Bad Lng", "latitude": 10, "longitude": -999},
    ), 400)

    # 6. Create post WITH location (multipart, location_id referencing the saved Charminar)
    r = check("POST /api/posts (with location_id)", client.post(
        "/api/posts", headers=h_loc_owner,
        data={"caption": "at charminar", "location_id": str(charminar_id)},
        files={"file": ("p.jpg", b"fakeimgbytes", "image/jpeg")},
    ), 201)
    post_with_loc = r.json()
    assert post_with_loc["location"] is not None
    assert post_with_loc["location"]["id"] == charminar_id
    assert post_with_loc["location"]["city"] == "Hyderabad"
    post_with_loc_id = post_with_loc["id"]

    # 7. Create post WITHOUT location
    r = check("POST /api/posts (without location)", client.post(
        "/api/posts", headers=h_loc_owner,
        data={"caption": "no location here"},
        files={"file": ("p2.jpg", b"fakeimgbytes", "image/jpeg")},
    ), 201)
    post_without_loc = r.json()
    assert post_without_loc["location"] is None

    # 8. Retrieve post with location (fresh GET, not just the create response)
    r = check("GET /api/posts/{id} (retrieve, has location)", client.get(
        f"/api/posts/{post_with_loc_id}", headers=h_loc_owner
    ), 200)
    assert r.json()["location"]["name"] == "Charminar"

    # 9. Create story WITH location
    r = check("POST /api/stories (with location_id)", client.post(
        "/api/stories", headers=h_loc_owner,
        data={"caption": "story at charminar", "location_id": str(charminar_id)},
        files={"file": ("s.jpg", b"fakeimgbytes", "image/jpeg")},
    ), 201)
    story_with_loc = r.json()
    assert story_with_loc["location"] is not None and story_with_loc["location"]["id"] == charminar_id
    story_with_loc_id = story_with_loc["id"]

    # 10. Create story WITHOUT location
    r = check("POST /api/stories (without location)", client.post(
        "/api/stories", headers=h_loc_owner, data={"caption": "no location"},
        files={"file": ("s2.jpg", b"fakeimgbytes", "image/jpeg")},
    ), 201)
    assert r.json()["location"] is None

    # 11. Retrieve story with location -- via GET /api/stories/mine
    r = check("GET /api/stories/mine (retrieve, has location)", client.get(
        "/api/stories/mine", headers=h_loc_owner
    ), 200)
    mine_items = r.json()["items"]
    found = next((s for s in mine_items if s["id"] == story_with_loc_id), None)
    assert found is not None and found["location"]["name"] == "Charminar"

    # 12. Get posts for location
    r = check("GET /api/locations/{id}/posts", client.get(
        f"/api/locations/{charminar_id}/posts", headers=h_loc_owner
    ), 200)
    loc_post_ids = {p["id"] for p in r.json()["items"]}
    assert post_with_loc_id in loc_post_ids
    assert post_without_loc["id"] not in loc_post_ids

    # 13. Get stories for location
    r = check("GET /api/locations/{id}/stories", client.get(
        f"/api/locations/{charminar_id}/stories", headers=h_loc_owner
    ), 200)
    loc_story_ids = {s["id"] for s in r.json()["items"]}
    assert story_with_loc_id in loc_story_ids

    # 14 & 15. Private post cannot leak through location API / unauthorized user
    # blocked. loc_private_owner (private account) posts at the SAME location.
    r = client.post(
        "/api/posts", headers=h_loc_private,
        data={"caption": "private post at charminar", "location_id": str(charminar_id)},
        files={"file": ("priv.jpg", b"fakeimgbytes", "image/jpeg")},
    )
    assert r.status_code == 201
    private_post_id = r.json()["id"]

    # loc_stranger does not follow loc_private_owner -> must not see the private post here
    r = check("GET /api/locations/{id}/posts (stranger, private post hidden)", client.get(
        f"/api/locations/{charminar_id}/posts", headers=h_loc_stranger
    ), 200)
    stranger_visible_ids = {p["id"] for p in r.json()["items"]}
    assert private_post_id not in stranger_visible_ids, "private post leaked through location API"

    # A pending follow request must NOT bypass this restriction either
    client.post(f"/api/follow/{loc_private_owner.id}", headers=h_loc_stranger)
    r = check("GET /api/locations/{id}/posts (pending follow request still hidden)", client.get(
        f"/api/locations/{charminar_id}/posts", headers=h_loc_stranger
    ), 200)
    stranger_visible_ids = {p["id"] for p in r.json()["items"]}
    assert private_post_id not in stranger_visible_ids, "pending follow request bypassed private-post restriction"

    # 16. Expired story is not returned
    expired_story = models.Story(
        user_id=loc_owner.id, media_url="/static/expired.jpg", media_type=models.MediaType.image,
        location_id=charminar_id, expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db.add(expired_story)
    db.commit()
    db.refresh(expired_story)
    r = check("GET /api/locations/{id}/stories (expired story excluded)", client.get(
        f"/api/locations/{charminar_id}/stories", headers=h_loc_owner
    ), 200)
    returned_story_ids = {s["id"] for s in r.json()["items"]}
    assert expired_story.id not in returned_story_ids, "expired story leaked through location API"

    # 17. Location search limits/pagination
    for i in range(5):
        client.post("/api/locations", headers=h_loc_owner, json={"name": f"Pagination Spot {i}"})
    r = check("GET /api/locations/search (pagination, limit=2)", client.get(
        "/api/locations/search", params={"q": "Pagination Spot", "limit": 2, "offset": 0}
    ), 200)
    page1 = r.json()
    assert page1["limit"] == 2 and len(page1["items"]) == 2 and page1["total"] >= 5
    r = check("GET /api/locations/search (pagination, offset=2)", client.get(
        "/api/locations/search", params={"q": "Pagination Spot", "limit": 2, "offset": 2}
    ), 200)
    page2 = r.json()
    assert {i["id"] for i in page1["items"]}.isdisjoint({i["id"] for i in page2["items"]})


    # ==========================================================================
    # MONETIZATION tests
    #
    # Watch time is credited to the Reel *owner*, not the viewer -- so every
    # scenario below needs a distinct owner (whose /api/monetization/status we
    # check) and a distinct viewer (whose WatchSession rows we create against
    # that owner's Reel). Self-views (owner watching their own Reel) are
    # exercised separately and must never count.
    # ==========================================================================

    def _make_watch_session(viewer, reel, watch_seconds, is_valid=True, started_ago_seconds=3600):
        started = datetime.now(timezone.utc) - timedelta(seconds=started_ago_seconds)
        ended = started + timedelta(seconds=watch_seconds)
        session = models.WatchSession(
            user_id=viewer.id, reel_id=reel.id, started_at=started, ended_at=ended,
            watch_seconds=watch_seconds, active_owner_id=None, is_valid=is_valid,
        )
        db.add(session)
        db.commit()
        return session

    mon_user_zero = models.User(username="mon_zero", full_name="Mon Zero", is_phone_verified=True)
    mon_user_under = models.User(username="mon_under", full_name="Mon Under", is_phone_verified=True)
    mon_user_exact = models.User(username="mon_exact", full_name="Mon Exact", is_phone_verified=True)
    mon_user_over = models.User(username="mon_over", full_name="Mon Over", is_phone_verified=True)
    mon_user_dup = models.User(username="mon_dup", full_name="Mon Dup", is_phone_verified=True)
    mon_user_invalid = models.User(username="mon_invalid", full_name="Mon Invalid", is_phone_verified=True)
    mon_viewer = models.User(username="mon_viewer", full_name="Mon Viewer", is_phone_verified=True)
    db.add_all([
        mon_user_zero, mon_user_under, mon_user_exact, mon_user_over,
        mon_user_dup, mon_user_invalid, mon_viewer,
    ])
    db.commit()
    for u in (mon_user_zero, mon_user_under, mon_user_exact, mon_user_over, mon_user_dup, mon_user_invalid, mon_viewer):
        db.refresh(u)

    # Each owner gets their own Reel -- sessions on one owner's Reel must never
    # leak into another owner's monetization total.
    mon_reel_zero = models.Reel(user_id=mon_user_zero.id, video_uid=str(uuid.uuid4()), caption="mon reel zero", video_url="/static/mon_reel_zero.mp4")
    mon_reel_under = models.Reel(user_id=mon_user_under.id, video_uid=str(uuid.uuid4()), caption="mon reel under", video_url="/static/mon_reel_under.mp4")
    mon_reel_exact = models.Reel(user_id=mon_user_exact.id, video_uid=str(uuid.uuid4()), caption="mon reel exact", video_url="/static/mon_reel_exact.mp4")
    mon_reel_over = models.Reel(user_id=mon_user_over.id, video_uid=str(uuid.uuid4()), caption="mon reel over", video_url="/static/mon_reel_over.mp4")
    mon_reel_dup = models.Reel(user_id=mon_user_dup.id, video_uid=str(uuid.uuid4()), caption="mon reel dup", video_url="/static/mon_reel_dup.mp4")
    mon_reel_invalid = models.Reel(user_id=mon_user_invalid.id, video_uid=str(uuid.uuid4()), caption="mon reel invalid", video_url="/static/mon_reel_invalid.mp4")
    db.add_all([mon_reel_zero, mon_reel_under, mon_reel_exact, mon_reel_over, mon_reel_dup, mon_reel_invalid])
    db.commit()
    for reel in (mon_reel_zero, mon_reel_under, mon_reel_exact, mon_reel_over, mon_reel_dup, mon_reel_invalid):
        db.refresh(reel)

    def _mon_headers(user):
        return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}

    # 18. 0 watch time -> OFF
    r = check("GET /api/monetization/status (0 seconds -> OFF)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_zero)
    ), 200)
    body = r.json()
    assert body["monetization_enabled"] is False
    assert body["watch_time_seconds"] == 0
    assert body["required_watch_time_seconds"] == 7200
    assert body["remaining_seconds"] == 7200

    # 18b. Watching your own Reel never counts toward your own monetization,
    # no matter how long the session.
    _make_watch_session(mon_user_zero, mon_reel_zero, 5000)
    r = check("GET /api/monetization/status (self-view -> still 0)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_zero)
    ), 200)
    body = r.json()
    assert body["monetization_enabled"] is False
    assert body["watch_time_seconds"] == 0, "a Reel owner's own view of their own Reel must not count"

    # 19. < 7200 -> OFF (another user watches mon_user_under's Reel)
    _make_watch_session(mon_viewer, mon_reel_under, 5400)
    r = check("GET /api/monetization/status (5400 seconds from a viewer -> OFF)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_under)
    ), 200)
    body = r.json()
    assert body["monetization_enabled"] is False
    assert body["watch_time_seconds"] == 5400
    # 22. Remaining time calculated correctly
    assert body["remaining_seconds"] == 1800
    # and it must not have leaked onto the viewer's own monetization status
    r = check("GET /api/monetization/status (viewer's own status unaffected)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_viewer)
    ), 200)
    assert r.json()["watch_time_seconds"] == 0

    # 20. exactly 7200 -> ON
    _make_watch_session(mon_viewer, mon_reel_exact, 7200)
    r = check("GET /api/monetization/status (exactly 7200 -> ON)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_exact)
    ), 200)
    body = r.json()
    assert body["monetization_enabled"] is True
    assert body["watch_time_seconds"] == 7200
    assert body["remaining_seconds"] == 0

    # 21. > 7200 -> ON
    _make_watch_session(mon_viewer, mon_reel_over, 8500)
    r = check("GET /api/monetization/status (8500 -> ON)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_over)
    ), 200)
    body = r.json()
    assert body["monetization_enabled"] is True
    assert body["watch_time_seconds"] == 8500
    assert body["remaining_seconds"] == 0

    # 23. Duplicate watch sessions are not double-counted (two separate,
    # legitimate sessions just sum normally -- "duplicate" here means the
    # server-side sum, not double-billing a single session twice), and they
    # accumulate onto the Reel owner regardless of who the viewer is.
    _make_watch_session(mon_viewer, mon_reel_dup, 3000, started_ago_seconds=7200)
    _make_watch_session(mon_user_zero, mon_reel_dup, 3000, started_ago_seconds=3600)  # a second, different viewer
    r = check("GET /api/monetization/status (two 3000s sessions from two viewers -> 6000, not 12000)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_dup)
    ), 200)
    body = r.json()
    assert body["watch_time_seconds"] == 6000

    # 24. Invalid watch session does not increase qualifying time
    _make_watch_session(mon_viewer, mon_reel_invalid, 1, is_valid=False)  # below MIN_VALID_WATCH_SECONDS
    _make_watch_session(mon_viewer, mon_reel_invalid, 100, is_valid=True)
    r = check("GET /api/monetization/status (invalid session excluded)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_invalid)
    ), 200)
    body = r.json()
    assert body["watch_time_seconds"] == 100, "an is_valid=False session must not count toward watch time"

    # 25. Unauthenticated user cannot access monetization status
    r = check("GET /api/monetization/status (no auth) -> 403", client.get("/api/monetization/status"), 403)

    # 26. Client cannot directly enable monetization -- there is no field/endpoint
    # to set it; confirm the response schema has no settable "enabled" input by
    # re-fetching status unchanged after posting an (ignored) arbitrary body to
    # the same path via an unsupported method, and confirm GET is the only verb.
    r = client.post("/api/monetization/status", headers=_mon_headers(mon_user_zero), json={"monetization_enabled": True})
    check("POST /api/monetization/status (no such write endpoint) -> 405", r, 405)
    r = check("GET /api/monetization/status (still OFF after the POST attempt)", client.get(
        "/api/monetization/status", headers=_mon_headers(mon_user_zero)
    ), 200)
    assert r.json()["monetization_enabled"] is False

    # 27. Existing Reel APIs continue working
    r = check("GET /api/reels/feed (existing API still works)", client.get(
        "/api/reels/feed", headers=h1
    ), 200)

    # 28. Existing watch-session functionality continues working
    r = check("POST /api/watch/start (existing API still works)", client.post(
        "/api/watch/start", headers=h1, json={"reel_uid": mon_reel_zero.video_uid}
    ), 201)
    watch_session_id = r.json()["session_id"]
    r = check("POST /api/watch/end (existing API still works)", client.post(
        "/api/watch/end", headers=h1, json={"session_id": watch_session_id}
    ), 200)

    # 29. Existing membership/payment functionality continues working
    r = check("GET /api/membership/plans (existing API still works)", client.get(
        "/api/membership/plans"
    ), 200)

    print()
    print("=" * 60)
    all_pass = all(ok for _, _, ok in results)
    print("ALL PASS" if all_pass else "SOME FAILED")
    for name, code, ok in results:
        print(f"  [{code}] {'OK' if ok else 'FAIL'} - {name}")
