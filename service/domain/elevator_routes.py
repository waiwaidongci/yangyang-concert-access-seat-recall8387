"""Versioned elevator plans and shared wheelchair capacity on each trip.

A plan describes the elevator trips that run on the way to a performance and the
route options that reach each seating section before the show starts.  A trip is
shared by every section whose route boards it, so two groups searching in
different sections still compete for the same wheelchair places.
"""
from collections import Counter
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import access_preferences as policy, allocation_rules as constraints


TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])\Z")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS elevator_plan(
            channel TEXT NOT NULL,
            performance TEXT NOT NULL,
            version INTEGER NOT NULL,
            starts TEXT NOT NULL,
            config TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(channel,performance,version),
            UNIQUE(channel,performance,starts)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS trip_hold(
            receipt TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            channel TEXT NOT NULL,
            performance TEXT NOT NULL,
            trip TEXT NOT NULL,
            day TEXT NOT NULL,
            until TEXT NOT NULL,
            wheelchairs INTEGER NOT NULL CHECK(wheelchairs >= 0),
            validated INTEGER NOT NULL DEFAULT 0 CHECK(validated IN (0,1)),
            released INTEGER NOT NULL DEFAULT 0 CHECK(released IN (0,1)),
            PRIMARY KEY(receipt,sequence),
            FOREIGN KEY(receipt) REFERENCES issuance(receipt)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS trip_hold_by_trip "
        "ON trip_hold(channel,performance,trip,released)"
    )


def time_of(value, name):
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise ValueError(f"{name} must be a 24-hour HH:MM value")
    return value


def minute_of(value):
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def snapshot(db, channel, performance, day):
    row = db.execute(
        "SELECT version,starts,config,digest FROM elevator_plan "
        "WHERE channel=? AND performance=? AND starts<=? ORDER BY starts DESC LIMIT 1",
        (channel, performance, day),
    ).fetchone()
    if row is None:
        return {"version": None, "starts": None, "config": None, "digest": None}
    return {"version": row["version"], "starts": row["starts"],
            "config": json.loads(row["config"]), "digest": row["digest"]}


def normalize_config(raw, performance):
    show_start = time_of(raw["show_start"], "show_start")
    penalty = constraints.integer(raw.get("transfer_penalty", 10), "transfer_penalty", 0, 120)

    listed_trips = raw["trips"]
    if not isinstance(listed_trips, list) or not 1 <= len(listed_trips) <= 50:
        raise ValueError("1-50 elevator trips are required")
    trips = {}
    for item in listed_trips:
        if not isinstance(item, dict):
            raise ValueError("each trip must be an object")
        trip = policy.version_of(item["trip"])
        if trip in trips:
            raise ValueError("trip identifiers must be unique")
        departs = time_of(item["departs"], "departs")
        arrives = time_of(item["arrives"], "arrives")
        if minute_of(departs) >= minute_of(arrives):
            raise ValueError("a trip must arrive after it departs")
        capacity = constraints.integer(item["wheelchairs"], "wheelchairs", 0, 30)
        trips[trip] = {"trip": trip, "departs": departs,
                       "arrives": arrives, "wheelchairs": capacity}

    listed_routes = raw["routes"]
    if not isinstance(listed_routes, list) or not 1 <= len(listed_routes) <= 50:
        raise ValueError("1-50 elevator routes are required")
    routes = []
    seen = set()
    for item in listed_routes:
        if not isinstance(item, dict):
            raise ValueError("each route must be an object")
        route = policy.version_of(item["route"])
        section = policy.channel_of({"channel": item["section"]})
        legs = item["legs"]
        if not isinstance(legs, list) or not 1 <= len(legs) <= 4:
            raise ValueError("1-4 trip legs are required per route")
        chosen = []
        for trip in legs:
            trip = policy.version_of(trip)
            if trip not in trips:
                raise ValueError("a route may only board trips in this plan")
            if trip in chosen:
                raise ValueError("a route cannot board the same trip twice")
            chosen.append(trip)
        transfer = constraints.integer(item.get("transfer_minutes", 0),
                                       "transfer_minutes", 0, 120)
        for first, second in zip(chosen, chosen[1:]):
            if minute_of(trips[second]["departs"]) < minute_of(trips[first]["arrives"]) + transfer:
                raise ValueError("a transfer cannot catch its next trip")
        if minute_of(trips[chosen[-1]]["arrives"]) > minute_of(show_start):
            raise ValueError("a route must arrive before the show starts")
        if (section, route) in seen:
            raise ValueError("route identifiers must be unique per section")
        seen.add((section, route))
        routes.append({"route": route, "section": section,
                        "legs": chosen, "transfer_minutes": transfer})
    return {"performance": performance, "show_start": show_start,
            "transfer_penalty": penalty, "trips": trips, "routes": routes}


def publish(db, data):
    channel = policy.channel_of(data)
    performance = policy.version_of(data["performance"])
    version = constraints.integer(data["version"], "version", 1, 2_147_483_647)
    starts = policy.day_of(data["starts"])
    config = normalize_config(data["config"], performance)
    digest = payload_hash(config)
    existing = db.execute(
        "SELECT starts,digest FROM elevator_plan "
        "WHERE channel=? AND performance=? AND version=?",
        (channel, performance, version),
    ).fetchone()
    if existing is not None:
        if (existing["starts"], existing["digest"]) != (starts, digest):
            raise ServiceError(409, "plan_immutable", "Existing elevator plan cannot be rewritten")
        return snapshot(db, channel, performance, starts)
    latest = db.execute(
        "SELECT version,starts FROM elevator_plan "
        "WHERE channel=? AND performance=? ORDER BY version DESC LIMIT 1",
        (channel, performance),
    ).fetchone()
    if latest and (version <= latest["version"] or starts <= latest["starts"]):
        raise ServiceError(409, "plan_out_of_order",
                           "Plan version and effective date must advance")
    db.execute("INSERT INTO elevator_plan VALUES(?,?,?,?,?,?)",
               (channel, performance, version, starts, encode(config), digest))
    return snapshot(db, channel, performance, starts)


def read(db, data):
    channel = policy.channel_of(data)
    performance = policy.version_of(data["performance"])
    day = policy.day_of(data["day"])
    plan = snapshot(db, channel, performance, day)
    if plan["config"] is None:
        raise ServiceError(404, "plan_unknown", "No elevator plan is effective on the requested date")
    usage = {}
    for trip, definition in plan["config"]["trips"].items():
        used = capacity_used(db, channel, performance, trip, day)
        usage[trip] = {"capacity": definition["wheelchairs"], "used": used,
                       "remaining": definition["wheelchairs"] - used}
    return {"channel": channel, "performance": performance, "day": day,
            "version": plan["version"], "starts": plan["starts"],
            "config": plan["config"], "digest": plan["digest"], "trip_usage": usage}


def history(db, data):
    channel = policy.channel_of(data)
    performance = policy.version_of(data["performance"])
    rows = db.execute(
        "SELECT version,starts,config,digest FROM elevator_plan "
        "WHERE channel=? AND performance=? ORDER BY version DESC LIMIT 50",
        (channel, performance),
    )
    return {"performance": performance, "plan_history": [
        {"version": row["version"], "starts": row["starts"],
         "config": json.loads(row["config"]), "digest": row["digest"]} for row in rows
    ]}


def capacity_used(db, channel, performance, trip, day, exclude_receipt=None):
    rows = db.execute(
        "SELECT receipt,wheelchairs FROM trip_hold "
        "WHERE channel=? AND performance=? AND trip=? AND released=0 AND until>?",
        (channel, performance, trip, day),
    )
    return sum(count for receipt, count in rows if receipt != exclude_receipt)


def evaluate_route(db, channel, performance, config, route, wheelchairs, day, receipt):
    trips = config["trips"]
    legs = []
    for number, trip in enumerate(route["legs"], 1):
        definition = trips[trip]
        if wheelchairs:
            waiting = definition["wheelchairs"] - capacity_used(
                db, channel, performance, trip, day, exclude_receipt=receipt,
            )
            if waiting < wheelchairs:
                return None, "route_capacity"
        legs.append({"sequence": number, "trip": trip,
                     "departs": definition["departs"], "arrives": definition["arrives"]})
    buffer = minute_of(config["show_start"]) - minute_of(trips[route["legs"][-1]]["arrives"])
    score = buffer - config["transfer_penalty"] * (len(legs) - 1)
    return {"route": route["route"], "section": route["section"], "legs": legs,
            "transfers": len(legs) - 1, "arrival_buffer": buffer,
            "score": round(score, 6)}, None


def recommend(db, channel, performance, section, wheelchairs, day,
              receipt=None, reserved=None):
    """Pick the best published route that can seat this group before the show.

    Returns ``configured=False`` when no plan governs the performance, which
    keeps older bookings working unchanged.  A configured plan with no usable
    route returns ``route=None`` and a reason the caller can report.
    """
    plan = snapshot(db, channel, performance, day)
    if plan["config"] is None:
        return {"configured": False, "route": None, "reason": None,
                "plan_version": None}
    config = plan["config"]
    common = {"configured": True, "plan_version": plan["version"]}
    if wheelchairs == 0:
        return common | {"route": None, "reason": None}
    routes = [route for route in config["routes"] if route["section"] == section]
    if reserved is not None:
        routes = [route for route in routes if route["route"] == reserved]
        if not routes:
            return common | {"route": None, "reason": "route_changed"}
    if not routes:
        return common | {"route": None, "reason": "no_route"}
    options = []
    reasons = Counter()
    for route in routes:
        option, reason = evaluate_route(db, channel, performance, config, route,
                                        wheelchairs, day, receipt)
        if option is None:
            reasons[reason] += 1
        else:
            options.append(option)
    if not options:
        reason = "route_capacity" if set(reasons) == {"route_capacity"} else next(iter(reasons))
        return common | {"route": None, "reason": reason}
    options.sort(key=lambda option: (-option["score"], option["route"]))
    return common | {"route": options[0], "reason": None,
                     "alternatives": [option["route"] for option in options[1:]]}


def reserve(db, receipt, channel, performance, plan_version, route, wheelchairs, day, until):
    """Consume wheelchair places on every leg or reject the entire booking."""
    if route is None or wheelchairs == 0:
        return
    plan = snapshot(db, channel, performance, day)
    if plan["config"] is None or plan["version"] != plan_version:
        raise ServiceError(409, "candidate_stale", "Elevator plan changed since search")
    config = plan["config"]
    trips = config["trips"]
    for leg in route["legs"]:
        trip = leg["trip"]
        definition = trips.get(trip)
        if definition is None:
            raise ServiceError(409, "candidate_stale", "Elevator trip is no longer in the plan")
        waiting = definition["wheelchairs"] - capacity_used(db, channel, performance, trip, day)
        if waiting < wheelchairs:
            raise ServiceError(409, "route_capacity",
                               f"Trip {trip} has only {max(waiting, 0)} wheelchair places left")
    for leg in route["legs"]:
        db.execute(
            "INSERT INTO trip_hold(receipt,sequence,channel,performance,trip,day,until,wheelchairs) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (receipt, leg["sequence"], channel, performance, leg["trip"],
             day, until, wheelchairs),
        )
