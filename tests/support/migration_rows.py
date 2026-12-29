"""Compare historical rows by their surviving columns across schema changes."""

import json


def surviving_rows(connection, table, columns=None):
    if columns is None:
        removed = {"message_context_mode", "context_anchor_message_id", "context_anchor_create_time_ms", "context_revision"}
        columns = ", ".join(row[1] for row in connection.execute(f"PRAGMA table_info({table})")
                            if table != "bindings" or row[1] not in removed)
    return columns, connection.execute(f"SELECT {columns} FROM {table}").fetchall()


def surviving_settings(raw):
    settings = json.loads(raw)
    del settings["message_context_mode"]
    return settings
