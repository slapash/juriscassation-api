#!/usr/bin/env python3
"""
Parallel bulk scraper for juriscassation.cspj.ma
Hits the upstream Arabic search directly with multiple concurrent workers.
Each chamber gets its own async worker. Commits to SQLite in batches.
"""
import asyncio
import sqlite3
import os
import sys
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

DB_PATH = Path(os.environ.get("JURIS_DB", "/mnt/data/juriscassation/decisions.db"))
BASE_URL = "https://juriscassation.cspj.ma"
DELAY = 0.3  # seconds between page requests per worker
BATCH_SIZE = 100  # commit every N items

CHAMBERS = {
    1: "الغرفة المدنية",
    2: "غرفة الأحوال الشخصية و الميراث",
    3: "الغرفة التجارية",
    4: "الغرفة الإدارية",
    5: "الغرفة الاجتماعية",
    6: "الغرفة الجنائية",
    7: "الغرفة العقارية",
}

# Chambers to scrape, in order of size (smallest first)
SCRAPE_ORDER = [7, 5, 2, 3, 4, 6, 1]


def init_db():
    """Ensure DB schema exists."""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                encrypted_id TEXT UNIQUE,
                dossier_number TEXT,
                decision_number TEXT,
                decision_date TEXT,
                chamber_id INTEGER,
                keywords_ar TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_chamber ON decisions(chamber_id);
            CREATE INDEX IF NOT EXISTS idx_dossier ON decisions(dossier_number);
        """)
        # Add FTS if not exists
        try:
            conn.execute("SELECT count(*) FROM decisions_fts LIMIT 1")
        except sqlite3.OperationalError:
            conn.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS decisions_fts USING fts5(
                    dossier_number, decision_number, keywords_ar, keywords_fr,
                    content=decisions, content_rowid=id
                );
                INSERT INTO decisions_fts(rowid, dossier_number, decision_number, keywords_ar, keywords_fr)
                    SELECT id, dossier_number, decision_number, keywords_ar, '' FROM decisions;
            """)
        conn.commit()
    finally:
        conn.close()


async def fetch_page(client: httpx.AsyncClient, chamber_id: int, page: int, token: str) -> list[dict]:
    """Fetch one page of search results from the Arabic endpoint."""
    import html as html_lib

    # Page 1: POST only. Page 2+: POST with URL params
    if page == 1:
        url = f"{BASE_URL}/Decisions/RechercheDecisionsRes"
        data = {
            "ChambreIds": str(chamber_id),
            "Sujet": "ا",  # alef wildcard
            "Dossier": "",
            "Decision": "",
            "Date": "",
            "PageNumber": "",
            "__RequestVerificationToken": token,
        }
    else:
        url = f"{BASE_URL}/Decisions/RechercheDecisionsRes?page={page}&ChambreIds={chamber_id}&Sujet=%D8%A7"
        data = {
            "ChambreIds": str(chamber_id),
            "Sujet": "ا",
            "Dossier": "",
            "Decision": "",
            "Date": "",
            "PageNumber": str(page),
            "__RequestVerificationToken": token,
        }

    resp = await client.post(url, data=data, follow_redirects=True)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} on page {page}")

    decoded = html_lib.unescape(resp.text)
    soup = BeautifulSoup(decoded, "html.parser")
    results = []

    tbody = soup.find("tbody")
    if not tbody:
        return results

    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue

        dossier = tds[0].get_text(strip=True)
        decision_num = tds[1].get_text(strip=True)
        decision_date = tds[2].get_text(strip=True)
        keywords = tds[3].get_text(strip=True) if len(tds) > 3 else ""

        encrypted_id = ""
        last_td = tds[-1] if len(tds) >= 5 else None
        if last_td:
            link = last_td.find(attrs={"data-id": True})
            if link:
                enc_id = link.get("data-id", "")
                if enc_id and enc_id.startswith("CfDJ8"):
                    encrypted_id = enc_id

        if not encrypted_id:
            continue

        results.append({
            "encrypted_id": encrypted_id,
            "dossier_number": dossier,
            "decision_number": decision_num,
            "decision_date": decision_date,
            "chamber_id": chamber_id,
            "keywords_ar": keywords,
        })

    return results


async def get_token(client: httpx.AsyncClient) -> str:
    """Fetch CSRF token from the search page."""
    resp = await client.get(f"{BASE_URL}/Decisions/RechercheDecisions")
    soup = BeautifulSoup(resp.text, "html.parser")
    token_el = soup.select_one("input[name='__RequestVerificationToken']")
    if not token_el:
        raise RuntimeError("Could not find CSRF token")
    return token_el.get("value", "")


async def scrape_chamber(chamber_id: int, semaphore: asyncio.Semaphore):
    """Scrape all pages for one chamber."""
    async with semaphore:
        client = httpx.AsyncClient(verify=False, timeout=30.0, follow_redirects=True)
        count = 0
        page = 1
        errors_in_row = 0
        batch = []

        # Get initial token
        try:
            token = await get_token(client)
        except Exception as e:
            print(f"  [!] Chamber {chamber_id}: Failed to get token: {e}")
            await client.aclose()
            return 0

        while True:
            try:
                # Refresh token every 50 pages to avoid expiry
                if page % 50 == 1 and page > 1:
                    token = await get_token(client)

                items = await fetch_page(client, chamber_id, page, token)
                errors_in_row = 0
            except Exception as e:
                errors_in_row += 1
                if errors_in_row > 5:
                    print(f"  [!] Chamber {chamber_id}: Too many errors, stopping at page {page}: {e}")
                    break
                print(f"  [!] Chamber {chamber_id}: Error on page {page} (retry {errors_in_row}/5): {e}")
                await asyncio.sleep(DELAY * 5)
                # Try refreshing token on error
                try:
                    token = await get_token(client)
                except:
                    pass
                continue

            if not items:
                print(f"  Chamber {chamber_id}: No more results at page {page}")
                break

            batch.extend(items)

            # Commit in batches
            if len(batch) >= BATCH_SIZE:
                new = commit_batch(batch)
                count += new
                batch = []

            if page % 100 == 0:
                print(f"  Chamber {chamber_id}: page {page} — {count} new so far")

            page += 1
            await asyncio.sleep(DELAY)

        # Commit remaining
        if batch:
            new = commit_batch(batch)
            count += new

        await client.aclose()
        print(f"  ✓ Chamber {chamber_id}: Done! {count} new decisions indexed (up to page {page})")
        return count


def commit_batch(items: list[dict]) -> int:
    """Commit a batch of decisions to SQLite. Returns new rows inserted."""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        new = 0
        for item in items:
            try:
                cursor = conn.execute(
                    """INSERT OR IGNORE INTO decisions
                    (encrypted_id, dossier_number, decision_number, decision_date, chamber_id, keywords_ar)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (item["encrypted_id"], item["dossier_number"], item["decision_number"],
                     item["decision_date"], item["chamber_id"], item["keywords_ar"])
                )
                if cursor.rowcount > 0:
                    new += 1
            except Exception:
                pass
        conn.commit()
        return new
    finally:
        conn.close()


async def main():
    init_db()

    # Determine which chambers to scrape
    target_chambers = []
    if len(sys.argv) > 1:
        target_chambers = [int(x) for x in sys.argv[1:]]
    else:
        target_chambers = SCRAPE_ORDER

    # Filter out chambers that are already fully scraped
    # (we can't really know this without checking, so just scrape all requested)
    
    print(f"Starting parallel scrape of chambers: {target_chambers}")
    print(f"DB: {DB_PATH}")
    
    start_time = time.time()
    
    # Run 3 chambers concurrently (be nice to the upstream)
    semaphore = asyncio.Semaphore(3)
    tasks = [scrape_chamber(cid, semaphore) for cid in target_chambers]
    results = await asyncio.gather(*tasks)
    
    elapsed = time.time() - start_time
    total_new = sum(results)
    
    # Final stats
    conn = sqlite3.connect(str(DB_PATH))
    try:
        total = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        by_chamber = {}
        for cid in range(1, 8):
            cnt = conn.execute("SELECT COUNT(*) FROM decisions WHERE chamber_id = ?", (cid,)).fetchone()[0]
            by_chamber[cid] = cnt
    finally:
        conn.close()
    
    print(f"\n{'='*60}")
    print(f"Scrape complete! {total_new} new decisions in {elapsed:.0f}s")
    print(f"Total indexed: {total}")
    for cid, cnt in by_chamber.items():
        print(f"  Chamber {cid} ({CHAMBERS.get(cid, '?')}): {cnt}")
    
    # Rebuild FTS index
    print("\nRebuilding FTS5 index...")
    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.execute("INSERT INTO decisions_fts(decisions_fts) VALUES('rebuild')")
        conn.commit()
        print("FTS5 index rebuilt successfully!")
    except Exception as e:
        print(f"FTS rebuild error (table may not exist): {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    asyncio.run(main())