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
Frontiers Paper Downloader
--------------------------
Input (fixed filename beside this script): non_mdpi_dois.txt

Workflow:
1. Extract and normalize unique DOIs from the input file.
2. Select Frontiers DOIs (10.3389/).
3. Write doi.txt (Frontiers DOIs) and non_mdpi_frontiers_dois.txt.
4. Complete the automatic download pass for every Frontiers DOI.
5. Only after the automatic pass, offer a browser-assisted manual pass.
6. Save verified PDFs using a Windows-safe DOI-based filename.

Only retrieves openly available publisher PDFs. It does not bypass access
controls, authentication, rate limits, or publisher restrictions.

Python standard library only.
"""

from __future__ import annotations

import csv
import datetime as dt
import html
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

ROOT = Path(__file__).resolve().parent
INPUT_FILE = ROOT / "non_mdpi_dois.txt"
FRONTIERS_DOI_FILE = ROOT / "doi.txt"
OTHER_DOI_FILE = ROOT / "non_mdpi_frontiers_dois.txt"
OUT_DIR = ROOT / "library"
LOG_FILE = ROOT / "library" / "frontiers_download_log.csv"

DOI_PREFIX = "10.3389/"
DOI_PATTERN = re.compile(
    r"(?i)(?<![A-Z0-9])10\.\d{4,9}/[-._;()/:A-Z0-9]+"
)
USER_AGENT = "AcademicResearchPDFCollector/1.0 (polite open-access retrieval)"
TIMEOUT = 60
MAX_RETRIES = 4
MIN_DELAY = 2.0

LOG_FIELDS = [
    "doi", "article_url", "pdf_url", "status", "file",
    "bytes", "notes", "checked_at"
]


def normalize_doi(value: str) -> str:
    value = value.strip()
    value = re.sub(r"(?i)^https?://(?:dx\.)?doi\.org/", "", value)
    value = re.sub(r"(?i)^doi\s*:\s*", "", value)
    value = value.strip().rstrip(".,;:")
    while value.endswith((")", "]", "}")):
        close = value[-1]
        opening = {")": "(", "]": "[", "}": "{"}[close]
        if value.count(close) > value.count(opening):
            value = value[:-1]
        else:
            break
    return value.strip()


def read_text_robust(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "utf-16-le",
                     "utf-16-be", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_dois(text: str) -> list[str]:
    found, seen = [], set()
    for match in DOI_PATTERN.finditer(text):
        doi = normalize_doi(match.group(0))
        key = doi.casefold()
        if doi and key not in seen:
            seen.add(key)
            found.append(doi)
    return found


def write_lines(path: Path, values: list[str]) -> None:
    path.write_text("".join(v + "\n" for v in values), encoding="utf-8")


def doi_filename(doi: str) -> str:
    # Preserve DOI text while replacing characters forbidden in Windows filenames.
    name = doi.replace("/", "__")
    name = re.sub(r'[<>:"/\\\\|?*\x00-\x1f]+', "_", name)
    return name.strip(" .") + ".pdf"


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.meta: dict[str, str] = {}
        self.canonical = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag.lower() == "meta":
            key = (a.get("name") or a.get("property") or "").strip().lower()
            val = (a.get("content") or "").strip()
            if key and val:
                self.meta[key] = val
        elif tag.lower() == "link":
            rel = (a.get("rel") or "").lower()
            href = (a.get("href") or "").strip()
            if "canonical" in rel and href:
                self.canonical = href
            if href:
                self.links.append(href)
        elif tag.lower() == "a":
            href = (a.get("href") or "").strip()
            if href:
                self.links.append(href)


class PoliteHTTP:
    def __init__(self):
        self.last_request = 0.0
        self.robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def wait(self):
        remaining = MIN_DELAY - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)

    def request(self, url: str, accept: str = "*/*"):
        last_error = None
        for attempt in range(MAX_RETRIES + 1):
            self.wait()
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                    data = response.read()
                    result = (data, response.headers.get("Content-Type", ""),
                              response.geturl(), response.status)
                self.last_request = time.monotonic()
                return result
            except urllib.error.HTTPError as exc:
                self.last_request = time.monotonic()
                last_error = exc
                # Do not retry permanent access/authorization or not-found responses.
                if exc.code in (400, 401, 403, 404, 410, 451):
                    raise
                retry_after = exc.headers.get("Retry-After")
                delay = min(60, int(retry_after)) if retry_after and retry_after.isdigit() else min(30, 2 ** attempt)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.last_request = time.monotonic()
                last_error = exc
                delay = min(30, 2 ** attempt)

            if attempt < MAX_RETRIES:
                print(f"      Temporary request failure ({last_error}); retrying in {delay}s...")
                time.sleep(delay)

        raise RuntimeError(f"Request failed after retries: {type(last_error).__name__}: {last_error}")

    def allowed_by_robots(self, url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self.robots_cache:
            robots_url = origin + "/robots.txt"
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(robots_url)
            try:
                data, _, _, _ = self.request(robots_url, "text/plain")
                rp.parse(data.decode("utf-8", errors="replace").splitlines())
                self.robots_cache[origin] = rp
            except Exception:
                # If robots.txt cannot be read, do not infer permission from failure.
                self.robots_cache[origin] = None
        rp = self.robots_cache[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)


def resolve_article_page(doi: str, client: PoliteHTTP) -> tuple[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    _, _, final_url, _ = client.request(doi_url, "text/html,application/xhtml+xml")
    host = (urllib.parse.urlparse(final_url).hostname or "").lower()
    if not (host == "frontiersin.org" or host.endswith(".frontiersin.org")):
        raise ValueError(f"DOI resolved outside Frontiers: {final_url}")
    return doi_url, final_url


def build_pdf_candidates(article_url: str, html_text: str) -> list[str]:
    parser = PageParser()
    parser.feed(html_text)
    candidates = []

    # Prefer publisher-provided PDF metadata and links.
    for key in ("citation_pdf_url", "og:pdf", "pdf_url"):
        value = parser.meta.get(key)
        if value:
            candidates.append(urllib.parse.urljoin(article_url, html.unescape(value)))

    for href in parser.links:
        absolute = urllib.parse.urljoin(article_url, html.unescape(href))
        low = absolute.lower()
        if (".pdf" in low or
                re.search(r"/articles?/[^?#]+/(pdf|pdf-download)(?:[/?#]|$)", low)):
            candidates.append(absolute)

    # Current Frontiers article pages commonly use /full; try the sibling /pdf endpoint.
    parsed = urllib.parse.urlsplit(article_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/full"):
        candidates.append(urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path[:-5] + "/pdf", "", "")
        ))
    elif "/articles/" in path:
        candidates.append(urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path + "/pdf", "", "")
        ))

    # De-duplicate while retaining order and restrict to Frontiers hosts.
    output, seen = [], set()
    for url in candidates:
        p = urllib.parse.urlparse(url)
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https"):
            continue
        if not (host == "frontiersin.org" or host.endswith(".frontiersin.org")):
            continue
        if url not in seen:
            seen.add(url)
            output.append(url)
    return output


def valid_pdf(data: bytes) -> bool:
    return data.startswith(b"%PDF-")


def load_previous_log() -> dict[str, dict[str, str]]:
    if not LOG_FILE.exists():
        return {}
    try:
        with LOG_FILE.open("r", newline="", encoding="utf-8-sig") as stream:
            return {row.get("doi", "").casefold(): row
                    for row in csv.DictReader(stream) if row.get("doi")}
    except Exception:
        return {}


def save_log(rows: dict[str, dict[str, str]]) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=LOG_FIELDS)
        writer.writeheader()
        for row in rows.values():
            writer.writerow({k: row.get(k, "") for k in LOG_FIELDS})


def log_record(doi, status, article_url="", pdf_url="", file="",
               size=0, notes=""):
    return {
        "doi": doi,
        "article_url": article_url,
        "pdf_url": pdf_url,
        "status": status,
        "file": file,
        "bytes": str(size),
        "notes": notes,
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def download_one(doi: str, client: PoliteHTTP) -> dict[str, str]:
    target = OUT_DIR / doi_filename(doi)
    if target.is_file() and target.stat().st_size > 0:
        try:
            with target.open("rb") as f:
                if f.read(5) == b"%PDF-":
                    return log_record(doi, "ALREADY_PRESENT", file=target.name,
                                      size=target.stat().st_size,
                                      notes="Existing PDF signature verified")
        except OSError:
            pass

    doi_url, article_url = resolve_article_page(doi, client)
    page_data, _, final_article_url, _ = client.request(
        article_url, "text/html,application/xhtml+xml"
    )
    page_text = page_data.decode("utf-8", errors="replace")

    # Confirm the page corresponds to the requested DOI when a DOI metadata field exists.
    parser = PageParser()
    parser.feed(page_text)
    page_doi = parser.meta.get("citation_doi", "").strip().lower()
    if page_doi and page_doi != doi.lower():
        raise ValueError(f"Article page DOI mismatch: page has {page_doi}")

    candidates = build_pdf_candidates(final_article_url, page_text)
    if not candidates:
        raise RuntimeError("No PDF candidate link found on the Frontiers article page")

    last_note = "No candidate returned a valid PDF"
    for pdf_url in candidates:
        try:
            if not client.allowed_by_robots(pdf_url):
                last_note = "robots.txt disallows this PDF URL"
                continue
            data, content_type, final_pdf_url, _ = client.request(
                pdf_url, "application/pdf,application/octet-stream;q=0.9,*/*;q=0.5"
            )
            if not valid_pdf(data):
                last_note = f"Not a PDF (Content-Type: {content_type[:100]})"
                continue

            temp = target.with_suffix(target.suffix + ".part")
            temp.write_bytes(data)
            temp.replace(target)
            return log_record(
                doi, "DOWNLOADED", final_article_url, final_pdf_url,
                target.name, len(data), "PDF signature verified"
            )
        except urllib.error.HTTPError as exc:
            last_note = f"HTTP_{exc.code}: {exc.reason}"
            if exc.code in (403, 401, 451):
                break
        except Exception as exc:
            last_note = f"{type(exc).__name__}: {str(exc)[:200]}"

    raise RuntimeError(last_note)


def manual_download(doi: str, client: PoliteHTTP) -> dict[str, str]:
    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/()")
    target = OUT_DIR / doi_filename(doi)
    print("\n" + "=" * 76)
    print(f"DOI: {doi}")
    print(f"Opening: {doi_url}")
    print(f"Expected filename: {target.name}")
    webbrowser.open(doi_url, new=2)

    while True:
        raw = input("Paste downloaded PDF full path (Enter to skip): ").strip()
        if not raw:
            return log_record(doi, "MANUAL_SKIPPED", doi_url,
                              notes="User skipped manual retrieval")
        source = Path(raw.strip('"')).expanduser()
        if not source.is_file():
            print("File not found. Try again or press Enter to skip.")
            continue
        try:
            with source.open("rb") as stream:
                signature = stream.read(5)
            if signature != b"%PDF-":
                print("Selected file is not a valid PDF.")
                continue
            if source.resolve() != target.resolve():
                shutil.copy2(source, target)
            return log_record(
                doi, "DOWNLOADED_MANUALLY", doi_url, "",
                target.name, target.stat().st_size,
                "User-provided PDF; PDF signature verified"
            )
        except OSError as exc:
            print(f"Could not copy file: {exc}")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    if not INPUT_FILE.is_file():
        print(f"ERROR: Required input file not found: {INPUT_FILE}", file=sys.stderr)
        return 2

    all_dois = extract_dois(read_text_robust(INPUT_FILE))
    frontiers = [d for d in all_dois if d.lower().startswith(DOI_PREFIX)]
    others = [d for d in all_dois if not d.lower().startswith(DOI_PREFIX)]

    write_lines(FRONTIERS_DOI_FILE, frontiers)
    write_lines(OTHER_DOI_FILE, others)

    print(f"Input file: {INPUT_FILE.name}")
    print(f"Unique DOIs found: {len(all_dois)}")
    print(f"Frontiers DOIs: {len(frontiers)}")
    print(f"Other publisher DOIs: {len(others)}")
    print(f"Frontiers DOI list written to: {FRONTIERS_DOI_FILE.name}")
    print(f"Other DOI list written to: {OTHER_DOI_FILE.name}")

    if not frontiers:
        print("No Frontiers DOIs (10.3389/) found. Nothing to download.")
        return 0

    previous = load_previous_log()
    records = dict(previous)
    client = PoliteHTTP()
    failed = []

    print("\nPASS 1: AUTOMATIC DOWNLOAD")
    print("The program will attempt every Frontiers DOI before starting manual retrieval.\n")

    for index, doi in enumerate(frontiers, 1):
        print(f"[{index}/{len(frontiers)}] {doi}")
        try:
            record = download_one(doi, client)
            records[doi.casefold()] = record
            print(f"    {record['status']}: {record['file']}")
        except Exception as exc:
            note = f"{type(exc).__name__}: {str(exc)[:250]}"
            records[doi.casefold()] = log_record(doi, "AUTO_FAILED", notes=note)
            failed.append(doi)
            print(f"    AUTO_FAILED: {note}")
        save_log(records)

    # Re-check files and logs; only unresolved papers enter manual pass.
    pending = []
    for doi in frontiers:
        row = records.get(doi.casefold(), {})
        path = OUT_DIR / doi_filename(doi)
        is_saved = path.is_file() and path.stat().st_size > 0
        if is_saved:
            try:
                with path.open("rb") as f:
                    is_saved = f.read(5) == b"%PDF-"
            except OSError:
                is_saved = False
        if not is_saved:
            pending.append(doi)

    print("\nAUTOMATIC PASS COMPLETE")
    print(f"Frontiers DOIs: {len(frontiers)}")
    print(f"Verified PDFs present: {len(frontiers) - len(pending)}")
    print(f"Remaining for manual pass: {len(pending)}")

    if pending:
        answer = input("\nStart manual download pass? [y/N]: ").strip().lower()
        if answer in ("y", "yes"):
            print("\nPASS 2: MANUAL DOWNLOAD")
            for index, doi in enumerate(pending, 1):
                print(f"\n[{index}/{len(pending)}]")
                record = manual_download(doi, client)
                records[doi.casefold()] = record
                save_log(records)
        else:
            print("Manual pass not started. Unresolved DOIs remain in the log.")

    downloaded = 0
    for doi in frontiers:
        path = OUT_DIR / doi_filename(doi)
        if path.is_file():
            try:
                with path.open("rb") as f:
                    if f.read(5) == b"%PDF-":
                        downloaded += 1
            except OSError:
                pass

    print("\nFINAL REPORT")
    print(f"Frontiers DOIs processed: {len(frontiers)}")
    print(f"Verified PDFs saved: {downloaded}")
    print(f"Still unresolved: {len(frontiers) - downloaded}")
    print(f"PDF folder: {OUT_DIR}")
    print(f"Download log: {LOG_FILE}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Completed PDFs and logs have been retained.")
        raise SystemExit(130)
