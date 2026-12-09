from datetime import UTC, datetime, timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import create_engine

from cogent import create_app
from cogent.base.model import (
    Base,
    House,
    Location,
    Node,
    Reading,
    Room,
    Session,
    init_data,
    init_model,
)
from cogent.config import GRAPH_HOST
from cogent.report.lowbat import _parse_node_set, lowBat, nodes_in_set, nodesInSet


def test_lowbat(monkeypatch, tmp_path):
    db_path = tmp_path / "test.db"
    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url)
    init_model(engine)
    Base.metadata.create_all(engine)
    init_data()

    now = datetime.now(UTC) - timedelta(days=2)
    with Session(engine) as session:
        house = House(id=100, address="House 1")
        room = Room(id=100, name="Room 1")
        loc = Location(id=100, houseId=house.id, roomId=room.id)
        low_node = Node(id=100, locationId=loc.id)
        ok_node = Node(id=101, locationId=loc.id)
        session.add_all([house, room, loc, low_node, ok_node])
        session.commit()
        readings = [
            Reading(time=now, nodeId=100, typeId=6, locationId=loc.id, value=2.5),
            Reading(time=now, nodeId=101, typeId=6, locationId=loc.id, value=2.7),
        ]
        session.add_all(readings)
        session.commit()

    monkeypatch.setenv("CH_DBURL", db_url)
    app = create_app()
    client = app.test_client()
    resp = client.get("/lowbat?bat=2.6")
    assert resp.status_code == 200
    assert b"Low batteries" in resp.data
    assert b"100" in resp.data
    assert b"2.5" in resp.data
    assert b"House 1" in resp.data
    assert b"Room 1" in resp.data
    assert b"2.7" not in resp.data
    assert b"101" not in resp.data


def test_low_battery_email_transitions_and_forecast():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    end = datetime(2026, 12, 9, 12, tzinfo=UTC)

    with Session(engine) as session:
        house = House(id=42, address="Loc 42")
        room = Room(id=1, name="main & bathroom")
        location = Location(id=1, houseId=42, roomId=1)
        node = Node(id=234, locationId=1)
        session.add_all([house, room, location, node])
        session.commit()

        legacy_table = nodesInSet(session, {234})
        assert legacy_table == nodes_in_set(session, {234})
        assert "<td>234</td>" in "".join(legacy_table)
        assert "Latest battery reading" not in "".join(legacy_table)

        # A steady 10 mV/day decline, with three low readings on the final day.
        samples = [
            (end - timedelta(days=day, hours=1), 2.54 + 0.01 * day) for day in range(7)
        ]
        samples += [(end - timedelta(hours=hour), 2.54) for hour in (2, 3)]
        samples += [(end + timedelta(hours=1), 2.49)]
        session.add_all(
            Reading(nodeId=234, typeId=6, locationId=1, time=time, value=voltage)
            for time, voltage in samples
        )
        session.commit()

        email = "".join(lowBat(session, end_t=end))
        assert "started to report low battery" in email
        assert "main &amp; bathroom" in email
        assert "2.54 V (09 Dec 11:00 UTC)" in email
        assert "2.56 V (7/7 days)" in email
        assert "About 4 days" in email
        link = unescape(email.split('href="', 1)[1].split('"', 1)[0])
        assert link.startswith(f"{GRAPH_HOST}/nodeGraph?")
        query = parse_qs(urlsplit(link).query)
        assert query == {
            "node": ["234"],
            "typ": ["6"],
            "period": ["week"],
            "at": [(end - timedelta(days=3.5)).isoformat()],
        }
        assert lowBat(session, end_t=end) == []

        mail_after_silence = "".join(lowBat(session, end_t=end + timedelta(days=2)))
        assert "no longer reporting low battery" in mail_after_silence
        assert "2.49 V (09 Dec 13:00 UTC) (stale)" in mail_after_silence
        assert "No recent reading" in mail_after_silence

        later = end + timedelta(days=3)
        session.add(Reading(nodeId=234, typeId=6, locationId=1, time=later, value=2.49))
        session.commit()
        mail_below_floor = "".join(
            lowBat(session, end_t=later + timedelta(hours=1), count_thresh=1)
        )
        assert "At or below 2.5 V" in mail_below_floor


def test_parse_persisted_low_battery_nodes():
    assert _parse_node_set("{234, 235}") == {234, 235}
    assert _parse_node_set("set()") == set()
    assert _parse_node_set("{(234, 235)}") == set()
    assert _parse_node_set("{True}") == set()
    assert _parse_node_set("set([234])") == set()
