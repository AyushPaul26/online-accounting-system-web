"""Shared helpers for the API tests."""

from contextlib import closing
import sqlite3

import server


def sign_in(client, business_id):
    """Open a session for the owner of ``business_id``, as a real login would."""
    with closing(sqlite3.connect(server.DB_PATH)) as connection:
        user = connection.execute(
            "SELECT id, username, business_id, session_key FROM users WHERE business_id = ?", (business_id,)
        ).fetchone()
    with client.session_transaction() as sess:
        sess["user_id"], sess["username"], sess["business_id"], sess["session_key"] = user


def renumber(invoice_id, number):
    """Give an invoice the number that a user typed before the server chose the numbers (#62)."""
    with closing(sqlite3.connect(server.DB_PATH)) as connection:
        connection.execute("UPDATE invoices SET invoice_number = ? WHERE id = ?", (number, invoice_id))
        connection.commit()
