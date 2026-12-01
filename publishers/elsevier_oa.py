# ============================================================
# PaperFetch: Unified Open-Access Research Paper Downloader
#
# DEVELOPED BY:
# Dr. Kanak Kalita
#
# VERSION: 1.0
# DATE: December 2026
#
# DESCRIPTION:
# An integrated Python-based research paper retrieval
# system supporting multiple academic publishers and
# open-access discovery through OpenAlex.
#
# COPYRIGHT:
# Copyright (c) 2026 Dr. Kanak Kalita.
# All rights reserved.
# ============================================================

#!/usr/bin/env python3
"""
Elsevier Open-Access Paper Downloader (improved OA discovery)
====================================

Fixed input file beside this script:
    non_mdpi_frontiers_springer_dois.txt

Workflow:
  1. Extract and normalize unique DOIs from the fixed input file.
  2. Identify likely Elsevier DOIs (10.1016/ and 10.1054/).
  3. Write doi.txt (Elsevier DOI list) and non_elsevier_dois.txt.
  4. Attempt automatic retrieval of open-access copies using:
       a. OpenAlex locations explicitly marked as open access
       b. Elsevier Article Retrieval API (optional Elsevier API key),
          but only after open-access status has been identified
       c. PDF links exposed by an Elsevier publisher page when the page
          indicates an open-access licence/status
  5. Complete the entire automatic pass before offering the manual pass.
  6. Validate PDF signatures and save as DOI-based filenames.
  7. Maintain a persistent CSV download log and unresolved DOI list.

The program retrieves openly available copies only. It does not bypass
subscription access, authentication, publisher controls, or paywalls.

Python standard library only.
"""

from __future__ import annotations

import csv
import datetime as dt
import getpass
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import webbrowser
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
INPUT_FILE_CANDIDATES = (
    ROOT / "non_mdpi_frontiers_springer_dois.txt",
)
ELSEVIER_DOI_FILE = ROOT / "doi.txt"
OTHER_DOI_FILE = ROOT / "non_mdpi_frontiers_springer_elsevier_dois.txt"
UNRESOLVED_FILE = ROOT / "elsevier_unresolved_dois.txt"

OUTPUT_DIR = ROOT / "library"
LOG_FILE = OUTPUT_DIR / "elsevier_download_log.csv"

# Prefixes commonly associated with Elsevier. The resolved publisher host is
# checked as an additional safeguard; the prefix alone is not proof of OA.
ELSEVIER_PREFIXES = (
    "10.1016/",
    "10.1054/",
)

ELSEVIER_HOSTS = (
    "sciencedirect.com",
    "elsevier.com",
    "cell.com",
    "thelancet.com",
)

ELSEVIER_ARTICLE_API = "https://api.elsevier.com/content/article/doi/"
OPENALEX_WORKS_API = "https://api.openalex.org/works"

DOI_PATTERN = re.compile(
    r"(?i)(?<![A-Z0-9])10\.\d{4,9}/[-._;()/:A-Z0-9]+"
)

USER_AGENT = (
    "AcademicResearchOpenAccessDownloader/1.0 "
    "(polite retrieval of legally available open-access article PDFs)"
)
REQUEST_TIMEOUT = 75
MAX_RETRIES = 4
MIN_REQUEST_DELAY = 1.5

LOG_FIELDS = [
    "doi",
    "publisher",
    "journal",
    "title",
    "article_url",
    "pdf_url",
    "oa_evidence",
    "status",
    "file",
    "bytes",
    "notes",
    "checked_at",
]


def now_string() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def normalize_doi(value: str) -> str:
    value = value.strip()
    value = re.sub(r"(?i)^https?://(?:dx\.)?doi\.org/", "", value)
    value = re.sub(r"(?i)^doi\s*:\s*", "", value)
    value = value.strip().rstrip(".,;:")
    while value.endswith((")", "]", "}")):
        closing = value[-1]
        opening = {")": "(", "]": "[", "}": "{"}[closing]
        if value.count(closing) > value.count(opening):
            value = value[:-1]
        else:
            break
    return value.strip()


def read_text_robust(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in (
        "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
        "cp1252", "latin-1",
    ):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_dois(text: str) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for match in DOI_PATTERN.finditer(text):
        doi = normalize_doi(match.group(0))
        key = doi.casefold()
        if doi and key not in seen:
            seen.add(key)
            output.append(doi)
    return output


def write_lines(path: Path, values: list[str]) -> None:
    path.write_text("".join(value + "\n" for value in values), encoding="utf-8")


def is_elsevier_candidate(doi: str) -> bool:
    return doi.casefold().startswith(ELSEVIER_PREFIXES)


def doi_filename(doi: str) -> str:
    # Keep the DOI recognizable while making it safe on Windows.
    value = doi.replace("/", "__")
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value)
    return value.strip(" .") + ".pdf"


def is_elsevier_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain)
               for domain in ELSEVIER_HOSTS)


def valid_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.links: list[str] = []
        self.canonical = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        values = dict(attrs)
        tag = tag.lower()

        if tag == "meta":
            key = (
                values.get("name")
                or values.get("property")
                or values.get("scheme")
                or ""
            ).strip().lower()
            content = (values.get("content") or "").strip()
            if key and content:
                self.meta[key] = content

        elif tag == "link":
            href = (values.get("href") or "").strip()
            rel = (values.get("rel") or "").lower()
            if href:
                self.links.append(href)
                if "canonical" in rel:
                    self.canonical = href

        elif tag == "a":
            href = (values.get("href") or "").strip()
            if href:
                self.links.append(href)


class PoliteHTTP:
    def __init__(self) -> None:
        self.last_request = 0.0
        self.robots_cache: dict[
            str, urllib.robotparser.RobotFileParser | None
        ] = {}

    def wait(self) -> None:
        remaining = MIN_REQUEST_DELAY - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)

    def get(
        self,
        url: str,
        accept: str = "*/*",
        extra_headers: dict[str, str] | None = None,
    ):
        last_error: Exception | None = None

        for attempt in range(MAX_RETRIES + 1):
            self.wait()
            headers = {"User-Agent": USER_AGENT, "Accept": accept}
            if extra_headers:
                headers.update(extra_headers)
            request = urllib.request.Request(url, headers=headers)

            try:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                    result = (
                        response.read(),
                        response.headers.get("Content-Type", ""),
                        response.geturl(),
                        response.status,
                    )
                self.last_request = time.monotonic()
                return result

            except urllib.error.HTTPError as exc:
                self.last_request = time.monotonic()
                last_error = exc
                # Do not retry permanent access / authorization / DOI errors.
                if exc.code in (400, 401, 403, 404, 410, 451):
                    raise
                retry_after = exc.headers.get("Retry-After", "")
                delay = (
                    min(60, int(retry_after))
                    if retry_after.isdigit()
                    else min(30, 2 ** attempt)
                )

            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.last_request = time.monotonic()
                last_error = exc
                delay = min(30, 2 ** attempt)

            if attempt < MAX_RETRIES:
                print(
                    f"      Temporary request failure: {last_error}. "
                    f"Retrying in {delay}s..."
                )
                time.sleep(delay)

        raise RuntimeError(
            f"Request failed after retries: "
            f"{type(last_error).__name__}: {last_error}"
        )

    def allowed_by_robots(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        if origin not in self.robots_cache:
            robots_url = origin + "/robots.txt"
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(robots_url)
            try:
                data, _, _, _ = self.get(robots_url, "text/plain")
                parser.parse(data.decode("utf-8", errors="replace").splitlines())
                self.robots_cache[origin] = parser
            except Exception:
                # A robots.txt network failure is not itself permission to
                # ignore the publisher's policy; mark as unknown and continue
                # only at the conservative request interval set above.
                self.robots_cache[origin] = None

        parser = self.robots_cache[origin]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)


def make_record(
    doi: str,
    status: str,
    *,
    journal: str = "",
    title: str = "",
    article_url: str = "",
    pdf_url: str = "",
    oa_evidence: str = "",
    filename: str = "",
    size: int = 0,
    notes: str = "",
) -> dict[str, str]:
    return {
        "doi": doi,
        "publisher": "Elsevier",
        "journal": journal,
        "title": title,
        "article_url": article_url,
        "pdf_url": pdf_url,
        "oa_evidence": oa_evidence,
        "status": status,
        "file": filename,
        "bytes": str(size),
        "notes": notes,
        "checked_at": now_string(),
    }


def load_log() -> dict[str, dict[str, str]]:
    if not LOG_FILE.exists():
        return {}
    try:
        with LOG_FILE.open("r", newline="", encoding="utf-8-sig") as stream:
            return {
                row["doi"].casefold(): row
                for row in csv.DictReader(stream)
                if row.get("doi")
            }
    except Exception:
        return {}


def save_log(rows: dict[str, dict[str, str]]) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=LOG_FIELDS)
        writer.writeheader()
        for row in rows.values():
            writer.writerow({key: row.get(key, "") for key in LOG_FIELDS})


def get_optional_api_key() -> str:
    key = os.environ.get("ELSEVIER_API_KEY", "").strip()
    if key:
        print("Elsevier API key found in ELSEVIER_API_KEY.")
        return key

    if sys.stdin.isatty():
        print(
            "\nOptional: Elsevier API key.\n"
            "Press Enter to continue without it. OpenAlex OA discovery and "
            "publisher-page discovery will still be attempted."
        )
        try:
            return getpass.getpass("Elsevier API key (hidden; optional): ").strip()
        except (EOFError, KeyboardInterrupt):
            return ""
    return ""


def openalex_oa_data(doi: str, client: PoliteHTTP) -> tuple[bool, list[dict[str, str]], dict[str, str]]:
    """
    Return OA status, direct-PDF candidates and OA landing-page candidates.
    OpenAlex distinguishes a location's landing_page_url from its pdf_url:
    some OA copies have a repository/publisher page but no machine-readable
    direct PDF URL. Those landing pages are now inspected for a PDF link.
    """
    url = (
        OPENALEX_WORKS_API
        + "/https://doi.org/"
        + urllib.parse.quote(doi, safe="/()")
    )
    data, _, _, _ = client.get(url, "application/json")
    payload = json.loads(data.decode("utf-8", errors="replace"))

    oa = payload.get("open_access") or {}
    is_oa = bool(oa.get("is_oa", False))

    metadata = {
        "title": str(payload.get("title") or ""),
        "journal": str(
            ((payload.get("primary_location") or {}).get("source") or {}).get("display_name")
            or ""
        ),
    }

    candidates: list[dict[str, str]] = []
    if not is_oa:
        return False, candidates, metadata

    locations = []
    if payload.get("best_oa_location"):
        locations.append(payload["best_oa_location"])
    locations.extend(payload.get("locations") or [])

    seen = set()
    for location in locations:
        if not location or location.get("is_oa") is False:
            continue

        location_source = (
            (location.get("source") or {}).get("display_name")
            or metadata["journal"]
        )
        location_title = metadata["title"]

        pdf_url = location.get("pdf_url")
        if pdf_url and pdf_url not in seen:
            seen.add(pdf_url)
            candidates.append({
                "url": str(pdf_url),
                "source": "OpenAlex OA direct PDF",
                "is_oa_verified": "true",
                "kind": "pdf",
                "journal": str(location_source),
                "title": location_title,
            })

        landing_url = location.get("landing_page_url")
        if landing_url and landing_url not in seen:
            seen.add(landing_url)
            candidates.append({
                "url": str(landing_url),
                "source": "OpenAlex OA landing page",
                "is_oa_verified": "true",
                "kind": "landing_page",
                "journal": str(location_source),
                "title": location_title,
            })

    return True, candidates, metadata

def resolve_elsevier_page(doi: str, client: PoliteHTTP) -> tuple[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    _, _, final_url, _ = client.get(doi_url, "text/html,application/xhtml+xml")

    if not is_elsevier_host(final_url):
        raise ValueError(
            f"DOI did not resolve to a recognized Elsevier platform: {final_url}"
        )
    return doi_url, final_url


def publisher_page_data(
    article_url: str,
    page_html: str,
) -> tuple[bool, list[dict[str, str]], dict[str, str]]:
    parser = PageParser()
    parser.feed(page_html)

    metadata = {
        "title": (
            parser.meta.get("citation_title")
            or parser.meta.get("dc.title")
            or parser.meta.get("og:title")
            or ""
        ),
        "journal": (
            parser.meta.get("citation_journal_title")
            or parser.meta.get("prism.publicationname")
            or parser.meta.get("dc.source")
            or ""
        ),
    }

    searchable = (
        page_html + " " + " ".join(parser.meta.values())
    ).lower()

    # Conservative positive indicators only. A DOI prefix is not proof of OA.
    oa_markers = (
        "open access",
        "open-access",
        "openaccess",
        "creativecommons.org/licenses",
        "creative commons attribution",
        "cc by 4.0",
        "cc-by-4.0",
        "article is published open access",
    )
    is_oa_page = any(marker in searchable for marker in oa_markers)

    candidates: list[dict[str, str]] = []
    if not is_oa_page:
        return False, candidates, metadata

    for key in ("citation_pdf_url", "citation_pdf", "og:pdf"):
        value = parser.meta.get(key)
        if value:
            candidates.append({
                "url": urllib.parse.urljoin(article_url, html.unescape(value)),
                "source": "Elsevier article-page PDF metadata",
                "is_oa_verified": "true",
                **metadata,
            })

    for href in parser.links:
        absolute = urllib.parse.urljoin(article_url, html.unescape(href))
        low = absolute.lower()
        if ".pdf" in low or "/pdfft" in low or "downloadpdf" in low:
            candidates.append({
                "url": absolute,
                "source": "Elsevier article-page PDF link",
                "is_oa_verified": "true",
                **metadata,
            })

    # ScienceDirect commonly uses this PDF route, but it is attempted only
    # after a positive OA signal was found on the article page.
    parsed = urllib.parse.urlsplit(article_url)
    if parsed.hostname and parsed.hostname.lower().endswith("sciencedirect.com"):
        path = parsed.path.rstrip("/")
        if "/science/article/pii/" in path:
            candidates.append({
                "url": urllib.parse.urlunsplit(
                    (parsed.scheme, parsed.netloc, path + "/pdfft", "", "")
                ),
                "source": "ScienceDirect PDF endpoint (OA page verified)",
                "is_oa_verified": "true",
                **metadata,
            })

    unique, seen = [], set()
    for candidate in candidates:
        url = candidate["url"]
        parsed_candidate = urllib.parse.urlparse(url)
        if parsed_candidate.scheme not in ("http", "https"):
            continue
        if not is_elsevier_host(url):
            continue
        if url not in seen:
            seen.add(url)
            unique.append(candidate)

    return True, unique, metadata


def try_elsevier_api_pdf(
    doi: str,
    api_key: str,
    client: PoliteHTTP,
    metadata: dict[str, str],
    article_url: str,
    oa_evidence: str,
) -> dict[str, str] | None:
    """
    Try the official Article Retrieval API with Accept: application/pdf.
    This is called only after an OA status has been established elsewhere.
    An API key does not itself grant subscription entitlement.
    """
    if not api_key:
        return None

    encoded_doi = urllib.parse.quote(doi, safe="/()")
    url = ELSEVIER_ARTICLE_API + encoded_doi
    headers = {"X-ELS-APIKey": api_key}

    data, content_type, final_url, _ = client.get(
        url,
        "application/pdf",
        extra_headers=headers,
    )

    if not data.startswith(b"%PDF-"):
        raise RuntimeError(
            "Elsevier Article Retrieval API did not return a PDF "
            f"(Content-Type: {content_type[:120]})."
        )

    target = OUTPUT_DIR / doi_filename(doi)
    temporary = target.with_suffix(target.suffix + ".part")
    temporary.write_bytes(data)
    temporary.replace(target)

    return make_record(
        doi,
        "DOWNLOADED",
        journal=metadata.get("journal", ""),
        title=metadata.get("title", ""),
        article_url=article_url,
        pdf_url=final_url,
        oa_evidence=oa_evidence,
        filename=target.name,
        size=len(data),
        notes="PDF retrieved through official Elsevier Article Retrieval API; signature verified",
    )


def download_candidate(
    doi: str,
    candidate: dict[str, str],
    client: PoliteHTTP,
    metadata: dict[str, str],
    article_url: str,
    oa_evidence: str,
) -> dict[str, str] | None:
    """
    Retrieve a verified OA PDF. If an OpenAlex OA location has only a
    landing-page URL, inspect that page and discover its PDF link.
    """
    url = candidate.get("url", "")
    if not url:
        return None

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None

    if candidate.get("is_oa_verified") != "true":
        return None

    # OpenAlex has explicitly identified the location as OA. Its repository
    # or publisher may be hosted outside Elsevier, so allow that known OA URL.
    from_openalex = candidate.get("source", "").startswith("OpenAlex")
    if not is_elsevier_host(url) and not from_openalex:
        return None

    pdf_candidates = [url] if candidate.get("kind") != "landing_page" else []

    if candidate.get("kind") == "landing_page":
        try:
            print(f"      Inspecting OA landing page: {url}")
            page_data, _, final_page_url, _ = client.get(
                url, "text/html,application/xhtml+xml"
            )
            page_html = page_data.decode("utf-8", errors="replace")
            parser = PageParser()
            parser.feed(page_html)

            for field in ("citation_pdf_url", "citation_pdf", "og:pdf"):
                value = parser.meta.get(field)
                if value:
                    pdf_candidates.append(
                        urllib.parse.urljoin(final_page_url, html.unescape(value))
                    )

            for href in parser.links:
                absolute = urllib.parse.urljoin(final_page_url, html.unescape(href))
                low = absolute.lower()
                if (
                    ".pdf" in low
                    or "/content/pdf/" in low
                    or "/pdfft" in low
                    or "downloadpdf" in low
                ):
                    pdf_candidates.append(absolute)

            # A few platforms expose a predictable PDF endpoint on the article page.
            # Only use the endpoint when the OA landing page itself was identified
            # by OpenAlex as an OA location.
            page_parsed = urllib.parse.urlsplit(final_page_url)
            page_path = page_parsed.path.rstrip("/")
            if (
                page_parsed.hostname
                and page_parsed.hostname.lower().endswith("sciencedirect.com")
                and "/science/article/pii/" in page_path
            ):
                pdf_candidates.append(
                    urllib.parse.urlunsplit(
                        (page_parsed.scheme, page_parsed.netloc,
                         page_path + "/pdfft", "", "")
                    )
                )

        except urllib.error.HTTPError as exc:
            print(f"      OA landing page returned HTTP {exc.code}.")
            return None
        except Exception as exc:
            print(f"      Could not inspect OA landing page: {type(exc).__name__}: {exc}")
            return None

    unique_pdf_urls = []
    seen = set()
    for candidate_url in pdf_candidates:
        parsed_pdf = urllib.parse.urlparse(candidate_url)
        if parsed_pdf.scheme not in ("http", "https"):
            continue
        if candidate_url not in seen:
            seen.add(candidate_url)
            unique_pdf_urls.append(candidate_url)

    for pdf_url in unique_pdf_urls:
        try:
            if not client.allowed_by_robots(pdf_url):
                print(f"      Skipping PDF URL: robots.txt disallows retrieval.")
                continue

            data, content_type, final_url, _ = client.get(
                pdf_url,
                "application/pdf,application/octet-stream;q=0.9,*/*;q=0.5",
            )

            if not data.startswith(b"%PDF-"):
                print(
                    "      Candidate did not return a PDF "
                    f"(Content-Type: {content_type[:100]})."
                )
                continue

            target = OUTPUT_DIR / doi_filename(doi)
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(data)
            temporary.replace(target)

            return make_record(
                doi,
                "DOWNLOADED",
                journal=candidate.get("journal") or metadata.get("journal", ""),
                title=candidate.get("title") or metadata.get("title", ""),
                article_url=article_url or url,
                pdf_url=final_url,
                oa_evidence=oa_evidence,
                filename=target.name,
                size=len(data),
                notes=(
                    "Verified PDF signature; discovered through "
                    f"{candidate.get('source', 'OA location')}"
                ),
            )

        except urllib.error.HTTPError as exc:
            print(
                f"      PDF host returned HTTP {exc.code} "
                f"({urllib.parse.urlparse(pdf_url).hostname})."
            )
            continue
        except Exception as exc:
            print(f"      PDF candidate failed: {type(exc).__name__}: {exc}")
            continue

    return None

def automatic_download(
    doi: str,
    client: PoliteHTTP,
    api_key: str,
    api_state: dict[str, bool],
) -> dict[str, str]:
    """
    Automatic retrieval order:
      1. Use OpenAlex OA direct PDF URLs immediately.
      2. Inspect OpenAlex OA landing pages for PDF links.
      3. Resolve and inspect the Elsevier publisher page.
      4. Try the Elsevier Article Retrieval API only after OA evidence exists.

    This ordering is intentional: a blocked publisher landing page must not
    prevent use of a direct OA repository PDF that OpenAlex already identified.
    """
    target = OUTPUT_DIR / doi_filename(doi)

    if target.is_file() and valid_pdf(target):
        return make_record(
            doi,
            "ALREADY_PRESENT",
            filename=target.name,
            size=target.stat().st_size,
            oa_evidence="Previously verified local PDF",
            notes="Existing PDF signature verified",
        )

    metadata: dict[str, str] = {}
    candidates: list[dict[str, str]] = []
    is_oa = False
    oa_evidence = ""
    resolved_page = ""

    # STEP 1: Discover OpenAlex OA copies and try them BEFORE resolving the publisher DOI.
    print("    Checking OpenAlex open-access records...")
    try:
        is_oa, candidates, metadata = openalex_oa_data(doi, client)
        if is_oa:
            direct_count = sum(
                1 for c in candidates if c.get("kind") != "landing_page"
            )
            landing_count = sum(
                1 for c in candidates if c.get("kind") == "landing_page"
            )
            oa_evidence = "OpenAlex reports an open-access location"
            print(
                "    OpenAlex: OA copy identified "
                f"({direct_count} direct PDF link(s), "
                f"{landing_count} landing page(s))."
            )

            # Try direct PDF URLs and inspect OpenAlex OA landing pages now.
            seen = set()
            for candidate in candidates:
                candidate_url = candidate.get("url", "")
                if not candidate_url or candidate_url in seen:
                    continue
                seen.add(candidate_url)

                result = download_candidate(
                    doi,
                    candidate,
                    client,
                    metadata,
                    candidate_url if candidate.get("kind") == "landing_page" else "",
                    oa_evidence,
                )
                if result:
                    return result
        else:
            print("    OpenAlex: no OA copy identified.")

    except Exception as exc:
        print(f"    OpenAlex lookup unavailable: {type(exc).__name__}: {exc}")

    # STEP 2: Resolve and inspect Elsevier's own landing page.
    # This is a fallback, not a prerequisite for using OpenAlex locations.
    page_candidates: list[dict[str, str]] = []
    try:
        print("    Inspecting Elsevier article page...")
        doi_url, article_url = resolve_elsevier_page(doi, client)
        page_data, _, resolved_page, _ = client.get(
            article_url, "text/html,application/xhtml+xml"
        )
        page_html = page_data.decode("utf-8", errors="replace")

        page_is_oa, page_candidates, page_metadata = publisher_page_data(
            resolved_page, page_html
        )
        for key, value in page_metadata.items():
            if value and not metadata.get(key):
                metadata[key] = value

        if page_is_oa:
            is_oa = True
            if oa_evidence:
                oa_evidence += "; Elsevier page also shows OA/licence indicators"
            else:
                oa_evidence = "Elsevier publisher page shows OA/licence indicators"

            for candidate in page_candidates:
                result = download_candidate(
                    doi, candidate, client, metadata, resolved_page, oa_evidence
                )
                if result:
                    return result
        else:
            print("    Elsevier page did not expose a clear OA/licence indicator.")

    except Exception as exc:
        print(
            "    Elsevier landing-page lookup failed; previously discovered "
            f"OA copies have already been tried. Details: {type(exc).__name__}: {exc}"
        )

    if not is_oa:
        raise RuntimeError(
            "No OA status was confirmed by OpenAlex or Elsevier page metadata. "
            "This is not proof that no legal OA copy exists."
        )

    # STEP 3: The API is optional and often subject to separate entitlements.
    # Use it only after an OA status has been independently established.
    if api_key and not api_state.get("disabled", False):
        print("    Trying official Elsevier Article Retrieval API (PDF view)...")
        try:
            api_result = try_elsevier_api_pdf(
                doi, api_key, client, metadata, resolved_page, oa_evidence
            )
            if api_result:
                return api_result
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                api_state["disabled"] = True
                print(
                    f"    Elsevier API returned HTTP {exc.code}. "
                    "Disabling further API PDF calls for this run; "
                    "OpenAlex OA and publisher-page retrieval remain available. "
                    "Check API format permissions and institutional entitlements."
                )
            else:
                print(f"    Elsevier API HTTP {exc.code}: {exc.reason}")
        except Exception as exc:
            print(f"    Elsevier API did not return a PDF: {type(exc).__name__}: {exc}")

    raise RuntimeError(
        "An OA copy was identified, but none of its discovered PDF routes "
        "returned a valid PDF. The paper will be offered in the manual pass."
    )

def manual_download(doi: str) -> dict[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    target = OUTPUT_DIR / doi_filename(doi)

    print("\n" + "-" * 78)
    print(f"DOI: {doi}")
    print(f"Opening DOI: {doi_url}")
    print(f"Expected filename: {target.name}")
    print("Download only a copy permitted by the article's licence or your access rights.")
    webbrowser.open(doi_url, new=2)

    while True:
        raw = input("Paste downloaded PDF full path (Enter to skip): ").strip()
        if not raw:
            return make_record(
                doi,
                "MANUAL_SKIPPED",
                article_url=doi_url,
                notes="User skipped manual retrieval",
            )

        source = Path(raw.strip('"')).expanduser()
        if not source.is_file():
            print("File not found. Try again or press Enter to skip.")
            continue

        if not valid_pdf(source):
            print("Selected file is not a valid PDF (missing %PDF- signature).")
            continue

        try:
            if source.resolve() != target.resolve():
                shutil.copy2(source, target)
            return make_record(
                doi,
                "DOWNLOADED_MANUALLY",
                article_url=doi_url,
                filename=target.name,
                size=target.stat().st_size,
                notes="User-provided PDF; signature verified",
            )
        except OSError as exc:
            print(f"Copy failed: {exc}")


def main() -> int:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    input_file = next(
        (candidate for candidate in INPUT_FILE_CANDIDATES if candidate.is_file()),
        None,
    )

    if input_file is None:
        expected = "\n".join(f"  - {p.name}" for p in INPUT_FILE_CANDIDATES)
        print(
            "ERROR: No input DOI file was found in the program folder.\n"
            "The program checks these names in order:\n"
            f"{expected}\n\n"
            f"Program folder: {ROOT}\n"
            "Place your DOI TXT file beside this Python program.",
            file=sys.stderr,
        )
        return 2

    try:
        all_dois = extract_dois(read_text_robust(input_file))
    except Exception as exc:
        print(
            f"ERROR: Could not read input file {input_file.name}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    elsevier_dois = [doi for doi in all_dois if is_elsevier_candidate(doi)]
    other_dois = [doi for doi in all_dois if not is_elsevier_candidate(doi)]

    write_lines(ELSEVIER_DOI_FILE, elsevier_dois)
    write_lines(OTHER_DOI_FILE, other_dois)

    print("=" * 76)
    print("ELSEVIER OPEN-ACCESS PAPER DOWNLOADER")
    print("=" * 76)
    print(f"Input file: {input_file.name}")
    if input_file.name != INPUT_FILE_CANDIDATES[0].name:
        print("NOTE: Used a compatible fallback input filename.")
    print(f"Unique DOIs found: {len(all_dois)}")
    print(f"Elsevier candidate DOIs: {len(elsevier_dois)}")
    print(f"Other publisher DOIs: {len(other_dois)}")
    print(f"Elsevier DOI list: {ELSEVIER_DOI_FILE.name}")
    print(f"Other DOI list: {OTHER_DOI_FILE.name}")

    if not elsevier_dois:
        print("\nNo likely Elsevier DOI prefixes were found.")
        return 0

    api_key = get_optional_api_key()
    client = PoliteHTTP()
    rows = load_log()
    api_state = {"disabled": False}

    print("\nPASS 1: AUTOMATIC DOWNLOAD")
    print("Every Elsevier candidate will be processed before manual retrieval.\n")

    for index, doi in enumerate(elsevier_dois, 1):
        print(f"[{index}/{len(elsevier_dois)}] Checking {doi}")
        try:
            result = automatic_download(doi, client, api_key, api_state)
            rows[doi.casefold()] = result
            print(f"    {result['status']}: {result.get('file', '')}")
        except Exception as exc:
            note = f"{type(exc).__name__}: {str(exc)[:350]}"
            rows[doi.casefold()] = make_record(
                doi, "AUTO_FAILED", notes=note
            )
            print(f"    AUTO_FAILED: {note}")

        save_log(rows)

    pending: list[str] = []
    for doi in elsevier_dois:
        target = OUTPUT_DIR / doi_filename(doi)
        if not (target.is_file() and valid_pdf(target)):
            pending.append(doi)

    print("\nAUTOMATIC PASS COMPLETE")
    print(f"Elsevier candidates processed: {len(elsevier_dois)}")
    print(f"Verified PDFs saved/already present: {len(elsevier_dois) - len(pending)}")
    print(f"Remaining for manual pass: {len(pending)}")

    if pending:
        answer = input("\nStart manual download pass? [y/N]: ").strip().lower()
        if answer in ("y", "yes"):
            print("\nPASS 2: MANUAL DOWNLOAD")
            for index, doi in enumerate(pending, 1):
                print(f"\n[{index}/{len(pending)}]")
                result = manual_download(doi)
                rows[doi.casefold()] = result
                save_log(rows)
        else:
            print("Manual pass not started. Remaining DOIs are recorded in the log.")

    unresolved: list[str] = []
    downloaded = 0
    for doi in elsevier_dois:
        target = OUTPUT_DIR / doi_filename(doi)
        if target.is_file() and valid_pdf(target):
            downloaded += 1
        else:
            unresolved.append(doi)

    write_lines(UNRESOLVED_FILE, unresolved)

    print("\nFINAL REPORT")
    print(f"Elsevier candidates: {len(elsevier_dois)}")
    print(f"Verified PDFs saved: {downloaded}")
    print(f"Still unresolved: {len(unresolved)}")
    print(f"PDF folder: {OUTPUT_DIR}")
    print(f"Download log: {LOG_FILE}")
    if unresolved:
        print(f"Unresolved DOI list: {UNRESOLVED_FILE}")

    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Completed PDFs and log entries have been retained.")
        raise SystemExit(130)
