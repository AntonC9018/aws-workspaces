#!/usr/bin/env python3
"""Provision and operate private Coder Compute Engine workers with bounded leases and budget alerts."""
from coder_workspace import controller

if __name__ == "__main__":
    controller.run_cli(default_provider="gcp", prog="coder-gcp")
