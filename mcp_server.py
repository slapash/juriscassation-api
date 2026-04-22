"""
JurisCassation MCP Server
=========================
Exposes the Moroccan Court of Cassation API as MCP tools.
Runs as an HTTP/SSE server on port 5098.

Tools:
  - search_decisions: Live search against juriscassation.cspj.ma
  - search_local: Full-text search over local SQLite index
  - check_decision_pdf: Check PDF availability by encrypted ID
  - download_decision_pdf: Download PDF to local cache
  - list_chambers: List all chambers
  - scrape_chamber: Index decisions from a chamber
  - get_stats: Local index statistics
"""

import os
import hashlib
from pathlib import Path
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP

# ──────────────────── Config ────────────────────

API_BASE = os.environ.get("JURIS_API_BASE", "http://localhost:5091")
DB_PATH = Path(os.environ.get("JURIS_DB", "/mnt/data/juriscassation/decisions.db"))
PDF_CACHE = Path(os.environ.get("JURIS_PDF_CACHE", "/mnt/data/juriscassation/pdfs"))
MCP_PORT = int(os.environ.get("MCP_PORT", "5098"))
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")

CHAMBERS = {
    1: {"ar": "الغرفة المدنية", "fr": "Chambre Civile", "en": "Civil Chamber"},
    2: {"ar": "غرفة الأحوال الشخصية و الميراث", "fr": "Chambre du Statut Personnel et des Successions", "en": "Personal Status & Inheritance Chamber"},
    3: {"ar": "الغرفة التجارية", "fr": "Chambre Commerciale", "en": "Commercial Chamber"},
    4: {"ar": "الغرفة الإدارية", "fr": "Chambre Administrative", "en": "Administrative Chamber"},
    5: {"ar": "الغرفة الاجتماعية", "fr": "Chambre Sociale", "en": "Social Chamber"},
    6: {"ar": "الغرفة الجنائية", "fr": "Chambre Pénale", "en": "Criminal Chamber"},
    7: {"ar": "الغرفة العقارية", "fr": "Chambre Immobilière", "en": "Real Estate Chamber"},
}

# ──────────────────── MCP Server ────────────────────

mcp = FastMCP(
    "juriscassation",
    instructions=(
        "MCP server for the Moroccan Court of Cassation (juriscassation.cspj.ma). "
        "Provides live search, local full-text search, PDF download, and scraping tools. "
        "Arabic keywords work best for search. Chambers: 1=Civil, 2=Personal Status, "
        "3=Commercial, 4=Administrative, 5=Social, 6=Criminal, 7=Real Estate."
    ),
    host=MCP_HOST,
    port=MCP_PORT,
)

# ──────────────────── GraphQL helpers ────────────────────

_client = httpx.Client(timeout=30.0)


def _gql(query: str, variables: dict | None = None) -> dict:
    """Execute a GraphQL query against the juriscassation API."""
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    resp = _client.post(f"{API_BASE}/graphql", json=payload)
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data.get("data", {})


# ──────────────────── Tools ────────────────────

@mcp.tool()
def search_decisions(
    sujet: Optional[str] = None,
    chamber_id: Optional[int] = None,
    page: int = 1,
    lang: str = "ar",
) -> str:
    """Search Moroccan Court of Cassation decisions in real-time.

    Searches the live juriscassation.cspj.ma portal. Arabic keywords work best.
    Common search terms: طلاق (divorce), جريمة (crime), بيع (sale), إيجار (rent),
    تعويض (compensation), طرد (eviction), ميراث (inheritance), نقض (cassation).

    Args:
        sujet: Search keyword (Arabic or French). Arabic works best.
        chamber_id: Chamber to filter by (1-7). Null = all chambers.
        page: Page number (default 1).
        lang: Search language — "ar" (recommended) or "fr".

    Returns:
        Search results with decision metadata and encrypted IDs for PDF download.
    """
    query = """
    query SearchLive($chamberId: Int, $sujet: String, $page: Int!, $lang: String!) {
        searchLive(chamberId: $chamberId, sujet: $sujet, lang: $lang, page: $page) {
            total
            page
            perPage
            items {
                encryptedId
                dossierNumber
                decisionNumber
                decisionDate
                keywordsAr
                keywordsFr
                pdfUrl
                chamberName(lang: $lang)
            }
        }
    }
    """
    data = _gql(query, {
        "chamberId": chamber_id,
        "sujet": sujet or "",
        "page": page,
        "lang": lang,
    })

    result = data.get("searchLive", {})
    items = result.get("items", [])
    total = result.get("total", 0)
    page_num = result.get("page", 1)

    if not items:
        return f"No results found. Total matches on upstream: {total}"

    lines = [f"Found {total} decisions (page {page_num}, {len(items)} results):"]
    for i, item in enumerate(items, 1):
        enc_id = item.get("encryptedId", "")
        dossier = item.get("dossierNumber", "N/A")
        decision = item.get("decisionNumber", "N/A")
        date = item.get("decisionDate", "N/A")
        chamber = item.get("chamberName", "")
        keywords = (item.get("keywordsAr") or item.get("keywordsFr") or "")[:120]
        pdf_url = item.get("pdfUrl", "")

        lines.append(f"\n{i}. [{dossier}] Decision {decision} — {date}")
        if chamber:
            lines.append(f"   Chamber: {chamber}")
        if keywords:
            lines.append(f"   Keywords: {keywords}...")
        if pdf_url:
            lines.append(f"   PDF: {API_BASE}{pdf_url}")

    return "\n".join(lines)


@mcp.tool()
def search_local(
    query: Optional[str] = None,
    chamber_id: Optional[int] = None,
    dossier_number: Optional[str] = None,
    decision_number: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    page: int = 1,
    per_page: int = 20,
) -> str:
    """Search the local SQLite index of Moroccan cassation decisions.

    Uses FTS5 full-text search over previously scraped decisions.
    You must run scrape_chamber first to populate the index.
    Supports Arabic and French full-text search.

    Args:
        query: Full-text search term (Arabic or French keywords).
        chamber_id: Filter by chamber (1-7). Null = all.
        dossier_number: Filter by dossier number (e.g. "2022/7/1/1661").
        decision_number: Filter by decision number.
        date_from: Start date filter (YYYY-MM-DD).
        date_to: End date filter (YYYY-MM-DD).
        page: Page number (default 1).
        per_page: Results per page (default 20, max 100).

    Returns:
        Matching decisions from local index with encrypted IDs.
    """
    gql_query = """
    query SearchLocal($query: String, $chamberId: Int, $dossierNumber: String,
                      $decisionNumber: String, $dateFrom: String, $dateTo: String,
                      $page: Int!, $perPage: Int!) {
        searchLocal(query: $query, chamberId: $chamberId, dossierNumber: $dossierNumber,
                    decisionNumber: $decisionNumber, dateFrom: $dateFrom, dateTo: $dateTo,
                    page: $page, perPage: $perPage) {
            total
            page
            perPage
            items {
                id
                encryptedId
                dossierNumber
                decisionNumber
                decisionDate
                keywordsAr
                pdfUrl
            }
        }
    }
    """
    data = _gql(gql_query, {
        "query": query, "chamberId": chamber_id,
        "dossierNumber": dossier_number, "decisionNumber": decision_number,
        "dateFrom": date_from, "dateTo": date_to,
        "page": page, "perPage": min(per_page, 100),
    })

    result = data.get("searchLocal", {})
    items = result.get("items", [])
    total = result.get("total", 0)

    if not items:
        return f"No decisions found in local index. Total indexed: {total}. Try scrape_chamber first."

    lines = [f"Local index: {total} matches (page {result.get('page', 1)}, showing {len(items)}):"]
    for i, item in enumerate(items, 1):
        enc_id = item.get("encryptedId", "N/A")
        dossier = item.get("dossierNumber", "N/A")
        decision = item.get("decisionNumber", "N/A")
        date = item.get("decisionDate", "N/A")
        keywords = (item.get("keywordsAr") or "")[:120]
        pdf_url = item.get("pdfUrl", "")

        lines.append(f"\n{i}. [{dossier}] Decision {decision} — {date}")
        if keywords:
            lines.append(f"   Keywords: {keywords}...")
        if pdf_url:
            lines.append(f"   PDF: {API_BASE}{pdf_url}")

    return "\n".join(lines)


@mcp.tool()
def check_decision_pdf(encrypted_id: str) -> str:
    """Check whether a decision PDF is available by its encrypted ID.

    Performs a HEAD request to verify the PDF exists and returns metadata
    (size, content-type). Does NOT download the file.

    Args:
        encrypted_id: The encrypted decision ID from search results.

    Returns:
        PDF availability info including download URL.
    """
    url = f"{API_BASE}/api/pdf/{encrypted_id}"
    try:
        resp = _client.head(url, follow_redirects=True)
        size = resp.headers.get("content-length", "unknown")
        ctype = resp.headers.get("content-type", "unknown")
        status = resp.status_code
    except Exception as e:
        return f"Error checking PDF: {e}"

    if status == 200:
        return (
            f"PDF is available for download.\n"
            f"URL: {url}\n"
            f"Size: {size} bytes\n"
            f"Content-Type: {ctype}\n"
            f"Encrypted ID: {encrypted_id}"
        )
    return f"PDF not available (status {status}). The encrypted ID may be invalid or expired."


@mcp.tool()
def download_decision_pdf(encrypted_id: str) -> str:
    """Download a decision PDF by its encrypted ID and save it locally.

    Saves the PDF to the local cache directory. Useful for reading or
    processing decision content.

    Args:
        encrypted_id: The encrypted decision ID from search results.

    Returns:
        Local file path of the saved PDF, or error message if download failed.
    """
    PDF_CACHE.mkdir(parents=True, exist_ok=True)
    enc_hash = hashlib.sha256(encrypted_id.encode()).hexdigest()[:16]
    local_path = PDF_CACHE / f"{enc_hash}.pdf"

    # Return cached file if already present
    if local_path.exists():
        return (
            f"PDF already cached.\n"
            f"Local path: {local_path}\n"
            f"Encrypted ID: {encrypted_id}"
        )

    url = f"{API_BASE}/api/pdf/{encrypted_id}"
    try:
        resp = _client.get(url, follow_redirects=True, timeout=60.0)
        resp.raise_for_status()
    except Exception as e:
        return f"Error downloading PDF: {e}"

    content_type = resp.headers.get("content-type", "")
    if "pdf" not in content_type.lower() and not resp.content[:5] == b"%PDF-":
        return (
            f"Upstream returned non-PDF content.\n"
            f"Content-Type: {content_type}\n"
            f"First bytes: {resp.content[:20]}"
        )

    try:
        with open(local_path, "wb") as f:
            f.write(resp.content)
    except OSError as e:
        return f"Error saving PDF to {local_path}: {e}"

    size = len(resp.content)
    return (
        f"PDF downloaded and cached successfully.\n"
        f"Local path: {local_path}\n"
        f"Size: {size} bytes\n"
        f"Encrypted ID: {encrypted_id}"
    )


@mcp.tool()
def list_chambers() -> str:
    """List all chambers of the Moroccan Court of Cassation with indexed decision counts.

    Returns:
        All 7 chambers with Arabic, French, and English names plus local index counts.
    """
    query = """
    query {
        chambers {
            id
            nameAr
            nameFr
            nameEn
            decisionCount
        }
    }
    """
    data = _gql(query)
    chambers = data.get("chambers", [])

    lines = ["Moroccan Court of Cassation — Chambers:"]
    for ch in chambers:
        lines.append(
            f"\n  {ch['id']}. {ch['nameEn']}\n"
            f"     FR: {ch['nameFr']}\n"
            f"     AR: {ch['nameAr']}\n"
            f"     Indexed decisions: {ch['decisionCount']}"
        )
    return "\n".join(lines)


@mcp.tool()
def scrape_chamber(
    chamber_id: int,
    max_pages: int = 10,
) -> str:
    """Index decisions from a chamber into the local SQLite database.

    Scrapes the Arabic endpoint of juriscassation.cspj.ma for the specified
    chamber and stores decisions (with encrypted IDs and keywords) locally.
    This enables fast offline search via search_local.

    WARNING: Scraping all pages (max_pages=0) for one chamber can take 10+ minutes.

    Args:
        chamber_id: Chamber to scrape (1-7). See list_chambers for IDs.
        max_pages: Max pages to scrape (10 results/page). 0 = all pages.

    Returns:
        Number of new decisions indexed.
    """
    if chamber_id < 1 or chamber_id > 7:
        return f"Invalid chamber_id {chamber_id}. Must be 1-7."

    query = """
    mutation ScrapeChamber($chamberId: Int!, $maxPages: Int!) {
        scrapeChamber(chamberId: $chamberId, maxPages: $maxPages)
    }
    """
    data = _gql(query, {"chamberId": chamber_id, "maxPages": max_pages})
    return data.get("scrapeChamber", "Unknown result")


@mcp.tool()
def get_stats() -> str:
    """Get statistics about the local decision index.

    Returns:
        Total decisions indexed and counts per chamber.
    """
    resp = _client.get(f"{API_BASE}/api/stats")
    resp.raise_for_status()
    stats = resp.json()

    total = stats.get("total_decisions", 0)
    by_chamber = stats.get("by_chamber", {})

    lines = [f"Local index: {total} total decisions"]
    for cid_str, count in by_chamber.items():
        cid = int(cid_str)
        name = CHAMBERS.get(cid, {}).get("en", f"Chamber {cid}")
        lines.append(f"  {cid}. {name}: {count}")

    return "\n".join(lines)


# ──────────────────── Resources ────────────────────

@mcp.resource("juriscassation://chambers")
def chambers_resource() -> str:
    """Reference list of all chambers with IDs and names in AR/FR/EN."""
    lines = ["Chamber ID | Arabic | French | English"]
    lines.append("--- | --- | --- | ---")
    for cid, names in CHAMBERS.items():
        lines.append(f"{cid} | {names['ar']} | {names['fr']} | {names['en']}")
    return "\n".join(lines)


@mcp.resource("juriscassation://stats")
def stats_resource() -> str:
    """Current local index statistics."""
    return get_stats()


# ──────────────────── Prompts ────────────────────

@mcp.prompt()
def search_moroccan_law(topic: str, chamber: str = "") -> str:
    """Search for Moroccan cassation decisions on a legal topic.

    Args:
        topic: Legal topic in Arabic or French (e.g. "طلاق", "بيع", "تعويض").
        chamber: Optional chamber name or ID (e.g. "6" or "criminal").
    """
    chamber_hint = ""
    if chamber:
        # Try to resolve chamber name to ID
        chamber_lower = chamber.lower()
        for cid, names in CHAMBERS.items():
            if chamber_lower in str(cid) or chamber_lower in names["en"].lower() or chamber_lower in names["fr"].lower():
                chamber_hint = f"\nFilter by chamber_id={cid} ({names['en']})."
                break

    return (
        f"Search for Moroccan Court of Cassation decisions about: {topic}\n"
        f"{chamber_hint}\n\n"
        f"Use the search_decisions tool with sujet=\"{topic}\" and lang=\"ar\".\n"
        f"If the user needs detailed results, also try search_local after scraping.\n"
        f"Arabic keywords work best: طلاق (divorce), جريمة (crime), بيع (sale), "
        f"إيجار (rent), تعويض (compensation), طرد (eviction), ميراث (inheritance)."
    )


# ──────────────────── Entry ────────────────────

if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "sse")
    mcp.run(transport=transport)