#!/usr/bin/env python3
"""
interrail_export.py - Export all Eurail/Interrail Rail Planner trips via the app's GraphQL API.

Auth (one of):
  INTERRAIL_ID_TOKEN=<idToken cookie value>        # valid ~1h
  INTERRAIL_REFRESH_TOKEN=<refreshToken cookie>    # exchanged for a fresh idToken

Cookies are named CognitoIdentityServiceProvider.<client>.<user>.idToken / .refreshToken
on interrail.com after logging in.

Usage:
  python scripts/interrail_export.py --out /some/dir
"""

import argparse
import json
import os
import sys
from pathlib import Path

import requests

GRAPHQL_URL = "https://4vfk7ifzynbpxiscgo3srmlp7u.appsync-api.eu-central-1.amazonaws.com/graphql"
COGNITO_URL = "https://cognito-idp.eu-central-1.amazonaws.com/"
WEB_CLIENT_ID = "4e4ei2hckcctshgcrmfm9gfb5v"
PAGE_SIZE = 50

TRIPS_QUERY = """
query($limit: Int, $nextFrom: String) {
  getTrips(limit: $limit, nextFrom: $nextFrom) {
    nextFrom
    trips { id name createDateTime modificationDateTime }
  }
}"""

TRAVELS_QUERY = """
query($tripId: ID!, $limit: Int, $nextFrom: String) {
  getTripTravels(tripId: $tripId, limit: $limit, nextFrom: $nextFrom) {
    nextFrom
    travels {
      id from to date type infoJson optionsJson createDateTime modificationDateTime
      legs { id sortOrder checkedIn infoJson }
    }
  }
}"""


def get_id_token():
    if tok := os.environ.get("INTERRAIL_ID_TOKEN"):
        return tok
    refresh = os.environ.get("INTERRAIL_REFRESH_TOKEN")
    if not refresh:
        sys.exit("Set INTERRAIL_ID_TOKEN or INTERRAIL_REFRESH_TOKEN")
    r = requests.post(
        COGNITO_URL,
        headers={
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
        },
        json={
            "AuthFlow": "REFRESH_TOKEN_AUTH",
            "ClientId": WEB_CLIENT_ID,
            "AuthParameters": {"REFRESH_TOKEN": refresh},
        },
        timeout=30,
    )
    if not r.ok:
        sys.exit(f"Token refresh failed: {r.status_code} {r.text[:300]}")
    return r.json()["AuthenticationResult"]["IdToken"]


def gql(session, query, variables):
    r = session.post(GRAPHQL_URL, json={"query": query, "variables": variables}, timeout=120)
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        msg = body["errors"][0].get("message", "")[:300]
        raise RuntimeError(f"GraphQL error: {msg}")
    return body["data"]


def paginate(session, query, field, items_key, variables):
    next_from = None
    while True:
        data = gql(session, query, {**variables, "limit": PAGE_SIZE, "nextFrom": next_from})[field]
        yield from data[items_key] or []
        next_from = data.get("nextFrom")
        if not next_from:
            break


def decode(s):
    return json.loads(s) if isinstance(s, str) and s else s


def leg_features(trip, travel, leg):
    info = leg["infoJson"] or {}
    stations = info.get("trainStopStations") or []
    coords = [
        [s["coordinates"]["longitude"], s["coordinates"]["latitude"]]
        for s in stations
        if s.get("coordinates")
    ]
    props = {
        "trip": trip["name"],
        "tripId": trip["id"],
        "travelId": travel["id"],
        "date": (travel.get("date") or "")[:10],
        "travelFrom": travel.get("from"),
        "travelTo": travel.get("to"),
        "sortOrder": leg.get("sortOrder"),
        "from": stations[0]["name"] if stations else None,
        "to": stations[-1]["name"] if stations else None,
        "trainName": info.get("trainName"),
        "operator": info.get("operator"),
        "startTime": info.get("startTime"),
        "endTime": info.get("endTime"),
        "duration": info.get("duration"),
    }
    feats = []
    if len(coords) >= 2:
        feats.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": props})
    for s in stations:
        if s.get("coordinates"):
            feats.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [s["coordinates"]["longitude"], s["coordinates"]["latitude"]]},
                "properties": {"kind": "station", "name": s.get("name"), "country": s.get("country"),
                               "stationId": s.get("stationId"), "travelId": travel["id"]},
            })
    return feats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("interrail_export"), help="output directory")
    args = ap.parse_args()

    session = requests.Session()
    session.headers.update({"Authorization": get_id_token(), "Content-Type": "application/json"})

    trips = list(paginate(session, TRIPS_QUERY, "getTrips", "trips", {}))
    features = []
    for trip in trips:
        travels = list(paginate(session, TRAVELS_QUERY, "getTripTravels", "travels", {"tripId": trip["id"]}))
        for t in travels:
            t["infoJson"] = decode(t["infoJson"])
            t["optionsJson"] = decode(t["optionsJson"])
            t["legs"] = sorted(t["legs"] or [], key=lambda l: l.get("sortOrder") or 0)
            for leg in t["legs"]:
                leg["infoJson"] = decode(leg["infoJson"])
                features.extend(leg_features(trip, t, leg))
        trip["travels"] = sorted(travels, key=lambda t: t.get("date") or "")
        print(f"{trip['createDateTime'][:10]}  {trip['name']:<20} {len(travels):>4} travels  {trip['id']}")

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "interrail_trips.json").write_text(json.dumps(trips, indent=1, ensure_ascii=False))
    (args.out / "interrail_trips.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False)
    )
    print(f"Wrote {len(trips)} trips, {len(features)} features to {args.out}")


if __name__ == "__main__":
    main()
