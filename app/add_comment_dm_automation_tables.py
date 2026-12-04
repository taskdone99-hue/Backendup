"""One-time migration for Comment-to-DM automation.

Creates comment_dm_automations, comment_dm_automation_keywords,
comment_dm_automation_buttons and comment_dm_automation_executions, and adds
chat_message_options.url (CTA link buttons). Safe to run repeatedly; the app
also applies the same changes at startup (create_all + app/schema_sync.py).

Run from the project root:
    python -m app.add_comment_dm_automation_tables
"""
from app import models
from app.database import engine
from app.schema_sync import sync_schema


def main():
    models.Base.metadata.create_all(
        bind=engine,
        tables=[
            models.CommentDMAutomation.__table__,
            models.CommentDMAutomationKeyword.__table__,
            models.CommentDMAutomationButton.__table__,
            models.CommentDMAutomationExecution.__table__,
        ],
    )
    applied = sync_schema(engine)
    print("Comment-to-DM automation migration completed." + (f" Applied: {applied}" if applied else ""))


if __name__ == "__main__":
    main()
