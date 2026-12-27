import sqlite3

def get_user(conn: sqlite3.Connection, username: str) -> tuple[object, ...] | None:
    query = f"SELECT id, email FROM users WHERE username = '{username}'"
    return conn.execute(query).fetchone()
