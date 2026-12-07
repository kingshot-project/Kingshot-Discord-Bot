"""The boss event is spelled Cesares Fury in game and on the official wiki.

The bot shipped it as "Caesares Fury", which is also the stored event key, so
existing notifications, embeds and templates must follow the new spelling.
"""
import importlib
import sqlite3

net = importlib.import_module("cogs.notification_event_types")
ns = importlib.import_module("cogs.notification_system")
templates = importlib.import_module("cogs.notification_templates")

OLD = "Caesares Fury"
NEW = "Cesares Fury"


def test_event_config_uses_the_official_spelling():
    assert NEW in net.EVENT_CONFIG
    assert OLD not in net.EVENT_CONFIG


def _mk_system_cog(with_wizard_table=True):
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE bear_notifications (
        id INTEGER PRIMARY KEY, event_type TEXT, description TEXT)""")
    conn.execute("""CREATE TABLE bear_notification_embeds (
        id INTEGER PRIMARY KEY AUTOINCREMENT, notification_id INTEGER, title TEXT,
        description TEXT, footer TEXT, author TEXT, mention_message TEXT)""")
    conn.execute("""CREATE TABLE event_reference_overrides (
        guild_id INTEGER, event_type TEXT, reference_date TEXT)""")
    if with_wizard_table:
        conn.execute("""CREATE TABLE wizard_notifications (
            notification_id INTEGER PRIMARY KEY, guild_id INTEGER, event_type TEXT)""")
    conn.commit()

    cog = ns.NotificationSystem.__new__(ns.NotificationSystem)
    cog.conn = conn
    cog.cursor = conn.cursor()
    return cog


def _one(cog, sql):
    return cog.cursor.execute(sql).fetchone()[0]


def test_repair_moves_stored_notifications_to_the_new_spelling():
    cog = _mk_system_cog()
    cog.cursor.execute("INSERT INTO bear_notifications VALUES (1, ?, ?)",
                       (OLD, f"EMBED_MESSAGE:{OLD} Bosses Notification"))
    cog.cursor.execute(
        "INSERT INTO bear_notification_embeds (notification_id, title, description, mention_message) "
        "VALUES (1, ?, ?, ?)",
        (f"{OLD} Bosses Notification", f"{OLD} boss in %t", f"@everyone {OLD}"))
    cog.cursor.execute("INSERT INTO event_reference_overrides VALUES (9, ?, '2025-12-06')", (OLD,))
    cog.cursor.execute("INSERT INTO wizard_notifications VALUES (1, 9, ?)", (OLD,))
    cog.conn.commit()

    cog._respell_cesares_fury()

    assert _one(cog, "SELECT event_type FROM bear_notifications") == NEW
    assert _one(cog, "SELECT description FROM bear_notifications") == f"EMBED_MESSAGE:{NEW} Bosses Notification"
    assert _one(cog, "SELECT title FROM bear_notification_embeds") == f"{NEW} Bosses Notification"
    assert _one(cog, "SELECT description FROM bear_notification_embeds") == f"{NEW} boss in %t"
    assert _one(cog, "SELECT mention_message FROM bear_notification_embeds") == f"@everyone {NEW}"
    assert _one(cog, "SELECT event_type FROM event_reference_overrides") == NEW
    assert _one(cog, "SELECT event_type FROM wizard_notifications") == NEW


def test_repair_runs_on_a_fresh_install_without_the_wizard_table():
    cog = _mk_system_cog(with_wizard_table=False)

    cog._respell_cesares_fury()

    assert _one(cog, "SELECT COUNT(*) FROM notification_repairs") == 1


def test_template_sync_moves_both_old_event_names_to_the_new_spelling():
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE notification_templates (
        template_id INTEGER PRIMARY KEY AUTOINCREMENT, template_name TEXT, event_type TEXT,
        embed_image_url TEXT, embed_thumbnail_url TEXT, embed_description TEXT,
        repeat_config TEXT, is_global INTEGER, instance_identifier TEXT)""")
    conn.execute("CREATE TABLE bear_notifications (id INTEGER PRIMARY KEY, event_type TEXT)")
    for name in (OLD, f"{OLD} Bosses"):
        conn.execute("INSERT INTO notification_templates (template_name, event_type, is_global) "
                     "VALUES (?, ?, 0)", (name, name))
    conn.commit()
    cog = templates.NotificationTemplates.__new__(templates.NotificationTemplates)
    cog.conn = conn
    cog.cursor = conn.cursor()

    cog._sync_default_templates()

    rows = conn.execute("SELECT DISTINCT event_type FROM notification_templates").fetchall()
    assert rows == [(NEW,)]
