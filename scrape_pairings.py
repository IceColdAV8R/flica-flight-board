#!/usr/bin/env python3
"""
Scrape FLICA assigned pairings (all bases) using the Sort All Pairings flow.

Steps (per current instructions):
  1. Log in
  2. Open the *last* "View or Print Pairings" link on the main menu
  3. Select Base/Equipment/Position = ALL (CC=ALL)
  4. Sort All Pairings with:
       from = today − 5 days (YYYYMMDD)
       to   = tomorrow      (YYYYMMDD)
  5. Parse HTML → pairings-all-bases.json

Credentials: FLICA_USER_ID / FLICA_PASSWORD env vars, or defaults for local use.

Kill switch: scraping is OFF by default. Set FLICA_SCRAPER_ENABLED=1 in .env
(or export it) to resume. Remove/set to 0 to pause again without deleting cron.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent

# Temporarily off — cron/manual runs exit immediately until re-enabled via env.
_SCRAPER_ENABLED_DEFAULT = False


def scraper_enabled() -> bool:
    """Return whether FLICA scraping should run.

    FLICA_SCRAPER_ENABLED overrides the in-code default:
      1/true/yes/on  → run
      0/false/no/off → skip
      unset          → _SCRAPER_ENABLED_DEFAULT (currently False)
    """
    raw = (
        os.environ.get("FLICA_SCRAPER_ENABLED")
        or _parse_env_file(ROOT / ".env").get("FLICA_SCRAPER_ENABLED")
        or _parse_env_file(Path.cwd() / ".env").get("FLICA_SCRAPER_ENABLED")
        or ""
    ).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return _SCRAPER_ENABLED_DEFAULT


def _parse_env_file(path: Path) -> dict[str, str]:
    """Minimal .env reader (handles quotes; # only starts comments outside quotes)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def load_credentials() -> tuple[str, str, Path | None]:
    """
    Load FLICA credentials from (in order):
      1. Process environment
      2. .env next to this script
      3. .env in the current working directory
    """
    env_path = ROOT / ".env"
    cwd_env = Path.cwd() / ".env"

    # python-dotenv if available (override so empty shell vars don't block)
    try:
        from dotenv import load_dotenv

        if env_path.is_file():
            load_dotenv(env_path, override=True)
        elif cwd_env.is_file():
            load_dotenv(cwd_env, override=True)
    except ImportError:
        pass

    file_vals: dict[str, str] = {}
    used: Path | None = None
    for candidate in (env_path, cwd_env):
        if candidate.is_file():
            file_vals = _parse_env_file(candidate)
            used = candidate
            break

    user = (
        os.environ.get("FLICA_USER_ID")
        or os.environ.get("FLICA_USER")
        or file_vals.get("FLICA_USER_ID")
        or file_vals.get("FLICA_USER")
        or ""
    ).strip()
    password = (
        os.environ.get("FLICA_PASSWORD")
        or os.environ.get("FLICA_PASS")
        or file_vals.get("FLICA_PASSWORD")
        or file_vals.get("FLICA_PASS")
        or ""
    )
    # Don't strip password — only ends; leading/trailing spaces rare but possible
    if password is not None:
        password = str(password)
        if password.startswith(("'", '"')) and password.endswith(("'", '"')):
            password = password[1:-1]

    return user, password, used


USER_ID = ""
PASSWORD = ""
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
LOGIN_URL = "https://www.flica.net/ui/public/login/index.html"
LOGON = "https://www.flica.net/public/flicaLogon.cgi"
OUT_JSON = ROOT / "pairings-all-bases.json"
OUT_RAW = ROOT / "all_bases_sorted.html"

DAY_RE = re.compile(r"^(MO|TU|WE|TH|FR|SA|SU)$", re.I)
PAIR_RE = re.compile(
    r"(?:Pairing\s*#\s*)?([A-Z][A-Z0-9]{2,8})\s*:\s*(\d{2}[A-Z]{3})\s*$", re.I
)


@dataclass
class Crew:
    position: str
    employee_id: str
    name: str


@dataclass
class Leg:
    day_of_week: str
    day: str
    deadhead: str
    flight_number: str
    city_pair: str
    depart: str
    arrive: str
    block: str
    ground: str
    other_airline: str


@dataclass
class Pairing:
    pairing_id: str
    report_date: str
    frequency: str
    base_report: str
    operates: str
    base: str
    equip: str
    positions: str
    duty_end: str
    tafb: str
    legs: list[Leg] = field(default_factory=list)
    crew: list[Crew] = field(default_factory=list)


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def login(session: requests.Session) -> str:
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    session.get(LOGIN_URL, timeout=45)
    r = session.post(
        LOGON,
        data={"UserId": USER_ID, "Password": PASSWORD, "RememberMe": "true"},
        headers={
            "Referer": LOGIN_URL,
            "Origin": "https://www.flica.net",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=45,
    )
    r.raise_for_status()
    m = re.search(r"top\.location\s*=\s*['\"]([^'\"]+)['\"]", r.text)
    if not m:
        raise SystemExit("Login failed — no portal redirect")
    host = re.search(r"https?://([^/]+)", m.group(1))
    portal = f"https://{host.group(1)}" if host else "https://rpa.flica.net"
    menu = session.get(urljoin(portal, "/online/mainmenu.cgi"), timeout=45)
    menu.raise_for_status()
    return portal, menu.text


def last_view_or_print_bcid(menu_html: str) -> tuple[str, str]:
    """Last 'View or Print Pairings' link on the main menu."""
    paths = re.findall(
        r'"(/(?:full/)?pdpairingdetail\.cgi\?[^"]*BCID=([^"&]+)[^"]*)"',
        menu_html,
        re.I,
    )
    if not paths:
        raise SystemExit("No View or Print Pairings links found on main menu")
    path, bcid = paths[-1]
    return bcid, path


def fetch_all_pairings_html(
    session: requests.Session,
    portal: str,
    bcid: str,
    start_yyyymmdd: str,
    end_yyyymmdd: str,
) -> str:
    # Shell
    session.get(
        urljoin(portal, f"/full/pdpairingdetail.cgi?WAIT=YES&BCID={bcid}"),
        headers={"Referer": urljoin(portal, "/online/mainmenu.cgi")},
        timeout=60,
    )
    # Base/Equipment/Position = ALL
    print("  Loading Base/Equipment/Position = ALL …")
    inp = session.get(
        urljoin(portal, f"/full/Pduserinput.cgi?BCID={bcid}&CC=ALL"),
        timeout=180,
    )
    inp.raise_for_status()
    print(f"  pduserinput ALL: {len(inp.text):,} bytes")

    # Detail frame
    session.get(
        urljoin(portal, f"/full/pddetail.cgi?bcid={bcid}&cfg=1&cc=ALL"),
        timeout=120,
    )

    # Sort All Pairings with date window (empty sort opts = show all)
    post_url = urljoin(
        portal,
        f"/full/pddetail.cgi?WithSorting=YES&bFromOT=1&BCID={bcid}&CC=ALL&SortOperation=0",
    )
    data = [
        ("PairNo", ""),
        ("LineNo", ""),
        ("LinesPerPage", "200"),
        ("fontsize", "8"),
        ("ftype", "0"),
        ("AllPairingFlag", "1"),
        ("Group", "0"),
        ("CSBID", "0"),
        ("InternalSelect", "0"),
        ("StartDate", start_yyyymmdd),
        ("EndDate", end_yyyymmdd),
        ("bydate", ""),
        ("bypid", ""),
    ]
    for _ in range(40):
        data.append(("OptOrder", ""))

    print(f"  Sort All Pairings {start_yyyymmdd} → {end_yyyymmdd} …")
    r = session.post(post_url, data=data, timeout=300)
    r.raise_for_status()
    print(f"  detail HTML: {len(r.text):,} bytes")
    if "No pairings" in r.text and "Pairing #" not in r.text:
        raise SystemExit("Sort All returned no pairings")
    return r.text


def parse_legs(outer) -> tuple[list[Leg], str, str]:
    legs: list[Leg] = []
    duty_end = tafb = ""
    leg_table = None
    for table in outer.find_all("table"):
        header = table.find("tr", class_="main")
        if not header:
            continue
        headers = [
            clean(c.get_text(" ", strip=True)).upper() for c in header.find_all("td")
        ]
        if "FLTNO" in headers and "DPS-ARS" in headers:
            leg_table = table
            break
    if not leg_table:
        return legs, duty_end, tafb
    for tr in leg_table.find_all("tr"):
        classes = tr.get("class") or []
        class_str = " ".join(classes) if isinstance(classes, list) else str(classes)
        row_text = clean(tr.get_text(" ", strip=True))
        if "D-END" in row_text or "T.A.F.B" in row_text:
            de = re.search(r"D-END:\s*(\S+)", row_text, re.I)
            tf = re.search(r"T\.?A\.?F\.?B\.?:\s*(\S+)", row_text, re.I)
            if de:
                duty_end = de.group(1)
            if tf:
                tafb = tf.group(1)
            continue
        if "main" in class_str or "bold" in class_str:
            continue
        cells = [clean(c.get_text(" ", strip=True)) for c in tr.find_all("td")]
        if len(cells) < 9:
            continue
        if not DAY_RE.match(cells[0] or ""):
            if not (len(cells) > 4 and re.search(r"\d{3,4}", cells[4] or "")):
                continue
        if not cells[4] and not cells[5]:
            continue
        legs.append(
            Leg(
                day_of_week=cells[0],
                day=cells[1] if len(cells) > 1 else "",
                deadhead=cells[2] if len(cells) > 2 else "",
                flight_number=cells[4] if len(cells) > 4 else "",
                city_pair=cells[5] if len(cells) > 5 else "",
                depart=cells[6] if len(cells) > 6 else "",
                arrive=cells[7] if len(cells) > 7 else "",
                block=cells[8] if len(cells) > 8 else "",
                ground=cells[9] if len(cells) > 9 else "",
                other_airline=cells[10] if len(cells) > 10 else "",
            )
        )
    return legs, duty_end, tafb


def parse_crew(outer) -> list[Crew]:
    crew: list[Crew] = []
    for tr in outer.find_all("tr"):
        texts = [clean(c.get_text(" ", strip=True)) for c in tr.find_all("td")]
        i = 0
        while i < len(texts) - 2:
            pos = texts[i]
            if re.fullmatch(r"(CA|FO|FA|SP)", pos or "", re.I):
                emp, name = texts[i + 1], texts[i + 2]
                if re.fullmatch(r"\d{4,8}", emp or ""):
                    crew.append(Crew(pos.upper(), emp, name))
                    i += 3
                    continue
            i += 1
    seen: set[tuple[str, str]] = set()
    out: list[Crew] = []
    for c in crew:
        k = (c.position, c.employee_id)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def parse_pairings(html: str) -> list[Pairing]:
    print("  Parsing pairings from HTML …")
    soup = BeautifulSoup(html, "lxml")
    pairings: list[Pairing] = []
    seen: set[tuple[str, str]] = set()

    for td in soup.find_all("td"):
        raw = clean(td.get_text(" ", strip=True))
        m = PAIR_RE.match(raw)
        if not m:
            continue
        pid, rdate = m.group(1).upper(), m.group(2).upper()
        key = (pid, rdate)
        if key in seen:
            continue
        header_row = td.find_parent("tr")
        if not header_row:
            continue
        row = header_row
        outer = header_row.find_parent("table")
        if outer:
            needle = f"{pid} : {rdate}".upper()
            for tr in outer.find_all("tr"):
                t = clean(tr.get_text(" ", strip=True)).upper()
                if needle in t and ("REPT" in t or "OPERATES" in t or "ONLY" in t):
                    row = tr
                    break

        cells = [
            clean(c.get_text(" ", strip=True))
            for c in row.find_all("td", recursive=False)
        ]
        frequency = base_report = operates = ""
        for t in cells[1:]:
            u = t.upper()
            if u.startswith("BSE REPT") or u.startswith("REPT"):
                base_report = t
            elif u.startswith("OPERATES"):
                operates = t
            elif t and not frequency:
                frequency = t

        base = equip = positions = ""
        for sib in row.find_next_siblings("tr"):
            rt = clean(sib.get_text(" ", strip=True))
            if rt.startswith("Base/Equip"):
                be = re.search(r"Base/Equip:\s*(\S+)", rt, re.I)
                if be:
                    parts = be.group(1).split("/", 1)
                    base = parts[0]
                    equip = parts[1] if len(parts) > 1 else ""
                pos_cells = [
                    clean(c.get_text(" ", strip=True)) for c in sib.find_all("td")
                ]
                for pc in pos_cells:
                    if re.fullmatch(r"(CA|FO|FA|SP)\d{2}.*", pc, re.I):
                        positions = pc
                        break
                if not positions and len(pos_cells) > 1:
                    positions = pos_cells[1]
                break

        outer = row.find_parent("table")
        if not outer:
            continue
        legs, duty_end, tafb = parse_legs(outer)
        crew = parse_crew(outer)
        if not legs and not crew and not base_report:
            continue
        seen.add(key)
        pairings.append(
            Pairing(
                pairing_id=pid,
                report_date=rdate,
                frequency=frequency,
                base_report=base_report,
                operates=operates,
                base=base,
                equip=equip,
                positions=positions,
                duty_end=duty_end,
                tafb=tafb,
                legs=legs,
                crew=crew,
            )
        )
        if len(pairings) % 1000 == 0:
            print(f"    … {len(pairings)} pairings")
    return pairings


def main() -> int:
    global USER_ID, PASSWORD

    if not scraper_enabled():
        print(
            "FLICA scraper is OFF (FLICA_SCRAPER_ENABLED not set to 1).\n"
            "No login or network requests were made.\n"
            "To resume: set FLICA_SCRAPER_ENABLED=1 in .env (or export it), "
            "then re-run.",
            file=sys.stderr,
        )
        return 0

    USER_ID, PASSWORD, env_used = load_credentials()

    if not USER_ID or not PASSWORD:
        print(
            "Missing FLICA credentials.\n"
            f"  Looked for: {ROOT / '.env'}\n"
            f"  Also:       {Path.cwd() / '.env'}\n"
            f"  Found file: {env_used or '(none)'}\n"
            "Create a .env file next to scrape_pairings.py with:\n"
            "  FLICA_USER_ID=RPA625944\n"
            "  FLICA_PASSWORD='your_password_here'\n"
            "(Use single quotes around the password if it contains # characters.)",
            file=sys.stderr,
        )
        return 2

    print(f"Credentials loaded for {USER_ID}" + (f" from {env_used}" if env_used else ""))

    today = date.today()
    start = (today - timedelta(days=5)).strftime("%Y%m%d")
    end = (today + timedelta(days=1)).strftime("%Y%m%d")

    t0 = time.perf_counter()
    phases: dict[str, float] = {}

    print("Logging in …")
    t = time.perf_counter()
    session = requests.Session()
    portal, menu = login(session)
    phases["login"] = time.perf_counter() - t
    print(f"Portal: {portal}  ({phases['login']:.1f}s)")

    bcid, path = last_view_or_print_bcid(menu)
    print(f"Last View or Print Pairings: BCID={bcid}  {path}")
    print(f"Date window: {start} → {end} (today−5 → tomorrow)")

    t = time.perf_counter()
    html = fetch_all_pairings_html(session, portal, bcid, start, end)
    phases["fetch"] = time.perf_counter() - t
    print(f"  Fetch complete in {phases['fetch']:.1f}s")

    t = time.perf_counter()
    OUT_RAW.write_text(html, encoding="utf-8", errors="replace")
    phases["write_raw"] = time.perf_counter() - t
    print(f"  Wrote raw HTML → {OUT_RAW.name}  ({phases['write_raw']:.1f}s)")

    t = time.perf_counter()
    pairings = parse_pairings(html)
    phases["parse"] = time.perf_counter() - t
    print(
        f"Parsed {len(pairings)} pairings, "
        f"{sum(len(p.legs) for p in pairings)} legs  ({phases['parse']:.1f}s)"
    )
    print("Bases:", dict(Counter(p.base for p in pairings)))

    def _fmt_dur(seconds: float) -> str:
        if seconds < 60:
            return f"{seconds:.1f}s"
        s = int(round(seconds))
        m, sec = divmod(s, 60)
        if m < 60:
            return f"{m}m {sec:02d}s"
        h, m = divmod(m, 60)
        return f"{h}h {m:02d}m {sec:02d}s"

    # Build payload without final write time first; include phases so far
    as_of = datetime.now().isoformat(timespec="seconds")
    pre_write_total = time.perf_counter() - t0
    payload = {
        "source": "FLICA last View or Print Pairings · CC=ALL · Sort All Pairings",
        "note": (
            "Assigned-crew pairings for ALL bases. Date window: from = today−5 days, "
            "to = tomorrow (YYYYMMDD). OA AA/DL/UA = OAL deadhead metal."
        ),
        "as_of": as_of,
        "user_id": USER_ID,
        "bcid": bcid,
        "crew_class": "ALL",
        "start_date": start,
        "end_date": end,
        "pairing_count": len(pairings),
        "leg_count": sum(len(p.legs) for p in pairings),
        "scrape_duration_seconds": round(pre_write_total, 2),
        "scrape_duration_human": _fmt_dur(pre_write_total),
        "scrape_phases_seconds": {k: round(v, 2) for k, v in phases.items()},
        "pairings": [asdict(p) for p in pairings],
    }

    t = time.perf_counter()
    raw_json = json.dumps(payload)
    OUT_JSON.write_text(raw_json, encoding="utf-8")
    phases["write_json"] = time.perf_counter() - t
    total_s = time.perf_counter() - t0

    # Small sidecar with accurate totals (avoids rewriting 10MB+ JSON)
    meta = {
        "as_of": as_of,
        "scrape_duration_seconds": round(total_s, 2),
        "scrape_duration_human": _fmt_dur(total_s),
        "scrape_phases_seconds": {k: round(v, 2) for k, v in phases.items()},
        "pairing_count": len(pairings),
        "leg_count": sum(len(p.legs) for p in pairings),
        "bcid": bcid,
        "start_date": start,
        "end_date": end,
        "json_bytes": OUT_JSON.stat().st_size,
        "html_bytes": OUT_RAW.stat().st_size if OUT_RAW.is_file() else 0,
    }
    meta_path = ROOT / "scrape_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(f"Wrote {OUT_JSON} ({OUT_JSON.stat().st_size / 1e6:.1f} MB)")
    print(f"Wrote {meta_path.name}")
    print(f"Data as_of: {as_of}")
    print("--- Timing ---")
    print(f"  Login:      {_fmt_dur(phases['login'])}")
    print(f"  Fetch:      {_fmt_dur(phases['fetch'])}")
    print(f"  Write raw:  {_fmt_dur(phases['write_raw'])}")
    print(f"  Parse:      {_fmt_dur(phases['parse'])}")
    print(f"  Write JSON: {_fmt_dur(phases['write_json'])}")
    print(f"  TOTAL:     {_fmt_dur(total_s)}  ({total_s:.1f}s)")
    print("Next: run build_flight_board.py to refresh the flight board snapshot.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
