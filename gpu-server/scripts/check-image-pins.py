#!/usr/bin/env python3
"""Fail when a compose stack uses a registry image without a digest.

Change pin-floating-container-images (design D2). A tag can move to another
build on the next pull; `@sha256:` cannot. Images built on the host have no
registry digest, so names like `local-ai-llama:latest` are exempt. A name with
a slash is in a registry namespace and is not.

The input is what compose renders, not the YAML file, so `${VAR:-default}`
image names are already resolved. Compose leaves out services behind
`profiles:` unless it is given `--profile '*'`.

Usage (one or more files, or one config on stdin):
  docker compose -f litellm/docker-compose.yml --profile '*' config --format json > litellm.json
  check-image-pins.py litellm.json [langfuse.json ...]
"""
from __future__ import annotations

import argparse
import json
import re
import sys

LOCAL_IMAGE = re.compile(r"^local-ai-[^/]+$")
PINNED = re.compile(r"@sha256:[0-9a-f]{64}$")


def check(config: dict) -> list[str]:
    """Return one problem per service whose image is neither pinned nor local."""
    stack = config.get("name") or "(unnamed stack)"
    services = config.get("services") or {}
    if not services:
        return [f"{stack}: the rendered config has no services"]
    problems = []
    for service, settings in services.items():
        image = settings.get("image")
        if image is None:  # built from `build:` and never pulled
            continue
        if not LOCAL_IMAGE.match(image) and not PINNED.search(image):
            problems.append(f"{stack}: {service} uses {image}, which has no @sha256: digest")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("configs", nargs="*", default=["-"], metavar="FILE",
                        help="output of `docker compose config --format json` (default: stdin)")
    args = parser.parse_args(argv)

    problems: list[str] = []
    for name in args.configs:
        try:
            if name == "-":
                config = json.load(sys.stdin)
            else:
                with open(name, encoding="utf-8") as file:
                    config = json.load(file)
        except (OSError, ValueError) as error:
            parser.error(f"{name}: cannot read a JSON compose config: {error}")
        if not isinstance(config, dict):
            parser.error(f"{name}: not a compose config")
        problems += check(config)

    for problem in problems:
        print(f"FAIL: {problem}")
    if not problems:
        print("OK: every registry image is pinned by digest")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
