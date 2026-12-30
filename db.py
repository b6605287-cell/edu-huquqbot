import os
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.environ["DATABASE_URL"]  # Neon ulanish manzili (postgresql://...)


@contextmanager
def conn():
    c = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    with conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS topics (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                material TEXT NOT NULL DEFAULT ''
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS questions (
                id SERIAL PRIMARY KEY,
                topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                opt_a TEXT NOT NULL,
                opt_b TEXT NOT NULL,
                opt_c TEXT NOT NULL,
                opt_d TEXT NOT NULL,
                answer TEXT NOT NULL,
                explanation TEXT NOT NULL DEFAULT ''
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS results (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
                score INTEGER NOT NULL,
                total INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now()
            )
            """
        )


def upsert_topic(name: str, material: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO topics (name, material) VALUES (%s, %s) "
            "ON CONFLICT (name) DO UPDATE SET material = EXCLUDED.material",
            (name, material),
        )


def list_topics():
    with conn() as c:
        return c.execute("SELECT id, name FROM topics ORDER BY name").fetchall()


def get_topic(topic_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM topics WHERE id = %s", (topic_id,)).fetchone()


def get_topic_by_name(name: str):
    with conn() as c:
        return c.execute("SELECT * FROM topics WHERE name = %s", (name,)).fetchone()


def add_questions(topic_id: int, items: list[dict]) -> None:
    with conn() as c:
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO questions (topic_id, text, opt_a, opt_b, opt_c, opt_d, answer, explanation) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (topic_id, i["text"], i["A"], i["B"], i["C"], i["D"], i["answer"], i["explanation"])
                    for i in items
                ],
            )


def get_questions(topic_id: int):
    with conn() as c:
        return c.execute(
            "SELECT * FROM questions WHERE topic_id = %s ORDER BY id", (topic_id,)
        ).fetchall()


def count_questions(topic_id: int) -> int:
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) AS n FROM questions WHERE topic_id = %s", (topic_id,)
        ).fetchone()["n"]


def save_result(user_id: int, user_name: str, topic_id: int, score: int, total: int) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO results (user_id, user_name, topic_id, score, total) VALUES (%s, %s, %s, %s, %s)",
            (user_id, user_name, topic_id, score, total),
        )


def user_results(user_id: int, limit: int = 10):
    with conn() as c:
        return c.execute(
            "SELECT r.score, r.total, r.created_at, t.name AS topic "
            "FROM results r JOIN topics t ON t.id = r.topic_id "
            "WHERE r.user_id = %s ORDER BY r.id DESC LIMIT %s",
            (user_id, limit),
        ).fetchall()
