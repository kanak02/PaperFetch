# PaperFetch
### Unified Open-Access Research Paper Downloader

**One input file. Multiple publishers. One organized research library.**

PaperFetch is a Python tool that downloads legally available research papers using publisher-specific workflows and an OpenAlex open-access (OA) fallback. It supports automatic retrieval and optional browser-assisted downloading.

## Features

- Publisher workflows for **MDPI, Frontiers, Springer Nature and Elsevier**.
- OpenAlex OA discovery for unresolved DOIs across publishers.
- Two modes: automatic-only or browser-assisted.
- DOI-based PDF filenames and existing-file detection.
- One consolidated report of unresolved papers.
- Python 3.10+; no third-party packages required by the supplied launchers.

## Quick Start

1. Extract the PaperFetch ZIP.
2. Keep the complete `paper_downloader` folder together.
3. Place `Citation_DOI_Mapping.txt` beside the launchers.
4. Open a terminal in that folder and run one of the commands below.

### Browser-assisted

```bash
python download_with_browser.py
```

Runs all automatic publisher and OA retrieval stages first. It then opens unresolved DOI pages one at a time. Download the PDF yourself and paste its full local path when prompted. Press **Enter** to skip or **`q`** to finish the manual pass.

### Automatic-only

```bash
python download_automatic_only.py
```

Runs the same automatic stages but does not open a browser or request keyboard input. Review `not_downloaded.txt` for papers that remain unresolved.

> Use one launcher at a time. Do not run both simultaneously against the same output folder. On Windows, use `py` instead of `python` if needed.

## Input

Both launchers read:

```text
Citation_DOI_Mapping.txt
```

The input can be the supplied tab-separated citation mapping, a plain DOI list, or reference text containing DOI strings. The supplied mapping is read from its DOI column. Citation entries without a DOI are listed separately in the final report.

## Workflow

```text
Citation_DOI_Mapping.txt
        |
        v
   Extract DOIs
        |
        v
MDPI -> Frontiers -> Springer Nature -> Elsevier
        |
        v
OpenAlex OA fallback for unresolved DOIs
        |
        v
 Save DOI-named PDFs
        |
        v
  not_downloaded.txt
```

OpenAlex locations explicitly marked as open access are checked. Direct PDF links are tried first, followed by OA landing pages. A repository copy may be an accepted manuscript rather than the publisher's final PDF.

## Output

```text
paper_downloader/
├── Citation_DOI_Mapping.txt
├── download_with_browser.py
├── download_automatic_only.py
├── not_downloaded.txt
└── library/
    ├── 10.3390__su15010109.pdf
    ├── 10.3389__fmech.2024.1404116.pdf
    └── 10.1016__j.conbuildmat.2025.144194.pdf
```

PDF names are based on their DOI. The `/` in a DOI is replaced with `__` for Windows compatibility.

`not_downloaded.txt` lists unresolved DOIs with reasons and citation entries that have no DOI. It is updated after attempts; each run replaces the report for the current input.

## Optional API Keys

Keys are read from environment variables and are not embedded in the scripts.

| Service | Environment variable |
|---|---|
| OpenAlex | `OPENALEX_API_KEY` |
| Springer Nature | `SPRINGERNATURE_API_KEY` |
| Elsevier | `ELSEVIER_API_KEY` |

PowerShell example:

```powershell
$env:OPENALEX_API_KEY = "YOUR_KEY"
$env:SPRINGERNATURE_API_KEY = "YOUR_KEY"
$env:ELSEVIER_API_KEY = "YOUR_KEY"
python download_automatic_only.py
```

OpenAlex documentation: [Authentication](https://help.openalex.org/api/authentication/) · [Locations](https://help.openalex.org/data/locations/)

API keys do not automatically grant subscription full-text access; each service's permissions and entitlements apply.

## Resume and Troubleshooting

- Rerun either launcher to retry unresolved papers.
- Existing DOI-named PDFs with a `%PDF-` signature are skipped.
- If interrupted with `Ctrl+C`, the report is updated; a hard termination may leave the last checkpoint.
- To import a PDF manually outside the browser workflow, place it in `library/` using its DOI-based filename.
- If a paper remains unresolved, check `not_downloaded.txt`. It may have no discoverable OA copy, an inaccessible host, an invalid DOI, or an API/access restriction.
- The PDF signature check does not prove that a file is complete, correct, or reusable.

Optional command-line examples:

```bash
python download_automatic_only.py --dry-run
python download_automatic_only.py --input "C:\papers\references.txt" --output-dir "C:\papers"
```

Dry-run checks DOI routing without network requests or download outputs.

## Coverage and Validation

The supplied dataset contains **135 unique DOIs**: 11 MDPI, 1 Frontiers, 20 Springer Nature, 77 Elsevier and 26 from other publishers. Seven citation rows have no DOI. Publisher routing uses the prefix rules in the supplied scripts and is not a complete publisher registry; other publishers are still checked by the OpenAlex fallback.

Offline tests cover DOI extraction and deduplication, publisher routing, OA candidate filtering, PDF and landing-page handling, failure continuation, restart behavior, interruption handling and manual PDF import. The full online download batch has not been run.

## Copyright

Copyright © 2026 Dr. Kanak Kalita. All rights reserved.

PaperFetch is intended for retrieving and organizing legally available open-access papers and files you are authorized to access. Users are responsible for complying with publisher terms, article licences, institutional subscriptions and applicable copyright law.
