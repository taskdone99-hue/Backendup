"""Consolidated chat-screen reads + the group-management writes that were missing.

Reads (one request per screen section):
  GET  /api/chat/conversations/{id}                               group / chat info
  GET  /api/chat/conversations/{id}/participants/{user_id}/details participant sheet
  GET  /api/chat/streaks                                          streak dashboard

Writes (one endpoint per operation; reuse existing ones where they exist):
  PATCH  /api/chat/conversations/{id}                         name / description / remove avatar
  POST   /api/chat/conversations/{id}/avatar                  upload group avatar
  POST   /api/chat/conversations/{id}/members                 add members
  DELETE /api/chat/conversations/{id}/members/{user_id}       remove member
  PUT    /api/chat/conversations/{id}/members/{user_id}/role  promote / demote admin

Already existing and reused, not duplicated: create group (POST
/api/chat/conversations with 2+ participant_ids), leave group (POST
/api/chat/conversations/{id}/leave), shared media (GET .../media), shared links
(GET .../messages?filter=links), messages, send text/media.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, status
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, joinedload

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.routers.chat_routes import _get_conversation_or_404, _get_participant_or_403, request_state
from app.services.profile_counts import profile_counts
from app.services import notification_events
from app.services import chat_read_service as reads
from app.services import chat_streak_service as streaks
from app.services.media_service import save_upload_file
from app.services.privacy_service import blocked_user_ids, is_blocked, is_conversation_muted
from app.ws_manager import manager

router = APIRouter(prefix="/api/chat", tags=["chat-screens"])

MAX_GROUP_MEMBERS = 256
SHARED_MEDIA_PREVIEW = 12

CP = models.ConversationParticipant


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _light_participants(db: Session, conversation_id: int):
    """id/user_id/role/status/joined_at for every member — narrow rows, no
    user join — enough for counts, roles and permission checks."""
    return db.query(CP.id, CP.user_id, CP.role, CP.status, CP.joined_at).filter(
        CP.conversation_id == conversation_id
    ).all()


def _require_group(conversation: models.Conversation) -> None:
    if not conversation.is_group:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This is not a group conversation")


def _require_admin(db: Session, conversation: models.Conversation, user_id: int):
    _require_group(conversation)
    _get_participant_or_403(db, conversation.id, user_id)
    light = _light_participants(db, conversation.id)
    admin_ids = reads.effective_admin_ids(light)
    if user_id not in admin_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only group admins can do this")
    return light, admin_ids


def _member_outs(
    db: Session, rows: list[models.ConversationParticipant], viewer_id: int,
    admin_ids: set[int], is_group: bool,
) -> list[schemas.ChatMemberOut]:
    user_ids = [r.user_id for r in rows]
    visible = reads.activity_status_visible_map(db, user_ids, viewer_id)
    stories = reads.users_with_visible_active_story(db, viewer_id, user_ids)
    return [
        schemas.ChatMemberOut(
            id=r.user.id, username=r.user.username, full_name=r.user.full_name,
            avatar_url=r.user.avatar_url,
            is_online=reads.online_for(r.user.id, viewer_id, visible),
            has_active_story=r.user.id in stories,
            role=reads.role_of(r.user.id, admin_ids) if is_group else None,
            joined_at=r.joined_at, is_me=r.user.id == viewer_id,
        )
        for r in rows
    ]


def _streak_out(db: Session, conversation_id: int, viewer_id: int) -> schemas.ConversationStreakOut | None:
    row = db.query(models.ChatStreak).filter_by(conversation_id=conversation_id).first()
    if row is None:
        return None
    st = streaks.state_for(row, viewer_id)
    if not (st.is_active or st.longest_days):
        return None
    return schemas.ConversationStreakOut(
        days=st.days, is_active=st.is_active, completed_today=st.completed_today,
        sent_today_by_me=st.sent_today_by_me, sent_today_by_them=st.sent_today_by_them,
        expires_at=st.expires_at, longest_days=st.longest_days,
    )


def _sv(value):
    return value.value if hasattr(value, "value") else (str(value) if value is not None else None)


def build_conversation_detail(
    db: Session,
    conversation: models.Conversation,
    viewer: models.User,
    *,
    include_members: bool = True,
    members_page: int = 1,
    members_limit: int = 50,
    include_shared_media: bool = False,
) -> schemas.ConversationDetailOut:
    viewer_id = viewer.id
    light = _light_participants(db, conversation.id)
    me = next((p for p in light if p.user_id == viewer_id), None)
    if me is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="You're not a participant in this conversation")
    admin_ids = reads.effective_admin_ids(light) if conversation.is_group else set()
    member_total = len(light)
    other_row = None if conversation.is_group else next((p for p in light if p.user_id != viewer_id), None)
    other_row_status = _sv(other_row.status) if other_row is not None else None
    req = request_state(conversation.is_group, _sv(me.status), other_row_status)

    members = None
    if include_members:
        order_admin_first = case((CP.user_id.in_(admin_ids or {-1}), 0), else_=1)
        page_rows = (
            db.query(CP).options(joinedload(CP.user))
            .filter(CP.conversation_id == conversation.id)
            .order_by(order_admin_first, CP.id)
            .offset((members_page - 1) * members_limit).limit(members_limit)
            .all()
        )
        members = _member_outs(db, page_rows, viewer_id, admin_ids, conversation.is_group)

    admins: list[schemas.ChatMemberOut] = []
    if conversation.is_group and admin_ids:
        if members is not None and admin_ids <= {m.id for m in members}:
            admins = [m for m in members if m.id in admin_ids]
        else:
            admin_rows = (
                db.query(CP).options(joinedload(CP.user))
                .filter(CP.conversation_id == conversation.id, CP.user_id.in_(admin_ids))
                .order_by(CP.id).all()
            )
            admins = _member_outs(db, admin_rows, viewer_id, admin_ids, True)

    other = None
    other_left = False
    if not conversation.is_group:
        other_id = next((p.user_id for p in light if p.user_id != viewer_id), None)
        if other_id is None:  # older "delete chat" removed their row
            other_id = reads.missing_direct_partner_ids(db, [conversation], viewer_id).get(conversation.id)
            other_left = other_id is not None
        other = db.get(models.User, other_id) if other_id else None

    my_row = db.query(CP).filter(CP.conversation_id == conversation.id, CP.user_id == viewer_id).first()
    hidden = reads.hidden_before(my_row)
    media_count, links_count = reads.shared_counts(db, conversation.id, after_id=hidden,
                                                   media_after_id=reads.media_hidden_before(my_row), viewer_id=viewer_id)
    shared_media = None
    if include_shared_media:
        rows = (
            db.query(models.Message.id, models.Message.sender_id, models.Message.media_url,
                     models.Message.media_type, models.Message.created_at)
            .filter(
                models.Message.conversation_id == conversation.id,
                models.Message.is_deleted.is_(False),
                models.Message.media_url.isnot(None),
                models.Message.id > reads.media_hidden_before(my_row),
                reads.not_deleted_for(viewer_id),
            )
            .order_by(models.Message.id.desc()).limit(SHARED_MEDIA_PREVIEW).all()
        )
        shared_media = [
            schemas.SharedMediaItemOut(message_id=r.id, sender_id=r.sender_id, media_url=r.media_url,
                                       media_type=r.media_type, created_at=r.created_at)
            for r in rows
        ]

    created_by = None
    if conversation.created_by_id:
        creator = db.get(models.User, conversation.created_by_id)
        if creator is not None:
            created_by = schemas.UserSummaryOut.model_validate(creator)

    if conversation.is_group:
        display_name = conversation.title
    else:
        display_name = (other.full_name or other.username) if other else None

    return schemas.ConversationDetailOut(
        id=conversation.id,
        is_group=conversation.is_group,
        conversation_type="group" if conversation.is_group else "direct",
        title=conversation.title,
        display_name=display_name,
        description=conversation.description if conversation.is_group else None,
        avatar_url=conversation.avatar_url if conversation.is_group else (other.avatar_url if other else None),
        created_at=conversation.created_at,
        created_by=created_by,
        member_count=member_total,
        my_role=reads.role_of(viewer_id, admin_ids) if conversation.is_group else None,
        my_status=_sv(me.status),
        request_status=req["status"],
        request_direction=req["direction"],
        is_request=req["direction"] == "incoming",
        awaiting_acceptance=req["direction"] == "outgoing",
        other_participant_status=other_row_status,
        is_muted=is_conversation_muted(db, viewer_id, conversation.id),
        can_manage=conversation.is_group and viewer_id in admin_ids,
        admin_ids=sorted(admin_ids),
        admins=admins,
        members=members,
        members_total=member_total,
        members_page=members_page,
        members_limit=members_limit if include_members else 0,
        members_has_more=include_members and members_page * members_limit < member_total,
        shared_media_count=media_count,
        shared_links_count=links_count,
        shared_media=shared_media,
        streak=None if conversation.is_group else _streak_out(db, conversation.id, viewer_id),
        other_participant_left=other_left,
    )


async def _notify_group_updated(db: Session, conversation_id: int, actor_id: int, change: str, **extra) -> None:
    ids = [r[0] for r in db.query(CP.user_id).filter(CP.conversation_id == conversation_id).all()]
    await manager.send_to_users(
        ids, {"type": "group_updated", "conversation_id": conversation_id,
              "actor_id": actor_id, "change": change, **extra},
    )


def _action(db, conversation, user, message) -> schemas.GroupActionResponse:
    db.refresh(conversation)
    return schemas.GroupActionResponse(
        message=message, conversation=build_conversation_detail(db, conversation, user)
    )


# ---------------------------------------------------------------------------
# API 2: unified conversation / group details
# ---------------------------------------------------------------------------

@router.get("/conversations/{conversation_id}", response_model=schemas.ConversationDetailOut)
def get_conversation_details(
    conversation_id: int,
    include_members: bool = Query(True),
    members_page: int = Query(1, ge=1),
    members_limit: int = Query(50, ge=1, le=200),
    include_shared_media: bool = Query(False, description="Add the latest 12 media items"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Everything the group info screen (or 1:1 chat info) needs in one call:
    name, description, avatar, creator, member count, your role, admins,
    a page of members with avatar/online/role, shared media & link counts.
    Members only (403 otherwise)."""
    conversation = _get_conversation_or_404(db, conversation_id)
    return build_conversation_detail(
        db, conversation, current_user,
        include_members=include_members, members_page=members_page,
        members_limit=members_limit, include_shared_media=include_shared_media,
    )


# ---------------------------------------------------------------------------
# API 3: participant details
# ---------------------------------------------------------------------------

@router.get(
    "/conversations/{conversation_id}/participants/{user_id}/details",
    response_model=schemas.ParticipantDetailsOut,
)
def get_participant_details(
    conversation_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Profile card for someone in this conversation. Never returns email,
    phone, date of birth or other account data. Online/last seen follow
    "Show activity status" (hidden unless both sides have it on, as on
    Instagram). If either side has blocked the other, only the basic
    identity fields are returned.

    shared_media_count / shared_links_count: in a 1:1 chat they cover the
    whole conversation; in a group, only what this participant sent."""
    conversation = _get_conversation_or_404(db, conversation_id)
    _get_participant_or_403(db, conversation_id, current_user.id)
    membership = db.query(CP).filter(CP.conversation_id == conversation_id, CP.user_id == user_id).first()
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User is not in this conversation")
    target = db.get(models.User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    is_me = user_id == current_user.id
    admin_ids = (
        reads.effective_admin_ids(_light_participants(db, conversation_id)) if conversation.is_group else set()
    )
    out = schemas.ParticipantDetailsOut(
        user_id=target.id, username=target.username, full_name=target.full_name,
        avatar_url=target.avatar_url, is_private=target.is_private,
        conversation_id=conversation_id,
        role=reads.role_of(user_id, admin_ids) if conversation.is_group else None,
        joined_at=membership.joined_at,
        membership_status=membership.status.value,
        is_me=is_me,
    )
    if not is_me and is_blocked(db, current_user.id, user_id):
        out.is_blocked = True
        return out

    out.bio = target.bio
    posts, _reels, followers, following = profile_counts(db, user_id, current_user.id)
    out.posts_count, out.followers_count, out.following_count = posts, followers, following

    if not is_me:
        rel = {
            (f, t) for f, t in db.query(models.Follow.follower_id, models.Follow.following_id).filter(
                or_(
                    and_(models.Follow.follower_id == current_user.id, models.Follow.following_id == user_id),
                    and_(models.Follow.follower_id == user_id, models.Follow.following_id == current_user.id),
                )
            ).all()
        }
        out.is_following = (current_user.id, user_id) in rel
        out.is_followed_by = (user_id, current_user.id) in rel
        out.request_pending = db.query(models.FollowRequest.id).filter(
            models.FollowRequest.requester_id == current_user.id,
            models.FollowRequest.target_id == user_id,
        ).first() is not None

    visible = reads.activity_status_visible_map(db, {user_id, current_user.id}, current_user.id)
    show = is_me or (visible[user_id] and visible[current_user.id])
    out.activity_status_visible = show
    if show:
        out.is_online = manager.is_online(user_id)
        out.last_seen_at = target.last_seen_at
    out.has_active_story = user_id in reads.users_with_visible_active_story(db, current_user.id, [user_id])
    viewer_row = db.query(CP).filter(CP.conversation_id == conversation_id, CP.user_id == current_user.id).first()
    out.shared_media_count, out.shared_links_count = reads.shared_counts(
        db, conversation_id, sender_id=user_id if conversation.is_group else None,
        after_id=reads.hidden_before(viewer_row), media_after_id=reads.media_hidden_before(viewer_row),
        viewer_id=current_user.id,
    )
    return out


# ---------------------------------------------------------------------------
# Group management (writes)
# ---------------------------------------------------------------------------

@router.patch("/conversations/{conversation_id}", response_model=schemas.GroupActionResponse)
async def update_group(
    conversation_id: int,
    payload: schemas.GroupUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Admins only. Send any of: title, description ("" clears it),
    remove_avatar=true. Upload a new avatar with POST .../avatar."""
    conversation = _get_conversation_or_404(db, conversation_id)
    _require_admin(db, conversation, current_user.id)
    fields = payload.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nothing to update")
    if "title" in fields and payload.title is not None:
        conversation.title = payload.title
    if "description" in fields:
        conversation.description = (payload.description or "").strip() or None
    if payload.remove_avatar:
        # The stored file is kept on disk on purpose (uploads are never deleted).
        conversation.avatar_url = None
    db.commit()
    await _notify_group_updated(db, conversation_id, current_user.id, "info")
    await notification_events.in_thread(notification_events.group_changed, db, conversation_id, current_user, "info")
    return _action(db, conversation, current_user, "Group updated")


@router.post("/conversations/{conversation_id}/avatar", response_model=schemas.GroupActionResponse)
async def upload_group_avatar(
    conversation_id: int,
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Admins only. Image upload (same validation as profile pictures)."""
    conversation = _get_conversation_or_404(db, conversation_id)
    _require_admin(db, conversation, current_user.id)
    url, _kind = save_upload_file(file, "group_avatars", verify_image_content=True)
    conversation.avatar_url = url
    db.commit()
    await _notify_group_updated(db, conversation_id, current_user.id, "avatar")
    await notification_events.in_thread(notification_events.group_changed, db, conversation_id, current_user, "avatar")
    return _action(db, conversation, current_user, "Group avatar updated")


@router.post("/conversations/{conversation_id}/members", response_model=schemas.GroupActionResponse)
async def add_group_members(
    conversation_id: int,
    payload: schemas.GroupMembersAddRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Admins only. Users already in the group are skipped. Fails (nothing
    added) if any user doesn't exist, is blocked either way with you, or the
    group would exceed the member limit."""
    conversation = _get_conversation_or_404(db, conversation_id)
    light, _admins = _require_admin(db, conversation, current_user.id)
    existing = {p.user_id for p in light}
    new_ids = [uid for uid in payload.user_ids if uid not in existing]
    if not new_ids:
        return _action(db, conversation, current_user, "No new members to add")
    found = {
        u.id for u in db.query(models.User.id).filter(
            models.User.id.in_(new_ids), models.User.is_active.is_(True)
        ).all()
    }
    missing = [uid for uid in new_ids if uid not in found]
    if missing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"User(s) not found: {', '.join(map(str, missing))}")
    blocked = set(blocked_user_ids(db, current_user.id))
    if any(uid in blocked for uid in new_ids):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Can't add this user")
    if len(existing) + len(new_ids) > MAX_GROUP_MEMBERS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"A group can have at most {MAX_GROUP_MEMBERS} members")
    for uid in new_ids:
        db.add(CP(conversation_id=conversation_id, user_id=uid,
                  status=models.ParticipantStatus.accepted, role=reads.ROLE_MEMBER))
    db.commit()
    await _notify_group_updated(db, conversation_id, current_user.id, "members_added", user_ids=new_ids)
    await notification_events.in_thread(notification_events.added_to_group, db, conversation_id, current_user, new_ids)
    await notification_events.in_thread(
        notification_events.group_changed, db, conversation_id, current_user, "members_added", new_ids)
    return _action(db, conversation, current_user, f"Added {len(new_ids)} member(s)")


@router.delete("/conversations/{conversation_id}/members/{user_id}", response_model=schemas.GroupActionResponse)
async def remove_group_member(
    conversation_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Admins only. To leave a group yourself use POST /api/chat/conversations/{id}/leave."""
    conversation = _get_conversation_or_404(db, conversation_id)
    _require_admin(db, conversation, current_user.id)
    if user_id == current_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Use POST /api/chat/conversations/{id}/leave to leave the group")
    row = db.query(CP).filter(CP.conversation_id == conversation_id, CP.user_id == user_id).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User is not in this group")
    await _notify_group_updated(db, conversation_id, current_user.id, "member_removed", user_id=user_id)
    db.delete(row)
    db.commit()
    return _action(db, conversation, current_user, "Member removed")


@router.put(
    "/conversations/{conversation_id}/members/{user_id}/role", response_model=schemas.GroupActionResponse
)
async def update_group_member_role(
    conversation_id: int,
    user_id: int,
    payload: schemas.GroupRoleUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Admins only: role="admin" promotes, role="member" removes admin.
    Nobody can change their own role."""
    conversation = _get_conversation_or_404(db, conversation_id)
    light, admin_ids = _require_admin(db, conversation, current_user.id)
    if user_id == current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can't change your own role")
    row = db.query(CP).filter(CP.conversation_id == conversation_id, CP.user_id == user_id).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User is not in this group")
    # A legacy group's implicit admin becomes explicit the first time roles
    # change, so the computed fallback never flips to someone else.
    if not any((p.role or reads.ROLE_MEMBER) == reads.ROLE_ADMIN for p in light):
        db.query(CP).filter(CP.conversation_id == conversation_id, CP.user_id.in_(admin_ids)).update(
            {CP.role: reads.ROLE_ADMIN}, synchronize_session=False
        )
    row.role = payload.role
    db.commit()
    await _notify_group_updated(db, conversation_id, current_user.id, "role", user_id=user_id, role=payload.role)
    return _action(db, conversation, current_user,
                   "Promoted to admin" if payload.role == reads.ROLE_ADMIN else "Admin permissions removed")


# ---------------------------------------------------------------------------
# API 4: streak dashboard
# ---------------------------------------------------------------------------

@router.get("/streaks", response_model=schemas.StreakDashboardOut)
def get_streak_dashboard(
    status_filter: str = Query("active", alias="status", pattern="^(active|all)$",
                               description="Your streak list: active only, or include broken ones"),
    q: str | None = Query(None, max_length=100, description="Filter both lists by username / name"),
    page: int = Query(1, ge=1, description="Leaderboard page"),
    limit: int = Query(20, ge=1, le=100, description="Leaderboard page size"),
    streaks_limit: int = Query(50, ge=1, le=200, description="Max rows in your own streak list"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Daily Shot Streak screen in one call.

    * streaks — your streaks with each partner (days, today's progress,
      when it expires).
    * leaderboard — you and the accounts you follow, ranked by best active
      streak, then number of active streaks. Friends' rows show only their
      totals, never who their streaks are with.
    * my_rank / totals for the header.
    """
    me = current_user.id
    today = streaks.streak_day()
    T = models.ChatStreak
    blocked = set(blocked_user_ids(db, me))
    term = (q or "").strip().lower()

    # ---- my streaks (SQL filtered/ordered, partner joined in the same query)
    partner_id = case((T.user_low_id == me, T.user_high_id), else_=T.user_low_id)
    active = streaks.active_clause(today)
    shown_days = case((active, T.current_count), else_=0)
    Partner = models.User
    mine_q = (
        select(T, Partner)
        .join(Partner, Partner.id == partner_id)
        .where(or_(T.user_low_id == me, T.user_high_id == me))
    )
    if blocked:
        mine_q = mine_q.where(partner_id.notin_(blocked))
    if status_filter == "active":
        mine_q = mine_q.where(active)
    else:
        mine_q = mine_q.where(or_(T.current_count > 0, T.longest_count > 0))
    if term:
        like = f"%{term}%"
        mine_q = mine_q.where(or_(func.lower(Partner.username).like(like),
                                  func.lower(func.coalesce(Partner.full_name, "")).like(like)))
    mine_total = db.execute(select(func.count()).select_from(mine_q.subquery())).scalar_one()
    mine_rows = db.execute(
        mine_q.order_by(shown_days.desc(), T.longest_count.desc(), T.id).limit(streaks_limit)
    ).all()
    my_following = {
        r[0] for r in db.query(models.Follow.following_id).filter(models.Follow.follower_id == me).all()
    }
    # people who follow me (was never filled, so is_followed_by was always false)
    my_followers = {
        r[0] for r in db.query(models.Follow.follower_id).filter(models.Follow.following_id == me).all()
    }
    my_streaks = []
    for row, partner in mine_rows:
        st = streaks.state_for(row, me, today)
        summary = schemas.UserSummaryOut.model_validate(partner)
        summary.is_following = partner.id in my_following
        summary.is_followed_by = partner.id in my_followers
        my_streaks.append(schemas.StreakPartnerOut(
            conversation_id=row.conversation_id, user=summary, days=st.days,
            longest_days=st.longest_days, is_active=st.is_active,
            completed_today=st.completed_today, sent_today_by_me=st.sent_today_by_me,
            sent_today_by_them=st.sent_today_by_them, expires_at=st.expires_at,
            last_activity_day=st.last_activity_day, started_on=st.started_on,
        ))

    totals = db.execute(
        select(func.count(T.id), func.coalesce(func.max(T.current_count), 0))
        .where(or_(T.user_low_id == me, T.user_high_id == me), active)
    ).one()
    total_active, longest_active = int(totals[0]), int(totals[1])

    # ---- leaderboard (aggregated in SQL; one row per user)
    board = streaks.leaderboard_subquery(today)
    candidates = ({me} | my_following) - blocked
    ranked = (
        select(board.c.user_id, board.c.best, board.c.active, models.User)
        .join(models.User, models.User.id == board.c.user_id)
        .where(board.c.user_id.in_(candidates), models.User.is_active.is_(True))
    )
    if term:
        like = f"%{term}%"
        ranked = ranked.where(or_(func.lower(models.User.username).like(like),
                                  func.lower(func.coalesce(models.User.full_name, "")).like(like)))
    board_total = db.execute(select(func.count()).select_from(ranked.subquery())).scalar_one()
    board_rows = db.execute(
        ranked.order_by(board.c.best.desc(), board.c.active.desc(), board.c.user_id)
        .offset((page - 1) * limit).limit(limit)
    ).all()
    leaderboard = []
    for i, (uid, best, n_active, user) in enumerate(board_rows):
        summary = schemas.UserSummaryOut.model_validate(user)
        summary.is_following = uid in my_following
        summary.is_followed_by = uid in my_followers
        leaderboard.append(schemas.StreakLeaderboardEntryOut(
            rank=(page - 1) * limit + i + 1, user=summary,
            best_streak_days=int(best), active_streaks=int(n_active), is_me=uid == me,
        ))

    # ---- my rank among the same (unsearched) candidate set
    my_rank = None
    mine_board = db.execute(select(board.c.best, board.c.active).where(board.c.user_id == me)).first()
    if mine_board is not None:
        best, n_active = mine_board
        ahead = db.execute(
            select(func.count()).select_from(board)
            .join(models.User, models.User.id == board.c.user_id)
            .where(
                board.c.user_id.in_(candidates), models.User.is_active.is_(True),
                or_(
                    board.c.best > best,
                    and_(board.c.best == best, board.c.active > n_active),
                    and_(board.c.best == best, board.c.active == n_active, board.c.user_id < me),
                ),
            )
        ).scalar_one()
        my_rank = int(ahead) + 1

    return schemas.StreakDashboardOut(
        timezone=streaks.streak_timezone_name(),
        today=today,
        total_active_streaks=total_active,
        longest_active_streak=longest_active,
        my_rank=my_rank,
        my_best_streak_days=int(mine_board[0]) if mine_board else 0,
        streaks=my_streaks,
        streaks_total=int(mine_total),
        leaderboard=leaderboard,
        leaderboard_total=int(board_total),
        page=page,
        limit=limit,
        has_more=page * limit < board_total,
    )
