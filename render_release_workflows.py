#!/usr/bin/env python3
"""Render the two small repository-side release train workflow adapters."""

import argparse
from pathlib import Path

from release_train import ORG, CATALOG, TrainError, load_manifest


WORKFLOW = """name: Release train
run-name: Release train ${{ inputs.train_id }}

on:
  workflow_dispatch:
    inputs:
      train_id:
        type: string
        required: true
      version:
        type: string
        required: true
      source_sha:
        type: string
        required: true
      catalog_sha:
        type: string
        required: true

permissions:
  contents: read

jobs:
  release:
    uses: @CONTROL@/.github/workflows/release-train-repository.yml@main
    with:
      train_id: ${{ inputs.train_id }}
      version: ${{ inputs.version }}
      source_sha: ${{ inputs.source_sha }}
      catalog_sha: ${{ inputs.catalog_sha }}
    secrets:
      RELEASE_REPOSITORY_APP_CLIENT_ID: ${{ secrets.RELEASE_REPOSITORY_APP_CLIENT_ID }}
      RELEASE_REPOSITORY_APP_PRIVATE_KEY: ${{ secrets.RELEASE_REPOSITORY_APP_PRIVATE_KEY }}
"""

CALLBACK = """name: Release train receipt

on:
  workflow_run:
    workflows: [@PUBLISHER@]
    types: [completed]

permissions:
  contents: read

jobs:
  receipt:
    if: github.event.workflow_run.event == 'release' && github.event.workflow_run.conclusion == 'success'
    uses: @CONTROL@/.github/workflows/release-train-callback.yml@main
    secrets:
      RELEASE_CATALOG_REPORT_TOKEN: ${{ secrets.RELEASE_CATALOG_REPORT_TOKEN }}
"""


def render(repo, definition):
    import json
    if definition.get("publisher") != "github-release" or not definition.get("publisher_name"):
        raise TrainError(f"{repo}: release workflow needs a repository-specific adapter")
    control = f"{ORG}/{CATALOG}"
    return {
        ".github/workflows/release-train.yml": WORKFLOW.replace("@CONTROL@", control),
        ".github/workflows/release-train-receipt.yml": CALLBACK.replace("@CONTROL@", control)
            .replace("@PUBLISHER@", json.dumps(definition["publisher_name"])),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("--out", type=Path, help="Render into a checkout; otherwise print only")
    args = parser.parse_args()
    repositories = load_manifest(Path(__file__).with_name("release-train.toml"))["repositories"]
    if args.repository not in repositories:
        parser.error("Repository is not in the release train manifest")
    for path, content in render(args.repository, repositories[args.repository]).items():
        if args.out:
            target = args.out / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.read_text() != content:
                raise TrainError(f"Existing nonmatching workflow: {target}")
            target.write_text(content, encoding="utf-8")
        else:
            print(f"--- {path}\n{content}")


if __name__ == "__main__":
    main()
