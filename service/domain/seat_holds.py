"""Issue, revoke and reconcile online search results within a transaction."""
import json
import secrets

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import (seat_blocks as collection, access_preferences as policy,
               seat_recall as recall, elevator_routes as elevators)


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS issuance(
            receipt TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            client TEXT NOT NULL,
            client_ref TEXT NOT NULL,
            day TEXT NOT NULL,
            query TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            result TEXT NOT NULL,
            token TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
            UNIQUE(channel,client,client_ref)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS issuance_by_source ON issuance(channel,key,cancelled)"
    )


def lookup(db, channel, receipt):
    row = db.execute("SELECT * FROM issuance WHERE receipt=? AND channel=?",
                     (receipt, channel)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No receipt for this channel")
    return row


def render(row, status=None):
    return {"receipt": row["receipt"], "key": row["key"], "client": row["client"],
            "client_ref": row["client_ref"], "issued_on": row["day"],
            "status": status or ("cancelled" if row["cancelled"] else "issued"),
            "result": json.loads(row["result"])}


def recheck(db, row, day):
    if row["cancelled"]:
        return "cancelled"
    if day < row["day"]:
        raise ValueError("day cannot precede issue date")
    if not downstream_current(row, day):
        return "expired"
    query = json.loads(row["query"]) | {"day": day}
    reservation = json.loads(row["result"])["reservation"] | {"receipt": row["receipt"]}
    try:
        current = recall.explain(db, query, reservation)["result"]
    except ServiceError as error:
        if error.code != "policy_inactive":
            raise
        current = None
    except ValueError:
        # A retired facet or synonym can make a previously valid query inadmissible.
        current = None
    previous = json.loads(row["result"])["versions"]
    comparison = [key for key in previous if key != "elevator_plan"]
    if current is None or any(current[key] != previous[key] for key in comparison):
        return "stale"
    if current.get("elevator_plan") != previous.get("elevator_plan"):
        return "stale"
    routed = json.loads(row["result"])["reservation"].get("route")
    if routed is not None:
        live = current.get("elevator")
        if live is None or live["route"] != routed["route"] or live["legs"] != routed["legs"]:
            return "stale"
    return "issued" if downstream_current(row, day) else "expired"


def issue(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    client = policy.version_of(data["client"])
    client_ref = policy.version_of(data["client_ref"])
    query = {"channel": channel, "day": policy.day_of(data["day"]), "key": key,
             "criteria": data["criteria"]}
    token = data.get("token")
    if token is not None and (not isinstance(token, str) or len(token) != 64):
        raise ValueError("token must be the search evidence digest")
    options = issue_options(data)
    digest = payload_hash({"query": query, "token": token, "options": options})
    row = db.execute("SELECT * FROM issuance WHERE channel=? AND client=? AND client_ref=?",
                     (channel, client, client_ref)).fetchone()
    if row is not None:
        if row["input_digest"] != digest:
            raise ServiceError(409, "reference_conflict", "Client reference already describes another request")
        status = recheck(db, row, query["day"])
        if status != "issued":
            raise ServiceError(409, "receipt_" + status, "Start a new downstream request")
        return render(row, status)
    report = recall.explain(db, query)
    candidate = report["result"]
    if candidate is None:
        if report["reason"] == "route_capacity":
            raise ServiceError(409, "route_capacity", "The recommended trip has no places left")
        raise ServiceError(409, "candidate_stale", "Candidate no longer matches active versions and controls")
    if token is not None and candidate["token"] != token:
        raise ServiceError(409, "candidate_stale", "Candidate no longer matches active versions and controls")
    result = deliver(db, query, candidate, options)
    version_keys = ("revision", "policy_version", "activation", "control_version")
    result["versions"] = {key: candidate[key] for key in version_keys}
    result["versions"]["elevator_plan"] = candidate.get("elevator_plan")
    receipt = secrets.token_hex(16)
    db.execute(
        "INSERT INTO issuance(receipt,channel,key,client,client_ref,day,query,input_digest,result,token) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (receipt, channel, key, client, client_ref, query["day"], encode(query),
         digest, encode(result), candidate["token"]),
    )
    elevators.reserve(db, receipt, channel, candidate["proof"]["performance"],
                      candidate.get("elevator_plan"), candidate.get("elevator"),
                      candidate["proof"]["facility_counts"].get("wheelchair", 0),
                      query["day"], result["reservation"]["until"])
    return render(lookup(db, channel, receipt))


def status(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    row = lookup(db, channel, policy.version_of(data["receipt"]))
    return render(row, recheck(db, row, day))


def cancel(db, data):
    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    row = lookup(db, channel, receipt)
    if not row["cancelled"]:
        db.execute("UPDATE issuance SET cancelled=1 WHERE receipt=?", (receipt,))
    release_unvalidated(db, receipt)
    return render(lookup(db, channel, receipt))


def validate(db, data):
    """Mark one boarded leg, or every remaining leg when no leg is named.

    A validated leg keeps its wheelchair places after a later release, even
    when the party leaves the rest of the journey unused.
    """
    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    row = lookup(db, channel, receipt)
    legs = timed_legs(db, channel, receipt)
    if not legs:
        raise ServiceError(409, "no_elevator_hold", "This receipt holds no elevator trips")
    if data.get("day") is not None and policy.day_of(data["day"]) != row["day"]:
        raise ValueError("day must match the issue date")
    named = data.get("leg")
    if named is not None:
        trip = policy.version_of(named)
        targets = [leg for leg in legs if leg["trip"] == trip and not leg["released"]]
        if not targets:
            raise ServiceError(404, "leg_unknown", "No active leg matches this trip")
    else:
        targets = [leg for leg in legs if not leg["released"] and not leg["validated"]]
    validated = []
    for leg in targets:
        if not leg["validated"]:
            db.execute("UPDATE trip_hold SET validated=1 WHERE receipt=? AND sequence=?",
                       (receipt, leg["sequence"]))
        validated.append(leg["trip"])
    return {"receipt": receipt, "validated": validated,
            "status": recheck(db, row, row["day"])}


def release_unvalidated(db, receipt):
    db.execute(
        "UPDATE trip_hold SET released=1 WHERE receipt=? AND validated=0 AND released=0",
        (receipt,),
    )


def history(db, data):
    channel = policy.channel_of(data)
    client = policy.version_of(data["client"])
    day = policy.day_of(data["day"])
    rows = db.execute(
        "SELECT * FROM issuance WHERE channel=? AND client=? AND day<=? ORDER BY rowid DESC LIMIT 100",
        (channel, client, day),
    ).fetchall()
    receipts = [render(row, recheck(db, row, day)) for row in rows]
    return {"channel": channel, "client": client, "receipts": receipts}





from datetime import date, timedelta

from . import allocation_rules as constraints


def issue_options(data):
    return {"hold_days": constraints.integer(data.get("hold_days", 2), "hold_days", 1, 5)}


def deliver(db, query, candidate, options):
    proof = candidate["proof"]
    rule = constraints.snapshot(db, query["channel"], query["key"], query["day"])
    day = date.fromisoformat(query["day"])
    show = date.fromisoformat(rule["config"]["show_date"])
    days = min(options["hold_days"], (show - day).days + 1,
               (date.max - day).days)
    if days < 1:
        raise ValueError("No hold time remains this calendar day")
    until = (day + timedelta(days=days)).isoformat()
    reservation = {"seats": proof["seats"], "until": until,
                   "section": proof["section"], "performance": proof["performance"]}
    route = candidate.get("elevator")
    if route is not None:
        reservation["route"] = {"route": route["route"], "legs": route["legs"],
                                "arrival_buffer": route["arrival_buffer"],
                                "transfers": route["transfers"]}
        reservation["elevator_plan"] = candidate.get("elevator_plan")
    return {"reservation": reservation}


def timed_legs(db, channel, receipt):
    """Return the held elevator legs for this receipt in boarding order."""
    rows = db.execute(
        "SELECT sequence,trip,day,until,validated,released FROM trip_hold "
        "WHERE receipt=? AND channel=? ORDER BY sequence",
        (receipt, channel),
    ).fetchall()
    return [dict(row) for row in rows]


def downstream_current(row, day):
    return day < json.loads(row["result"])["reservation"]["until"]
