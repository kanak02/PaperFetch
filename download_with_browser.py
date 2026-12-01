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

"""Run all automatic stages, then open unresolved DOIs for manual retrieval."""
from downloader_core import entry

if __name__ == '__main__':
    raise SystemExit(entry(browser_assisted=True))
