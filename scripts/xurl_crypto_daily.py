#!/usr/bin/env python3
"""Backward-compatible wrapper for Crypto Daily Brief (delegates to xurl_daily.py)."""

from xurl_daily import main

if __name__ == "__main__":
    main(default_profile="crypto")
