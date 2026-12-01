"""Fill day replaces one minister day from an ordered paste of governor IDs.

Validation finishes before any delete. An occupied day waits for confirm.
The write is one commit on the menu's svs connection.
"""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

import cogs.minister_menu as mm
import cogs.minister_schedule as ms

DAY = "Construction Day"


def _dbs():
    svs = sqlite3.connect(":memory:")
    svs.execute("""CREATE TABLE appointments (
        fid INTEGER, appointment_type TEXT, time TEXT, alliance INTEGER,
        PRIMARY KEY (fid, appointment_type))""")
    svs.execute("CREATE TABLE reference (context TEXT, context_id INTEGER)")
    svs.execute("INSERT INTO reference VALUES ('slot_mode', 0)")
    svs.commit()

    users = sqlite3.connect(":memory:")
    users.execute("CREATE TABLE users (fid INTEGER, nickname TEXT, alliance INTEGER)")
    users.executemany(
        "INSERT INTO users VALUES (?,?,?)",
        [(1, "Alice", 5), (2, "Bob", 5), (3, "Cara", 5), (4, "Dan", 9), (7, "Eve", 5)],
    )
    users.commit()

    alliance = sqlite3.connect(":memory:")
    alliance.execute("CREATE TABLE alliance_list (alliance_id INTEGER, name TEXT)")
    alliance.execute("INSERT INTO alliance_list VALUES (5, 'TestAlli')")
    alliance.commit()
    return svs, users, alliance


class _Schedule:
    def __init__(self, changes, summaries):
        self.changes = changes
        self.summaries = summaries

    def get_time_slots(self, slot_mode):
        return ms.MinisterSchedule.get_time_slots(self, slot_mode)

    async def log_change(self, **kwargs):
        self.changes.append(kwargs)

    async def send_embed_to_channel(self, embed):
        self.summaries.append(embed)


def _cog(svs, users, alliance, global_admin=True):
    cog = mm.MinisterMenu.__new__(mm.MinisterMenu)
    cog.svs_conn = svs
    cog.svs_cursor = svs.cursor()
    cog.users_cursor = users.cursor()
    cog.alliance_cursor = alliance.cursor()
    changes = []
    summaries = []
    refreshed = []
    results = []
    schedule = _Schedule(changes, summaries)

    async def get_admin_permissions(user_id, guild_id=None):
        if global_admin:
            return True, True, []
        return True, False, [5]

    async def show_filtered(interaction, activity, message, is_error=False):
        results.append((message, is_error))

    async def update_channel_message(activity_name):
        refreshed.append(activity_name)

    cog.bot = SimpleNamespace(get_cog=lambda name: schedule if name == "MinisterSchedule" else None)
    cog.get_admin_permissions = get_admin_permissions
    cog.show_filtered_user_select_with_message = show_filtered
    cog.update_channel_message = update_channel_message
    return cog, results, schedule, refreshed


def _interaction(user_id=1):
    state = {"done": False, "edit": None, "sent": None}

    async def edit_message(**kwargs):
        state["edit"] = kwargs
        state["done"] = True

    async def send_message(*args, **kwargs):
        state["sent"] = (args, kwargs)
        state["done"] = True

    async def defer(*args, **kwargs):
        state["done"] = True

    interaction = SimpleNamespace(
        response=SimpleNamespace(
            is_done=lambda: state["done"],
            edit_message=edit_message,
            send_message=send_message,
            defer=defer,
        ),
        user=SimpleNamespace(id=user_id, display_name="Admin", avatar=None),
        guild=SimpleNamespace(id=10),
    )
    return interaction, state


def _rows(svs, activity=DAY):
    return dict(svs.execute(
        "SELECT fid, time FROM appointments WHERE appointment_type=?",
        (activity,),
    ))


def test_parse_skips_empty_entries():
    assert mm.parse_governor_ids("1,\n\n2, , 3") == ["1", "2", "3"]
    assert mm.parse_governor_ids(" \n, ") == []


def test_fill_modal_title_fits():
    modal = mm.FillDayModal(None, DAY)
    assert modal.title == "Fill day"
    assert len(modal.title) <= 45
    assert len(modal.ids_input.label) <= 45
    assert len(modal.ids_input.placeholder) <= 100
    assert modal.ids_input.style is mm.discord.TextStyle.paragraph


def test_fill_day_button_is_unavailable_unless_global():
    closed = mm.FilteredUserSelectView(None, None, DAY, [], {})
    closed_button = next(child for child in closed.children if getattr(child, "custom_id", None) == "fill_day")
    assert closed_button.label == "Fill day"
    assert closed_button.disabled

    opened = mm.FilteredUserSelectView(None, None, DAY, [], {}, is_global_admin=True)
    opened_button = next(child for child in opened.children if getattr(child, "custom_id", None) == "fill_day")
    assert opened_button.disabled is False


@pytest.mark.parametrize("paste", ["1\n2\n3", "1, 2, 3", "1 2 3"])
def test_fill_places_ids_in_slot_order(paste):
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (9, 'Research Day', '09:00', 5)")
    svs.commit()
    cog, results, schedule, refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, paste))

    expected = schedule.get_time_slots(0)
    assert _rows(svs) == {1: expected[0], 2: expected[1], 3: expected[2]}
    assert svs.execute(
        "SELECT time FROM appointments WHERE appointment_type='Research Day'"
    ).fetchone() == ("09:00",)
    assert results and results[0][1] is False
    assert len(schedule.summaries) == 1
    assert refreshed == [DAY]


def test_fill_uses_the_current_slot_mode():
    svs, users, alliance = _dbs()
    svs.execute("UPDATE reference SET context_id=1 WHERE context='slot_mode'")
    svs.commit()
    cog, _results, schedule, _refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "1\n2"))

    expected = schedule.get_time_slots(1)
    assert _rows(svs) == {1: expected[0], 2: expected[1]}


@pytest.mark.parametrize("paste,token", [("abc", "abc"), ("1.5", "1.5"), ("-3", "-3"), ("1, 404", "404")])
def test_bad_entry_writes_nothing(paste, token):
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.commit()
    cog, results, schedule, refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, paste))

    assert _rows(svs) == {1: "12:00"}
    assert results and results[0][1] is True
    assert token in results[0][0]
    assert schedule.changes == []
    assert schedule.summaries == []
    assert refreshed == []


def test_duplicate_is_rejected():
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.commit()
    cog, results, schedule, _refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "7, 7"))

    assert _rows(svs) == {1: "12:00"}
    assert results and results[0][1] is True
    assert "7" in results[0][0]
    assert "repeated" in results[0][0]
    assert schedule.changes == []


def test_list_past_the_last_slot_writes_nothing():
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.commit()
    cog, results, schedule, _refreshed = _cog(svs, users, alliance)
    schedule.get_time_slots = lambda mode: ["00:00", "00:30"]
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "1, 2, 3"))

    assert _rows(svs) == {1: "12:00"}
    assert "3" in results[0][0]
    assert schedule.changes == []


def test_empty_paste_writes_nothing():
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.commit()
    cog, results, _schedule, _refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, " , \n "))

    assert _rows(svs) == {1: "12:00"}
    assert results and results[0][1] is True


def test_replace_drops_ids_missing_from_the_paste():
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.execute("INSERT INTO appointments VALUES (2, ?, '13:00', 5)", (DAY,))
    svs.commit()
    cog, results, schedule, refreshed = _cog(svs, users, alliance)
    interaction, state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "1\n3"))

    assert _rows(svs) == {1: "12:00", 2: "13:00"}
    assert state["edit"] is not None
    assert "remove 1 appointment" in state["edit"]["embed"].description
    assert schedule.changes == []

    confirm = next(child for child in state["edit"]["view"].children if child.label == "Confirm")
    asyncio.run(confirm.callback(interaction))

    expected = schedule.get_time_slots(0)
    assert _rows(svs) == {1: expected[0], 3: expected[1]}
    assert {(change["action_type"], change["fid"]) for change in schedule.changes} == {
        ("reschedule", 1),
        ("remove", 2),
        ("add", 3),
    }
    assert len(schedule.summaries) == 1
    assert refreshed == [DAY]
    assert results and results[-1][1] is False


def test_fill_commits_the_replacement_once():
    svs, users, alliance = _dbs()
    cog, _results, _schedule, _refreshed = _cog(svs, users, alliance)
    statements = []
    svs.set_trace_callback(statements.append)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "1\n2"))

    writes = [sql for sql in statements if sql.split(None, 1)[0].upper() in {"DELETE", "INSERT", "COMMIT"}]
    assert writes[0].upper().startswith("DELETE")
    assert any(sql.upper().startswith("INSERT") for sql in writes)
    assert writes[-1].upper() == "COMMIT"
    assert sum(sql.upper() == "COMMIT" for sql in writes) == 1
    assert len(_rows(svs)) == 2


def test_missing_alliance_name_still_books():
    svs, users, alliance = _dbs()
    cog, _results, schedule, _refreshed = _cog(svs, users, alliance)
    interaction, _state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "4"))

    assert svs.execute("SELECT alliance FROM appointments WHERE fid=4").fetchone() == (9,)
    added = [change for change in schedule.changes if change["action_type"] == "add"]
    assert added and added[0]["alliance_name"] == "Unknown"
    assert "Unknown" in schedule.summaries[0].description


def test_failed_insert_leaves_the_day_unchanged():
    svs, users, alliance = _dbs()
    svs.execute("INSERT INTO appointments VALUES (1, ?, '12:00', 5)", (DAY,))
    svs.commit()
    cog, results, schedule, _refreshed = _cog(svs, users, alliance)

    class BoomCursor:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, *args, **kwargs):
            return self._inner.execute(*args, **kwargs)

        def executemany(self, *args, **kwargs):
            raise sqlite3.OperationalError("fail")

        def fetchone(self):
            return self._inner.fetchone()

        def fetchall(self):
            return self._inner.fetchall()

    cog.svs_cursor = BoomCursor(cog.svs_cursor)
    interaction, _state = _interaction()

    asyncio.run(cog.write_day_fill(interaction, DAY, [1, 2]))
    svs.commit()

    assert _rows(svs) == {1: "12:00"}
    assert results and results[0][1] is True
    assert schedule.changes == []
    assert schedule.summaries == []


def test_non_global_fill_writes_nothing():
    svs, users, alliance = _dbs()
    cog, results, schedule, _refreshed = _cog(svs, users, alliance, global_admin=False)
    interaction, state = _interaction()

    asyncio.run(cog.fill_day(interaction, DAY, "1\n2"))

    assert _rows(svs) == {}
    assert state["sent"] is not None
    assert results == []
    assert schedule.changes == []
