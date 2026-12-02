#!/usr/bin/env python3
"""Throughput metrics report (B8). A thin wrapper: the code is worker/metricsreport.py, which the dispatcher also
uses for the DAILY DIGEST's METRICS line. Read-only; `--gh` reads GitHub (never writes). See docs/OPERATING.md
"Throughput metrics (B8)"."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "worker"))
import metricsreport  # noqa: E402

if __name__ == "__main__":
    sys.exit(metricsreport.main())
