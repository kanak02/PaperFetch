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
Springer Nature Open-Access Paper Downloader
============================================

Fixed input file beside this script:
    non_frontiers_dois.txt

The downloader targets Springer Nature publications across Nature Portfolio,
Springer, SpringerOpen, and BioMed Central. It does NOT assume that every
10.1038 or 10.1007 DOI is open access.

Workflow:
  1. Read and normalize all DOI strings from non_mdpi_frontiers_dois.txt.
  2. Shortlist likely Springer Nature DOI prefixes and save doi.txt.
  3. Save other DOI prefixes to non_mdpi_frontiers_springer_dois.txt.
  4. For every shortlisted DOI, attempt automatic retrieval using:
       a. Springer Nature Open Access API (optional API key)
       b. OpenAlex locations explicitly identified as open access
       c. Publisher article page PDF links, only when the page indicates OA
          or the DOI belongs to the BioMed Central 10.1186/ family.
  5. Finish the entire automatic pass before offering manual retrieval.
  6. Validate downloaded files by checking the PDF signature.
  7. Save PDFs with DOI-based names and maintain a persistent CSV log.

The program retrieves available open-access copies only. It does not bypass
paywalls, authentication, publisher controls, or institutional subscriptions.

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
INPUT_FILE = ROOT / "non_mdpi_frontiers_dois.txt"
SPRINGER_DOI_FILE = ROOT / "doi.txt"
OTHER_DOI_FILE = ROOT / "non_mdpi_frontiers_springer_dois.txt"

OUTPUT_DIR = ROOT / "library"
LOG_FILE = OUTPUT_DIR / "springer_nature_download_log.csv"

# DOI prefixes commonly used by Springer Nature / Nature Portfolio.
# Final publisher identity is checked after DOI resolution; prefix alone is
# not treated as proof that a DOI belongs to Springer Nature.
SPRINGER_PREFIXES = (
    "10.1007/",
    "10.1038/",
    "10.1186/",
    "10.1057/",
    "10.1617/",
    "10.1134/",
)

SPRINGER_HOSTS = (
    "nature.com",
    "springer.com",
    "springerlink.com",
    "springeropen.com",
    "biomedcentral.com",
    "springernature.com",
)

SPRINGER_OA_API = "https://api.springernature.com/openaccess/json"
OPENALEX_WORKS_API = "https://api.openalex.org/works"

DOI_PATTERN = re.compile(
    r"(?i)(?<![A-Z0-9])10\.\d{4,9}/[-._;()/:A-Z0-9]+"
)

USER_AGENT = (
    "AcademicResearchOpenAccessDownloader/1.0 "
    "(polite retrieval of publisher-designated open-access articles)"
)
REQUEST_TIMEOUT = 60
MAX_RETRIES = 4
MIN_REQUEST_DELAY = 1.25

LOG_FIELDS = [
    "doi",
    "publisher",
    "journal",
    "title",
    "article_url",
    "pdf_url",
    "status",
    "file",
    "bytes",
    "notes",
    "checked_at",
]


def now_string() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def normalize_doi(value: str) -> str:
    """Remove DOI labels/URLs and punctuation commonly attached in references."""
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
    results: list[str] = []
    seen: set[str] = set()
    for match in DOI_PATTERN.finditer(text):
        doi = normalize_doi(match.group(0))
        key = doi.casefold()
        if doi and key not in seen:
            seen.add(key)
            results.append(doi)
    return results


def write_lines(path: Path, values: list[str]) -> None:
    path.write_text(
        "".join(value + "\n" for value in values),
        encoding="utf-8",
    )


def is_springer_candidate(doi: str) -> bool:
    return doi.casefold().startswith(SPRINGER_PREFIXES)


def safe_doi_filename(doi: str) -> str:
    """Windows-safe filename that retains the DOI string except slash separators."""
    filename = doi.replace("/", "__")
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", filename)
    filename = filename.strip(" .")
    return filename + ".pdf"


def host_is_springer_nature(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain)
               for domain in SPRINGER_HOSTS)


def valid_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False


class PageParser(HTMLParser):
    """Collect page metadata, link tags, and anchor URLs."""
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.links: list[str] = []
        self.canonical = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        attributes = dict(attrs)
        tag = tag.lower()

        if tag == "meta":
            key = (
                attributes.get("name")
                or attributes.get("property")
                or attributes.get("http-equiv")
                or ""
            ).strip().lower()
            value = (attributes.get("content") or "").strip()
            if key and value:
                self.meta[key] = value

        elif tag == "link":
            href = (attributes.get("href") or "").strip()
            rel = (attributes.get("rel") or "").lower()
            if href:
                self.links.append(href)
                if "canonical" in rel:
                    self.canonical = href

        elif tag == "a":
            href = (attributes.get("href") or "").strip()
            if href:
                self.links.append(href)


class PoliteHTTP:
    """HTTP client with conservative retries and per-host robots.txt checks."""
    def __init__(self) -> None:
        self.last_request = 0.0
        self.robots_cache: dict[
            str, urllib.robotparser.RobotFileParser | None
        ] = {}

    def _wait(self) -> None:
        remaining = MIN_REQUEST_DELAY - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)

    def get(self, url: str, accept: str = "*/*"):
        last_error: Exception | None = None

        for attempt in range(MAX_RETRIES + 1):
            self._wait()
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                },
            )

            try:
                with urllib.request.urlopen(
                    request, timeout=REQUEST_TIMEOUT
                ) as response:
                    data = response.read()
                    result = (
                        data,
                        response.headers.get("Content-Type", ""),
                        response.geturl(),
                        response.status,
                    )
                self.last_request = time.monotonic()
                return result

            except urllib.error.HTTPError as exc:
                self.last_request = time.monotonic()
                last_error = exc

                # These are not transient server errors; do not keep retrying.
                if exc.code in (400, 401, 403, 404, 410, 451):
                    raise

                retry_after = exc.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(60, int(retry_after))
                else:
                    delay = min(30, 2 ** attempt)

            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.last_request = time.monotonic()
                last_error = exc
                delay = min(30, 2 ** attempt)

            if attempt < MAX_RETRIES:
                print(
                    f"      Temporary request problem: {last_error}. "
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
                # A failed robots.txt fetch is not interpreted as explicit
                # permission or explicit prohibition. The script continues
                # with a conservative, low request rate.
                self.robots_cache[origin] = None

        parser = self.robots_cache[origin]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)


def record(
    doi: str,
    status: str,
    *,
    journal: str = "",
    title: str = "",
    article_url: str = "",
    pdf_url: str = "",
    filename: str = "",
    size: int = 0,
    notes: str = "",
) -> dict[str, str]:
    return {
        "doi": doi,
        "publisher": "Springer Nature",
        "journal": journal,
        "title": title,
        "article_url": article_url,
        "pdf_url": pdf_url,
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
    key = os.environ.get("SPRINGERNATURE_API_KEY", "").strip()
    if key:
        print("Springer Nature API key found in SPRINGERNATURE_API_KEY.")
        return key

    if sys.stdin.isatty():
        print(
            "\nOptional: Springer Nature Open Access API key.\n"
            "A free API account may be registered at "
            "https://dev.springernature.com/.\n"
            "Press Enter to continue without an API key; OpenAlex and "
            "publisher-page OA discovery will still be attempted."
        )
        try:
            return getpass.getpass("Springer Nature API key (hidden; optional): ").strip()
        except (EOFError, KeyboardInterrupt):
            return ""

    return ""


def extract_api_pdf_urls(payload: dict[str, Any], doi: str) -> list[dict[str, str]]:
    """Extract PDF URLs only from an exact DOI record returned by OA API."""
    outputs: list[dict[str, str]] = []

    for item in payload.get("records", []) or []:
        item_doi = (
            item.get("doi")
            or item.get("identifier", "").replace("doi:", "")
            or ""
        ).strip().lower()

        if item_doi and item_doi != doi.lower():
            continue

        for url_item in item.get("url", []) or []:
            if not isinstance(url_item, dict):
                continue
            fmt = str(url_item.get("format", "")).lower()
            value = str(url_item.get("value", "")).strip()
            if value and (fmt == "pdf" or value.lower().split("?")[0].endswith(".pdf")):
                outputs.append({
                    "url": value,
                    "source": "Springer Nature Open Access API",
                    "journal": str(item.get("publicationName") or item.get("journalTitle") or ""),
                    "title": str(item.get("title") or ""),
                })

    # Some API payload versions expose pdfUrl or fullTextUrl fields.
    for item in payload.get("records", []) or []:
        item_doi = str(item.get("doi") or "").lower()
        if item_doi and item_doi != doi.lower():
            continue
        for field in ("pdfUrl", "pdf_url", "fullTextPdfUrl"):
            value = item.get(field)
            if isinstance(value, str) and value.strip():
                outputs.append({
                    "url": value.strip(),
                    "source": "Springer Nature Open Access API",
                    "journal": str(item.get("publicationName") or item.get("journalTitle") or ""),
                    "title": str(item.get("title") or ""),
                })

    seen, unique = set(), []
    for item in outputs:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)
    return unique


def springer_oa_api_candidates(
    doi: str, api_key: str, client: PoliteHTTP
) -> list[dict[str, str]]:
    if not api_key:
        return []

    params = urllib.parse.urlencode({
        "api_key": api_key,
        "q": f"doi:{doi}",
        "p": "5",
    })
    url = f"{SPRINGER_OA_API}?{params}"

    data, content_type, _, _ = client.get(
        url, "application/json"
    )
    if "json" not in content_type.lower() and not data.lstrip().startswith(b"{"):
        raise RuntimeError(
            f"Springer Nature OA API returned unexpected content type: {content_type}"
        )
    payload = json.loads(data.decode("utf-8", errors="replace"))
    return extract_api_pdf_urls(payload, doi)


def openalex_candidates(doi: str, client: PoliteHTTP) -> list[dict[str, str]]:
    # OpenAlex is used only to discover locations explicitly marked open access.
    work_url = (
        OPENALEX_WORKS_API
        + "/https://doi.org/"
        + urllib.parse.quote(doi, safe="/()")
    )
    data, _, _, _ = client.get(work_url, "application/json")
    payload = json.loads(data.decode("utf-8", errors="replace"))

    oa = payload.get("open_access") or {}
    if not oa.get("is_oa", False):
        return []

    outputs: list[dict[str, str]] = []
    locations = []

    best = payload.get("best_oa_location")
    if best:
        locations.append(best)
    locations.extend(payload.get("locations") or [])

    seen = set()
    for location in locations:
        if not location or location.get("is_oa") is False:
            continue
        pdf_url = location.get("pdf_url")
        if not pdf_url or pdf_url in seen:
            continue
        seen.add(pdf_url)
        source = location.get("landing_page_url") or "OpenAlex OA location"
        outputs.append({
            "url": str(pdf_url),
            "source": str(source),
            "journal": str((location.get("source") or {}).get("display_name") or ""),
            "title": str(payload.get("title") or ""),
        })

    return outputs


def resolve_publisher_article(doi: str, client: PoliteHTTP) -> tuple[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    _, _, final_url, _ = client.get(
        doi_url, "text/html,application/xhtml+xml"
    )

    if not host_is_springer_nature(final_url):
        raise ValueError(
            f"DOI resolved outside Springer Nature: {final_url}"
        )

    return doi_url, final_url


def publisher_page_candidates(
    article_url: str,
    page_html: str,
    doi: str,
) -> tuple[list[dict[str, str]], dict[str, str], bool]:
    parser = PageParser()
    parser.feed(page_html)

    # Open-access determination must not be inferred from DOI prefix alone.
    searchable = (page_html + " " + " ".join(parser.meta.values())).lower()
    oa_markers = (
        "open access",
        "open-access",
        "creativecommons.org/licenses",
        "creative commons",
        "cc by",
        "cc-by",
        "openaccess",
    )
    is_oa_page = (
        doi.lower().startswith("10.1186/")
        or any(marker in searchable for marker in oa_markers)
    )

    metadata = {
        "title": (
            parser.meta.get("citation_title")
            or parser.meta.get("dc.title")
            or parser.meta.get("og:title")
            or ""
        ),
        "journal": (
            parser.meta.get("citation_journal_title")
            or parser.meta.get("dc.source")
            or ""
        ),
    }

    candidates: list[dict[str, str]] = []
    if not is_oa_page:
        return candidates, metadata, False

    for field in ("citation_pdf_url", "citation_pdf", "og:pdf"):
        value = parser.meta.get(field)
        if value:
            candidates.append({
                "url": urllib.parse.urljoin(article_url, html.unescape(value)),
                "source": "Publisher article-page PDF metadata",
                **metadata,
            })

    for href in parser.links:
        absolute = urllib.parse.urljoin(article_url, html.unescape(href))
        low = absolute.lower()
        if (
            ".pdf" in low
            or "/content/pdf/" in low
            or "/pdf/" in low
            or "downloadpdf" in low
        ):
            candidates.append({
                "url": absolute,
                "source": "Publisher article-page PDF link",
                **metadata,
            })

    parsed = urllib.parse.urlsplit(article_url)
    path = parsed.path.rstrip("/")

    # Nature Portfolio article URL pattern: /articles/<article-id>.pdf
    if parsed.hostname and parsed.hostname.lower().endswith("nature.com"):
        if "/articles/" in path and not path.lower().endswith(".pdf"):
            candidates.append({
                "url": urllib.parse.urlunsplit(
                    (parsed.scheme, parsed.netloc, path + ".pdf", "", "")
                ),
                "source": "Nature article PDF endpoint",
                **metadata,
            })

    # SpringerLink article PDF endpoint. This is only attempted after the
    # article page itself has positively indicated open-access status.
    if parsed.hostname and "springer" in parsed.hostname.lower():
        candidates.append({
            "url": "https://link.springer.com/content/pdf/"
                   + urllib.parse.quote(doi, safe="/()") + ".pdf",
            "source": "SpringerLink article PDF endpoint",
            **metadata,
        })

    unique, seen = [], set()
    for item in candidates:
        url = item["url"]
        parsed_candidate = urllib.parse.urlparse(url)
        if parsed_candidate.scheme not in ("http", "https"):
            continue
        if not host_is_springer_nature(url):
            continue
        if url not in seen:
            seen.add(url)
            unique.append(item)

    return unique, metadata, True


def download_pdf_candidate(
    doi: str,
    candidate: dict[str, str],
    client: PoliteHTTP,
) -> dict[str, str] | None:
    url = candidate["url"]
    target = OUTPUT_DIR / safe_doi_filename(doi)

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None

    # OA repository links from OpenAlex may be hosted outside Springer Nature.
    # They are accepted only when OpenAlex explicitly marked the location OA.
    is_openalex_oa = candidate.get("source", "").startswith("https://") \
        or candidate.get("source", "").startswith("OpenAlex")
    if not host_is_springer_nature(url) and not is_openalex_oa:
        return None

    try:
        if not client.allowed_by_robots(url):
            print("      Skipping URL: robots.txt disallows retrieval.")
            return None

        data, content_type, final_url, _ = client.get(
            url, "application/pdf,application/octet-stream;q=0.9,*/*;q=0.5"
        )

        if not data.startswith(b"%PDF-"):
            print(
                f"      Candidate was not a PDF "
                f"(Content-Type: {content_type[:100]})."
            )
            return None

        temporary = target.with_suffix(target.suffix + ".part")
        temporary.write_bytes(data)
        temporary.replace(target)

        return record(
            doi,
            "DOWNLOADED",
            journal=candidate.get("journal", ""),
            title=candidate.get("title", ""),
            article_url=candidate.get("source", ""),
            pdf_url=final_url,
            filename=target.name,
            size=len(data),
            notes=f"Verified PDF signature; source: {candidate.get('source', '')}",
        )

    except urllib.error.HTTPError as exc:
        print(f"      HTTP {exc.code} for PDF candidate.")
        return None
    except Exception as exc:
        print(f"      Candidate failed: {type(exc).__name__}: {exc}")
        return None


def automatic_download(
    doi: str,
    client: PoliteHTTP,
    api_key: str,
) -> dict[str, str]:
    target = OUTPUT_DIR / safe_doi_filename(doi)

    if target.is_file() and valid_pdf(target):
        return record(
            doi,
            "ALREADY_PRESENT",
            filename=target.name,
            size=target.stat().st_size,
            notes="Existing PDF verified by PDF signature",
        )

    candidates: list[dict[str, str]] = []
    metadata: dict[str, str] = {}
    article_url = ""

    # 1. Springer Nature Open Access API, if the user has configured a key.
    if api_key:
        try:
            print("    Checking Springer Nature Open Access API...")
            candidates.extend(springer_oa_api_candidates(doi, api_key, client))
        except Exception as exc:
            print(f"    Springer OA API unavailable: {type(exc).__name__}: {exc}")

    # 2. OpenAlex locations explicitly marked as open access.
    try:
        print("    Checking OpenAlex open-access locations...")
        candidates.extend(openalex_candidates(doi, client))
    except Exception as exc:
        print(f"    OpenAlex lookup unavailable: {type(exc).__name__}: {exc}")

    # Try authoritative OA/API candidates before page scraping.
    unique_candidates, seen = [], set()
    for candidate in candidates:
        candidate_url = candidate.get("url", "")
        if candidate_url and candidate_url not in seen:
            seen.add(candidate_url)
            unique_candidates.append(candidate)

    for candidate in unique_candidates:
        downloaded = download_pdf_candidate(doi, candidate, client)
        if downloaded:
            downloaded["article_url"] = article_url
            if not downloaded.get("journal"):
                downloaded["journal"] = metadata.get("journal", "")
            if not downloaded.get("title"):
                downloaded["title"] = metadata.get("title", "")
            return downloaded

    # 3. Resolve the DOI and inspect the publisher page.
    doi_url, article_url = resolve_publisher_article(doi, client)
    page_data, _, resolved_page, _ = client.get(
        article_url, "text/html,application/xhtml+xml"
    )
    page_html = page_data.decode("utf-8", errors="replace")

    page_candidates, page_metadata, is_oa_page = publisher_page_candidates(
        resolved_page, page_html, doi
    )
    metadata.update(page_metadata)

    if not is_oa_page:
        raise RuntimeError(
            "No confirmed open-access copy found in Springer OA API/OpenAlex, "
            "and publisher page did not identify the article as open access"
        )

    for candidate in page_candidates:
        downloaded = download_pdf_candidate(doi, candidate, client)
        if downloaded:
            downloaded["article_url"] = resolved_page
            downloaded["journal"] = metadata.get("journal", "")
            downloaded["title"] = metadata.get("title", "")
            return downloaded

    raise RuntimeError(
        "Publisher page indicates open access, but no candidate returned "
        "a valid downloadable PDF"
    )


def manual_download(doi: str, client: PoliteHTTP) -> dict[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    target = OUTPUT_DIR / safe_doi_filename(doi)

    print("\n" + "-" * 78)
    print(f"DOI: {doi}")
    print(f"Opening DOI: {doi_url}")
    print(f"Expected filename: {target.name}")
    print("Download only a copy permitted by the article's licence or your access rights.")
    webbrowser.open(doi_url, new=2)

    while True:
        raw = input("Paste downloaded PDF full path (Enter to skip): ").strip()
        if not raw:
            return record(
                doi, "MANUAL_SKIPPED", article_url=doi_url,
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
            return record(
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

    if not INPUT_FILE.is_file():
        print(
            f"ERROR: Input file not found: {INPUT_FILE}\n"
            "Place non_frontiers_dois.txt in the same folder as this script.",
            file=sys.stderr,
        )
        return 2

    all_dois = extract_dois(read_text_robust(INPUT_FILE))
    springer_dois = [doi for doi in all_dois if is_springer_candidate(doi)]
    other_dois = [doi for doi in all_dois if not is_springer_candidate(doi)]

    write_lines(SPRINGER_DOI_FILE, springer_dois)
    write_lines(OTHER_DOI_FILE, other_dois)

    print("=" * 76)
    print("SPRINGER NATURE OPEN-ACCESS PAPER DOWNLOADER")
    print("=" * 76)
    print(f"Input file: {INPUT_FILE.name}")
    print(f"Unique DOIs found: {len(all_dois)}")
    print(f"Springer Nature candidate DOIs: {len(springer_dois)}")
    print(f"Other publisher DOIs: {len(other_dois)}")
    print(f"Candidate list: {SPRINGER_DOI_FILE.name}")
    print(f"Other DOI list: {OTHER_DOI_FILE.name}")

    if not springer_dois:
        print("\nNo likely Springer Nature DOI prefixes were found.")
        print("No downloading was attempted.")
        return 0

    api_key = get_optional_api_key()
    client = PoliteHTTP()
    rows = load_log()

    print("\nPASS 1: AUTOMATIC DOWNLOAD")
    print("All candidate DOIs will be processed before the manual pass begins.\n")

    for index, doi in enumerate(springer_dois, 1):
        print(f"[{index}/{len(springer_dois)}] Checking {doi}")
        try:
            result = automatic_download(doi, client, api_key)
            rows[doi.casefold()] = result
            print(f"    {result['status']}: {result.get('file', '')}")
        except Exception as exc:
            note = f"{type(exc).__name__}: {str(exc)[:350]}"
            rows[doi.casefold()] = record(
                doi, "AUTO_FAILED", notes=note
            )
            print(f"    AUTO_FAILED: {note}")

        save_log(rows)

    # A local signature check, rather than the log status alone, determines
    # whether a DOI is excluded from the manual queue.
    pending: list[str] = []
    for doi in springer_dois:
        target = OUTPUT_DIR / safe_doi_filename(doi)
        if not (target.is_file() and valid_pdf(target)):
            pending.append(doi)

    successful = len(springer_dois) - len(pending)
    print("\nAUTOMATIC PASS COMPLETE")
    print(f"Candidate DOIs processed: {len(springer_dois)}")
    print(f"Verified PDFs saved/already present: {successful}")
    print(f"Remaining for manual pass: {len(pending)}")

    if pending:
        answer = input("\nStart manual download pass? [y/N]: ").strip().lower()
        if answer in ("y", "yes"):
            print("\nPASS 2: MANUAL DOWNLOAD")
            for index, doi in enumerate(pending, 1):
                print(f"\n[{index}/{len(pending)}]")
                result = manual_download(doi, client)
                rows[doi.casefold()] = result
                save_log(rows)
        else:
            print("Manual pass not started. Remaining DOIs are recorded in the log.")

    final_count = 0
    unresolved = []
    for doi in springer_dois:
        target = OUTPUT_DIR / safe_doi_filename(doi)
        if target.is_file() and valid_pdf(target):
            final_count += 1
        else:
            unresolved.append(doi)

    print("\nFINAL REPORT")
    print(f"Springer Nature candidate DOIs: {len(springer_dois)}")
    print(f"Verified PDFs saved: {final_count}")
    print(f"Still unresolved: {len(unresolved)}")
    print(f"PDF folder: {OUTPUT_DIR}")
    print(f"Download log: {LOG_FILE}")
    if unresolved:
        print(f"Unresolved DOI list: {ROOT / 'springer_nature_unresolved_dois.txt'}")
        write_lines(ROOT / "springer_nature_unresolved_dois.txt", unresolved)
    else:
        unresolved_file = ROOT / "springer_nature_unresolved_dois.txt"
        if unresolved_file.exists():
            unresolved_file.unlink()

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Completed PDFs and log entries have been retained.")
        raise SystemExit(130)
