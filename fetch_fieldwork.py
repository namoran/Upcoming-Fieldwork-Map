#!/usr/bin/env python3
"""Fetch recent FDEP field work notifications and write docs/data/fieldwork.json.

FDEP migrated its Electronic Document Management System (EDMS) from OCULUS /
DepNexus to a Laserfiche Cloud Public Portal (repo r-dbdcc2bc) in December 2026.
Because the portal's search endpoint is session-cookie-backed and does not send
CORS headers, this script runs on a schedule in GitHub Actions and commits the
result, which the static map then reads.

A note on dates: a field work notification's "document date" is the day the
notice was filed with FDEP, and notices are filed on or just before the work
happens. Asking for a window that starts today always returns nothing, so the
default here is a rolling look-back window. The map therefore shows notices
filed recently — i.e. the fieldwork that is about to happen.

Usage:
    python3 fetch_fieldwork.py                    # last 14 days .. today
    python3 fetch_fieldwork.py --days-back 30
    python3 fetch_fieldwork.py --from 2026-01-01 --to 2026-02-01
"""
import argparse
import datetime as dt
import json
import pathlib
import sys
import time

import requests

PORTAL_ORIGIN = "https://portal.laserfiche.com"
PORTAL_BASE = PORTAL_ORIGIN + "/Portal"
PORTAL_REPO = "r-dbdcc2bc"
PORTAL_SEARCH_PAGE = "%s/Search.aspx?repo=%s" % (PORTAL_BASE, PORTAL_REPO)
PORTAL_SEARCH_API = "%s/SearchService.aspx/GetSearchListing" % PORTAL_BASE
PORTAL_DOC_URL = "%s/DocView.aspx?id=%%s&repo=%s" % (PORTAL_BASE, PORTAL_REPO)

DWM_LAYER = "https://ca.dep.state.fl.us/arcgis/rest/services/OpenData/DWM_STCM/MapServer/1/query"
ERIC_LAYER = "https://ca.dep.state.fl.us/arcgis/rest/services/OpenData/CLEANUP_SP/MapServer/8/query"

# Official U.S. EPA UST Finder FeatureServer on ArcGIS Online (38k+ FL STCM
# facilities + 35k+ releases, keyed by "FL" + STCM FACILITY_ID). Used as a
# fallback whenever FDEP's self-hosted ArcGIS server is unavailable.
EPA_UST_FAC_LAYER = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/UST_Finder_Feature_Layer_2/FeatureServer/0/query"
EPA_UST_REL_LAYER = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/UST_Finder_Feature_Layer_2/FeatureServer/1/query"
EPA_BATCH = 50

USER_AGENT = "fieldwork-map/1.1 (+https://github.com/namoran/Upcoming-Fieldwork-Map)"
PAGE_SIZE = 100      # documents per Laserfiche GetSearchListing page
BATCH = 100          # facility IDs per ArcGIS request
PAUSE = 0.5          # seconds between paged/batched requests, to stay polite
ARCGIS_RETRIES = 2   # retries for transient ArcGIS HTTP 5xx/network errors
ARCGIS_BACKOFF = 2.0 # base delay (seconds) between ArcGIS retry attempts


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="date_from", help="YYYY-MM-DD (default: today - days-back)")
    ap.add_argument("--to", dest="date_to", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--days-back", type=int, default=14,
                    help="how many days of filings to look back (default 14)")
    ap.add_argument("--out", default="docs/data/fieldwork.json")
    return ap.parse_args()


def _parse_listing_results(results):
    """Normalize Laserfiche GetSearchListing result items into flat row dicts."""
    rows = []
    for item in results:
        meta = {}
        for field in item.get("metadata") or []:
            name = field.get("name")
            values = field.get("values") or []
            if name and values:
                meta[name] = str(values[0]).strip()

        entry_id = item.get("entryId")
        subject = meta.get("Document Subject") or (item.get("name") or "").strip()
        rows.append({
            "entry_id": entry_id,
            "facility_id": meta.get("Facility Site ID", ""),
            "county": meta.get("County", "").upper(),
            "document_date": meta.get("Document Date", ""),
            "subject": subject,
            "link": PORTAL_DOC_URL % entry_id if entry_id else "",
        })
    return rows


def search(session, date_from, date_to):
    """Query FDEP's Laserfiche Public Portal for Field Work Notifications."""
    # Establish PublicPortalSession and Cloudflare cookies before calling the API.
    init = session.get(PORTAL_SEARCH_PAGE, timeout=60)
    init.raise_for_status()

    search_syn = (
        '{[]:[Document Type]="FIELD WORK NOTIFICATION"} & '
        '{[]:[Document Date]>="%s", <="%s"}'
        % (date_from.strftime("%m/%d/%Y"), date_to.strftime("%m/%d/%Y"))
    )
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": PORTAL_ORIGIN,
        "Referer": PORTAL_SEARCH_PAGE,
    }

    rows = []
    seen_entries = set()
    search_uuid = None
    hit_count = None
    start_idx = 0

    while True:
        payload = {
            "repoName": PORTAL_REPO,
            "searchSyn": search_syn,
            "searchUuid": search_uuid,
            "sortColumn": "",
            "sortOrder": 2,
            "startIdx": start_idx,
            "endIdx": start_idx + PAGE_SIZE if hit_count is None else min(start_idx + PAGE_SIZE, hit_count),
            "getNewListing": search_uuid is None,
            "displayInGridView": False,
        }
        resp = session.post(PORTAL_SEARCH_API, json=payload, headers=headers, timeout=120)
        resp.raise_for_status()

        try:
            body = resp.json()
        except ValueError:
            raise SystemExit(
                "Laserfiche returned non-JSON response (%s, %d bytes).\n"
                "Check search() in fetch_fieldwork.py."
                % (resp.headers.get("content-type"), len(resp.text))
            )

        data = body.get("data") or {}
        if data.get("failed"):
            raise SystemExit("Laserfiche search failed: %s" % (data.get("errMsg") or "unknown error"))

        if hit_count is None:
            hit_count = int(data.get("hitCount") or 0)
            search_uuid = data.get("searchUUID")
            if hit_count == 0:
                return []

        batch = data.get("results") or []
        if not batch:
            break

        for row in _parse_listing_results(batch):
            eid = row["entry_id"]
            if eid is not None:
                if eid in seen_entries:
                    continue
                seen_entries.add(eid)
            rows.append(row)

        start_idx += len(batch)
        if start_idx >= hit_count:
            break
        time.sleep(PAUSE)

    return rows


def iso_date(value):
    """FDEP writes dates as MM-DD-YYYY (or MM/DD/YYYY in some portal fields)."""
    raw = (value or "").strip()
    for fmt in ("%m-%d-%Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return raw


def collect_documents(rows):
    """Group documents per facility, dropping repeated attachment noise.

    FDEP attaches the same notice several times (one file per attachment), so
    the same subject+date shows up repeatedly. Collapse those into one entry and
    keep the first link.
    """
    facilities = {}
    for row in rows:
        fid = (row.get("facility_id") or "").strip()
        if not fid:
            continue
        fac = facilities.setdefault(fid, {
            "id": fid,
            "name": "",
            "address": "",
            "city": "",
            "county": (row.get("county") or "").strip().upper(),
            "documents": [],
        })
        if not fac["county"] and row.get("county"):
            fac["county"] = row["county"].strip().upper()

        doc = {
            "date": iso_date(row.get("document_date", "")),
            "subject": (row.get("subject") or "").strip(),
            "link": (row.get("link") or "").strip(),
        }
        seen = {(d["date"], d["subject"]): d for d in fac["documents"]}
        existing = seen.get((doc["date"], doc["subject"]))
        if existing is None:
            fac["documents"].append(doc)
        elif not existing["link"]:
            existing["link"] = doc["link"]
    for fac in facilities.values():
        fac["documents"].sort(key=lambda d: (d["date"], d["subject"]), reverse=True)
    return facilities


def load_cached_facilities(out_path):
    """Load valid cached facility metadata/coordinates from an existing output JSON."""
    p = pathlib.Path(out_path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    cached = {}
    for fac in data.get("facilities") or []:
        fid = str(fac.get("id") or "").strip()
        lat, lon = fac.get("lat"), fac.get("lon")
        if fid and isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            cached[fid] = {
                "name": str(fac.get("name") or "").strip(),
                "address": str(fac.get("address") or "").strip(),
                "city": str(fac.get("city") or "").strip(),
                "county": str(fac.get("county") or "").strip().upper(),
                "lat": lat,
                "lon": lon,
            }
    return cached


def look_up_facilities(session, ids):
    """Batch geocode facility IDs and fetch name/address/city/county from ArcGIS.

    Laserfiche document metadata no longer includes facility name, street address,
    or city, so we enrich each facility from the same ArcGIS layers already used
    for coordinates (STCM for numeric IDs, ERIC for ERIC-* IDs).

    If FDEP's ArcGIS server returns transient HTTP 5xx or network errors, retry
    briefly and return whatever was resolved so callers can fall back to cached
    coordinates instead of failing the entire workflow.
    """
    numeric = [i for i in ids if i.isdigit()]
    eric = [i for i in ids if not i.isdigit()]
    found = {}
    arcgis_down = {}

    def clean(value):
        return str(value).strip() if value is not None else ""

    def query(url, where, key, out_fields, map_attrs, label):
        if arcgis_down.get(url):
            return False
        last_err = None
        for attempt in range(ARCGIS_RETRIES + 1):
            try:
                resp = session.get(url, params={
                    "where": where,
                    "outFields": out_fields,
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                }, timeout=90)
                if resp.status_code >= 500:
                    last_err = "HTTP %d" % resp.status_code
                else:
                    resp.raise_for_status()
                    body = resp.json()
                    if "error" in body:
                        raise SystemExit("ArcGIS error: %s" % body["error"])
                    for feature in body.get("features", []):
                        geom = feature.get("geometry") or {}
                        attrs = feature.get("attributes") or {}
                        if "x" in geom and "y" in geom and attrs.get(key) is not None:
                            info = map_attrs(attrs)
                            info["lat"] = round(geom["y"], 6)
                            info["lon"] = round(geom["x"], 6)
                            found[str(attrs[key])] = info
                    time.sleep(PAUSE)
                    return True
            except requests.RequestException as exc:
                last_err = str(exc)
            except ValueError as exc:
                last_err = "non-JSON response (%s)" % exc

            if attempt < ARCGIS_RETRIES:
                time.sleep(ARCGIS_BACKOFF * (attempt + 1))

        arcgis_down[url] = True
        print(
            "  warning: ArcGIS %s unavailable after %d attempts (%s); skipping remaining batches"
            % (label, ARCGIS_RETRIES + 1, last_err),
            file=sys.stderr,
        )
        return False

    for start in range(0, len(numeric), BATCH):
        chunk = numeric[start:start + BATCH]
        ok = query(
            DWM_LAYER,
            "FACILITY_ID IN (%s)" % ",".join(chunk),
            "FACILITY_ID",
            "FACILITY_ID,FACILITY_NAME,ADDRESS1,CITY,COUNTY",
            lambda a: {
                "name": clean(a.get("FACILITY_NAME")),
                "address": clean(a.get("ADDRESS1")),
                "city": clean(a.get("CITY")),
                "county": clean(a.get("COUNTY")).upper(),
            },
            "STCM",
        )
        if not ok:
            break
        print("  geocoded %d/%d" % (min(start + BATCH, len(numeric)), len(numeric)))

    for start in range(0, len(eric), BATCH):
        chunk = eric[start:start + BATCH]
        quoted = ",".join("'%s'" % i.replace("'", "''") for i in chunk)
        ok = query(
            ERIC_LAYER,
            "ERIC_ID IN (%s)" % quoted,
            "ERIC_ID",
            "ERIC_ID,SITE_NAME,SOURCE_FACILITY_NAME,ADDRESS,CITY,COUNTY_NAME",
            lambda a: {
                "name": clean(a.get("SITE_NAME")) or clean(a.get("SOURCE_FACILITY_NAME")),
                "address": clean(a.get("ADDRESS")),
                "city": clean(a.get("CITY")),
                "county": clean(a.get("COUNTY_NAME")).upper(),
            },
            "ERIC",
        )
        if not ok:
            break
        print("  geocoded %d/%d (ERIC)" % (min(start + BATCH, len(eric)), len(eric)))

    return found


def look_up_epa_ust_finder(session, ids):
    """Fallback lookup for numeric STCM facility IDs via EPA UST Finder.

    EPA keys Florida records as "FL" + numeric STCM FACILITY_ID. Layer 0 holds
    Facilities (38k+ FL records) and Layer 1 holds Releases (35k+ FL records).
    """
    remaining = [i for i in ids if i.isdigit()]
    found = {}

    def clean(value):
        return str(value).strip() if value is not None else ""

    def query_layer(url, target_ids, label):
        for start in range(0, len(target_ids), EPA_BATCH):
            chunk = target_ids[start:start + EPA_BATCH]
            quoted = ",".join("'FL%s'" % i for i in chunk)
            try:
                resp = session.get(url, params={
                    "where": "Facility_ID IN (%s)" % quoted,
                    "outFields": "Facility_ID,Name,Address,City,County,Latitude,Longitude",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                }, timeout=60)
                if resp.status_code >= 500:
                    print("  warning: EPA UST Finder %s returned HTTP %d" % (label, resp.status_code), file=sys.stderr)
                    return
                resp.raise_for_status()
                body = resp.json()
                if "error" in body:
                    print("  warning: EPA UST Finder %s error: %s" % (label, body["error"]), file=sys.stderr)
                    return
                for feature in body.get("features", []):
                    attrs = feature.get("attributes") or {}
                    geom = feature.get("geometry") or {}
                    raw_id = clean(attrs.get("Facility_ID"))
                    fid = raw_id[2:] if raw_id.startswith("FL") else raw_id
                    lat = geom.get("y") if isinstance(geom.get("y"), (int, float)) else attrs.get("Latitude")
                    lon = geom.get("x") if isinstance(geom.get("x"), (int, float)) else attrs.get("Longitude")
                    if fid and fid not in found and isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                        found[fid] = {
                            "name": clean(attrs.get("Name")),
                            "address": clean(attrs.get("Address")),
                            "city": clean(attrs.get("City")),
                            "county": clean(attrs.get("County")).upper(),
                            "lat": round(lat, 6),
                            "lon": round(lon, 6),
                        }
            except (requests.RequestException, ValueError) as exc:
                print("  warning: EPA UST Finder %s unavailable (%s)" % (label, exc), file=sys.stderr)
                return
            time.sleep(PAUSE)

    if remaining:
        query_layer(EPA_UST_FAC_LAYER, remaining, "Facilities")
        still_missing = [i for i in remaining if i not in found]
        if still_missing:
            query_layer(EPA_UST_REL_LAYER, still_missing, "Releases")

    return found


def main():
    args = parse_args()
    today = dt.date.today()
    date_to = dt.date.fromisoformat(args.date_to) if args.date_to else today
    date_from = (dt.date.fromisoformat(args.date_from) if args.date_from
                 else date_to - dt.timedelta(days=args.days_back))

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    print("searching %s .. %s" % (date_from, date_to))
    rows = search(session, date_from, date_to)
    print("  %d documents" % len(rows))

    facilities = collect_documents(rows)
    print("  %d facilities" % len(facilities))

    cached_by_id = load_cached_facilities(args.out)
    info_by_id = look_up_facilities(session, list(facilities)) if facilities else {}
    unresolved = [fid for fid in facilities if fid not in info_by_id]
    epa_by_id = look_up_epa_ust_finder(session, unresolved) if unresolved else {}
    placed, missing = [], []
    from_arcgis, from_epa, from_cache = 0, 0, 0
    for fac in facilities.values():
        info = info_by_id.get(fac["id"])
        if info:
            from_arcgis += 1
        else:
            info = epa_by_id.get(fac["id"])
            if info:
                from_epa += 1
            else:
                info = cached_by_id.get(fac["id"])
                if info:
                    from_cache += 1
        if info:
            fac["name"] = info["name"] or fac["name"]
            fac["address"] = info["address"] or fac["address"]
            fac["city"] = info["city"] or fac["city"]
            fac["county"] = info["county"] or fac["county"]
            fac["lat"] = info["lat"]
            fac["lon"] = info["lon"]
            placed.append(fac)
        else:
            missing.append(fac)

    if from_epa or from_cache:
        print("  resolved via FDEP ArcGIS: %d, EPA UST Finder: %d, cache: %d"
              % (from_arcgis, from_epa, from_cache))

    if facilities and not placed:
        raise SystemExit(
            "Unable to place any of %d facilities (ArcGIS unavailable and no cached matches); "
            "leaving %s unchanged." % (len(facilities), args.out)
        )

    placed.sort(key=lambda f: (f["county"], f["name"]))
    by_county = {}
    for fac in placed:
        by_county[fac["county"]] = by_county.get(fac["county"], 0) + 1

    payload = {
        "generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "window": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "facility_count": len(placed),
        "document_count": sum(len(f["documents"]) for f in placed),
        "missing_coordinates": len(missing),
        "by_county": dict(sorted(by_county.items(), key=lambda kv: -kv[1])),
        "facilities": placed,
    }

    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1) + "\n")
    print("wrote %s: %d facilities, %d documents, %d without coordinates"
          % (out, len(placed), payload["document_count"], len(missing)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
