# FLICA Flight Board

Interactive flight board built from Republic Airways **assigned pairings** scraped from FLICA.

## Live board

**[Open the Flight Board](https://icecoldav8r.github.io/flica-flight-board/)**

(GitHub Pages serves `index.html`.)

## Features

- Merge legs across CA/FO/FA pairings with DH vs operating crew tags
- Filters: date, base, aircraft, crew search, pairing, free text, hide DH, **Live** (schedule airborne)
- Route map (Leaflet) with network / crew / aircraft / pairing paths
- Resizable map vs table split
- Pairing viewer and crew/aircraft itineraries

## Local use (Pi or Mac)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # add FLICA_USER_ID and FLICA_PASSWORD
# Scraper is OFF by default — set FLICA_SCRAPER_ENABLED=1 in .env to scrape
python3 scrape_pairings.py
python3 build_flight_board.py
# open flight-board.html  (also copies to index.html for Pages if you re-publish)
```

### Pause / resume scraping

`scrape_pairings.py` exits immediately unless `FLICA_SCRAPER_ENABLED=1` (env or `.env`).
Leave it unset/`0` to keep cron or manual runs from hitting FLICA.

## Publish updates to GitHub Pages

After rebuilding the board:

```bash
cp flight-board.html index.html
git add flight-board.html index.html pairings-all-bases.json
git commit -m "Update flight board data"
git push
```

## Privacy note

This site is **public**. The board includes crew names, employee IDs, pairings, and schedules from the scrape. Do not publish if that is not acceptable for your use.

## License

Personal / operational use. FLICA and Republic data remain subject to their terms.
