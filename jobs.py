"""PostgreSQL is shared by webhook instances. No transaction spans a network call."""

import base64
import os
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=6, prepare_threshold=None
    )


def preview(owner, request_id, payload, media=None):
    with connect() as db:
        db.execute("""DELETE FROM my_english_jobs
                      WHERE status <> 'queued' AND created_at < now() - interval '30 days'""")
        row = db.execute(
            """
            INSERT INTO my_english_jobs(id, owner_id, request_id, payload)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (owner_id, request_id) DO NOTHING RETURNING id
        """,
            (uuid4(), owner, request_id, Jsonb(payload)),
        ).fetchone()
        if row and media:
            db.execute(
                "INSERT INTO my_english_media (job_id,image,sound) VALUES (%s,%s,%s)",
                (row["id"], media.get("Image"), media.get("Sound")),
            )
        return row["id"].hex if row else None


def enqueue(owner, job_id, message_id, examples_only=False, caption=False):
    with connect() as db:
        row = db.execute(
            """SELECT status, payload FROM my_english_jobs
               WHERE owner_id=%s AND id=%s AND (message_id IS NULL OR message_id=%s)
               FOR UPDATE""",
            (owner, job_id, message_id),
        ).fetchone()
        if not row:
            return None
        payload = row["payload"]
        if row["status"] == "preview":
            if examples_only and payload.get("generated"):
                return "shown"
            payload.update(examples_only=examples_only, caption=caption)
            db.execute(
                """UPDATE my_english_jobs SET status='queued', queued_at=now(),
                   message_id=%s, payload=%s WHERE id=%s""",
                (message_id, Jsonb(payload), job_id),
            )
        elif row["status"] == "queued" and payload.get("examples_only"):
            if not examples_only:
                # A worker may already hold a lease to generate just the examples.
                db.execute(
                    "UPDATE my_english_jobs SET payload=payload - 'examples_only' WHERE id=%s",
                    (job_id,),
                )
        else:
            return row["status"]
        return "examples" if examples_only else "queued"


def claim(owner):
    with connect() as db:
        job = db.execute(
            """
            UPDATE my_english_jobs SET lease=%s, attempts=attempts+1,
                   available_at=now()+interval '20 minutes'
            WHERE id=(SELECT id FROM my_english_jobs
                      WHERE owner_id=%s AND status='queued' AND available_at<=now()
                      ORDER BY queued_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING id, lease, payload
        """,
            (uuid4(), owner),
        ).fetchone()

        if job and not job["payload"].get("examples_only"):
            media = db.execute(
                "SELECT image, sound FROM my_english_media WHERE job_id=%s", (job["id"],)
            ).fetchone()
            if media:
                job["media"] = {
                    field: base64.b64encode(media[field.lower()]).decode("ascii")
                    for field in ("Image", "Sound")
                    if media[field.lower()]
                }
        return job


def complete(owner, job_id, lease, result):
    with connect() as db:
        if result == "examples":
            # Never lose an Add click that arrived between claim and completion.
            return db.execute(
                """UPDATE my_english_jobs SET
                   status=CASE WHEN payload->>'examples_only'='true' THEN 'preview' ELSE 'queued' END,
                   attempts=0, available_at=now(), lease=NULL, payload=(payload - 'examples_only') || '{"examples_shown":true}'::jsonb
                   WHERE owner_id=%s AND id=%s AND lease=%s AND status='queued'
                     AND payload ? 'generated'
                   RETURNING status, message_id, payload""",
                (owner, job_id, lease),
            ).fetchone()
        return db.execute(
            """
            UPDATE my_english_jobs
            SET status=CASE WHEN %s='retry' AND attempts<5 THEN 'queued'
                            WHEN %s='retry' THEN 'failed' ELSE %s END,
                available_at=now()+interval '5 minutes', lease=NULL
            WHERE owner_id=%s AND id=%s AND lease=%s AND status='queued'
            RETURNING status, message_id, payload
        """,
            (result, result, result, owner, job_id, lease),
        ).fetchone()


def linked_owner():
    with connect() as db:
        row = db.execute("SELECT owner_id FROM my_english_owner WHERE singleton").fetchone()
        return row["owner_id"] if row else None


def link_once(owner):
    with connect() as db:
        return bool(
            db.execute(
                "INSERT INTO my_english_owner (owner_id) VALUES (%s) "
                "ON CONFLICT DO NOTHING RETURNING owner_id",
                (owner,),
            ).fetchone()
        )


def save_generated(owner, job_id, lease, card):
    with connect() as db:
        return db.execute(
            """
            UPDATE my_english_jobs SET payload = payload || %s
            WHERE owner_id=%s AND id=%s AND lease=%s AND status='queued'
              AND payload->'draft'->>'Word'=%s
              AND payload->'draft'->>'Russian' IN ('', %s)
            RETURNING payload
        """,
            (Jsonb({"generated": card}), owner, job_id, lease, card["Word"], card["Russian"]),
        ).fetchone()


def save_photo(owner, job_id, lease, fields, photo):
    with connect() as db:
        return db.execute(
            """
            UPDATE my_english_jobs SET payload = payload || %s
            WHERE owner_id=%s AND id=%s AND lease=%s AND status='queued'
            RETURNING payload
        """,
            (Jsonb({"fields": fields, "photo": photo}), owner, job_id, lease),
        ).fetchone()
