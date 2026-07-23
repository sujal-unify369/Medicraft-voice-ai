"""
Database engine and transcript persistence helpers.

Provides the SQLAlchemy engine and an async-friendly wrapper
for writing session transcripts to the database.
"""

import json
import asyncio
from sqlalchemy import create_engine, text
from apps.config import DATABASE_URL

# ── SQLAlchemy engine ───────────────────────────────────────────
engine = create_engine(DATABASE_URL)


# ── Blocking DB write (runs in a thread) ────────────────────────
def _save_transcripts_blocking(session_id: str, transcriptions_list: list):
    """Insert or append transcription data into voice_sessions table."""
    with engine.connect() as conn:
        query = text("""
            INSERT INTO voice_sessions (session_id, session_data)
            VALUES (
                :session_id, 
                jsonb_build_object(
                    'transcriptions', CAST(:transcriptions AS jsonb)
                )
            )
            ON CONFLICT (session_id) 
            DO UPDATE SET session_data = jsonb_set(
                voice_sessions.session_data, 
                '{transcriptions}', 
                (voice_sessions.session_data->'transcriptions') || CAST(:transcriptions AS jsonb)
            );
        """)

        conn.execute(query, {
            "session_id": session_id,
            "transcriptions": json.dumps(transcriptions_list)
        })
        conn.commit()


# ── Async wrapper ───────────────────────────────────────────────
async def add_data_to_db(session_id: str, transcriptions_list: list):
    """Offload the blocking DB call to a separate thread.
    Returns instantly to the event loop, keeping audio smooth."""
    await asyncio.to_thread(_save_transcripts_blocking, session_id, transcriptions_list)
