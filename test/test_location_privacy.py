"""Location endpoints: saved-location search and location reels privacy
(public endpoint, but the same visibility rules as every other reel list)."""
from app import models


def test_saved_locations_search_is_public_and_paginated(client, db):
    db.add_all([models.Location(name="Charminar", city="Hyderabad"),
                models.Location(name="Golconda Fort", city="Hyderabad"),
                models.Location(name="Marina Beach", city="Chennai")])
    db.commit()
    client.login(None)
    r = client.get("/api/locations/search", params={"q": "hyderabad", "limit": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2 and body["limit"] == 1 and len(body["items"]) == 1
    assert body["items"][0]["name"] == "Charminar"  # ordered by name
    assert client.get("/api/locations/search", params={"q": "nowhere"}).json()["items"] == []


def test_location_reels_public_and_respects_visibility(client, db, make_user, make_reel, follow):
    public_owner = make_user("loc_pub")
    private_owner = make_user("loc_priv", is_private=True)
    fan, blocked = make_user("loc_fan"), make_user("loc_blocked")
    place = models.Location(name="Hussain Sagar")
    db.add(place)
    db.commit()
    shown = make_reel(public_owner, location_id=place.id)
    hidden_visibility = make_reel(public_owner, location_id=place.id, visibility="private")
    private_account_reel = make_reel(private_owner, location_id=place.id)
    make_reel(public_owner)  # untagged
    follow(fan, private_owner)
    db.add(models.UserBlock(blocker_id=public_owner.id, blocked_id=blocked.id))
    db.commit()

    ids = lambda: [i["video_uid"] for i in client.get(f"/api/locations/{place.id}/reels").json()["items"]]  # noqa: E731

    client.login(None)  # logged out: public accounts' public reels only
    assert ids() == [shown.video_uid]
    client.login(fan)  # follower of the private account
    assert sorted(ids()) == sorted([shown.video_uid, private_account_reel.video_uid])
    client.login(public_owner)  # owner sees own private reel
    assert sorted(ids()) == sorted([shown.video_uid, hidden_visibility.video_uid])
    client.login(blocked)  # blocked by the author
    assert ids() == []

    client.login(None)
    body = client.get(f"/api/locations/{place.id}/reels", params={"limit": 1}).json()
    assert body["location_name"] == "Hussain Sagar" and body["total"] == 1 and body["limit"] == 1
    assert client.get("/api/locations/987654/reels").status_code == 404
