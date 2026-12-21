"""Who may reuse a reel's sound.

`Reel.remixing_enabled = false` means: other people may not remix this reel
or reuse its original audio. The owner always can. Long videos have no
remix setting of their own, so for a long-video audio remix the rule is
applied to the reel the chosen audio came from (Audio.source_reel_id)."""
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models

REEL_REMIX_DISABLED = "Remixing is disabled for this reel"
AUDIO_REMIX_DISABLED = "Remixing is disabled for this audio"
PRIVATE_ACCOUNT = "This account is private"
PRIVATE_AUDIO = "This sound is from a private account's reel; follow the account to use it"


def require_author_visible(db: Session, author: models.User | None, viewer_id: int,
                           private_message: str = PRIVATE_ACCOUNT) -> None:
    """You can only remix / reuse the sound of content you're allowed to see:
    blocked either way -> 404; private account you don't follow -> 403.
    Same rule (and messages) as opening a private account's reel."""
    if author is None or author.id == viewer_id:
        return
    from app.services.privacy_service import is_blocked

    if is_blocked(db, viewer_id, author.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if author.is_private:
        follows = db.query(models.Follow.id).filter(
            models.Follow.follower_id == viewer_id, models.Follow.following_id == author.id
        ).first() is not None
        if not follows:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=private_message)


def require_reel_remixable(original: models.Reel, user_id: int) -> None:
    if original.user_id != user_id and not original.remixing_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=REEL_REMIX_DISABLED)


def require_audio_reusable(db: Session, audio: models.Audio | None, user_id: int) -> None:
    if audio is None or not audio.source_reel_id:
        return  # library / uploaded sounds aren't tied to a reel's setting
    source = db.get(models.Reel, audio.source_reel_id)
    if source is not None:
        require_author_visible(db, source.user, user_id, PRIVATE_AUDIO)  # sound of a reel you can't see
    if source is not None and source.user_id != user_id and not source.remixing_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=AUDIO_REMIX_DISABLED)