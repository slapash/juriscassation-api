"""
juriscassation.cspj.ma GraphQL + REST Wrapper API
==================================================
Scraps the Moroccan Court of Cassation portal and provides:
- GraphQL API with search, pagination, and full-text queries
- REST endpoints for PDF download
- Background scraper to index all decisions into SQLite
- Real-time passthrough search when local index misses

Stack: FastAPI + Strawberry GraphQL + SQLite + httpx + BeautifulSoup4
"""

import asyncio
import hashlib
import os
import re
import sqlite3
import html as html_lib
from pathlib import Path
from typing import Optional

import httpx
import strawberry
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from strawberry.fastapi import GraphQLRouter

# ──────────────────── Config ────────────────────

BASE_URL = "https://juriscassation.cspj.ma"
DB_PATH = Path(os.environ.get("JURIS_DB", "/mnt/data/juriscassation/decisions.db"))
PDF_CACHE = Path(os.environ.get("JURIS_PDF_CACHE", "/mnt/data/juriscassation/pdfs"))
SCRAPE_CONCURRENCY = int(os.environ.get("JURIS_CONCURRENCY", "3"))
SCRAPE_DELAY = float(os.environ.get("JURIS_DELAY", "0.5"))
USER_AGENT = "JurisCassationWrapper/1.0 (Legal Research; +https://github.com/example)"

CHAMBERS = {
    1: {"ar": "الغرفة المدنية", "fr": "Chambre Civile", "en": "Civil Chamber"},
    2: {"ar": "غرفة الأحوال الشخصية و الميراث", "fr": "Chambre du Statut Personnel et des Successions", "en": "Personal Status & Inheritance Chamber"},
    3: {"ar": "الغرفة التجارية", "fr": "Chambre Commerciale", "en": "Commercial Chamber"},
    4: {"ar": "الغرفة الإدارية", "fr": "Chambre Administrative", "en": "Administrative Chamber"},
    5: {"ar": "الغرفة الاجتماعية", "fr": "Chambre Sociale", "en": "Social Chamber"},
    6: {"ar": "الغرفة الجنائية", "fr": "Chambre Pénale", "en": "Criminal Chamber"},
    7: {"ar": "الغرفة العقارية", "fr": "Chambre Immobilière", "en": "Real Estate Chamber"},
}

APPEAL_COURTS = {
    1: "Rabat", 2: "Kénitra", 3: "Casablanca", 4: "El Jadida", 5: "Fès",
    6: "Taza", 7: "Marrakech", 8: "Ouarzazate", 9: "Safi", 10: "Meknès",
    11: "Er-Rachidia", 12: "Agadir", 13: "Laâyoune", 14: "Tétouan",
    15: "Tanger", 16: "Settat", 17: "Béni Mellal", 18: "Khouribga",
    19: "Oujda", 20: "Nador", 21: "Guelmim", 22: "Errachidia",
}

# ──────────────────── Database ────────────────────

def init_db():
    """Initialize SQLite database with FTS5 full-text search."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            encrypted_id TEXT UNIQUE NOT NULL,
            dossier_number TEXT,
            decision_number TEXT,
            decision_date TEXT,
            chamber_id INTEGER,
            keywords_ar TEXT,
            keywords_fr TEXT,
            source_url TEXT,
            pdf_path TEXT,
            pdf_hash TEXT,
            scraped_at TEXT DEFAULT (datetime('now')),
            indexed_at TEXT DEFAULT (datetime('now'))
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_dossier ON decisions(dossier_number)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_decision ON decisions(decision_number)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_chamber ON decisions(chamber_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_date ON decisions(decision_date)
    """)

    # FTS5 virtual table for full-text search
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS decisions_fts USING fts5(
            dossier_number,
            decision_number,
            keywords_ar,
            keywords_fr,
            content=decisions,
            content_rowid=id
        )
    """)

    # Triggers to keep FTS in sync
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS decisions_ai AFTER INSERT ON decisions BEGIN
            INSERT INTO decisions_fts(rowid, dossier_number, decision_number, keywords_ar, keywords_fr)
            VALUES (new.id, new.dossier_number, new.decision_number, new.keywords_ar, new.keywords_fr);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS decisions_ad AFTER DELETE ON decisions BEGIN
            INSERT INTO decisions_fts(decisions_fts, rowid, dossier_number, decision_number, keywords_ar, keywords_fr)
            VALUES ('delete', old.id, old.dossier_number, old.decision_number, old.keywords_ar, old.keywords_fr);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS decisions_au AFTER UPDATE ON decisions BEGIN
            INSERT INTO decisions_fts(decisions_fts, rowid, dossier_number, decision_number, keywords_ar, keywords_fr)
            VALUES ('delete', old.id, old.dossier_number, old.decision_number, old.keywords_ar, old.keywords_fr);
            INSERT INTO decisions_fts(rowid, dossier_number, decision_number, keywords_ar, keywords_fr)
            VALUES (new.id, new.dossier_number, new.decision_number, new.keywords_ar, new.keywords_fr);
        END
    """)

    conn.commit()
    conn.close()

# ──────────────────── Scraper ────────────────────

class JurisScraper:
    """Handles all interaction with juriscassation.cspj.ma"""

    def __init__(self):
        self.client = httpx.AsyncClient(
            verify=False,  # Server has untrusted SSL cert
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
            follow_redirects=True,
        )
        self._token = None
        self._cookies = None

    async def _get_csrf_token(self, lang="ar") -> str:
        """Fetch CSRF token and session cookies from the search page."""
        if lang == "fr":
            url = f"{BASE_URL}/Decisions/RechercheDecisionsFr"
        else:
            url = f"{BASE_URL}/Decisions/RechercheDecisions"

        resp = await self.client.get(url)
        match = re.search(r'__RequestVerificationToken[^>]*value="([^"]+)"', resp.text)
        if not match:
            raise RuntimeError(f"Could not extract CSRF token from {url}")
        self._token = match.group(1)
        self._cookies = dict(resp.cookies)
        return self._token

    async def search_decisions(
        self,
        chamber_id: Optional[int] = None,
        sujet: str = "",
        dossier: str = "",
        decision_num: str = "",
        date: str = "",
        decision_prise_par: Optional[int] = None,
        page: int = 1,
        lang: str = "ar",
    ) -> dict:
        """
        Search cassation decisions via the site's form POST.
        Returns parsed results as dict.
        
        Note: The Arabic endpoint requires a non-empty Sujet to return results.
        When scraping (sujet=""), we use the Arabic letter ا (alef) as a wildcard
        since nearly every legal text contains it.
        """
        await self._get_csrf_token(lang)

        # Arabic search with empty sujet returns 0 results; use alef as wildcard
        effective_sujet = sujet
        if lang == "ar" and not sujet:
            effective_sujet = "ا"  # Arabic alef — matches nearly all decisions

        if lang == "fr":
            url = f"{BASE_URL}/Decisions/RechercheDecisionsResFr"
            if page > 1:
                url += f"?page={page}"
            # French uses single select 'Chambre'
            form_data = {
                "NumeroDos": dossier,
                "NumeroDec": decision_num,
                "DateDec": date,
                "Chambre": str(chamber_id) if chamber_id else "",
                "DecisionPriseParId": str(decision_prise_par) if decision_prise_par else "",
                "Sujet": sujet,
                "__RequestVerificationToken": self._token,
            }
        else:
            url = f"{BASE_URL}/Decisions/RechercheDecisionsRes"
            if page > 1:
                url += f"?page={page}&ChambreIds={chamber_id or ''}&Sujet={effective_sujet}"
            # Arabic uses multi-select 'ChambreIds'
            form_data = {}
            form_data["NumeroDos"] = dossier
            form_data["NumeroDec"] = decision_num
            form_data["DateDec"] = date
            # Send ChambreIds as separate fields for each value
            if chamber_id:
                form_data["ChambreIds"] = str(chamber_id)
            form_data["DecisionPriseParId"] = str(decision_prise_par) if decision_prise_par else ""
            form_data["Sujet"] = effective_sujet
            form_data["__RequestVerificationToken"] = self._token

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
        }

        resp = await self.client.post(url, data=form_data, headers=headers, cookies=self._cookies)
        return self._parse_search_results(resp.text, lang)

    def _parse_search_results(self, html_content: str, lang: str = "ar") -> dict:
        """Parse HTML search results into structured data."""
        decoded = html_lib.unescape(html_content)
        soup = BeautifulSoup(decoded, "html.parser")

        results = {"total": 0, "page": 1, "per_page": 10, "items": []}

        # Total count
        count_match = re.search(r"عدد القرارات\s*:\s*(\d+)", decoded)
        if not count_match:
            count_match = re.search(r"Nombre.*?arr.*?(\d+)", decoded)
        if count_match:
            results["total"] = int(count_match.group(1))

        # Current page from pagination
        active = soup.find("li", class_="active")
        if active:
            page_text = active.get_text(strip=True)
            try:
                results["page"] = int(page_text)
            except ValueError:
                pass

        # Parse table rows
        tbody = soup.find("tbody")
        if not tbody:
            return results

        for tr in tbody.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue

            item = {
                "dossier_number": tds[0].get_text(strip=True),
                "decision_number": tds[1].get_text(strip=True),
                "decision_date": tds[2].get_text(strip=True),
                "keywords": tds[3].get_text(strip=True) if tds[3] else "",
            }

            # Extract ID from the link/button
            last_td = tds[-1] if len(tds) >= 5 else None
            if last_td:
                # Arabic: data-id attribute (encrypted)
                link = last_td.find(attrs={"data-id": True})
                if link:
                    item["encrypted_id"] = link.get("data-id", "")
                # French: href with numeric idArretCassation
                a_tag = last_td.find("a", href=True)
                if a_tag:
                    href = a_tag.get("href", "")
                    id_match = re.search(r"idArretCassation=(\d+)", href)
                    if id_match:
                        item["numeric_id"] = int(id_match.group(1))

            results["items"].append(item)

        return results

    async def download_pdf(self, encrypted_id: str) -> bytes:
        """Download decision PDF via GetArret endpoint."""
        url = f"{BASE_URL}/Decisions/GetArret?encryptedId={encrypted_id}"
        resp = await self.client.get(url)
        if resp.status_code == 302:
            raise HTTPException(status_code=404, detail="Decision not found (redirected to NotFound)")
        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail=f"Upstream returned {resp.status_code}")
        content_type = resp.headers.get("content-type", "")
        if "pdf" not in content_type.lower() and not resp.content[:5] == b"%PDF-":
            raise HTTPException(status_code=502, detail="Upstream did not return a PDF")
        return resp.content

    async def scrape_chamber(self, chamber_id: int, since_page: int = 1, max_pages: int = 0) -> int:
        """
        Scrape all decisions for a given chamber, starting from since_page.
        Uses Arabic endpoint exclusively (it returns encrypted IDs directly).
        If max_pages > 0, stop after that many pages.
        Returns number of new decisions indexed.
        """
        count = 0
        page = since_page
        errors_in_row = 0

        while True:
            if max_pages > 0 and page > since_page + max_pages - 1:
                break

            try:
                results = await self.search_decisions(
                    chamber_id=chamber_id, sujet="", page=page, lang="ar"
                )
                errors_in_row = 0
            except Exception as e:
                errors_in_row += 1
                if errors_in_row > 3:
                    print(f"  [!] Too many errors scraping chamber {chamber_id}, stopping at page {page}: {e}")
                    break
                print(f"  [!] Error on page {page} (retry {errors_in_row}/3): {e}")
                await asyncio.sleep(SCRAPE_DELAY * 3)
                continue

            if not results["items"]:
                break

            conn = sqlite3.connect(str(DB_PATH))
            try:
                for item in results["items"]:
                    enc_id = item.get("encrypted_id", "")
                    dossier = item.get("dossier_number", "")
                    if not enc_id:
                        continue

                    cursor = conn.execute(
                        """INSERT OR IGNORE INTO decisions
                        (encrypted_id, dossier_number, decision_number, decision_date, chamber_id, keywords_ar)
                        VALUES (?, ?, ?, ?, ?, ?)""",
                        (enc_id, dossier, item.get("decision_number", ""),
                         item.get("decision_date", ""), chamber_id,
                         item.get("keywords", ""))
                    )
                    if cursor.rowcount > 0:
                        count += 1

                conn.commit()
            finally:
                conn.close()

            total = results.get("total", 0)
            if page % 50 == 0 or (total > 0 and page * 10 >= total):
                print(f"  Chamber {chamber_id} page {page}/{max(1, (total + 9) // 10)} — {count} new so far")

            if total > 0 and page * 10 >= total:
                break

            page += 1
            await asyncio.sleep(SCRAPE_DELAY)

        return count

    async def close(self):
        await self.client.aclose()


# ──────────────────── GraphQL Schema ────────────────────

@strawberry.type
class Decision:
    id: int
    encrypted_id: str
    dossier_number: Optional[str]
    decision_number: Optional[str]
    decision_date: Optional[str]
    chamber_id: Optional[int]
    keywords_ar: Optional[str]
    keywords_fr: Optional[str]
    pdf_url: Optional[str]

    @strawberry.field
    def chamber_name(self, lang: str = "fr") -> Optional[str]:
        if self.chamber_id and self.chamber_id in CHAMBERS:
            return CHAMBERS[self.chamber_id].get(lang, CHAMBERS[self.chamber_id]["fr"])
        return None


@strawberry.type
class SearchResult:
    total: int
    page: int
    per_page: int
    items: list[Decision]


@strawberry.type
class Chamber:
    id: int
    name_ar: str
    name_fr: str
    name_en: str
    decision_count: int


@strawberry.type
class ScraperStatus:
    total_decisions: int
    chambers: list[Chamber]
    last_scrape: Optional[str]


@strawberry.type
class Query:
    @strawberry.field
    def search_local(
        self,
        query: Optional[str] = None,
        chamber_id: Optional[int] = None,
        dossier_number: Optional[str] = None,
        decision_number: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
    ) -> SearchResult:
        """Search the local SQLite index with optional FTS5 full-text search."""
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            conditions = []
            params = []

            if query:
                safe_query = query.replace('"', '""')
                conditions.append("id IN (SELECT rowid FROM decisions_fts WHERE decisions_fts MATCH ?)")
                params.append(safe_query)

            if chamber_id:
                conditions.append("chamber_id = ?")
                params.append(chamber_id)

            if dossier_number:
                conditions.append("dossier_number LIKE ?")
                params.append(f"%{dossier_number}%")

            if decision_number:
                conditions.append("decision_number LIKE ?")
                params.append(f"%{decision_number}%")

            if date_from:
                conditions.append("decision_date >= ?")
                params.append(date_from)

            if date_to:
                conditions.append("decision_date <= ?")
                params.append(date_to)

            where = " AND ".join(conditions) if conditions else "1=1"

            total = conn.execute(f"SELECT COUNT(*) FROM decisions WHERE {where}", params).fetchone()[0]

            offset = (page - 1) * per_page
            rows = conn.execute(
                f"""SELECT id, encrypted_id, dossier_number, decision_number,
                           decision_date, chamber_id, keywords_ar, keywords_fr
                    FROM decisions WHERE {where}
                    ORDER BY decision_date DESC, id DESC
                    LIMIT ? OFFSET ?""",
                params + [per_page, offset]
            ).fetchall()

            items = []
            for row in rows:
                items.append(Decision(
                    id=row["id"],
                    encrypted_id=row["encrypted_id"],
                    dossier_number=row["dossier_number"],
                    decision_number=row["decision_number"],
                    decision_date=row["decision_date"],
                    chamber_id=row["chamber_id"],
                    keywords_ar=row["keywords_ar"],
                    keywords_fr=row["keywords_fr"],
                    pdf_url=f"/api/pdf/{row['encrypted_id']}" if row["encrypted_id"] else None,
                ))

            return SearchResult(total=total, page=page, per_page=per_page, items=items)
        finally:
            conn.close()

    @strawberry.field
    async def search_live(
        self,
        chamber_id: Optional[int] = None,
        sujet: Optional[str] = None,
        dossier: Optional[str] = None,
        decision_num: Optional[str] = None,
        date: Optional[str] = None,
        page: int = 1,
        lang: str = "fr",
    ) -> SearchResult:
        """Live passthrough search against juriscassation.cspj.ma"""
        scraper = JurisScraper()
        try:
            results = await scraper.search_decisions(
                chamber_id=chamber_id,
                sujet=sujet,
                dossier=dossier,
                decision_num=decision_num,
                date=date,
                page=page,
                lang=lang,
            )
            items = []
            for r in results["items"]:
                enc_id = r.get("encrypted_id", "")
                items.append(Decision(
                    id=0,
                    encrypted_id=enc_id,
                    dossier_number=r.get("dossier_number"),
                    decision_number=r.get("decision_number"),
                    decision_date=r.get("decision_date"),
                    chamber_id=chamber_id,
                    keywords_ar=r.get("keywords", "") if lang == "ar" else None,
                    keywords_fr=r.get("keywords", "") if lang == "fr" else None,
                    pdf_url=f"/api/pdf/{enc_id}" if enc_id else None,
                ))
            return SearchResult(
                total=results["total"],
                page=results["page"],
                per_page=results["per_page"],
                items=items,
            )
        finally:
            await scraper.close()

    @strawberry.field
    def chambers(self) -> list[Chamber]:
        """List all chambers with their decision counts."""
        conn = sqlite3.connect(str(DB_PATH))
        try:
            result = []
            for cid, names in CHAMBERS.items():
                count = conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE chamber_id = ?", (cid,)
                ).fetchone()[0]
                result.append(Chamber(
                    id=cid,
                    name_ar=names["ar"],
                    name_fr=names["fr"],
                    name_en=names["en"],
                    decision_count=count,
                ))
            return result
        finally:
            conn.close()

    @strawberry.field
    def scraper_status(self) -> ScraperStatus:
        """Get the current status of the local index."""
        conn = sqlite3.connect(str(DB_PATH))
        try:
            total = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            last = conn.execute(
                "SELECT MAX(indexed_at) FROM decisions"
            ).fetchone()[0]

            chambers_list = []
            for cid, names in CHAMBERS.items():
                count = conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE chamber_id = ?", (cid,)
                ).fetchone()[0]
                chambers_list.append(Chamber(
                    id=cid, name_ar=names["ar"], name_fr=names["fr"],
                    name_en=names["en"], decision_count=count,
                ))

            return ScraperStatus(
                total_decisions=total,
                chambers=chambers_list,
                last_scrape=last,
            )
        finally:
            conn.close()


@strawberry.type
class Mutation:
    @strawberry.mutation
    async def scrape_chamber(
        self,
        chamber_id: int,
        since_page: int = 1,
        max_pages: int = 10,
    ) -> str:
        """Trigger scraping for a specific chamber. Returns a status message."""
        scraper = JurisScraper()
        try:
            count = await scraper.scrape_chamber(chamber_id, since_page, max_pages)
            return f"Scraped chamber {chamber_id}: {count} new decisions indexed"
        except Exception as e:
            return f"Error scraping chamber {chamber_id}: {e}"
        finally:
            await scraper.close()


schema = strawberry.Schema(query=Query, mutation=Mutation)

# ──────────────────── FastAPI App ────────────────────

app = FastAPI(
    title="JurisCassation API",
    description="GraphQL + REST wrapper for juriscassation.cspj.ma — Moroccan Court of Cassation decisions",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

graphql_app = GraphQLRouter(schema)
app.include_router(graphql_app, prefix="/graphql")

# Shared scraper for PDF downloads
_scraper = JurisScraper()


@app.on_event("startup")
async def startup():
    init_db()
    PDF_CACHE.mkdir(parents=True, exist_ok=True)


@app.on_event("shutdown")
async def shutdown():
    await _scraper.close()


@app.get("/api/pdf/{encrypted_id:path}")
async def get_pdf(encrypted_id: str):
    """Download a decision PDF by its encrypted ID."""
    # Check local cache first
    enc_hash = hashlib.sha256(encrypted_id.encode()).hexdigest()[:16]
    local_path = PDF_CACHE / f"{enc_hash}.pdf"

    if local_path.exists():
        return FileResponse(
            local_path,
            media_type="application/pdf",
            filename=f"decision_{enc_hash}.pdf",
        )

    # Download from upstream
    try:
        pdf_bytes = await _scraper.download_pdf(encrypted_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Download failed: {e}")

    # Cache to disk
    with open(local_path, "wb") as f:
        f.write(pdf_bytes)

    return FileResponse(
        local_path,
        media_type="application/pdf",
        filename=f"decision_{enc_hash}.pdf",
    )


@app.get("/api/stats")
async def stats():
    """Quick stats about the local index."""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        total = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        by_chamber = {}
        for cid in CHAMBERS:
            count = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE chamber_id = ?", (cid,)
            ).fetchone()[0]
            by_chamber[cid] = count
        return {"total_decisions": total, "by_chamber": by_chamber}
    finally:
        conn.close()


@app.get("/")
async def root():
    return RedirectResponse("/graphql")


# ──────────────────── CLI Scrape Command ────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="JurisCassation scraper + API")
    sub = parser.add_subparsers(dest="command")

    scrape_cmd = sub.add_parser("scrape", help="Scrape decisions into local DB")
    scrape_cmd.add_argument("--chamber", type=int, help="Chamber ID (1-7), or 0 for all")
    scrape_cmd.add_argument("--since-page", type=int, default=1)
    scrape_cmd.add_argument("--max-pages", type=int, default=0, help="0=all")
    scrape_cmd.add_argument("--concurrency", type=int, default=3)

    serve_cmd = sub.add_parser("serve", help="Start the API server")
    serve_cmd.add_argument("--host", default="0.0.0.0")
    serve_cmd.add_argument("--port", type=int, default=8000)

    args = parser.parse_args()

    if args.command == "scrape":
        import asyncio

        async def do_scrape():
            init_db()
            scraper = JurisScraper()
            chambers = range(1, 8) if args.chamber == 0 or args.chamber is None else [args.chamber]
            for ch in chambers:
                name = CHAMBERS[ch]["fr"]
                print(f"Scraping Chamber {ch} ({name})...")
                count = await scraper.scrape_chamber(ch, args.since_page, args.max_pages)
                print(f"  -> {count} new decisions")
            await scraper.close()

        asyncio.run(do_scrape())
    elif args.command == "serve":
        import uvicorn
        uvicorn.run(app, host=args.host, port=args.port)
    else:
        parser.print_help()