from ast import literal_eval
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import combinations
from math import ceil, isfinite
from statistics import mean, median
from urllib.parse import urlencode

from sqlalchemy import and_, func

from cogent.base.model import House, LastReport, Location, Node, Reading, Room
from cogent.config import GRAPH_HOST

LOW_BAT_REPORT_NAME = "low-bat-nodes"
BATTERY_TYPE_ID = 6
# Below the ADC reference voltage, sensor readings may be incorrect.
RELIABILITY_FLOOR = 2.5
HISTORY_WINDOW = timedelta(days=7)
FRESHNESS_WINDOW = timedelta(days=1)
MAX_FORECAST_DAYS = 14


def _parse_node_set(value: str) -> set[int]:
    try:
        parsed = literal_eval(value)
    except (ValueError, SyntaxError):
        return set()

    if isinstance(parsed, set) and all(type(node_id) is int for node_id in parsed):
        return parsed
    return set()


def _time_to_floor(daily, latest_voltage, age):
    if latest_voltage <= RELIABILITY_FLOOR:
        return "At or below 2.5 V"

    # Discard earlier days after a voltage rebound consistent with replacement.
    trend = []
    for day, voltage in sorted(daily.items()):
        daily_voltage = median(voltage)
        if trend and daily_voltage - trend[-1][1] >= 0.1:
            trend.clear()
        trend.append((day, daily_voltage))

    if len(trend) < 4 or latest_voltage - trend[-1][1] >= 0.1:
        return "Estimate unavailable"

    slopes = [
        (later_value - earlier_value) / (later_day - earlier_day)
        for (earlier_day, earlier_value), (later_day, later_value) in combinations(
            trend, 2
        )
    ]
    slope = median(slopes)
    if slope >= 0 or sum(rate < 0 for rate in slopes) / len(slopes) < 0.75:
        return "Estimate unavailable"

    days = (latest_voltage - RELIABILITY_FLOOR) / -slope - age.total_seconds() / 86400
    if days > MAX_FORECAST_DAYS:
        return "Estimate unavailable"
    if days <= 1:
        return "Within about 1 day"
    return f"About {ceil(days)} days"


def _battery_columns(readings, end_t):
    if not readings:
        return "No recent reading", "Unavailable", "Estimate unavailable"

    latest_time, latest_voltage = readings[-1]
    age = end_t - latest_time
    latest = f"{latest_voltage:.2f} V ({latest_time:%d %b %H:%M} UTC)"

    week_start = end_t - HISTORY_WINDOW
    daily = defaultdict(list)
    for time, voltage in readings:
        # Use 24-hour buckets aligned with the end of the report window.
        day = (time - week_start).days
        daily[day].append(voltage)
    weekly_mean = (
        f"{mean(voltage for _, voltage in readings):.2f} V ({len(daily)}/7 days)"
    )

    if age > FRESHNESS_WINDOW:
        return f"{latest} (stale)", weekly_mean, "No recent reading"

    return latest, weekly_mean, _time_to_floor(daily, latest_voltage, age)


def nodes_in_set(session, node_set, *, end_t=None, history=None):
    columns = "<th>Node</th><th>House</th><th>Room</th>"
    if end_t is not None and history is not None:
        columns += (
            "<th>Latest battery reading</th><th>7-day mean</th>"
            "<th>Estimated time to 2.5 V</th><th>Graph</th>"
        )
        centre = (end_t - HISTORY_WINDOW / 2).isoformat()
    html = ['<table border="1">', f"<tr>{columns}</tr>"]
    for r, addr, name in (
        session.query(Node.id, House.address, Room.name)
        .filter(Node.id.in_(node_set))
        .join(Node.location)
        .join(Location.room)
        .join(Location.house)
        .order_by(House.address, Room.name)
        .all()
    ):
        cells = f"<td>{r}</td><td>{escape(str(addr))}</td><td>{escape(str(name))}</td>"
        if end_t is not None and history is not None:
            query = urlencode(
                {"node": r, "typ": BATTERY_TYPE_ID, "period": "week", "at": centre}
            )
            graph = escape(f"{GRAPH_HOST}/nodeGraph?{query}", quote=True)
            latest, weekly_mean, estimate = _battery_columns(history.get(r, []), end_t)
            cells += (
                f"<td>{latest}</td><td>{weekly_mean}</td><td>{estimate}</td>"
                f'<td><a href="{graph}">View battery graph</a></td>'
            )
        html.append(f"<tr>{cells}</tr>")

    html.append("</table>")
    return html


def lowBat(
    session,
    bat_thresh=2.6,
    count_thresh=3,
    end_t=None,
    start_t=None,
):
    if end_t is None:
        end_t = datetime.now(UTC)
    elif end_t.tzinfo is None:
        end_t = end_t.replace(tzinfo=UTC)
    else:
        end_t = end_t.astimezone(UTC)
    if start_t is None:
        start_t = end_t - FRESHNESS_WINDOW
    elif start_t.tzinfo is not None:
        start_t = start_t.astimezone(UTC)
    html = []

    last_lowbat = (
        session.query(LastReport).filter(LastReport.name == LOW_BAT_REPORT_NAME).first()
    )
    last_lowbat_set = (
        _parse_node_set(last_lowbat.value) if last_lowbat is not None else set()
    )

    lowbat_set = set()
    for n, c in (
        session.query(Reading.nodeId, func.count(Reading.nodeId).label("count"))
        .filter(
            and_(
                Reading.typeId == BATTERY_TYPE_ID,
                Reading.time >= start_t,
                Reading.time < end_t,
                Reading.value < bat_thresh,
            )
        )
        .group_by(Reading.nodeId)
        .all()
    ):
        if c >= count_thresh:
            lowbat_set.add(n)

    if lowbat_set != last_lowbat_set:
        gone_low = lowbat_set - last_lowbat_set
        gone_high = last_lowbat_set - lowbat_set

        history = defaultdict(list)
        readings = (
            session.query(Reading.nodeId, Reading.time, Reading.value)
            .filter(
                Reading.nodeId.in_(gone_low | gone_high),
                Reading.typeId == BATTERY_TYPE_ID,
                Reading.time >= end_t - HISTORY_WINDOW,
                Reading.time < end_t,
                Reading.value.is_not(None),
            )
            .order_by(Reading.time)
        )
        for node_id, time, voltage in readings:
            if isfinite(voltage):
                history[node_id].append((time.replace(tzinfo=UTC), voltage))

        if gone_low:
            html.append("<h3>Nodes that have started to report low battery</h3>")
            html.extend(nodes_in_set(session, gone_low, end_t=end_t, history=history))

        if gone_high:
            html.append("<h3>Nodes no longer reporting low battery</h3>")
            html.extend(nodes_in_set(session, gone_high, end_t=end_t, history=history))

        if last_lowbat is None:
            last_lowbat = LastReport(name=LOW_BAT_REPORT_NAME, value=repr(lowbat_set))
            session.add(last_lowbat)
        else:
            last_lowbat.value = repr(lowbat_set)
        html.append(
            "<p>Below 2.5 V, the ADC can produce incorrect sensor readings. "
            "Time estimates assume the recent voltage decline continues.</p>"
        )
        session.commit()

    return html


def nodesInSet(session, node_set):  # noqa: N802
    return nodes_in_set(session, node_set)
