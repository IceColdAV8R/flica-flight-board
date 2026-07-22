#!/usr/bin/env python3
"""
Build flight-board.html from pairings-all-bases-last3days.json.

Rules:
  - Real flight numbers only (not SIM/RSV/FAKE/…)
  - Latest pairing modification only (root id + start date)
  - OA AA/DL/UA = OAL deadhead (not company aircraft)
  - Other OA values = company aircraft id
  - Aircraft / crew itinerary pickers in the board UI
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Prefer new ALL-bases scrape; fall back to legacy multi-slice file.
SRC_CANDIDATES = [
    ROOT / "pairings-all-bases.json",
    ROOT / "pairings-all-bases-last3days.json",
]
OUT = ROOT / "flight-board.html"
AIRPORTS_DB = ROOT / "airports_iata.json"

MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
PAIRING_RE = re.compile(r"^([A-Z])([A-Z0-9]{4})([A-Z])?$", re.I)
REAL_FLIGHT_RE = re.compile(r"^\d{3,4}[A-Z]?$", re.I)
JUNK_FLIGHTS = {
    "SIM", "RSV", "FAKE", "LYFT", "VAN", "DLY", "TRN", "DUT", "DUTY",
    "GRS", "DRM", "PTT", "TAXI", "REST", "OFC", "GND", "DH", "DHD",
    "HOTEL", "BRF", "BRIEF", "TRAIN", "CQ", "PC", "LOFT",
}
OAL_CARRIERS = {"AA", "DL", "UA"}


def parse_pairing_id(pid: str) -> tuple[str, str, int]:
    m = PAIRING_RE.fullmatch((pid or "").strip().upper())
    if not m:
        p = (pid or "").strip().upper()
        return p, p, 0
    base_l, core, mod = m.group(1), m.group(2), m.group(3)
    root = f"{base_l}{core}"
    full = f"{root}{mod}" if mod else root
    rank = 0 if not mod else (ord(mod) - ord("A") + 1)
    return root, full, rank


def is_real_flight(flight: str) -> bool:
    f = (flight or "").strip().upper()
    if not f or f in JUNK_FLIGHTS:
        return False
    return bool(REAL_FLIGHT_RE.fullmatch(f))


def classify_aircraft(oa: str) -> tuple[str, str]:
    """Return (aircraft_id, kind) where kind is company | oal_dh | unknown."""
    raw = (oa or "").strip()
    if not raw:
        return "", "unknown"
    up = raw.upper()
    if up in OAL_CARRIERS:
        return up, "oal_dh"
    return raw, "company"


def fmt_time(raw: str) -> str:
    s = re.sub(r"\D", "", (raw or "").strip())
    if len(s) == 3:
        s = "0" + s
    if len(s) == 4 and s.isdigit():
        return f"{s[:2]}:{s[2:]}"
    return (raw or "").strip() or "—"


def parse_report_date(report: str, fallback_iso: str) -> tuple[int, int, int]:
    y, m, d = map(int, fallback_iso.split("-"))
    mobj = re.fullmatch(r"(\d{1,2})([A-Z]{3})", (report or "").upper().strip())
    if mobj:
        d = int(mobj.group(1))
        m = MONTHS.get(mobj.group(2), m)
    return y, m, d


def leg_calendar_date(leg: dict, pairing: dict, slice_iso: str) -> str:
    y, m, _ = parse_report_date(pairing.get("report_date", ""), slice_iso)
    day_s = (leg.get("day") or "").strip()
    if day_s.isdigit():
        d = int(day_s)
        try:
            return datetime(y, m, d).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return slice_iso


def _month_num(mon: str) -> int:
    return MONTHS.get(mon.upper()[:3], 1)


def report_date_to_iso(report: str, year_hint: int) -> str:
    """19JUL → YYYY-MM-DD using year_hint (adjust if needed for Jan wrap)."""
    m = re.fullmatch(r"(\d{1,2})([A-Z]{3})", (report or "").upper().strip())
    if not m:
        return date.today().isoformat()
    d, mon = int(m.group(1)), _month_num(m.group(2))
    y = year_hint
    try:
        return datetime(y, mon, d).strftime("%Y-%m-%d")
    except ValueError:
        return f"{y:04d}-{mon:02d}-01"


def iter_source_pairings(data: dict):
    """
    Yield (pairing_dict, base, equip, position, label, slice_iso) from either:
      - new flat format: data['pairings']
      - legacy slices: data['slices'][*]['pairings']
    """
    year_hint = date.today().year
    # Prefer year from start_date if present
    if data.get("start_date") and len(str(data["start_date"])) >= 4:
        try:
            year_hint = int(str(data["start_date"])[:4])
        except ValueError:
            pass

    if data.get("pairings") and not data.get("slices"):
        for p in data["pairings"]:
            base = p.get("base") or ""
            equip = p.get("equip") or ""
            label = f"{base}/{equip}/FO" if base else ""
            slice_iso = report_date_to_iso(p.get("report_date") or "", year_hint)
            yield p, base, equip, "FO", label, slice_iso
        return

    for sl in data.get("slices", []):
        base = sl.get("base", "")
        equip = sl.get("equip", "")
        position = sl.get("position", "")
        label = sl.get("label", "")
        slice_iso = sl.get("date", "")
        for p in sl.get("pairings", []):
            yield p, base, equip, position, label, slice_iso


def _pairing_crew_ids(p: dict) -> set[str]:
    ids: set[str] = set()
    for c in p.get("crew") or []:
        emp = str(c.get("employee_id") or "").strip()
        if emp:
            ids.add(emp)
    return ids


def select_pairing_versions(
    candidates: list[dict],
) -> list[dict]:
    """
    For one (root_id, start_date) family of pairing mods:

    - Prefer the latest suffix (…B over …A over bare id).
    - Also keep older versions when they still carry crew who are NOT on any
      newer kept version (split CA/FO/FA across original vs modified pairing).

    Legs from multiple kept versions are later collapsed by merge_duplicate_legs.
    """
    if not candidates:
        return []

    # Dedupe exact same pairing_id: keep the one with more legs
    by_id: dict[str, dict] = {}
    for c in candidates:
        pid = c["pairing_id"]
        prev = by_id.get(pid)
        if prev is None:
            by_id[pid] = c
            continue
        if len(c["pairing"].get("legs") or []) > len(prev["pairing"].get("legs") or []):
            by_id[pid] = c

    versions = sorted(
        by_id.values(),
        key=lambda c: (-c["mod_rank"], c["pairing_id"]),
    )

    kept: list[dict] = []
    covered_crew: set[str] = set()
    for v in versions:
        crew = _pairing_crew_ids(v["pairing"])
        # Always keep highest-rank first; then keep older only for uncovered crew
        if not kept:
            kept.append(v)
            covered_crew |= crew
            continue
        if crew - covered_crew:
            kept.append(v)
            covered_crew |= crew
        # else fully superseded for crew purposes — drop
    return kept


def build_rows(
    data: dict,
) -> tuple[
    list[dict], list[dict], list[str], list[str], list[str], dict[str, dict], list[dict]
]:
    # Group all pairing mods by (root_id, start_date)
    families: dict[tuple[str, str], list[dict]] = {}

    for p, base, equip, position, label, slice_iso in iter_source_pairings(data):
        pid = (p.get("pairing_id") or "").strip().upper()
        root, full, rank = parse_pairing_id(pid)
        start = (p.get("report_date") or "").strip().upper() or slice_iso
        key = (root, start)
        families.setdefault(key, []).append(
            {
                "mod_rank": rank,
                "pairing_id": full,
                "root_id": root,
                "start_date": start,
                "pairing": p,
                "base": base or p.get("base") or "",
                "equip": equip or p.get("equip") or "",
                "position": position,
                "label": label,
                "slice_iso": slice_iso,
            }
        )

    winners: list[dict] = []
    multi_kept = 0
    for key, cands in families.items():
        selected = select_pairing_versions(cands)
        if len(selected) > 1:
            multi_kept += 1
        winners.extend(selected)

    print(
        f"  Pairing families: {len(families)}; "
        f"kept versions: {len(winners)}; "
        f"families keeping 2+ (split crew): {multi_kept}"
    )

    rows: list[dict] = []
    seen_legs: set = set()
    crew_index: dict[str, dict] = {}  # emp_id -> {id, position, name, label}
    # Full pairing records for the pairing viewer (keyed by pairing|report_date)
    pairing_catalog: dict[str, dict] = {}

    for w in winners:
        p = w["pairing"]
        base = w["base"]
        equip = w["equip"]
        slice_iso = w["slice_iso"]

        crew_ids: list[str] = []
        crew_labels: list[str] = []
        ca_name = fo_name = ""
        ca_id = fo_id = ""
        # FAs in seat order (FA01 → one entry; FA02 → two)
        fas: list[dict] = []
        crew_structured: list[dict] = []

        for c in p.get("crew", []):
            emp = str(c.get("employee_id") or "").strip()
            pos = (c.get("position") or "").strip().upper()
            name = (c.get("name") or "").strip()
            if not emp:
                continue
            # Normalize FAx seat codes to FA for display/index
            if pos.startswith("FA"):
                pos = "FA"
            label_c = f"{pos} {name} ({emp})".strip()
            crew_ids.append(emp)
            crew_labels.append(label_c)
            crew_structured.append(
                {"id": emp, "position": pos, "name": name, "label": label_c}
            )
            if emp not in crew_index:
                crew_index[emp] = {
                    "id": emp,
                    "position": pos,
                    "name": name,
                    "label": label_c,
                }
            if pos == "CA":
                ca_name, ca_id = name, emp
            elif pos == "FO":
                fo_name, fo_id = name, emp
            elif pos == "FA":
                fas.append({"id": emp, "name": name, "label": f"{name} ({emp})"})

        mod_suffix = ""
        if w["mod_rank"] > 0:
            mod_suffix = chr(ord("A") + w["mod_rank"] - 1)

        report_date = p.get("report_date") or w["start_date"]
        pairing_key = f"{w['pairing_id']}|{report_date}"
        catalog_legs: list[dict] = []

        for leg in p.get("legs", []):
            flt = (leg.get("flight_number") or "").strip()
            if not is_real_flight(flt):
                continue

            cal = leg_calendar_date(leg, p, slice_iso)
            dep = (leg.get("depart") or "").strip()
            arr = (leg.get("arrive") or "").strip()
            route = (leg.get("city_pair") or "").strip()
            dep_apt = arr_apt = ""
            if "-" in route:
                a, b = route.split("-", 1)
                dep_apt, arr_apt = a.strip().upper(), b.strip().upper()

            aircraft, aircraft_kind = classify_aircraft(leg.get("other_airline") or "")
            flag_dh = bool((leg.get("deadhead") or "").strip())
            is_deadhead = flag_dh or aircraft_kind == "oal_dh"

            date_label = (
                datetime.strptime(cal, "%Y-%m-%d").strftime("%d%b").upper()
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cal)
                else w["start_date"]
            )

            leg_dep_digits = re.sub(r"\D", "", dep)
            if len(leg_dep_digits) == 3:
                leg_dep_digits = "0" + leg_dep_digits
            catalog_legs.append(
                {
                    "date": cal,
                    "date_label": date_label,
                    "dow": (leg.get("day_of_week") or "").upper(),
                    "day": leg.get("day") or "",
                    "depart": fmt_time(dep),
                    "arrive": fmt_time(arr),
                    "flight": flt.upper(),
                    "route": route,
                    "dep": dep_apt,
                    "arr": arr_apt,
                    "block": fmt_time(leg.get("block") or "") if leg.get("block") else "—",
                    "deadhead": is_deadhead,
                    "aircraft": aircraft,
                    "aircraft_kind": aircraft_kind,
                    "sort": f"{cal}T{leg_dep_digits or '9999'}",
                }
            )

            lkey = (
                base,
                w["pairing_id"],
                cal,
                flt.upper(),
                dep,
                route,
                aircraft,
            )
            if lkey in seen_legs:
                continue
            seen_legs.add(lkey)

            dep_digits = re.sub(r"\D", "", dep)
            if len(dep_digits) == 3:
                dep_digits = "0" + dep_digits
            sort_key = f"{cal}T{dep_digits or '9999'}"

            rows.append(
                {
                    "sort": sort_key,
                    "date": cal,
                    "date_label": date_label,
                    "dow": (leg.get("day_of_week") or "").upper(),
                    "depart": fmt_time(dep),
                    "arrive": fmt_time(arr),
                    "flight": flt.upper(),
                    "route": route,
                    "dep": dep_apt,
                    "arr": arr_apt,
                    "block": fmt_time(leg.get("block") or "") if leg.get("block") else "—",
                    "deadhead": is_deadhead,
                    "aircraft": aircraft,
                    "aircraft_kind": aircraft_kind,
                    "pairing": w["pairing_id"],
                    "pairing_root": w["root_id"],
                    "pairing_mod": mod_suffix,
                    "report_date": report_date,
                    "base": base,
                    "equip": equip,
                    "base_report": (p.get("base_report") or "")
                    .replace("BSE REPT:", "")
                    .strip(),
                    "ca": f"{ca_name} ({ca_id})" if ca_name else "",
                    "ca_id": ca_id,
                    "ca_dh": bool(is_deadhead and ca_id),
                    "fo": f"{fo_name} ({fo_id})" if fo_name else "",
                    "fo_id": fo_id,
                    "fo_dh": bool(is_deadhead and fo_id),
                    # Per-FA dh (same for all on this pairing-leg source)
                    "fas": [
                        {**f, "dh": bool(is_deadhead)} for f in fas
                    ],
                    "crew_ids": crew_ids,
                    "crew_labels": crew_labels,
                }
            )

        catalog_legs.sort(key=lambda x: x.get("sort") or "")
        for cl in catalog_legs:
            cl.pop("sort", None)

        pairing_catalog[pairing_key] = {
            "key": pairing_key,
            "pairing": w["pairing_id"],
            "pairing_mod": mod_suffix,
            "report_date": report_date,
            "base": base,
            "equip": equip,
            "positions": p.get("positions") or "",
            "base_report": (p.get("base_report") or "")
            .replace("BSE REPT:", "")
            .strip(),
            "operates": p.get("operates") or "",
            "frequency": p.get("frequency") or "",
            "duty_end": p.get("duty_end") or "",
            "tafb": p.get("tafb") or "",
            "crew": crew_structured,
            "legs": catalog_legs,
            "label": f"{w['pairing_id']} · {report_date}"
            + (f" · {base}" if base else ""),
        }

    before_merge = len(rows)
    rows = merge_duplicate_legs(rows)
    print(
        f"  Merged duplicate ops legs: {before_merge} → {len(rows)} "
        f"(-{before_merge - len(rows)})"
    )

    rows.sort(key=lambda r: (r["sort"], r["base"], r["pairing"], r["flight"]))
    for r in rows:
        del r["sort"]

    aircraft_list = sorted(
        {
            r["aircraft"]
            for r in rows
            if r["aircraft_kind"] == "company" and r["aircraft"]
        },
        key=lambda x: (len(x), x),
    )

    def crew_sort_key(c: dict) -> tuple:
        # Group by seat type (CA, FO, FA), then name
        order = {"CA": 0, "FO": 1, "FA": 2}.get(c.get("position") or "", 9)
        return (order, c.get("name") or "", c.get("id") or "")

    crew_list = sorted(crew_index.values(), key=crew_sort_key)
    dates = sorted({r["date"] for r in rows if r["date"]})
    bases = sorted({r["base"] for r in rows if r["base"]})
    pairing_list = sorted(
        pairing_catalog.values(),
        key=lambda x: (x.get("report_date") or "", x.get("pairing") or ""),
    )
    print(f"  Pairing catalog: {len(pairing_list)} pairings for viewer")
    return rows, crew_list, aircraft_list, dates, bases, pairing_catalog, pairing_list


def _leg_seat_rank(row: dict) -> int:
    """Seat weight only: CA=3, FO=2, FA=1 (used for source role labels)."""
    if row.get("ca_id"):
        return 3
    if row.get("fo_id"):
        return 2
    if row.get("fas"):
        return 1
    return 0


def _leg_crew_authority(row: dict) -> int:
    """
    Merge order FA → FO → CA (higher number wins / is applied last).
    Within the same seat, operating (non-DH) ranks above deadhead so a
    jumpseating/DH captain never overwrites the operating captain's times
    or seat assignment.
    Encoding: seat*2 + (1 if operating else 0) → FA-DH=2 … CA-op=7.
    """
    seat = _leg_seat_rank(row)
    if seat == 0:
        return 0
    operating = 0 if row.get("deadhead") else 1
    return seat * 2 + operating


def _ops_leg_key(row: dict) -> tuple:
    """Same physical leg: date + route + flight + aircraft."""
    return (
        row.get("date") or "",
        (row.get("flight") or "").upper(),
        (row.get("route") or "").upper().replace(" ", ""),
        (row.get("dep") or "").upper(),
        (row.get("arr") or "").upper(),
        (row.get("aircraft") or "").upper(),
    )


def _source_snapshot(r: dict) -> dict:
    """One original pairing contribution to a (possibly merged) ops leg."""
    seat = _leg_seat_rank(r)
    role = {3: "CA", 2: "FO", 1: "FA"}.get(seat, "")
    src_dh = bool(r.get("deadhead"))
    fas = []
    for f in r.get("fas") or []:
        fas.append({**f, "dh": bool(f.get("dh", src_dh))})
    return {
        "pairing": r.get("pairing") or "",
        "pairing_mod": r.get("pairing_mod") or "",
        "report_date": r.get("report_date") or "",
        "base_report": r.get("base_report") or "",
        "base": r.get("base") or "",
        "equip": r.get("equip") or "",
        "depart": r.get("depart") or "",
        "arrive": r.get("arrive") or "",
        "block": r.get("block") or "",
        "ca": r.get("ca") or "",
        "ca_id": r.get("ca_id") or "",
        "ca_dh": bool(r.get("ca_dh", src_dh and r.get("ca_id"))),
        "fo": r.get("fo") or "",
        "fo_id": r.get("fo_id") or "",
        "fo_dh": bool(r.get("fo_dh", src_dh and r.get("fo_id"))),
        "fas": fas,
        "role": role,
        "deadhead": src_dh,
        "aircraft_kind": r.get("aircraft_kind") or "",
    }


def _apply_person_dh(status: dict[str, bool], emp_id: str, from_dh_source: bool) -> None:
    """
    Track whether a person is deadheading on this ops leg.
    If they appear on any non-DH source, they are operating (not DH).
    """
    if not emp_id:
        return
    if emp_id not in status:
        status[emp_id] = bool(from_dh_source)
    elif not from_dh_source:
        status[emp_id] = False


def _pick_primary_seat(
    sources: list[dict], id_key: str, name_key: str, dh_key: str
) -> tuple[str, str, bool]:
    """
    Choose primary CA or FO for the merged leg.
    Prefer an operating (non-DH) person; only fall back to a DH person if
    nobody is operating that seat. A deadheading captain must not replace
    the operating captain.
    """
    op_name = op_id = ""
    dh_name = dh_id = ""
    for s in sources:
        eid = (s.get(id_key) or "").strip()
        if not eid:
            continue
        name = s.get(name_key) or ""
        is_dh = bool(s.get("deadhead") or s.get(dh_key))
        if is_dh:
            if not dh_id:
                dh_name, dh_id = name, eid
        else:
            if not op_id:
                op_name, op_id = name, eid
    if op_id:
        return op_name, op_id, False
    if dh_id:
        return dh_name, dh_id, True
    return "", "", False


def _finalize_per_person_dh(m: dict) -> None:
    """
    Re-resolve primary CA/FO (operating wins over DH) and set per-person
    ca_dh / fo_dh / fas[].dh from sources — not from a single leg flag.
    """
    sources = m.get("sources") or []

    ca_name, ca_id, ca_dh = _pick_primary_seat(sources, "ca_id", "ca", "ca_dh")
    fo_name, fo_id, fo_dh = _pick_primary_seat(sources, "fo_id", "fo", "fo_dh")
    if ca_id or any(s.get("ca_id") for s in sources):
        m["ca"] = ca_name
        m["ca_id"] = ca_id
        m["ca_dh"] = ca_dh
    if fo_id or any(s.get("fo_id") for s in sources):
        m["fo"] = fo_name
        m["fo_id"] = fo_id
        m["fo_dh"] = fo_dh

    status: dict[str, bool] = {}
    for s in sources:
        from_dh = bool(s.get("deadhead"))
        _apply_person_dh(status, s.get("ca_id") or "", from_dh)
        _apply_person_dh(status, s.get("fo_id") or "", from_dh)
        for f in s.get("fas") or []:
            _apply_person_dh(status, f.get("id") or "", from_dh)

    # Re-apply primary seat DH flags from person status (same person both
    # ways → operating wins)
    if m.get("ca_id"):
        m["ca_dh"] = bool(status.get(m["ca_id"], m.get("ca_dh", False)))
    else:
        m["ca_dh"] = False
    if m.get("fo_id"):
        m["fo_dh"] = bool(status.get(m["fo_id"], m.get("fo_dh", False)))
    else:
        m["fo_dh"] = False

    # Union FAs from all sources (dedupe by id); DH if only seen on DH sources
    fa_by_id: dict[str, dict] = {}
    for s in sources:
        for f in s.get("fas") or []:
            fid = f.get("id") or ""
            if not fid:
                continue
            if fid not in fa_by_id:
                fa_by_id[fid] = {
                    "id": fid,
                    "name": f.get("name") or "",
                    "label": f.get("label") or "",
                    "dh": bool(status.get(fid, f.get("dh", False))),
                }
    # Also keep any FA already on the merged row that sources might have missed
    for f in m.get("fas") or []:
        fid = f.get("id") or ""
        if fid and fid not in fa_by_id:
            fa_by_id[fid] = {
                "id": fid,
                "name": f.get("name") or "",
                "label": f.get("label") or "",
                "dh": bool(status.get(fid, f.get("dh", False))),
            }
    m["fas"] = list(fa_by_id.values())

    # Leg-level deadhead for filters: only if every source is DH, or OAL metal
    if m.get("aircraft_kind") == "oal_dh":
        m["deadhead"] = True
    elif sources:
        m["deadhead"] = all(bool(s.get("deadhead")) for s in sources)
    # else leave existing


def _assign_seat(
    m: dict,
    r: dict,
    id_key: str,
    name_key: str,
    dh_key: str,
) -> None:
    """
    Fill or update primary CA/FO on the merged row.
    Operating always wins over DH; never let a deadheading seat-holder
    replace an operating one.
    """
    new_id = r.get(id_key) or ""
    if not new_id:
        return
    new_dh = bool(r.get("deadhead") or r.get(dh_key))
    old_id = m.get(id_key) or ""
    old_dh = bool(m.get(dh_key))

    if not old_id:
        m[name_key] = r.get(name_key) or ""
        m[id_key] = new_id
        m[dh_key] = new_dh
        return

    if new_dh:
        # Incoming is DH — keep existing seat (operating or earlier DH)
        return

    # Incoming is operating: take it if current is DH, or same person update
    if old_dh or old_id == new_id:
        m[name_key] = r.get(name_key) or m.get(name_key) or ""
        m[id_key] = new_id
        m[dh_key] = False
        return

    # Two different operating people for same seat (rare) — keep first
    return


def merge_duplicate_legs(rows: list[dict]) -> list[dict]:
    """
    Collapse legs that share date, flight, route, and aircraft but come from
    different seat pairings (FA / FO / CA). Process FA then FO then CA so the
    captain's times/block win on conflict; union all crew onto one row.

    Deadheading seat-holders are tagged separately (DH CA / DH FO) and never
    replace the operating crew for that seat.

    Each merged row keeps sources[] with the original pairing rows so the UI
    can expand and show them individually. Per-person (DH) is derived from
    which source pairing each crewmember came from — not from a single
    leg-level flag.
    """
    # Stable: sort by key, then authority ascending (FA-DH first … CA-op last)
    ordered = sorted(
        rows,
        key=lambda r: (_ops_leg_key(r), _leg_crew_authority(r), r.get("pairing") or ""),
    )

    merged: dict[tuple, dict] = {}
    for r in ordered:
        key = _ops_leg_key(r)
        snap = _source_snapshot(r)
        if key not in merged:
            m = dict(r)
            m["pairings"] = [r["pairing"]] if r.get("pairing") else []
            m["bases"] = [r["base"]] if r.get("base") else []
            m["sources"] = [snap]
            m["merged"] = False
            # deep-ish copy lists we will mutate
            m["fas"] = [dict(f) for f in (r.get("fas") or [])]
            m["crew_ids"] = list(r.get("crew_ids") or [])
            m["crew_labels"] = list(r.get("crew_labels") or [])
            m["ca_dh"] = bool(r.get("ca_dh"))
            m["fo_dh"] = bool(r.get("fo_dh"))
            merged[key] = m
            continue

        m = merged[key]
        auth_new = _leg_crew_authority(r)
        auth_old = _leg_crew_authority(m)

        # Always record this source pairing (for expand UI)
        already = any(
            s.get("pairing") == snap["pairing"]
            and s.get("report_date") == snap["report_date"]
            and s.get("role") == snap["role"]
            for s in m["sources"]
        )
        if not already:
            m["sources"].append(snap)
        m["merged"] = len(m["sources"]) > 1

        # Higher authority overwrites times / ops fields (operating CA last)
        if auth_new >= auth_old:
            for field in (
                "sort",
                "depart",
                "arrive",
                "block",
                "aircraft_kind",
                "base_report",
                "dow",
                "day",
            ):
                if r.get(field) not in (None, ""):
                    m[field] = r[field]
            # Prefer operating pilot pairing as primary display pairing
            if r.get("pairing") and not r.get("deadhead"):
                m["pairing"] = r["pairing"]
                m["pairing_root"] = r.get("pairing_root") or m.get("pairing_root")
                m["pairing_mod"] = r.get("pairing_mod") or ""
                m["report_date"] = r.get("report_date") or m.get("report_date")
            elif r.get("pairing") and not m.get("pairing"):
                m["pairing"] = r["pairing"]
                m["pairing_root"] = r.get("pairing_root") or m.get("pairing_root")
                m["pairing_mod"] = r.get("pairing_mod") or ""
                m["report_date"] = r.get("report_date") or m.get("report_date")
            if r.get("base") and not r.get("deadhead"):
                m["base"] = r["base"]
            elif r.get("base") and not m.get("base"):
                m["base"] = r["base"]
            if r.get("equip") and not r.get("deadhead"):
                m["equip"] = r["equip"]
            elif r.get("equip") and not m.get("equip"):
                m["equip"] = r["equip"]

        # Union pairings / bases
        if r.get("pairing") and r["pairing"] not in m["pairings"]:
            m["pairings"].append(r["pairing"])
        if r.get("base") and r["base"] not in m["bases"]:
            m["bases"].append(r["base"])

        # Union crew seats — operating never replaced by DH
        _assign_seat(m, r, "ca_id", "ca", "ca_dh")
        _assign_seat(m, r, "fo_id", "fo", "fo_dh")

        seen_fa = {f.get("id") for f in m.get("fas") or []}
        for f in r.get("fas") or []:
            fid = f.get("id")
            if fid and fid not in seen_fa:
                m.setdefault("fas", []).append(dict(f))
                seen_fa.add(fid)

        for cid in r.get("crew_ids") or []:
            if cid not in m["crew_ids"]:
                m["crew_ids"].append(cid)
        for lab in r.get("crew_labels") or []:
            if lab not in m["crew_labels"]:
                m["crew_labels"].append(lab)

        m["merged"] = len(m["sources"]) > 1

    for m in merged.values():
        _finalize_per_person_dh(m)

    return list(merged.values())


def load_airport_db() -> dict[str, list[float]]:
    """IATA → [lat, lon] from airports_iata.json (OurAirports-derived)."""
    if not AIRPORTS_DB.is_file():
        print(f"  Warning: {AIRPORTS_DB.name} missing — map will have no coordinates")
        return {}
    try:
        raw = json.loads(AIRPORTS_DB.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"  Warning: could not read {AIRPORTS_DB.name}: {e}")
        return {}
    out: dict[str, list[float]] = {}
    for code, coords in raw.items():
        if not isinstance(coords, (list, tuple)) or len(coords) < 2:
            continue
        try:
            out[str(code).upper()] = [float(coords[0]), float(coords[1])]
        except (TypeError, ValueError):
            continue
    return out


def airports_for_rows(rows: list[dict], db: dict[str, list[float]]) -> dict[str, list[float]]:
    """Subset of airport coords actually used on the board."""
    codes: set[str] = set()
    for r in rows:
        for k in ("dep", "arr"):
            c = (r.get(k) or "").strip().upper()
            if c:
                codes.add(c)
    found = {c: db[c] for c in sorted(codes) if c in db}
    missing = sorted(codes - set(found))
    if missing:
        print(f"  Airport coords missing for: {', '.join(missing)}")
    print(f"  Map airports with coords: {len(found)} / {len(codes)}")
    return found


def render_html(
    rows: list[dict],
    crew_list: list[dict],
    aircraft_list: list[str],
    dates: list[str],
    bases: list[str],
    pairing_catalog: dict[str, dict],
    pairing_list: list[dict],
    data_as_of: str,
    board_built: str,
    data_source: str = "",
    scrape_duration: str = "",
    airports: dict[str, list[float]] | None = None,
) -> str:
    payload = json.dumps(rows, separators=(",", ":"))
    crew_json = json.dumps(crew_list, separators=(",", ":"))
    aircraft_json = json.dumps(aircraft_list, separators=(",", ":"))
    dates_json = json.dumps(dates)
    bases_json = json.dumps(bases)
    airports_json = json.dumps(airports or {}, separators=(",", ":"))
    # Compact catalog for viewer (full pairing detail)
    pairings_json = json.dumps(pairing_catalog, separators=(",", ":"))
    pairing_index_json = json.dumps(
        [{"key": p["key"], "label": p["label"]} for p in pairing_list],
        separators=(",", ":"),
    )
    data_as_of_disp = data_as_of or "—"
    board_built_disp = board_built or "—"
    # Tooltip details (not shown in chrome — hover the scraped timestamp)
    meta_tip_parts = [f"Built {board_built_disp}"]
    if scrape_duration:
        meta_tip_parts.append(f"Scrape {scrape_duration}")
    if data_source:
        meta_tip_parts.append(data_source)
    meta_tip = (
        " · ".join(meta_tip_parts)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>RPA Flight Board — Assigned Pairings</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
  integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="" />
<style>
  :root {{
    --bg: #070b14;
    --panel: #0f172a;
    --panel2: #1e293b;
    --line: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --amber: #fbbf24;
    --cyan: #22d3ee;
    --green: #4ade80;
    --pink: #f472b6;
    --dh: #a78bfa;
    --ac: #2dd4bf;
    --oal: #fb923c;
    --row: #0b1220;
    --row2: #0f172a;
    --hover: #164e63;
    --banner: #134e4a;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif;
    height: 100%;
  }}
  body {{
    display: flex; flex-direction: column;
    min-height: 100vh; max-height: 100vh; overflow: hidden;
  }}
  body.resizing {{ cursor: row-resize; user-select: none; }}
  body.resizing iframe, body.resizing #routeMap {{ pointer-events: none; }}
  header {{
    flex: 0 0 auto;
    background: linear-gradient(180deg, #0c4a6e 0%, var(--bg) 100%);
    border-bottom: 1px solid var(--line);
    padding: 0.55rem 1rem 0.5rem;
  }}
  .title-row {{
    display: flex; flex-wrap: wrap; justify-content: space-between;
    align-items: center; gap: 0.35rem 1rem;
  }}
  h1 {{
    margin: 0; font-size: 1.15rem; letter-spacing: 0.04em;
    color: var(--amber); font-weight: 700; text-transform: uppercase;
    line-height: 1.2;
  }}
  h1 span {{
    color: var(--cyan); font-weight: 500; font-size: 0.7rem;
    letter-spacing: 0.06em; display: inline; margin: 0 0.4rem 0 0;
    text-transform: none;
  }}
  .meta {{
    color: var(--muted); font-size: 0.8rem; text-align: right;
    display: flex; flex-wrap: wrap; align-items: baseline;
    justify-content: flex-end; gap: 0.3rem 0.7rem;
  }}
  .meta strong {{ color: var(--text); }}
  .meta-scraped {{ white-space: nowrap; cursor: help; }}
  .clock {{
    font-variant-numeric: tabular-nums; color: var(--green);
    font-size: 0.95rem; font-weight: 600;
  }}
  .controls {{
    display: flex; flex-wrap: wrap; gap: 0.4rem 0.55rem; margin-top: 0.4rem;
    align-items: flex-end;
  }}
  label.field {{
    display: flex; flex-direction: column; gap: 0.12rem;
    font-size: 0.65rem; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.04em;
  }}
  label.field > .field-label {{
    line-height: 1; min-height: 0;
  }}
  label.field > select,
  label.field > input[type="search"] {{
    height: 2.05rem;
    box-sizing: border-box;
    margin: 0;
  }}
  /* Keep non-visual children out of the flex column (no extra gaps) */
  label.field > datalist,
  label.field > input[type="hidden"] {{
    display: none !important;
  }}
  select, input[type="search"] {{
    background: #0b1220; color: var(--text);
    border: 1px solid var(--panel2); border-radius: 6px;
    padding: 0 0.5rem; font-size: 0.85rem; min-width: 7rem;
    height: 2.05rem; box-sizing: border-box;
    line-height: 1.2;
  }}
  select.wide {{ min-width: 12rem; max-width: 18rem; }}
  input[type="search"] {{ min-width: 10rem; }}
  input.wide {{
    min-width: 12rem; max-width: 18rem;
  }}
  /* Crew hint only when useful — no empty reserved row under every field */
  .crew-hint {{
    font-size: 0.62rem; color: var(--muted); text-transform: none;
    letter-spacing: 0; line-height: 1.15; max-width: 18rem;
    display: none;
  }}
  .crew-hint.visible {{ display: block; }}
  .crew-hint.match {{ color: var(--green); }}
  .crew-hint.ambig {{ color: var(--amber); }}
  .controls-actions {{
    display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap;
    min-height: 2.05rem;
  }}
  .check {{
    display: flex; align-items: center; gap: 0.3rem;
    color: var(--muted); font-size: 0.8rem;
    text-transform: none; letter-spacing: 0;
    white-space: nowrap; cursor: pointer;
    height: 2.05rem;
  }}
  .check input {{ margin: 0; }}
  .btn {{
    background: var(--panel2); color: var(--text); border: none;
    border-radius: 6px; padding: 0 0.7rem; font-weight: 600;
    font-size: 0.8rem; cursor: pointer;
    height: 2.05rem; box-sizing: border-box;
    display: inline-flex; align-items: center;
  }}
  .btn:hover {{ background: #475569; }}
  .btn.primary {{ background: #0ea5e9; color: #0f172a; }}
  #itineraryBanner {{
    display: none;
    flex: 0 0 auto;
    margin: 0.35rem 1rem 0;
    padding: 0.4rem 0.7rem;
    background: var(--banner);
    border: 1px solid #0f766e;
    border-radius: 8px;
    color: #ccfbf1;
    font-size: 0.85rem;
  }}
  #itineraryBanner.active {{ display: flex; flex-wrap: wrap; gap: 0.5rem;
    align-items: center; justify-content: space-between; }}
  #itineraryBanner strong {{ color: #f0fdfa; }}
  .kpis {{
    flex: 0 0 auto;
    display: grid; grid-template-columns: repeat(6, 1fr); gap: 0.35rem;
    padding: 0.4rem 1rem; border-bottom: 1px solid var(--line);
  }}
  @media (max-width: 900px) {{ .kpis {{ grid-template-columns: repeat(3, 1fr); }} }}
  .kpi {{
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 6px; padding: 0.28rem 0.35rem; text-align: center;
  }}
  .kpi .v {{ font-size: 1.05rem; font-weight: 700; color: var(--cyan);
    font-variant-numeric: tabular-nums; }}
  .kpi .c {{ font-size: 0.62rem; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.04em; margin-top: 0.05rem; }}
  /* Map + board share remaining viewport; drag the split to resize */
  .main-split {{
    flex: 1 1 auto;
    display: flex; flex-direction: column;
    min-height: 0;
    margin: 0.35rem 1rem 0.35rem;
    gap: 0;
  }}
  .board-wrap {{
    flex: 1 1 auto;
    min-height: 100px;
    overflow: auto;
    border: 1px solid var(--line); border-radius: 0 0 8px 8px;
    background: var(--row);
  }}
  .main-split.map-hidden .board-wrap {{
    border-radius: 8px;
  }}
  table {{
    width: max-content;
    min-width: 100%;
    border-collapse: collapse;
    font-size: 0.86rem; font-variant-numeric: tabular-nums;
    table-layout: auto;
  }}

  thead th {{
    position: sticky; top: 0; z-index: 2;
    background: #0c4a6e; color: #e0f2fe;
    text-align: left; padding: 0.55rem 0.5rem;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.06em;
    border-bottom: 2px solid #0369a1;
  }}
  tbody td {{
    padding: 0.35rem 0.45rem; border-bottom: 1px solid #1e293b;
    white-space: nowrap;
  }}
  tbody tr:nth-child(even) {{ background: var(--row2); }}
  tbody tr:hover {{ background: var(--hover); }}
  .flt {{ font-weight: 700; color: var(--amber); letter-spacing: 0.03em; }}
  .route {{ font-weight: 600; color: var(--text); }}
  .route .arrow {{ color: var(--muted); margin: 0 0.25rem; }}
  .dep {{ color: var(--green); font-weight: 700; }}
  .arr {{ color: var(--pink); font-weight: 600; }}
  .ac {{
    font-weight: 700; color: var(--ac); letter-spacing: 0.04em;
    font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: 0.84rem;
    cursor: pointer; text-decoration: underline dotted transparent;
  }}
  .ac:hover {{ text-decoration-color: var(--ac); }}
  .ac.oal {{ color: var(--oal); cursor: default; text-decoration: none; }}
  .crew-link {{
    cursor: pointer; color: var(--muted);
    text-decoration: underline dotted transparent;
  }}
  .crew-link:hover {{ color: var(--cyan); text-decoration-color: var(--cyan); }}
  th.col-crew, td.col-crew {{
    width: 1%;
    white-space: nowrap;
    vertical-align: top;
  }}
  .crew-btn {{
    background: #164e63; color: var(--cyan); border: 1px solid #0e7490;
    border-radius: 6px; padding: 0.25rem 0.55rem; font-size: 0.75rem;
    font-weight: 700; cursor: pointer; white-space: nowrap;
  }}
  .crew-btn:hover {{ background: #0e7490; color: #ecfeff; }}
  .crew-btn.empty {{
    background: transparent; border-color: var(--panel2); color: var(--muted);
    cursor: default; font-weight: 500;
    padding: 0.05rem 0.3rem; font-size: 0.65rem; border-radius: 3px;
    line-height: 1.2; opacity: 0.75;
  }}
  .crew-stack {{
    display: flex; flex-direction: column; align-items: flex-start;
    gap: 0.2rem; margin-top: 0.35rem; padding: 0.35rem 0 0.15rem;
    min-width: 10rem;
  }}
  .crew-stack-row {{
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.3rem;
    font-size: 0.8rem; line-height: 1.25;
  }}
  .crew-dh-tag {{
    color: var(--oal); font-size: 0.7rem; font-weight: 700;
  }}
  .fa-sep {{ color: var(--muted); margin: 0 0.1rem; }}
  .base-pill {{
    display: inline-block; background: #312e81; color: #c7d2fe;
    padding: 0.1rem 0.4rem; border-radius: 4px; font-size: 0.75rem; font-weight: 700;
  }}
  .dh {{
    display: inline-block; background: #4c1d95; color: var(--dh);
    padding: 0.05rem 0.35rem; border-radius: 3px; font-size: 0.7rem; font-weight: 700;
  }}
  .dh.oal {{
    background: #7c2d12; color: var(--oal);
  }}
  .dh.live {{
    background: #14532d; color: #86efac;
  }}
  .expand-cell {{ width: 1%; padding-right: 0.25rem !important; }}
  .expand-btn {{
    background: transparent; border: 1px solid var(--panel2); color: var(--cyan);
    border-radius: 4px; width: 1.5rem; height: 1.5rem; padding: 0;
    cursor: pointer; font-size: 0.7rem; line-height: 1;
  }}
  .expand-btn:hover {{ background: var(--work); border-color: var(--cyan); }}
  .expand-btn.solo {{
    visibility: hidden; pointer-events: none;
  }}
  .merge-badge {{
    display: inline-block; background: #422006; color: var(--amber);
    font-size: 0.65rem; font-weight: 700; padding: 0.05rem 0.3rem;
    border-radius: 3px; margin-left: 0.25rem; vertical-align: middle;
  }}
  tr.detail-row td {{
    background: #0a1628;
    white-space: normal;
    padding: 0.5rem 0.75rem 0.75rem 2rem;
    border-bottom: 1px solid #1e3a5f;
  }}
  .sources-table {{
    width: auto; min-width: 0; border-collapse: collapse;
    font-size: 0.8rem; margin: 0.15rem 0;
  }}
  .sources-table th {{
    position: static; background: #0c3a5e; color: #bae6fd;
    padding: 0.3rem 0.5rem; font-size: 0.65rem; text-align: left;
  }}
  .sources-table td {{
    padding: 0.3rem 0.5rem; border-bottom: 1px solid #1e293b;
    white-space: nowrap;
  }}
  .sources-table tr:last-child td {{ border-bottom: none; }}
  .role-pill {{
    display: inline-block; background: #164e63; color: var(--cyan);
    font-size: 0.65rem; font-weight: 700; padding: 0.05rem 0.3rem; border-radius: 3px;
    white-space: nowrap;
  }}
  .role-pill.dh {{
    background: #4c1d95; color: var(--dh);
  }}
  .pairing-id {{
    font-weight: 700; color: var(--cyan);
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    cursor: pointer; text-decoration: underline dotted transparent;
  }}
  .pairing-id:hover {{ text-decoration-color: var(--cyan); color: var(--amber); }}
  th.col-pairing, td.col-pairing {{
    width: 1%;
    white-space: nowrap;
  }}
  .muted {{ color: var(--muted); }}
  .empty {{ text-align: center; padding: 2.5rem; color: var(--muted); }}
  footer {{
    flex: 0 0 auto;
    padding: 0.35rem 1rem 0.5rem; color: var(--muted); font-size: 0.7rem; line-height: 1.35;
  }}
  /* Pairing viewer panel */
  #pairingViewer {{
    display: none;
    flex: 0 0 auto;
    margin: 0.35rem 1rem 0;
    background: var(--panel);
    border: 1px solid #0e7490;
    border-radius: 10px;
    overflow: hidden;
  }}
  #pairingViewer.active {{ display: block; }}
  .pv-header {{
    display: flex; flex-wrap: wrap; gap: 0.75rem 1.25rem;
    justify-content: space-between; align-items: flex-start;
    padding: 0.85rem 1rem;
    background: linear-gradient(90deg, #0c4a6e, #134e4a);
    border-bottom: 1px solid #155e75;
  }}
  .pv-title {{
    font-size: 1.15rem; font-weight: 700; color: var(--amber);
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    letter-spacing: 0.04em;
  }}
  .pv-meta {{ color: #a5f3fc; font-size: 0.85rem; margin-top: 0.25rem; line-height: 1.45; }}
  .pv-meta span {{ color: #e0f2fe; }}
  .pv-crew {{
    padding: 0.55rem 1rem;
    border-bottom: 1px solid var(--line);
    font-size: 0.88rem;
    display: flex; flex-wrap: wrap; gap: 0.5rem 1rem; align-items: center;
  }}
  .pv-body {{ overflow: auto; max-height: 280px; }}
  .pv-body table {{ width: 100%; min-width: 0; }}
  .pv-body th {{
    position: sticky; top: 0; background: #0c3a5e; z-index: 1;
  }}
  /* Route map */
  .map-panel {{
    flex: 0 0 auto;
    margin: 0;
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 8px 8px 0 0;
    overflow: hidden;
    display: flex; flex-direction: column;
    min-height: 0;
  }}
  .map-toolbar {{
    flex: 0 0 auto;
    display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem 0.7rem;
    padding: 0.35rem 0.7rem;
    background: #0c1a2e;
    border-bottom: 1px solid var(--line);
    font-size: 0.8rem;
  }}
  .map-toolbar strong {{ color: var(--cyan); letter-spacing: 0.04em; }}
  .map-mode {{
    display: inline-block; background: #164e63; color: var(--cyan);
    font-size: 0.7rem; font-weight: 700; padding: 0.15rem 0.45rem;
    border-radius: 4px; text-transform: uppercase; letter-spacing: 0.04em;
  }}
  .map-mode.path {{ background: #4c1d95; color: var(--dh); }}
  #routeMap {{
    height: 280px; width: 100%; background: #0a1628;
    flex: 0 0 auto;
  }}
  .map-panel.collapsed #routeMap {{ display: none; }}
  .map-panel.collapsed .map-toolbar {{ border-bottom: none; }}
  .map-panel.collapsed {{ border-radius: 8px; }}
  .split-handle {{
    flex: 0 0 10px;
    position: relative;
    cursor: row-resize;
    background: #0c1a2e;
    border-left: 1px solid var(--line);
    border-right: 1px solid var(--line);
    touch-action: none;
  }}
  .split-handle::before {{
    content: "";
    position: absolute; left: 50%; top: 50%;
    transform: translate(-50%, -50%);
    width: 36px; height: 3px;
    border-radius: 2px;
    background: #475569;
  }}
  .split-handle:hover::before,
  body.resizing .split-handle::before {{
    background: var(--cyan);
  }}
  .split-handle:hover,
  body.resizing .split-handle {{
    background: #132337;
  }}
  .main-split.map-hidden .map-panel {{
    border-radius: 8px;
  }}
  .main-split.map-hidden .split-handle {{
    display: none;
  }}
  .airport-marker {{
    background: #0e7490; color: #ecfeff; border: 1px solid #22d3ee;
    border-radius: 4px; font-size: 10px; font-weight: 700;
    padding: 1px 4px; white-space: nowrap;
    box-shadow: 0 1px 4px rgba(0,0,0,0.45);
  }}
  .airport-marker.hub {{
    background: #b45309; border-color: var(--amber); color: #fffbeb;
  }}
  .airport-marker.path-stop {{
    background: #5b21b6; border-color: var(--dh);
  }}
  .leaflet-container {{ background: #0a1628; font: inherit; }}
  .leaflet-popup-content-wrapper {{
    background: #0f172a; color: var(--text); border-radius: 8px;
    border: 1px solid var(--panel2);
  }}
  .leaflet-popup-tip {{ background: #0f172a; }}
  .leaflet-popup-content {{ margin: 0.55rem 0.75rem; font-size: 0.85rem; }}
  .leaflet-control-attribution {{
    background: rgba(15,23,42,0.85) !important; color: var(--muted) !important;
    font-size: 10px !important;
  }}
  .leaflet-control-attribution a {{ color: var(--cyan) !important; }}
  .leaflet-control-zoom a {{
    background: #0f172a !important; color: var(--text) !important;
    border-color: var(--panel2) !important;
  }}
</style>
</head>
<body>
<header>
  <div class="title-row">
    <h1><span>Republic · Pairings</span>Flight Board</h1>
    <div class="meta" title="{meta_tip}">
      <span class="clock" id="clock">—</span>
      <span class="meta-scraped">Scraped <strong>{data_as_of_disp}</strong></span>
    </div>
  </div>
  <div class="controls">
    <label class="field">
      <span class="field-label">Date</span>
      <select id="dateFilter"><option value="">All dates</option></select>
    </label>
    <label class="field">
      <span class="field-label">Base</span>
      <select id="baseFilter"><option value="">All bases</option></select>
    </label>
    <label class="field">
      <span class="field-label">Aircraft</span>
      <select id="aircraftFilter" class="wide"><option value="">All aircraft</option></select>
    </label>
    <label class="field">
      <span class="field-label">Crew</span>
      <input type="search" id="crewSearch" class="wide" list="crewDatalist"
             placeholder="Name or employee ID…" autocomplete="off" />
      <datalist id="crewDatalist"></datalist>
      <input type="hidden" id="crewFilter" value="" />
      <span class="crew-hint" id="crewHint"></span>
    </label>
    <label class="field">
      <span class="field-label">Pairing</span>
      <select id="pairingFilter" class="wide"><option value="">Select pairing…</option></select>
    </label>
    <label class="field">
      <span class="field-label">Search</span>
      <input type="search" id="search" placeholder="Flight, route, pairing…" />
    </label>
    <div class="controls-actions">
      <label class="check" title="Only legs whose scheduled block is in progress right now">
        <input type="checkbox" id="liveOnly" /> Live
      </label>
      <label class="check"><input type="checkbox" id="hideDh" /> Hide DH</label>
      <button type="button" class="btn" id="clearItinerary">Clear</button>
    </div>
  </div>
</header>

<div id="itineraryBanner">
  <div id="itineraryText"></div>
  <button type="button" class="btn primary" id="bannerClear">Show all flights</button>
</div>

<div id="pairingViewer">
  <div class="pv-header">
    <div>
      <div class="pv-title" id="pvTitle">—</div>
      <div class="pv-meta" id="pvMeta"></div>
    </div>
    <button type="button" class="btn" id="pvClose">Close pairing</button>
  </div>
  <div class="pv-crew" id="pvCrew"></div>
  <div class="pv-body">
    <table>
      <thead>
        <tr>
          <th>Date</th>
          <th>DOW</th>
          <th>Dep</th>
          <th>Arr</th>
          <th>Flight</th>
          <th>Route</th>
          <th>Aircraft</th>
          <th>Block</th>
          <th></th>
        </tr>
      </thead>
      <tbody id="pvTbody"></tbody>
    </table>
  </div>
</div>

<section class="kpis">
  <div class="kpi"><div class="v" id="kpiLegs">0</div><div class="c">Legs shown</div></div>
  <div class="kpi"><div class="v" id="kpiFlights">0</div><div class="c">Unique flights</div></div>
  <div class="kpi"><div class="v" id="kpiAircraft">0</div><div class="c">Company aircraft</div></div>
  <div class="kpi"><div class="v" id="kpiPairings">0</div><div class="c">Pairings</div></div>
  <div class="kpi"><div class="v" id="kpiBases">0</div><div class="c">Bases</div></div>
  <div class="kpi"><div class="v" id="kpiWindow">—</div><div class="c">Time window</div></div>
</section>

<div class="main-split" id="mainSplit">
  <section class="map-panel" id="mapPanel">
    <div class="map-toolbar">
      <strong>Route map</strong>
      <span class="map-mode" id="mapMode">Network</span>
      <span class="muted" id="mapStats">—</span>
      <span class="muted" style="flex:1"></span>
      <button type="button" class="btn" id="mapFit" title="Fit map to visible routes">Fit</button>
      <button type="button" class="btn" id="mapToggle">Hide map</button>
    </div>
    <div id="routeMap" role="img" aria-label="Flight route map"></div>
  </section>
  <div class="split-handle" id="splitHandle" role="separator"
       aria-orientation="horizontal" aria-label="Resize map and flight board"
       title="Drag to resize map / board" tabindex="0"></div>
  <div class="board-wrap" id="boardWrap">
    <table>
      <thead>
        <tr>
          <th class="expand-cell"></th>
          <th>Date</th>
          <th>DOW</th>
          <th>Dep</th>
          <th>Arr</th>
          <th>Flight</th>
          <th>Route</th>
          <th>Aircraft</th>
          <th>Block</th>
          <th>Pairing</th>
          <th class="col-crew">Crew</th>
          <th></th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
</div>
<footer>
  Drag the bar between map and board to resize ·
  <strong>Aircraft</strong> = company equipment · <strong>AA/DL/UA</strong> = OAL DH ·
  <strong>DH CA/FO/FA</strong> = deadheading crew · Map follows filters; pairing/crew/aircraft show a path
</footer>

<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
  integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<script>
const LEGS = {payload};
const CREW = {crew_json};
const AIRCRAFT = {aircraft_json};
const DATES = {dates_json};
const BASES = {bases_json};
const PAIRINGS = {pairings_json};
const PAIRING_INDEX = {pairing_index_json};
const AIRPORTS = {airports_json};

function esc(s) {{
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}}

function initFilters() {{
  const df = document.getElementById("dateFilter");
  const bf = document.getElementById("baseFilter");
  const af = document.getElementById("aircraftFilter");

  DATES.forEach(d => {{
    const o = document.createElement("option");
    o.value = d; o.textContent = d; df.appendChild(o);
  }});
  // Prefer today if present, else latest date in data
  const today = new Date().toISOString().slice(0, 10);
  df.value = DATES.includes(today) ? today : (DATES[DATES.length - 1] || "");

  BASES.forEach(b => {{
    const o = document.createElement("option");
    o.value = b; o.textContent = b; bf.appendChild(o);
  }});

  AIRCRAFT.forEach(a => {{
    const o = document.createElement("option");
    o.value = a; o.textContent = a; af.appendChild(o);
  }});

  // Crew typeahead datalist (browser autocomplete suggestions)
  const dl = document.getElementById("crewDatalist");
  CREW.forEach(c => {{
    const o = document.createElement("option");
    o.value = c.label;
    o.label = c.label;
    dl.appendChild(o);
  }});

  const pf = document.getElementById("pairingFilter");
  PAIRING_INDEX.forEach(p => {{
    const o = document.createElement("option");
    o.value = p.key; o.textContent = p.label; pf.appendChild(o);
  }});
}}

function findCrewMatches(q) {{
  q = (q || "").trim().toLowerCase();
  if (!q) return [];
  return CREW.filter(c => {{
    const label = (c.label || "").toLowerCase();
    const name = (c.name || "").toLowerCase();
    const id = (c.id || "").toLowerCase();
    const pos = (c.position || "").toLowerCase();
    return label.includes(q) || name.includes(q) || id.includes(q)
      || (`${{pos}} ${{name}}`).includes(q);
  }});
}}

// Resolve crew id from exact or unique partial match; null if none/ambiguous.
function resolveCrewQuery(q) {{
  q = (q || "").trim();
  if (!q) return "";
  const ql = q.toLowerCase();
  // Exact id
  let hit = CREW.find(c => c.id === q || c.id === ql);
  if (hit) return hit.id;
  // Exact label
  hit = CREW.find(c => (c.label || "").toLowerCase() === ql);
  if (hit) return hit.id;
  // Exact "NAME (id)" without position
  hit = CREW.find(c => {{
    const bare = `${{(c.name || "")}} (${{c.id}})`.toLowerCase();
    return bare === ql || (c.name || "").toLowerCase() === ql;
  }});
  if (hit) return hit.id;
  const matches = findCrewMatches(q);
  if (matches.length === 1) return matches[0].id;
  return null;
}}

function updateCrewHint(q, selectedId) {{
  const hint = document.getElementById("crewHint");
  if (!hint) return;
  q = (q || "").trim();
  if (selectedId) {{
    const c = CREW.find(x => x.id === selectedId);
    hint.textContent = c ? `Itinerary: ${{c.label}}` : "Crew selected";
    hint.className = "crew-hint visible match";
    return;
  }}
  if (!q) {{
    hint.textContent = "";
    hint.className = "crew-hint";
    return;
  }}
  const exact = resolveCrewQuery(q);
  if (exact) {{
    const c = CREW.find(x => x.id === exact);
    hint.textContent = c ? `Enter → ${{c.label}}` : "Enter to select";
    hint.className = "crew-hint visible match";
    return;
  }}
  const n = findCrewMatches(q).length;
  if (n === 0) {{
    hint.textContent = "No match";
    hint.className = "crew-hint visible ambig";
  }} else {{
    hint.textContent = `${{n}} matches`;
    hint.className = "crew-hint visible ambig";
  }}
}}

function setAircraft(id) {{
  document.getElementById("aircraftFilter").value = id || "";
  if (id) {{
    document.getElementById("crewFilter").value = "";
    document.getElementById("crewSearch").value = "";
    updateCrewHint("");
    document.getElementById("dateFilter").value = "";
  }}
  render();
}}

function setCrew(id) {{
  document.getElementById("crewFilter").value = id || "";
  const search = document.getElementById("crewSearch");
  if (id) {{
    const c = CREW.find(x => x.id === id);
    search.value = c ? c.label : id;
    document.getElementById("aircraftFilter").value = "";
    document.getElementById("dateFilter").value = "";
    updateCrewHint(search.value, id);
  }} else {{
    search.value = "";
    updateCrewHint("");
  }}
  render();
}}

function applyCrewSearch(commit) {{
  const raw = document.getElementById("crewSearch").value;
  const selected = document.getElementById("crewFilter").value;
  // While typing, only update the hint — do not interrupt mid-edit
  if (!commit) {{
    // If user edits away from the selected label, clear the itinerary filter
    if (selected) {{
      const c = CREW.find(x => x.id === selected);
      const label = c ? c.label : selected;
      if (raw.trim() !== label) {{
        document.getElementById("crewFilter").value = "";
        updateCrewHint(raw);
        render();
        return;
      }}
    }}
    updateCrewHint(raw);
    return;
  }}
  if (!raw.trim()) {{
    document.getElementById("crewFilter").value = "";
    updateCrewHint("");
    render();
    return;
  }}
  const id = resolveCrewQuery(raw);
  if (id) {{
    setCrew(id);
  }} else {{
    // Enter with ambiguous text: clear crew filter, use general search
    document.getElementById("crewFilter").value = "";
    document.getElementById("search").value = raw.trim();
    updateCrewHint(raw);
    render();
  }}
}}

function clearItinerary() {{
  document.getElementById("aircraftFilter").value = "";
  document.getElementById("crewFilter").value = "";
  document.getElementById("crewSearch").value = "";
  updateCrewHint("");
  render();
}}

function pairingKey(pairing, reportDate) {{
  return `${{pairing}}|${{reportDate || ""}}`;
}}

function openPairing(key) {{
  if (!key || !PAIRINGS[key]) {{
    console.warn("Pairing not found:", key);
    return;
  }}
  const p = PAIRINGS[key];
  document.getElementById("pairingFilter").value = key;
  document.getElementById("pvTitle").textContent = p.pairing;

  const metaBits = [];
  if (p.report_date) metaBits.push(`Report date: <span>${{esc(p.report_date)}}</span>`);
  if (p.base_report) metaBits.push(`Report: <span>${{esc(p.base_report)}}</span>`);
  if (p.base) metaBits.push(`Base: <span>${{esc(p.base)}}${{p.equip ? "/" + esc(p.equip) : ""}}</span>`);
  if (p.positions) metaBits.push(`Positions: <span>${{esc(p.positions)}}</span>`);
  if (p.frequency) metaBits.push(`<span>${{esc(p.frequency)}}</span>`);
  if (p.operates) metaBits.push(`<span>${{esc(p.operates)}}</span>`);
  if (p.duty_end) metaBits.push(`D-END: <span>${{esc(p.duty_end)}}</span>`);
  if (p.tafb) metaBits.push(`TAFB: <span>${{esc(p.tafb)}}</span>`);
  metaBits.push(`<span>${{(p.legs || []).length}} legs</span>`);
  document.getElementById("pvMeta").innerHTML = metaBits.join(" · ");

  const crewEl = document.getElementById("pvCrew");
  if (!(p.crew || []).length) {{
    crewEl.innerHTML = `<span class="muted">No crew listed</span>`;
  }} else {{
    crewEl.innerHTML = (p.crew || []).map(c =>
      `<span><span class="role-pill">${{esc(c.position)}}</span> ` +
      `<span class="crew-link" data-crew="${{esc(c.id)}}">${{esc(c.name)}}</span></span>`
    ).join("");
    crewEl.querySelectorAll("[data-crew]").forEach(el => {{
      el.addEventListener("click", () => setCrew(el.getAttribute("data-crew")));
    }});
  }}

  const tbody = document.getElementById("pvTbody");
  const legs = p.legs || [];
  if (!legs.length) {{
    tbody.innerHTML = `<tr><td colspan="9" class="empty">No operational legs on this pairing.</td></tr>`;
  }} else {{
    tbody.innerHTML = legs.map(leg => {{
      let ac;
      if (leg.aircraft_kind === "oal_dh") {{
        ac = `<span class="ac oal">${{esc(leg.aircraft)}}</span>`;
      }} else if (leg.aircraft) {{
        ac = `<span class="ac" data-aircraft="${{esc(leg.aircraft)}}">${{esc(leg.aircraft)}}</span>`;
      }} else {{
        ac = `<span class="muted">—</span>`;
      }}
      let dh = "";
      if (leg.aircraft_kind === "oal_dh") dh = `<span class="dh oal">DH·${{esc(leg.aircraft)}}</span>`;
      else if (leg.deadhead) dh = `<span class="dh">DH</span>`;
      return `<tr>
        <td>${{esc(leg.date_label)}} <span class="muted">${{esc(leg.date)}}</span></td>
        <td>${{esc(leg.dow)}}</td>
        <td class="dep">${{esc(leg.depart)}}</td>
        <td class="arr">${{esc(leg.arrive)}}</td>
        <td class="flt">${{esc(leg.flight)}}</td>
        <td class="route">${{esc(leg.dep)}}<span class="arrow">→</span>${{esc(leg.arr)}}</td>
        <td>${{ac}}</td>
        <td class="muted">${{esc(leg.block)}}</td>
        <td>${{dh}}</td>
      </tr>`;
    }}).join("");
    tbody.querySelectorAll("[data-aircraft]").forEach(el => {{
      el.addEventListener("click", () => setAircraft(el.getAttribute("data-aircraft")));
    }});
  }}

  document.getElementById("pairingViewer").classList.add("active");
  document.getElementById("pairingViewer").scrollIntoView({{ behavior: "smooth", block: "nearest" }});
  mapShouldFit = true;
  updateMap(filtered());
}}

function closePairing() {{
  document.getElementById("pairingFilter").value = "";
  document.getElementById("pairingViewer").classList.remove("active");
  mapShouldFit = true;
  updateMap(filtered());
}}

/** Parse "HH:MM" or "H:MM" → [h, m] or null. */
function parseHm(s) {{
  const m = String(s || "").trim().match(/^(\\d{{1,2}}):(\\d{{2}})$/);
  if (!m) return null;
  const h = +m[1], min = +m[2];
  if (h > 23 || min > 59) return null;
  return [h, min];
}}

/**
 * Scheduled airborne window for a leg (local browser timezone).
 * Overnight: if arrive clock is before depart on the same calendar date,
 * arrival is treated as next day. Zero-length (dep === arr) is not airborne.
 */
function legTimeWindow(r) {{
  if (!r.date) return null;
  const depHm = parseHm(r.depart);
  const arrHm = parseHm(r.arrive);
  if (!depHm || !arrHm) return null;
  const parts = String(r.date).split("-").map(Number);
  if (parts.length !== 3 || parts.some(n => !isFinite(n))) return null;
  const [Y, Mo, D] = parts;
  const start = new Date(Y, Mo - 1, D, depHm[0], depHm[1], 0, 0);
  let end = new Date(Y, Mo - 1, D, arrHm[0], arrHm[1], 0, 0);
  if (!isFinite(start.getTime()) || !isFinite(end.getTime())) return null;
  // Overnight only when arrival clock is strictly earlier than departure
  if (end.getTime() < start.getTime()) {{
    end = new Date(end.getTime() + 24 * 60 * 60 * 1000);
  }}
  // dep === arr (or still non-positive block) → not a real airborne window
  if (end.getTime() <= start.getTime()) return null;
  return {{ start, end }};
}}

function isLegLive(r, now) {{
  const win = legTimeWindow(r);
  if (!win) return false;
  const t = (now || new Date()).getTime();
  return t >= win.start.getTime() && t < win.end.getTime();
}}

function filtered() {{
  const date = document.getElementById("dateFilter").value;
  const base = document.getElementById("baseFilter").value;
  const aircraft = document.getElementById("aircraftFilter").value;
  const crew = document.getElementById("crewFilter").value;
  const q = (document.getElementById("search").value || "").trim().toLowerCase();
  const hideDh = document.getElementById("hideDh").checked;
  const liveOnly = document.getElementById("liveOnly").checked;
  const now = new Date();

  return LEGS.filter(r => {{
    if (date && r.date !== date) return false;
    if (base && r.base !== base) return false;
    if (aircraft) {{
      if (r.aircraft_kind !== "company" || r.aircraft !== aircraft) return false;
    }}
    if (crew) {{
      if (!(r.crew_ids || []).includes(crew)) return false;
    }}
    if (hideDh && r.deadhead) return false;
    if (liveOnly && !isLegLive(r, now)) return false;
    if (q) {{
      const blob = [
        r.flight, r.aircraft, r.route, r.dep, r.arr, r.pairing, r.pairing_root,
        r.ca, r.fo, r.base, ...(r.crew_labels || [])
      ].join(" ").toLowerCase();
      if (!blob.includes(q)) return false;
    }}
    return true;
  }});
}}

function updateBanner(rows) {{
  const banner = document.getElementById("itineraryBanner");
  const text = document.getElementById("itineraryText");
  const aircraft = document.getElementById("aircraftFilter").value;
  const crew = document.getElementById("crewFilter").value;

  if (!aircraft && !crew) {{
    banner.classList.remove("active");
    return;
  }}

  const pairings = new Set(rows.map(r => r.pairing + "@" + r.report_date));
  const first = rows[0];
  const last = rows[rows.length - 1];
  let title = "";
  if (aircraft) {{
    title = `<strong>Aircraft ${{esc(aircraft)}}</strong> itinerary`;
  }} else {{
    const c = CREW.find(x => x.id === crew);
    title = `<strong>${{esc(c ? c.label : crew)}}</strong> itinerary`;
  }}
  const range = rows.length
    ? `${{esc(first.date_label)}} ${{esc(first.depart)}} → ${{esc(last.date_label)}} ${{esc(last.depart)}}`
    : "no legs";
  text.innerHTML = `${{title}} · <strong>${{rows.length}}</strong> legs · ${{pairings.size}} pairing(s) · ${{range}}`;
  banner.classList.add("active");
}}

// Expanded merged-leg / crew keys persist across re-renders
const expandedLegs = new Set();
const expandedCrew = new Set();

function legExpandKey(r) {{
  return [r.date, r.flight, r.route, r.aircraft || ""].join("|");
}}

function legCrewKey(r) {{
  return "crew|" + legExpandKey(r);
}}

function roleTag(baseRole, dh) {{
  // Deadheaders get a distinct seat tag so they don't look like the operating crew
  return dh ? ("DH " + baseRole) : baseRole;
}}

function rolePillHtml(baseRole, dh) {{
  const tag = roleTag(baseRole, dh);
  const cls = dh ? "role-pill dh" : "role-pill";
  return `<span class="${{cls}}">${{esc(tag)}}</span>`;
}}

function buildCrewEntries(r) {{
  // Collect every person from source pairings so a DH CA appears as
  // "DH CA" alongside the operating "CA" — never replaces them.
  // Per-person DH comes from which source pairing they were on.
  const byKey = new Map(); // empId|role → entry
  const order = [];

  function add(baseRole, id, name, dh) {{
    id = id || "";
    name = (name || "").split(" (")[0] || "—";
    const key = (id || name) + "|" + baseRole;
    if (byKey.has(key)) {{
      const prev = byKey.get(key);
      // Operating wins if the same person appears both ways
      if (prev.dh && !dh) prev.dh = false;
      return;
    }}
    const entry = {{ role: baseRole, id, name, dh: !!dh }};
    byKey.set(key, entry);
    order.push(entry);
  }}

  const sources = r.sources || [];
  if (sources.length) {{
    for (const s of sources) {{
      const srcDh = !!s.deadhead;
      if (s.ca_id || s.ca) {{
        add("CA", s.ca_id, s.ca, !!(s.ca_dh || srcDh));
      }}
      if (s.fo_id || s.fo) {{
        add("FO", s.fo_id, s.fo, !!(s.fo_dh || srcDh));
      }}
      for (const f of (s.fas || [])) {{
        add("FA", f.id, f.name, !!(f.dh || srcDh));
      }}
    }}
  }} else {{
    // Fallback when sources not present
    if (r.ca_id || r.ca) add("CA", r.ca_id, r.ca, !!r.ca_dh);
    if (r.fo_id || r.fo) add("FO", r.fo_id, r.fo, !!r.fo_dh);
    for (const f of (r.fas || [])) add("FA", f.id, f.name, !!f.dh);
  }}

  // Sort: operating CA, FO, FA first; then DH CA, DH FO, DH FA
  const seatOrder = {{ CA: 0, FO: 1, FA: 2 }};
  order.sort((a, b) => {{
    const da = a.dh ? 1 : 0;
    const db = b.dh ? 1 : 0;
    if (da !== db) return da - db;
    return (seatOrder[a.role] ?? 9) - (seatOrder[b.role] ?? 9);
  }});
  return order;
}}

function renderCrewCell(r, key) {{
  const entries = buildCrewEntries(r);
  const isOpen = expandedCrew.has(key);
  if (!entries.length) {{
    return `<span class="crew-btn empty" title="No crew assigned">—</span>`;
  }}
  const label = isOpen ? `Crew ▾ (${{entries.length}})` : `Crew ▸ (${{entries.length}})`;
  let html = `<button type="button" class="crew-btn" data-crew-expand="${{esc(key)}}" title="Show/hide crew">${{label}}</button>`;
  if (isOpen) {{
    const rows = entries.map(e => {{
      const nameHtml = e.id
        ? `<span class="crew-link" data-crew="${{esc(e.id)}}" title="Show itinerary">${{esc(e.name)}}</span>`
        : `<span>${{esc(e.name)}}</span>`;
      return `<div class="crew-stack-row">${{rolePillHtml(e.role, e.dh)}}${{nameHtml}}</div>`;
    }}).join("");
    html += `<div class="crew-stack">${{rows}}</div>`;
  }}
  return html;
}}

function formatSourceCrew(s) {{
  const bits = [];
  const srcDh = !!s.deadhead;
  if (s.ca) {{
    const name = (s.ca || "").split(" (")[0];
    const dh = !!(s.ca_dh || srcDh);
    bits.push(`${{rolePillHtml("CA", dh)}} <span class="crew-link" data-crew="${{esc(s.ca_id)}}">${{esc(name)}}</span>`);
  }}
  if (s.fo) {{
    const name = (s.fo || "").split(" (")[0];
    const dh = !!(s.fo_dh || srcDh);
    bits.push(`${{rolePillHtml("FO", dh)}} <span class="crew-link" data-crew="${{esc(s.fo_id)}}">${{esc(name)}}</span>`);
  }}
  for (const f of (s.fas || [])) {{
    const dh = !!(f.dh || srcDh);
    bits.push(`${{rolePillHtml("FA", dh)}} <span class="crew-link" data-crew="${{esc(f.id)}}">${{esc(f.name)}}</span>`);
  }}
  return bits.length ? bits.join(` <span class="fa-sep">·</span> `) : `<span class="muted">—</span>`;
}}

function renderSourcesDetail(r) {{
  const sources = r.sources || [];
  if (sources.length < 2) return "";
  const rows = sources.map(s => {{
    const pkey = pairingKey(s.pairing, s.report_date);
    return `<tr>
      <td><span class="pairing-id" data-pairing="${{esc(pkey)}}" title="Open pairing viewer">${{esc(s.pairing)}}</span></td>
      <td>${{formatSourceCrew(s)}}</td>
    </tr>`;
  }}).join("");
  return `<tr class="detail-row"><td colspan="14">
    <div class="muted" style="margin-bottom:0.35rem;font-size:0.75rem;">
      Merged from <strong>${{sources.length}}</strong> pairings — click a pairing name to open the viewer
    </div>
    <table class="sources-table">
      <thead>
        <tr>
          <th>Pairing</th>
          <th>Crew</th>
        </tr>
      </thead>
      <tbody>${{rows}}</tbody>
    </table>
  </td></tr>`;
}}

// ── Route map (Leaflet) ──────────────────────────────────────────
let routeMap = null;
let mapLayer = null;
let mapReady = false;
let mapShouldFit = true;

function initMap() {{
  if (typeof L === "undefined") {{
    console.warn("Leaflet failed to load — route map disabled");
    document.getElementById("mapStats").textContent = "Map library unavailable (offline?)";
    return;
  }}
  routeMap = L.map("routeMap", {{
    zoomControl: true,
    attributionControl: true,
    worldCopyJump: true,
  }}).setView([39.5, -86.0], 5);

  L.tileLayer("https://{{s}}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}{{r}}.png", {{
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OSM</a> &copy; <a href="https://carto.com/">CARTO</a>',
    subdomains: "abcd",
    maxZoom: 18,
  }}).addTo(routeMap);

  mapLayer = L.layerGroup().addTo(routeMap);
  mapReady = true;
  // Leaflet needs a size refresh after layout
  setTimeout(() => routeMap.invalidateSize(), 50);
}}

function airportLatLng(code) {{
  const c = AIRPORTS[(code || "").toUpperCase()];
  if (!c || c.length < 2) return null;
  return L.latLng(c[0], c[1]);
}}

/** Spherical interpolation for a gentle great-circle arc. */
function greatCircleLatLngs(a, b, n) {{
  n = n || 24;
  const toRad = Math.PI / 180;
  const toDeg = 180 / Math.PI;
  const lat1 = a.lat * toRad, lon1 = a.lng * toRad;
  const lat2 = b.lat * toRad, lon2 = b.lng * toRad;
  const d = 2 * Math.asin(Math.sqrt(
    Math.sin((lat2 - lat1) / 2) ** 2 +
    Math.cos(lat1) * Math.cos(lat2) * Math.sin((lon2 - lon1) / 2) ** 2
  ));
  if (!isFinite(d) || d < 1e-9) return [a, b];
  const pts = [];
  for (let i = 0; i <= n; i++) {{
    const f = i / n;
    const A = Math.sin((1 - f) * d) / Math.sin(d);
    const B = Math.sin(f * d) / Math.sin(d);
    const x = A * Math.cos(lat1) * Math.cos(lon1) + B * Math.cos(lat2) * Math.cos(lon2);
    const y = A * Math.cos(lat1) * Math.sin(lon1) + B * Math.cos(lat2) * Math.sin(lon2);
    const z = A * Math.sin(lat1) + B * Math.sin(lat2);
    pts.push(L.latLng(Math.atan2(z, Math.sqrt(x * x + y * y)) * toDeg, Math.atan2(y, x) * toDeg));
  }}
  return pts;
}}

function airportIcon(code, kind) {{
  const cls = kind === "hub" ? "airport-marker hub"
    : kind === "path" ? "airport-marker path-stop"
    : "airport-marker";
  return L.divIcon({{
    className: "",
    html: `<div class="${{cls}}">${{esc(code)}}</div>`,
    iconSize: [1, 1],
    iconAnchor: [12, 10],
  }});
}}

function filterByAirport(code) {{
  const search = document.getElementById("search");
  search.value = (code || "").toUpperCase();
  render();
}}

/** Draw ordered path legs (crew / aircraft / pairing itinerary). Returns bounds. */
function drawMapPath(legs) {{
  const bounds = [];
  let routeCount = 0;
  const stopOrder = [];
  let lastCode = "";
  for (const r of legs) {{
    const dep = (r.dep || "").toUpperCase();
    const arr = (r.arr || "").toUpperCase();
    const a = airportLatLng(dep);
    const b = airportLatLng(arr);
    if (!a || !b) continue;
    const isDh = !!r.deadhead || r.aircraft_kind === "oal_dh";
    const color = isDh ? "#a78bfa" : "#22d3ee";
    const weight = isDh ? 2 : 3;
    const dash = isDh ? "6 4" : null;
    const arc = greatCircleLatLngs(a, b, 20);
    L.polyline(arc, {{
      color, weight, opacity: 0.9, dashArray: dash, lineJoin: "round",
    }}).bindPopup(
      `<strong>${{esc(r.flight)}}</strong> ${{esc(dep)}}→${{esc(arr)}}<br>` +
      `${{esc(r.date_label || "")}} ${{esc(r.depart || "")}}–${{esc(r.arrive || "")}}` +
      (isDh ? "<br>Deadhead" : "") +
      (r.aircraft ? `<br>Ac ${{esc(r.aircraft)}}` : "")
    ).addTo(mapLayer);
    routeCount++;
    if (dep !== lastCode) {{
      stopOrder.push(dep);
      lastCode = dep;
    }}
    stopOrder.push(arr);
    lastCode = arr;
    bounds.push(a, b);
  }}
  const seenStop = new Set();
  let airportCount = 0;
  for (const code of stopOrder) {{
    if (seenStop.has(code)) continue;
    seenStop.add(code);
    const ll = airportLatLng(code);
    if (!ll) continue;
    L.marker(ll, {{ icon: airportIcon(code, "path") }})
      .bindPopup(`<strong>${{esc(code)}}</strong><br>Click to filter table`)
      .on("click", () => filterByAirport(code))
      .addTo(mapLayer);
    airportCount++;
  }}
  return {{ bounds, routeCount, airportCount }};
}}

function updateMap(rows) {{
  if (!mapReady || !mapLayer) return;
  mapLayer.clearLayers();

  const modeEl = document.getElementById("mapMode");
  const statsEl = document.getElementById("mapStats");
  const crew = document.getElementById("crewFilter").value;
  const aircraft = document.getElementById("aircraftFilter").value;
  const pairingKeySel = document.getElementById("pairingFilter").value;
  const pairingObj = pairingKeySel ? PAIRINGS[pairingKeySel] : null;

  // Pairing selection wins: show only that pairing's path
  const pathMode = !!(pairingObj || crew || aircraft);
  let modeLabel = "Network";
  if (pairingObj) modeLabel = "Pairing path";
  else if (aircraft) modeLabel = "Aircraft path";
  else if (crew) modeLabel = "Crew path";
  modeEl.textContent = modeLabel;
  modeEl.className = pathMode ? "map-mode path" : "map-mode";

  let bounds = [];
  let routeCount = 0;
  let airportCount = 0;

  if (pairingObj) {{
    // Use catalog legs for the selected pairing only (not the full board filter)
    const pathLegs = (pairingObj.legs || []).slice();
    const drawn = drawMapPath(pathLegs);
    bounds = drawn.bounds;
    routeCount = drawn.routeCount;
    airportCount = drawn.airportCount;
    const name = pairingObj.pairing || pairingKeySel;
    statsEl.textContent = routeCount
      ? `${{esc(name)}} · ${{routeCount}} legs · ${{airportCount}} airports`
      : `${{esc(name)}} · no mappable legs`;
  }} else if (pathMode) {{
    // Ordered itinerary path for selected crew or aircraft
    const ordered = rows.slice().sort((a, b) => (a.sort || "").localeCompare(b.sort || ""));
    const drawn = drawMapPath(ordered);
    bounds = drawn.bounds;
    routeCount = drawn.routeCount;
    airportCount = drawn.airportCount;
    statsEl.textContent = routeCount
      ? `${{routeCount}} legs · ${{airportCount}} airports`
      : "No mappable legs in this itinerary";
  }} else {{
    // Network: aggregate unique city-pairs, weight by count
    const routeMap_ = new Map(); // "DEP|ARR" -> {{count, dhCount, oalCount}}
    const airportHits = new Map();
    for (const r of rows) {{
      const dep = (r.dep || "").toUpperCase();
      const arr = (r.arr || "").toUpperCase();
      if (!dep || !arr || dep === arr) continue;
      if (!airportLatLng(dep) || !airportLatLng(arr)) continue;
      const key = dep + "|" + arr;
      let rec = routeMap_.get(key);
      if (!rec) {{
        rec = {{ dep, arr, count: 0, dhCount: 0, oalCount: 0 }};
        routeMap_.set(key, rec);
      }}
      rec.count++;
      if (r.deadhead) rec.dhCount++;
      if (r.aircraft_kind === "oal_dh") rec.oalCount++;
      airportHits.set(dep, (airportHits.get(dep) || 0) + 1);
      airportHits.set(arr, (airportHits.get(arr) || 0) + 1);
    }}

    let maxCount = 1;
    for (const rec of routeMap_.values()) if (rec.count > maxCount) maxCount = rec.count;

    for (const rec of routeMap_.values()) {{
      const a = airportLatLng(rec.dep);
      const b = airportLatLng(rec.arr);
      if (!a || !b) continue;
      const t = rec.count / maxCount;
      const weight = 1.2 + t * 4.5;
      const opacity = 0.25 + t * 0.55;
      // Purple if mostly DH, cyan otherwise, orange if OAL-heavy
      let color = "#22d3ee";
      if (rec.oalCount / rec.count >= 0.5) color = "#fb923c";
      else if (rec.dhCount / rec.count >= 0.5) color = "#a78bfa";
      const arc = greatCircleLatLngs(a, b, 18);
      L.polyline(arc, {{
        color, weight, opacity, lineJoin: "round", interactive: true,
      }}).bindPopup(
        `<strong>${{esc(rec.dep)}} → ${{esc(rec.arr)}}</strong><br>` +
        `${{rec.count}} leg${{rec.count === 1 ? "" : "s"}} in filter` +
        (rec.dhCount ? `<br>${{rec.dhCount}} deadhead` : "") +
        (rec.oalCount ? `<br>${{rec.oalCount}} OAL metal` : "")
      ).addTo(mapLayer);
      bounds.push(a, b);
      routeCount++;
    }}

    // Airport markers — hubs get amber style
    const hits = [...airportHits.entries()].sort((a, b) => b[1] - a[1]);
    const hubCut = hits.length ? hits[Math.min(7, hits.length - 1)][1] : 0;
    for (const [code, n] of hits) {{
      const ll = airportLatLng(code);
      if (!ll) continue;
      const kind = n >= hubCut && n >= 10 ? "hub" : "normal";
      L.marker(ll, {{ icon: airportIcon(code, kind) }})
        .bindPopup(
          `<strong>${{esc(code)}}</strong><br>${{n}} leg touch(es)<br>` +
          `<span class="muted">Click marker to filter table</span>`
        )
        .on("click", () => filterByAirport(code))
        .addTo(mapLayer);
      bounds.push(ll);
      airportCount++;
    }}

    statsEl.textContent = rows.length
      ? `${{routeCount}} routes · ${{airportCount}} airports · ${{rows.length}} legs`
      : "No legs in current filter";
  }}

  if (mapShouldFit && bounds.length) {{
    try {{
      routeMap.fitBounds(L.latLngBounds(bounds).pad(0.12), {{ maxZoom: 8, animate: false }});
    }} catch (e) {{ /* ignore empty bounds */ }}
  }}
  mapShouldFit = false;
  setTimeout(() => {{ if (routeMap) routeMap.invalidateSize(); }}, 30);
}}

function render() {{
  const rows = filtered();
  const tbody = document.getElementById("tbody");
  updateBanner(rows);
  updateMap(rows);

  if (!rows.length) {{
    tbody.innerHTML = '<tr><td colspan="12" class="empty">No legs match filters.</td></tr>';
  }} else {{
    const parts = [];
    for (const r of rows) {{
      const key = legExpandKey(r);
      const crewKey = legCrewKey(r);
      const sources = r.sources || [];
      const isMerged = !!(r.merged || sources.length > 1);
      const isOpen = expandedLegs.has(key);

      let acCell;
      if (r.aircraft_kind === "oal_dh") {{
        acCell = `<span class="ac oal" title="Deadhead on ${{esc(r.aircraft)}} metal (not company aircraft)">${{esc(r.aircraft)}}</span>`;
      }} else if (r.aircraft) {{
        acCell = `<span class="ac" data-aircraft="${{esc(r.aircraft)}}" title="Show all flights for aircraft ${{esc(r.aircraft)}}">${{esc(r.aircraft)}}</span>`;
      }} else {{
        acCell = `<span class="muted">—</span>`;
      }}

      let dhBadge = "";
      if (r.aircraft_kind === "oal_dh") {{
        dhBadge = `<span class="dh oal">DH·${{esc(r.aircraft)}}</span>`;
      }} else if (r.deadhead) {{
        dhBadge = `<span class="dh">DH</span>`;
      }}
      // When Live filter is on, every row is live; still tag for clarity
      if (document.getElementById("liveOnly").checked) {{
        dhBadge = `<span class="dh live">LIVE</span>` + (dhBadge ? " " + dhBadge : "");
      }}

      const expandBtn = isMerged
        ? `<button type="button" class="expand-btn" data-expand="${{esc(key)}}" title="Show original pairings">${{isOpen ? "▼" : "▶"}}</button>`
        : `<button type="button" class="expand-btn solo" tabindex="-1" aria-hidden="true">▶</button>`;
      const mergeBadge = isMerged
        ? `<span class="merge-badge" title="Merged from ${{sources.length}} pairings">×${{sources.length}}</span>`
        : "";

      parts.push(`<tr>
        <td class="expand-cell">${{expandBtn}}</td>
        <td>${{esc(r.date_label)}} <span class="muted">${{esc(r.date)}}</span></td>
        <td>${{esc(r.dow)}}</td>
        <td class="dep">${{esc(r.depart)}}</td>
        <td class="arr">${{esc(r.arrive)}}</td>
        <td class="flt">${{esc(r.flight)}}${{mergeBadge}}</td>
        <td class="route">${{esc(r.dep)}}<span class="arrow">→</span>${{esc(r.arr)}}</td>
        <td>${{acCell}}</td>
        <td class="muted">${{esc(r.block)}}</td>
        <td class="col-pairing"><span class="pairing-id" data-pairing="${{esc(pairingKey(r.pairing, r.report_date))}}" title="Open pairing viewer">${{esc(r.pairing)}}</span></td>
        <td class="col-crew">${{renderCrewCell(r, crewKey)}}</td>
        <td>${{dhBadge}}</td>
      </tr>`);
      if (isMerged && isOpen) {{
        parts.push(renderSourcesDetail(r));
      }}
    }}
    tbody.innerHTML = parts.join("");

    tbody.querySelectorAll("[data-aircraft]").forEach(el => {{
      el.addEventListener("click", () => setAircraft(el.getAttribute("data-aircraft")));
    }});
    tbody.querySelectorAll("[data-crew]").forEach(el => {{
      el.addEventListener("click", () => setCrew(el.getAttribute("data-crew")));
    }});
    tbody.querySelectorAll("[data-expand]").forEach(el => {{
      el.addEventListener("click", (e) => {{
        e.stopPropagation();
        const k = el.getAttribute("data-expand");
        if (expandedLegs.has(k)) expandedLegs.delete(k);
        else expandedLegs.add(k);
        render();
      }});
    }});
    tbody.querySelectorAll("[data-crew-expand]").forEach(el => {{
      el.addEventListener("click", (e) => {{
        e.stopPropagation();
        const k = el.getAttribute("data-crew-expand");
        if (expandedCrew.has(k)) expandedCrew.delete(k);
        else expandedCrew.add(k);
        render();
      }});
    }});
    tbody.querySelectorAll("[data-pairing]").forEach(el => {{
      el.addEventListener("click", (e) => {{
        e.stopPropagation();
        openPairing(el.getAttribute("data-pairing"));
      }});
    }});
  }}

  const companyAc = new Set(
    rows.filter(r => r.aircraft_kind === "company" && r.aircraft).map(r => r.aircraft)
  );
  document.getElementById("kpiLegs").textContent = rows.length.toLocaleString();
  document.getElementById("kpiFlights").textContent = new Set(
    rows.map(r => r.flight + "|" + r.date + "|" + r.dep + "|" + r.depart)
  ).size.toLocaleString();
  document.getElementById("kpiAircraft").textContent = companyAc.size.toLocaleString();
  document.getElementById("kpiPairings").textContent = new Set(
    rows.map(r => r.base + ":" + r.pairing + ":" + r.report_date)
  ).size.toLocaleString();
  document.getElementById("kpiBases").textContent = new Set(rows.map(r => r.base)).size.toLocaleString();
  document.getElementById("kpiWindow").textContent = rows.length
    ? (rows[0].depart + "–" + rows[rows.length - 1].depart)
    : "—";
}}

let lastLiveRenderMin = -1;
function tick() {{
  const now = new Date();
  document.getElementById("clock").textContent = now.toLocaleString();
  // While "Live" is on, refresh once a minute so the list tracks airborne legs
  if (document.getElementById("liveOnly").checked) {{
    const minKey = now.getFullYear() * 1e8 + (now.getMonth() + 1) * 1e6
      + now.getDate() * 1e4 + now.getHours() * 100 + now.getMinutes();
    if (minKey !== lastLiveRenderMin) {{
      lastLiveRenderMin = minKey;
      render();
    }}
  }}
}}

initFilters();

document.getElementById("aircraftFilter").addEventListener("change", () => {{
  if (document.getElementById("aircraftFilter").value) {{
    document.getElementById("crewFilter").value = "";
    document.getElementById("crewSearch").value = "";
    updateCrewHint("");
    document.getElementById("dateFilter").value = "";
  }}
  render();
}});
const crewSearchEl = document.getElementById("crewSearch");
crewSearchEl.addEventListener("input", () => applyCrewSearch(false));
crewSearchEl.addEventListener("change", () => applyCrewSearch(true)); // datalist pick
crewSearchEl.addEventListener("keydown", (e) => {{
  if (e.key === "Enter") {{
    e.preventDefault();
    applyCrewSearch(true);
  }}
  if (e.key === "Escape") {{
    document.getElementById("crewSearch").value = "";
    document.getElementById("crewFilter").value = "";
    updateCrewHint("");
    render();
  }}
}});
["dateFilter","baseFilter","search","hideDh","liveOnly"].forEach(id => {{
  document.getElementById(id).addEventListener("input", render);
  document.getElementById(id).addEventListener("change", render);
}});
document.getElementById("liveOnly").addEventListener("change", () => {{
  // Prefer today's date when turning Live on (if present in scrape)
  if (document.getElementById("liveOnly").checked) {{
    const today = new Date().toISOString().slice(0, 10);
    const df = document.getElementById("dateFilter");
    if (DATES.includes(today)) df.value = today;
    lastLiveRenderMin = -1; // force refresh on next tick
    mapShouldFit = true;
    render(); // re-run after date snap (forEach render may have used old date)
  }} else {{
    mapShouldFit = true;
  }}
}});
document.getElementById("clearItinerary").addEventListener("click", clearItinerary);
document.getElementById("bannerClear").addEventListener("click", clearItinerary);
document.getElementById("pairingFilter").addEventListener("change", () => {{
  const key = document.getElementById("pairingFilter").value;
  if (key) openPairing(key);
  else closePairing();
}});
document.getElementById("pvClose").addEventListener("click", closePairing);

// Map / board vertical split resize
const MAP_H_KEY = "rpaFlightBoardMapH";
const MAP_H_MIN = 80;
const MAP_H_DEFAULT = 280;

function applyMapHeight(px) {{
  const mapEl = document.getElementById("routeMap");
  const split = document.getElementById("mainSplit");
  if (!mapEl || !split) return;
  const splitH = split.getBoundingClientRect().height;
  const handleH = 10;
  const boardMin = 100;
  const maxH = Math.max(MAP_H_MIN, splitH - handleH - boardMin);
  const h = Math.round(Math.min(maxH, Math.max(MAP_H_MIN, px)));
  mapEl.style.height = h + "px";
  try {{ localStorage.setItem(MAP_H_KEY, String(h)); }} catch (e) {{ /* ignore */ }}
  if (routeMap) setTimeout(() => routeMap.invalidateSize(), 0);
  return h;
}}

function initSplitResize() {{
  const handle = document.getElementById("splitHandle");
  const mapEl = document.getElementById("routeMap");
  if (!handle || !mapEl) return;

  let saved = MAP_H_DEFAULT;
  try {{
    const v = parseInt(localStorage.getItem(MAP_H_KEY) || "", 10);
    if (v >= MAP_H_MIN) saved = v;
  }} catch (e) {{ /* ignore */ }}
  applyMapHeight(saved);

  let dragging = false;
  let startY = 0;
  let startH = 0;

  const onMove = (clientY) => {{
    if (!dragging) return;
    const delta = clientY - startY;
    applyMapHeight(startH + delta);
  }};
  const onUp = () => {{
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("resizing");
    window.removeEventListener("pointermove", onPtrMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    if (routeMap) {{
      routeMap.invalidateSize();
    }}
  }};
  const onPtrMove = (e) => onMove(e.clientY);

  handle.addEventListener("pointerdown", (e) => {{
    if (document.getElementById("mapPanel").classList.contains("collapsed")) return;
    e.preventDefault();
    dragging = true;
    startY = e.clientY;
    startH = mapEl.getBoundingClientRect().height;
    document.body.classList.add("resizing");
    window.addEventListener("pointermove", onPtrMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  }});

  // Keyboard resize when handle focused
  handle.addEventListener("keydown", (e) => {{
    if (document.getElementById("mapPanel").classList.contains("collapsed")) return;
    const step = e.shiftKey ? 40 : 16;
    const cur = mapEl.getBoundingClientRect().height;
    if (e.key === "ArrowUp") {{ e.preventDefault(); applyMapHeight(cur - step); }}
    if (e.key === "ArrowDown") {{ e.preventDefault(); applyMapHeight(cur + step); }}
  }});

  window.addEventListener("resize", () => {{
    const cur = mapEl.getBoundingClientRect().height;
    if (cur > 0) applyMapHeight(cur);
  }});
}}

// Map controls
document.getElementById("mapToggle").addEventListener("click", () => {{
  const panel = document.getElementById("mapPanel");
  const split = document.getElementById("mainSplit");
  const btn = document.getElementById("mapToggle");
  panel.classList.toggle("collapsed");
  const hidden = panel.classList.contains("collapsed");
  split.classList.toggle("map-hidden", hidden);
  btn.textContent = hidden ? "Show map" : "Hide map";
  if (!hidden && routeMap) {{
    setTimeout(() => {{
      routeMap.invalidateSize();
      mapShouldFit = true;
      updateMap(filtered());
    }}, 40);
  }}
}});
document.getElementById("mapFit").addEventListener("click", () => {{
  mapShouldFit = true;
  updateMap(filtered());
}});

// Refit map when itinerary focus changes
const _setAircraft = setAircraft;
setAircraft = function(id) {{
  mapShouldFit = true;
  _setAircraft(id);
}};
const _setCrew = setCrew;
setCrew = function(id) {{
  mapShouldFit = true;
  _setCrew(id);
}};
const _clearItinerary = clearItinerary;
clearItinerary = function() {{
  mapShouldFit = true;
  _clearItinerary();
}};

initMap();
initSplitResize();
mapShouldFit = true;
render();
tick();
setInterval(tick, 1000);
</script>
</body>
</html>
"""


def main() -> None:
    src = next((p for p in SRC_CANDIDATES if p.is_file()), None)
    if not src:
        raise SystemExit(
            "Missing pairings JSON. Run scrape_pairings.py first "
            f"(looked for: {', '.join(p.name for p in SRC_CANDIDATES)})"
        )
    print(f"Reading {src.name} …")
    data = json.loads(src.read_text(encoding="utf-8"))
    (
        rows,
        crew_list,
        aircraft_list,
        dates,
        bases,
        pairing_catalog,
        pairing_list,
    ) = build_rows(data)

    # Prefer scrape timestamp from JSON; fall back to JSON file mtime
    data_as_of = (data.get("as_of") or "").strip()
    if not data_as_of:
        data_as_of = datetime.fromtimestamp(src.stat().st_mtime).isoformat(
            timespec="seconds"
        )
    board_built = datetime.now().isoformat(timespec="seconds")
    source_label = src.name
    if data.get("start_date") and data.get("end_date"):
        source_label += f" · window {data['start_date']}→{data['end_date']}"
    if data.get("bcid"):
        source_label += f" · BCID {data['bcid']}"
    # Prefer sidecar meta for accurate scrape duration (includes JSON write)
    meta_path = ROOT / "scrape_meta.json"
    scrape_dur = data.get("scrape_duration_human") or ""
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("scrape_duration_human"):
                scrape_dur = meta["scrape_duration_human"]
            elif meta.get("scrape_duration_seconds") is not None:
                scrape_dur = f"{meta['scrape_duration_seconds']}s"
            if meta.get("as_of") and not data_as_of:
                data_as_of = meta["as_of"]
        except (OSError, json.JSONDecodeError):
            pass
    if not scrape_dur and data.get("scrape_duration_seconds") is not None:
        scrape_dur = f"{data['scrape_duration_seconds']}s"

    airport_db = load_airport_db()
    airports = airports_for_rows(rows, airport_db)

    html = render_html(
        rows,
        crew_list,
        aircraft_list,
        dates,
        bases,
        pairing_catalog=pairing_catalog,
        pairing_list=pairing_list,
        data_as_of=data_as_of,
        board_built=board_built,
        data_source=source_label,
        scrape_duration=scrape_dur,
        airports=airports,
    )
    OUT.write_text(html, encoding="utf-8")

    company = sum(1 for r in rows if r["aircraft_kind"] == "company")
    oal = sum(1 for r in rows if r["aircraft_kind"] == "oal_dh")
    print(f"Wrote {OUT}")
    print(f"Data scraped: {data_as_of}")
    print(f"Board built:  {board_built}")
    print(f"Legs: {len(rows)}  company-aircraft legs: {company}  OAL DH legs: {oal}")
    print(f"Aircraft picker options: {len(aircraft_list)}")
    print(f"Crew picker options: {len(crew_list)}")
    print(f"Map airports embedded: {len(airports)}")
    print(f"Size: {OUT.stat().st_size / 1024:.0f} KB")
    if data.get("start_date"):
        print(
            f"Scrape window: {data.get('start_date')} → {data.get('end_date')}  "
            f"BCID={data.get('bcid')}"
        )
    subprocess.run(["open", str(OUT)], check=False)


if __name__ == "__main__":
    main()
