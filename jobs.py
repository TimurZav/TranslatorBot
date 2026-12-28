"""PostgreSQL is shared by webhook instances. No transaction spans a network call."""

import os
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=6, prepare_threshold=None
    )


def preview(owner, request_id, payload):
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
        return row["id"].hex if row else None


def enqueue(owner, job_id, message_id):
    with connect() as db:
        row = db.execute(
            """
            UPDATE my_english_jobs SET status='queued', queued_at=now(), message_id=%s
            WHERE owner_id=%s AND id=%s AND status='preview'
            RETURNING status
        """,
            (message_id, owner, job_id),
        ).fetchone()
        if row:
            return row["status"]
        row = db.execute(
            """SELECT status FROM my_english_jobs
                            WHERE owner_id=%s AND id=%s AND message_id=%s""",
            (owner, job_id, message_id),
        ).fetchone()
        return row["status"] if row else None


def claim(owner):
    with connect() as db:
        return db.execute(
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


def complete(owner, job_id, lease, result):
    with connect() as db:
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
