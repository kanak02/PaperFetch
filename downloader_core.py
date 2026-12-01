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

"""Four publisher stages plus an OA fallback; one final report. Standard library only."""
from __future__ import annotations

import argparse
import csv
import io
import os
from pathlib import Path
import shutil
import sys
import urllib.parse
import webbrowser
import oa_fallback

from publishers import mdpi, frontiers, springer_nature as springer, elsevier_oa as elsevier

ROOT = Path(__file__).resolve().parent
STAGES = ("MDPI", "Frontiers", "Springer Nature", "Elsevier")


def read_input(path):
    raw = path.read_bytes()
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16')
    elif b'\x00' in raw:
        text = raw.decode('utf-16-be' if raw.startswith(b'\x00') else 'utf-16-le')
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('cp1252')
    # Permit project headers and report comments before the tabular input.
    text = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#')).lstrip('\r\n')
    rows = list(csv.reader(io.StringIO(text), delimiter='\t'))
    missing = []
    if rows and 'DOI AS EXTRACTED' in rows[0]:
        column = rows[0].index('DOI AS EXTRACTED')
        values = []
        for number, row in enumerate(rows[1:], 2):
            if not any(cell.strip() for cell in row):
                continue
            cell = row[column] if len(row) > column else ''
            found = mdpi.extract_dois(cell)
            values.extend(found)
            if not found:
                missing.append(f"Line {number}: " + ' | '.join(row))
        return mdpi.extract_dois('\n'.join(values)), missing
    return mdpi.extract_dois(text), missing


def publisher(doi):
    if doi.casefold().startswith('10.3390/'):
        return 'MDPI'
    if doi.casefold().startswith('10.3389/'):
        return 'Frontiers'
    if springer.is_springer_candidate(doi):
        return 'Springer Nature'
    if elsevier.is_elsevier_candidate(doi):
        return 'Elsevier'
    return 'Other publisher'


def filename(doi):
    return mdpi.doi_filename(doi)


def configure(library):
    # Call the existing download functions, never their standalone main() routines.
    # Consequently no intermediate DOI lists or per-publisher CSV logs are created.
    mdpi.OUT = frontiers.OUT_DIR = springer.OUTPUT_DIR = elsevier.OUTPUT_DIR = library
    frontiers.doi_filename = springer.safe_doi_filename = elsevier.doi_filename = filename
    mdpi.write_log = lambda records: None


def write_report(report, dois, missing, library, notes):
    unresolved = [d for d in dois if not mdpi.is_pdf_file(library / filename(d))]
    lines = [
        '# Papers not downloaded (current input only)',
        f'# Unique DOIs: {len(dois)}; PDFs present: {len(dois) - len(unresolved)}; unresolved DOIs: {len(unresolved)}',
        '# DOI lines can be reused as input. Reasons are comments.',
    ]
    for doi in unresolved:
        reason = ' '.join(notes.get(doi.casefold(), 'Not attempted yet').split())
        lines.extend([f'# {publisher(doi)}: {reason}', doi])
    if missing:
        lines.append('# INPUT ENTRIES WITHOUT A DOI - require citation/title lookup')
        lines.extend('# ' + item.replace('\n', ' ') for item in missing)
    if not unresolved and not missing:
        lines.append('# All listed DOIs have a local PDF.')
    temporary = report.with_suffix(report.suffix + '.tmp')
    temporary.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    temporary.replace(report)
    return unresolved


def automatic(doi, clients, api_state):
    stage = publisher(doi)
    if stage == 'MDPI':
        records = {}
        mdpi.automatic_pass([doi], records, clients[stage])
        return records.get(doi.casefold(), {})
    if stage == 'Frontiers':
        return frontiers.download_one(doi, clients[stage])
    if stage == 'Springer Nature':
        return springer.automatic_download(doi, clients[stage], os.getenv('SPRINGERNATURE_API_KEY', '').strip())
    return elsevier.automatic_download(doi, clients[stage], os.getenv('ELSEVIER_API_KEY', '').strip(), api_state)


def manual(doi, destination):
    url = 'https://doi.org/' + urllib.parse.quote(doi, safe='/()')
    print(f'\nManual retrieval: {doi}\n{url}\nSave as: {destination.name}')
    try:
        if not webbrowser.open(url, new=2):
            print('Open the URL above in your browser.')
    except Exception:
        print('Open the URL above in your browser.')
    while True:
        raw = input('Downloaded PDF full path (Enter = skip, q = finish manual pass): ').strip()
        if raw.casefold() == 'q':
            return 'quit'
        if not raw:
            return 'skipped'
        source = Path(raw.strip('\"\'')).expanduser()
        if not mdpi.is_pdf_file(source):
            print('File not found or missing PDF signature. Try again.')
            continue
        try:
            if source.resolve() != destination.resolve():
                temporary = destination.with_suffix('.pdf.part')
                shutil.copyfile(source, temporary)
                temporary.replace(destination)
            return 'saved'
        except OSError as exc:
            print(f'Could not copy PDF: {exc}')


def main(browser_assisted=False, argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT / 'Citation_DOI_Mapping.txt')
    parser.add_argument('--output-dir', type=Path, default=ROOT,
                        help='Folder for library/ and not_downloaded.txt')
    parser.add_argument('--dry-run', action='store_true', help='Show counts without network access or output files')
    args = parser.parse_args(argv)
    try:
        dois, missing = read_input(args.input)
        # Do not silently overwrite one DOI with another after filename sanitization.
        names = {}
        for doi in dois:
            name = filename(doi).casefold()
            if len(name) > 240:
                raise ValueError(f'DOI filename is too long: {doi}')
            if name in names and names[name].casefold() != doi.casefold():
                raise ValueError(f'Filename collision: {names[name]} and {doi}')
            names[name] = doi
        report = args.output_dir.resolve() / 'not_downloaded.txt'
        if args.input.resolve() == report:
            raise ValueError('Input must not be the output not_downloaded.txt; copy it to another filename first.')
        if not dois and not missing:
            raise ValueError('No DOIs found; check the input file.')
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'Input error: {exc}', file=sys.stderr)
        return 2
    print(f'Input: {args.input.resolve()}\nUnique DOIs: {len(dois)}')
    for stage in (*STAGES, 'Other publisher'):
        print(f'  {stage}: {sum(publisher(d) == stage for d in dois)}')
    print(f'  Entries without a DOI: {len(missing)}')
    if args.dry_run:
        return 0
    library = args.output_dir.resolve() / 'library'
    library.mkdir(parents=True, exist_ok=True)
    configure(library)
    notes = {d.casefold(): 'Awaiting publisher-independent OA fallback'
             for d in dois if publisher(d) == 'Other publisher'}
    clients = {'MDPI': mdpi.HttpClient(), 'Frontiers': frontiers.PoliteHTTP(),
               'Springer Nature': springer.PoliteHTTP(), 'Elsevier': elsevier.PoliteHTTP()}
    api_state = {'disabled': False}
    code = 0
    write_report(report, dois, missing, library, notes)
    try:
        for stage in STAGES:
            queue = [d for d in dois if publisher(d) == stage]
            print(f'\n=== {stage}: {len(queue)} DOI(s) ===')
            for index, doi in enumerate(queue, 1):
                print(f'[{index}/{len(queue)}] {doi}')
                if mdpi.is_pdf_file(library / filename(doi)):
                    print('  Already present; skipped.')
                    continue
                try:
                    result = automatic(doi, clients, api_state)
                    notes[doi.casefold()] = result.get('notes') or result.get('status') or 'No PDF saved'
                except Exception as exc:
                    notes[doi.casefold()] = f'{type(exc).__name__}: {exc}'
                    print(f'  Not downloaded: {exc}')
                write_report(report, dois, missing, library, notes)
        pending = write_report(report, dois, missing, library, notes)
        print(f'\n=== Publisher-independent OA fallback: {len(pending)} DOI(s) ===')
        fallback_client = elsevier.PoliteHTTP()
        for index, doi in enumerate(pending, 1):
            print(f'[{index}/{len(pending)}] Open-access search: {doi}')
            try:
                result = oa_fallback.download(doi, library / filename(doi), fallback_client)
                print('  ' + result['status'])
                notes[doi.casefold()] = result.get('notes', result['status'])
            except Exception as exc:
                previous = notes.get(doi.casefold(), '')
                notes[doi.casefold()] = previous + f'; OA fallback: {type(exc).__name__}: {exc}'
                print(f'  OA fallback unsuccessful: {exc}')
            write_report(report, dois, missing, library, notes)
        pending = write_report(report, dois, missing, library, notes)
        print(f'\nAll automatic stages finished. Remaining DOIs: {len(pending)}')
        if browser_assisted and pending:
            for doi in pending:
                outcome = manual(doi, library / filename(doi))
                if outcome == 'quit':
                    break
                if outcome == 'skipped':
                    notes[doi.casefold()] = notes.get(doi.casefold(), '') + '; manual retrieval skipped'
                write_report(report, dois, missing, library, notes)
    except (KeyboardInterrupt, EOFError):
        print('\nStopped; downloaded PDFs and the remaining list are retained.')
        code = 130
    finally:
        unresolved = write_report(report, dois, missing, library, notes)
    print(f'\nPDFs present: {len(dois) - len(unresolved)}/{len(dois)}')
    print(f'Unresolved DOIs: {len(unresolved)}; entries without DOI: {len(missing)}')
    print(f'Library: {library}\nFinal report: {report}')
    return code


def entry(browser_assisted=False):
    try:
        return main(browser_assisted)
    except OSError as exc:
        print(f'File error: {exc}', file=sys.stderr)
        return 1
