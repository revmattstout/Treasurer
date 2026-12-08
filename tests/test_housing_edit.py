from treasurer.db import connect


def rid(conn, unit, room):
    return conn.execute("SELECT id FROM rooms WHERE unit=? AND room=?", (unit, room)).fetchone()[0]


def test_edit_and_remove_future_move_in(app, client):
    conn = connect(app.config["DATABASE"])
    client.post("/housing", data={"action": "assign", "room_id": rid(conn, "Unit 2", "Room A"),
                                  "name": "Futur Student", "move_in": "2027-01-10"})
    page = client.get("/housing?as_of=2026-12-08").data.decode()
    later = page.split("Moving in later")[1]
    assert "Futur Student" in later and 'name="action" value="edit_resident"' in later
    assert 'name="back" value="/housing?as_of=2026-12-08"' in later
    assert "Unit 3, Room B (475/mo)" in later  # room choices available
    assert 'value="move_out"' not in later.split("Past residents")[0]  # no Move out for someone not here yet
    sid = conn.execute("SELECT id FROM residents").fetchone()[0]
    # Fix the name, room and date
    r = client.post("/housing?as_of=2026-12-08", data={
        "action": "edit_resident", "id": sid, "name": "Future Student", "room_id": rid(conn, "Unit 3", "Room B"),
        "move_in": "2027-01-15", "back": "/housing?as_of=2026-12-08"}, follow_redirects=True)
    assert b"Future Student saved" in r.data
    row = conn.execute("SELECT name, room_id, move_in FROM residents").fetchone()
    assert tuple(row) == ("Future Student", rid(conn, "Unit 3", "Room B"), "2027-01-15")
    # Bad dates are refused instead of failing
    r = client.post("/housing", data={"action": "edit_resident", "id": sid, "name": "Future Student",
                                      "move_in": "2027-01-15", "move_out": "2027-01-01"}, follow_redirects=True)
    assert b"move-out date is before the move-in date" in r.data
    # Remove entirely
    client.post("/housing", data={"action": "delete_resident", "id": sid})
    assert conn.execute("SELECT COUNT(*) FROM residents").fetchone()[0] == 0


def test_past_residents_editable(app, client):
    conn = connect(app.config["DATABASE"])
    conn.execute("INSERT INTO residents(name, room_id, move_in, move_out) VALUES ('Old One', ?, '2025-08-15', '2026-05-10')",
                 (rid(conn, "Unit 1", "Room A"),))
    conn.commit()
    page = client.get("/housing?as_of=2026-12-08").data.decode()
    assert "Old One" in page.split("Past residents")[1] and "edit_resident" in page.split("Past residents")[1]
