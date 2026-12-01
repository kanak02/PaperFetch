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

"""MDPI DOI Paper Downloader — single-file, two-pass edition.

Workflow
--------
1. Read ./Citation_DOI_Mapping.txt (fixed input filename).
2. Extract unique DOI strings. MDPI journal DOIs (10.3390/...) are written
   to ./doi.txt. Other DOI prefixes are written to ./non_mdpi_dois.txt.
3. AUTOMATIC PASS: resolve each MDPI DOI to its MDPI article page, inspect the
   publisher-provided PDF metadata/links, and retrieve a PDF where permitted.
4. MANUAL PASS: after the complete automatic pass, open each remaining DOI
   in the browser. The user downloads the PDF and supplies its local path.

Output
------
./doi.txt
./non_mdpi_dois.txt
./library/<DOI-derived-name>.pdf
./library/mdpi_download_log.csv

Windows cannot use '/' in filenames, so it is replaced by '__'. For example:
10.3390/ma14123306 -> 10.3390__ma14123306.pdf

The program uses only the Python standard library. It does not bypass access
controls, evade HTTP 403 responses, automate logins, or ignore robots.txt.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import re
import shutil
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
INPUT_FILE = ROOT / "Citation_DOI_Mapping.txt"
DOI_FILE = ROOT / "doi.txt"
NON_MDPI_FILE = ROOT / "non_mdpi_dois.txt"
OUT = ROOT / "library"
LOG = OUT / "mdpi_download_log.csv"
MDPI_PREFIX = "10.3390/"
UA = "MDPI-DOI-Paper-Downloader/1.0"
REQUEST_TIMEOUT = 60
MAX_RETRIES = 4
MIN_REQUEST_DELAY = 1.5
MAX_HTML_BYTES = 12 * 1024 * 1024
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524}
TRAILING_PUNCTUATION = ".,;:!?\u3002\uff0c\uff1b"
DOI_PATTERN = re.compile(r"(?i)(?<![A-Z0-9])10\.\d{4,9}/[^\s<>\"']+")
FIELDS = [
    "doi", "status", "file", "bytes", "article_url", "pdf_url", "title",
    "notes", "checked_at",
]


def now_string() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def normalize_doi(token: str) -> str:
    value = html.unescape(token.strip()).strip("([{<\"'")
    value = re.sub(r"(?i)^https?://(?:dx\.)?doi\.org/", "", value)
    value = re.sub(r"(?i)^doi\s*:\s*", "", value)
    value = value.rstrip(TRAILING_PUNCTUATION)
    pairs = {")": "(", "]": "[", "}": "{"}
    changed = True
    while changed and value:
        changed = False
        for close, opening in pairs.items():
            if value.endswith(close) and value.count(close) > value.count(opening):
                value = value[:-1]
                changed = True
    return value.strip()


def extract_dois(text: str) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for match in DOI_PATTERN.finditer(text):
        doi = normalize_doi(match.group(0))
        if not re.fullmatch(r"10\.\d{4,9}/\S+", doi, flags=re.I):
            continue
        key = doi.casefold()
        if key not in seen:
            seen.add(key)
            unique.append(doi)
    return unique


def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def doi_filename(doi: str) -> str:
    name = doi.replace("/", "__")
    name = re.sub(r'[<>:"\\|?*\x00-\x1f]', "_", name)
    return name.rstrip(" .") + ".pdf"


def is_pdf_bytes(data: bytes) -> bool:
    return data.startswith(b"%PDF-")


def is_pdf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(5) == b"%PDF-"
    except OSError:
        return False


class ArticlePageParser(HTMLParser):
    """Collect publisher metadata, canonical article URL, and possible PDF hrefs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.canonical = ""
        self.pdf_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "meta":
            key = (a.get("name") or a.get("property") or a.get("itemprop") or "").strip().casefold()
            content = a.get("content", "").strip()
            if key and content:
                self.meta[key] = content
        elif tag.lower() == "link":
            rel = a.get("rel", "").casefold().split()
            if "canonical" in rel and a.get("href"):
                self.canonical = a["href"].strip()
        elif tag.lower() in {"a", "iframe", "embed"}:
            href = (a.get("href") or a.get("src") or "").strip()
            if href:
                low = urllib.parse.urlparse(href).path.casefold()
                if low.endswith(".pdf") or low.endswith("/pdf"):
                    self.pdf_links.append(href)


def is_mdpi_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").casefold()
    return host == "mdpi.com" or host.endswith(".mdpi.com")


def safe_url_join(base: str, candidate: str) -> str:
    return urllib.parse.urljoin(base, html.unescape(candidate.strip()))


class HttpClient:
    """Rate-limited HTTP client with retries for temporary server/network errors."""

    def __init__(self) -> None:
        self.last_request = 0.0

    def wait(self) -> None:
        remaining = MIN_REQUEST_DELAY - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)

    @staticmethod
    def retry_delay(headers: Any, attempt: int) -> float:
        retry_after = headers.get("Retry-After") if headers else None
        if retry_after:
            try:
                return min(max(float(retry_after), 1.0), 60.0)
            except (TypeError, ValueError):
                pass
        return min(2 ** attempt, 30)

    def get(self, url: str, accept: str) -> tuple[bytes, str, str]:
        headers = {
            "User-Agent": UA,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.8",
        }
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            self.wait()
            request = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                    data = response.read()
                    content_type = response.headers.get("Content-Type", "")
                    final_url = response.geturl()
                self.last_request = time.monotonic()
                return data, content_type, final_url
            except urllib.error.HTTPError as exc:
                self.last_request = time.monotonic()
                last_error = exc
                if exc.code == 403:
                    raise RuntimeError("HTTP 403: MDPI refused this automated request; manual browser access is required") from exc
                if exc.code not in TRANSIENT_HTTP:
                    raise
                delay = self.retry_delay(exc.headers, attempt)
                if attempt < MAX_RETRIES:
                    print(f"    Temporary HTTP {exc.code}; retrying in {delay:.0f}s ({attempt + 1}/{MAX_RETRIES})")
                    time.sleep(delay)
            except (TimeoutError, OSError, urllib.error.URLError) as exc:
                self.last_request = time.monotonic()
                last_error = exc
                if attempt < MAX_RETRIES:
                    delay = min(2 ** attempt, 30)
                    print(f"    Temporary network error; retrying in {delay}s ({attempt + 1}/{MAX_RETRIES})")
                    time.sleep(delay)
        if last_error:
            raise last_error
        raise RuntimeError("Request failed after retries")


class RobotsPolicy:
    """Cache robots.txt rules per host; fail closed if the policy cannot be checked."""

    def __init__(self, http: HttpClient) -> None:
        self.http = http
        self.parsers: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return False
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self.parsers:
            robots_url = origin + "/robots.txt"
            try:
                data, _, _ = self.http.get(robots_url, "text/plain,*/*;q=0.5")
                parser = urllib.robotparser.RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(data.decode("utf-8", errors="replace").splitlines())
                self.parsers[origin] = parser
            except urllib.error.HTTPError as exc:
                # Only a definitive missing file (404/410) is treated as no rules.
                self.parsers[origin] = None if exc.code in {404, 410} else False
            except Exception:
                self.parsers[origin] = False
        parser = self.parsers[origin]
        if parser is None:
            return True
        if parser is False:
            return False
        return parser.can_fetch(UA, url)


def read_log() -> dict[str, dict[str, str]]:
    if not LOG.exists():
        return {}
    try:
        with LOG.open("r", newline="", encoding="utf-8-sig") as stream:
            return {
                row.get("doi", "").casefold(): row
                for row in csv.DictReader(stream)
                if row.get("doi")
            }
    except (OSError, csv.Error):
        return {}


def write_log(records: dict[str, dict[str, str]]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    temp = LOG.with_suffix(".csv.tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        for record in records.values():
            writer.writerow({field: record.get(field, "") for field in FIELDS})
    temp.replace(LOG)


def update_record(
    records: dict[str, dict[str, str]], doi: str, status: str, note: str,
    target: Path | None = None, article_url: str = "", pdf_url: str = "", title: str = "",
) -> None:
    valid = target if target and target.is_file() and is_pdf_file(target) else None
    records[doi.casefold()] = {
        "doi": doi,
        "status": status,
        "file": valid.name if valid else "",
        "bytes": str(valid.stat().st_size) if valid else "0",
        "article_url": article_url,
        "pdf_url": pdf_url,
        "title": title,
        "notes": note,
        "checked_at": now_string(),
    }
    write_log(records)


def get_article_and_pdf_candidates(doi: str, http: HttpClient) -> tuple[str, str, list[str], str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    page_data, content_type, final_url = http.get(doi_url, "text/html,application/pdf;q=0.9,*/*;q=0.5")

    if is_pdf_bytes(page_data):
        if not is_mdpi_host(final_url):
            raise RuntimeError(f"DOI did not resolve to an MDPI host: {final_url}")
        return final_url, final_url, [final_url], ""

    if not is_mdpi_host(final_url):
        raise RuntimeError(f"DOI resolved outside MDPI (resolved URL: {final_url})")

    parser = ArticlePageParser()
    parser.feed(page_data.decode("utf-8", errors="replace"))
    canonical = safe_url_join(final_url, parser.canonical) if parser.canonical else final_url
    if not is_mdpi_host(canonical):
        canonical = final_url

    expected_doi = doi.casefold()
    page_doi = (
        parser.meta.get("citation_doi")
        or parser.meta.get("dc.identifier")
        or parser.meta.get("prism.doi")
        or ""
    )
    if page_doi:
        page_doi = normalize_doi(page_doi).casefold()
        if page_doi and page_doi != expected_doi:
            raise RuntimeError(f"MDPI page DOI mismatch: expected {doi}, page reports {page_doi}")

    title = parser.meta.get("citation_title") or parser.meta.get("og:title") or ""
    candidates: list[str] = []

    # Prefer MDPI's own citation_pdf_url metadata, then PDF links in the page.
    meta_pdf = parser.meta.get("citation_pdf_url") or parser.meta.get("pdf_url") or ""
    if meta_pdf:
        candidates.append(safe_url_join(canonical, meta_pdf))
    candidates.extend(safe_url_join(canonical, href) for href in parser.pdf_links)

    # MDPI article pages conventionally expose the PDF at <article-page>/pdf.
    # This is a fallback only, not an attempt to evade a blocked endpoint.
    clean_path = urllib.parse.urlparse(canonical).path.rstrip("/")
    if not clean_path.casefold().endswith("/pdf"):
        parts = urllib.parse.urlsplit(canonical)
        candidates.append(urllib.parse.urlunsplit((parts.scheme, parts.netloc, clean_path + "/pdf", "", "")))

    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not is_mdpi_host(candidate):
            continue
        if "/download" in parsed.path.casefold():
            continue
        if candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return canonical, "", unique, title


def automatic_pass(dois: list[str], records: dict[str, dict[str, str]], http: HttpClient) -> list[str]:
    print("\n" + "=" * 74)
    print("PASS 1 OF 2 — AUTOMATIC MDPI PDF DOWNLOAD")
    print("=" * 74)

    pending: list[str] = []
    for doi in dois:
        destination = OUT / doi_filename(doi)
        if destination.is_file() and is_pdf_file(destination):
            update_record(records, doi, "ALREADY_PRESENT", "Existing DOI-named PDF verified", destination)
        else:
            pending.append(doi)

    robots = RobotsPolicy(http)
    failed: list[str] = []
    downloaded = 0
    for index, doi in enumerate(pending, start=1):
        destination = OUT / doi_filename(doi)
        print(f"\n[{index}/{len(pending)}] {doi}")
        article_url = ""
        title = ""
        try:
            article_url, direct_pdf, candidates, title = get_article_and_pdf_candidates(doi, http)
            if direct_pdf:
                candidates = [direct_pdf]
            if not candidates:
                raise RuntimeError("The MDPI article page did not expose a PDF URL")

            result_status = "PDF_NOT_RETRIEVED"
            result_note = "MDPI PDF URL(s) were identified, but none could be retrieved"
            successful_pdf_url = ""
            for candidate_no, pdf_url in enumerate(candidates, start=1):
                if not robots.allowed(pdf_url):
                    result_status = "ROBOTS_DISALLOWED"
                    result_note = "robots.txt does not permit automated retrieval of this PDF URL"
                    continue
                try:
                    data, ctype, final_pdf_url = http.get(
                        pdf_url,
                        "application/pdf,application/octet-stream;q=0.9,*/*;q=0.5",
                    )
                    if not is_pdf_bytes(data):
                        result_status = "NOT_A_PDF"
                        result_note = f"MDPI endpoint did not return a PDF (Content-Type: {ctype[:100]})"
                        continue
                    temp = destination.with_suffix(destination.suffix + ".part")
                    temp.write_bytes(data)
                    temp.replace(destination)
                    result_status = "DOWNLOADED"
                    result_note = "PDF retrieved from the MDPI article page; PDF signature verified"
                    successful_pdf_url = final_pdf_url
                    downloaded += 1
                    print(f"  DOWNLOADED: {destination.name} ({len(data) / 1024:.0f} KiB)")
                    update_record(records, doi, result_status, result_note, destination,
                                  article_url, successful_pdf_url, title)
                    break
                except Exception as exc:
                    result_status = "PDF_DOWNLOAD_ERROR"
                    result_note = f"{type(exc).__name__}: {str(exc)[:220]}"
                    print(f"  PDF candidate {candidate_no}/{len(candidates)} failed: {result_note}")

            if result_status != "DOWNLOADED":
                print(f"  {result_status}: {result_note}")
                update_record(records, doi, result_status, result_note, None, article_url, "", title)
                failed.append(doi)
        except Exception as exc:
            note = f"{type(exc).__name__}: {str(exc)[:260]}"
            print(f"  AUTOMATIC_PASS_FAILED: {note}")
            update_record(records, doi, "AUTOMATIC_PASS_FAILED", note, None, article_url, "", title)
            failed.append(doi)

    print("\nAutomatic MDPI pass completed for all MDPI DOIs.")
    print(f"  Downloaded automatically: {downloaded}")
    print(f"  Remaining for manual pass: {len(failed)}")
    return failed


def manual_download(doi: str, destination: Path) -> tuple[bool, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    print("\n" + "-" * 74)
    print("MANUAL MDPI ACCESS")
    print("DOI:", doi_url)
    print("Opening the article in your default browser. Download its PDF yourself.")
    print("The program will copy the PDF into the library using the DOI filename.")
    try:
        webbrowser.open(doi_url, new=2)
    except Exception:
        print("Could not open the browser automatically. Open this DOI URL manually:", doi_url)

    while True:
        raw = input("Paste the downloaded PDF's full path (Enter = skip): ").strip().strip('"')
        if not raw:
            return False, "User skipped manual retrieval"
        source = Path(raw).expanduser()
        if not source.is_file():
            print("File not found. Paste the full path, or press Enter to skip.")
            continue
        if not is_pdf_file(source):
            print("The selected file is not a valid PDF. Please try again.")
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source.resolve() != destination.resolve():
                shutil.copy2(source, destination)
            return True, "User-supplied MDPI PDF copied; PDF signature verified"
        except OSError as exc:
            return False, f"COPY_ERROR: {type(exc).__name__}: {exc}"


def manual_pass(queue: list[str], records: dict[str, dict[str, str]]) -> tuple[int, int]:
    print("\n" + "=" * 74)
    print("PASS 2 OF 2 — MANUAL DOWNLOAD FOR PAPERS NOT DOWNLOADED AUTOMATICALLY")
    print("=" * 74)
    if not queue:
        print("All MDPI PDFs are already saved. No manual pass is needed.")
        return 0, 0

    print(f"{len(queue)} MDPI paper(s) remain for manual retrieval.")
    consent = input("Start the manual pass now? [y/N]: ").strip().casefold()
    if consent not in {"y", "yes"}:
        print("Manual pass deferred. The download log has been saved.")
        return 0, len(queue)

    saved = skipped = 0
    for index, doi in enumerate(queue, start=1):
        destination = OUT / doi_filename(doi)
        print(f"\nManual paper [{index}/{len(queue)}]: {doi}")
        success, note = manual_download(doi, destination)
        previous = records.get(doi.casefold(), {})
        if success:
            saved += 1
            update_record(records, doi, "DOWNLOADED_MANUALLY", note, destination,
                          previous.get("article_url", ""), previous.get("pdf_url", ""), previous.get("title", ""))
            print(f"  SAVED: {destination.name}")
        else:
            skipped += 1
            update_record(records, doi, "MANUAL_SKIPPED", note, None,
                          previous.get("article_url", ""), previous.get("pdf_url", ""), previous.get("title", ""))
            print("  Skipped; recorded in the log.")
    return saved, skipped


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    print("MDPI DOI PAPER DOWNLOADER")
    print("Input file:", INPUT_FILE)
    if not INPUT_FILE.is_file():
        print("ERROR: Citation_DOI_Mapping.txt was not found beside this program.")
        print("Place the TXT file in the same folder as mdpi_paper_downloader.py.")
        return 2

    all_dois = extract_dois(read_text_file(INPUT_FILE))
    mdpi_dois = [doi for doi in all_dois if doi.casefold().startswith(MDPI_PREFIX)]
    other_dois = [doi for doi in all_dois if not doi.casefold().startswith(MDPI_PREFIX)]

    DOI_FILE.write_text("\n".join(mdpi_dois) + ("\n" if mdpi_dois else ""), encoding="utf-8")
    NON_MDPI_FILE.write_text("\n".join(other_dois) + ("\n" if other_dois else ""), encoding="utf-8")

    print(f"Unique DOIs found in input: {len(all_dois)}")
    print(f"MDPI DOIs (10.3390/):      {len(mdpi_dois)}")
    print(f"Other publisher DOIs:     {len(other_dois)}")
    print("MDPI DOI list:", DOI_FILE)
    print("Non-MDPI DOI list:", NON_MDPI_FILE)
    print("PDF destination:", OUT)

    if not mdpi_dois:
        print("No MDPI DOIs with the 10.3390/ prefix were found.")
        print("Non-MDPI DOIs have been preserved in non_mdpi_dois.txt.")
        return 0

    records = read_log()
    http = HttpClient()
    manual_queue = automatic_pass(mdpi_dois, records, http)
    manual_saved, manual_skipped = manual_pass(manual_queue, records)

    present = sum(1 for doi in mdpi_dois if is_pdf_file(OUT / doi_filename(doi)))
    print("\n" + "=" * 74)
    print("FINAL SUMMARY")
    print("=" * 74)
    print(f"Total unique DOIs in source:  {len(all_dois)}")
    print(f"MDPI DOIs processed:         {len(mdpi_dois)}")
    print(f"Other publisher DOIs:        {len(other_dois)}")
    print(f"MDPI PDFs now in library:    {present}/{len(mdpi_dois)}")
    print(f"Downloaded manually:         {manual_saved}")
    print(f"Skipped in manual pass:      {manual_skipped}")
    print("DOI list:", DOI_FILE)
    print("Other publisher list:", NON_MDPI_FILE)
    print("PDF folder:", OUT)
    print("Download log:", LOG)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nStopped by user. Completed downloads and logs have been retained.")
        raise SystemExit(130)
    except Exception as exc:
        print(f"Fatal error: {type(exc).__name__}: {exc}")
        raise SystemExit(1)
