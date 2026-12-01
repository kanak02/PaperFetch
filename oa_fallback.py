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

"""Publisher-independent retrieval from OpenAlex locations explicitly marked OA."""
import json
import os
import urllib.parse

from publishers import mdpi, elsevier_oa


def http_url(url):
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme in ('http', 'https') and bool(parsed.hostname)


def discover(doi, client):
    url = 'https://api.openalex.org/works/https://doi.org/' + urllib.parse.quote(doi, safe='/()')
    key = os.getenv('OPENALEX_API_KEY', '').strip()
    headers = {'Authorization': 'Bearer ' + key} if key else {}
    data, _, _, _ = client.get(url, 'application/json', extra_headers=headers)
    payload = json.loads(data.decode('utf-8'))
    reported = mdpi.normalize_doi(payload.get('doi') or '')
    if reported.casefold() != doi.casefold():
        raise RuntimeError('OpenAlex record DOI is missing or does not match requested DOI')
    locations = [payload.get('best_oa_location'), payload.get('primary_location')]
    locations.extend(payload.get('locations') or [])
    candidates, seen = [], set()
    # Try every direct PDF before inspecting landing pages.
    for field in ('pdf_url', 'landing_page_url'):
        for location in locations:
            if not location or location.get('is_oa') is not True:
                continue
            candidate = location.get(field)
            if not isinstance(candidate, str) or not http_url(candidate) or candidate in seen:
                continue
            seen.add(candidate)
            candidates.append((candidate, field == 'landing_page_url'))
    return candidates


def download(doi, destination, client):
    if mdpi.is_pdf_file(destination):
        return {'status': 'ALREADY_PRESENT'}
    candidates = discover(doi, client)
    if not candidates:
        raise RuntimeError('OpenAlex returned no usable explicitly open-access locations')
    attempted = set()
    failures = []

    def fetch(url):
        if url in attempted or not http_url(url):
            return None
        attempted.add(url)
        if not client.allowed_by_robots(url):
            failures.append('robots.txt disallows retrieval')
            return None
        return client.get(url, 'application/pdf,text/html;q=0.9,*/*;q=0.5')

    def save(data):
        if not data.startswith(b'%PDF-'):
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.pdf.part')
        temporary.write_bytes(data)
        temporary.replace(destination)
        return True

    for url, landing in candidates:
        try:
            response = fetch(url)
            if response is None:
                continue
            data, _, final_url, _ = response
            if save(data):
                return {'status': 'DOWNLOADED', 'notes': 'Retrieved from an OpenAlex OA location'}
            # Some advertised direct PDF URLs return an article landing page.
            parser = elsevier_oa.PageParser()
            parser.feed(data.decode('utf-8', errors='replace'))
            page_doi = parser.meta.get('citation_doi') or parser.meta.get('prism.doi')
            if page_doi and mdpi.normalize_doi(page_doi).casefold() != doi.casefold():
                failures.append('Landing-page DOI mismatch')
                continue
            links = [parser.meta.get(field, '') for field in ('citation_pdf_url', 'citation_pdf', 'og:pdf')]
            links.extend(href for href in parser.links
                         if '.pdf' in href.lower() or urllib.parse.urlsplit(href).path.rstrip('/').endswith('/pdf'))
            for link in links:
                if not link:
                    continue
                try:
                    response = fetch(urllib.parse.urljoin(final_url, link))
                    if response and save(response[0]):
                        return {'status': 'DOWNLOADED', 'notes': 'Retrieved through an OpenAlex OA landing page'}
                except Exception as exc:
                    failures.append(f'{type(exc).__name__}: {exc}')
            failures.append('OA location did not return a PDF')
        except Exception as exc:
            failures.append(f'{type(exc).__name__}: {exc}')
    raise RuntimeError('OA locations found but retrieval failed: ' + '; '.join(dict.fromkeys(failures))[:800])
