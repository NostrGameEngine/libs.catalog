#!/usr/bin/env python3
"""Trusted release-train workflow entry points. Never execute caller-provided code."""

import base64
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib

from release_train import (
    CATALOG, ORG, RELEASE_CONTROL_FILES, TrainError, VERSION, api, branch_sha, central_has, central_has_any, encode, git_tag_sha, load_manifest,
    read_catalog, repo_path, version_core, wait_for, workflow_blocker,
)


MANIFEST = Path(__file__).with_name("release-train.toml")


def validated_request(environ):
    repo = environ["RELEASE_REPOSITORY"]
    definition = load_manifest(MANIFEST)["repositories"].get(repo)
    if not definition:
        raise TrainError("Repository is not in the release train allowlist")
    release_id = environ["RELEASE_TRAIN_ID"]
    if not re.fullmatch(r"[a-f0-9]{12}-" + re.escape(repo), release_id):
        raise TrainError("Invalid train step identifier")
    version = environ["RELEASE_VERSION"]
    if not VERSION.fullmatch(version) or "SNAPSHOT" in version.upper():
        raise TrainError("Invalid stable version")
    for key in ("SOURCE_SHA", "CATALOG_SHA"):
        if not re.fullmatch(r"[a-f0-9]{40}", environ[key]):
            raise TrainError(f"{key} must be a Git commit SHA")
    return repo, definition, dict(train_id=release_id, version=version,
                                 source_sha=environ["SOURCE_SHA"], catalog_sha=environ["CATALOG_SHA"])


def update_versions(text, keys, version):
    if not keys or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", key) or key.lower().endswith("snapshot") for key in keys):
        raise TrainError("Only declared stable version keys are writable")
    parsed = tomllib.loads(text)
    if "versions" not in parsed:
        raise TrainError("Catalog is missing its versions table")
    start = re.search(r"(?m)^\[versions\][ \t]*$", text)
    if not start:
        raise TrainError("Catalog is missing its versions table header")
    tail = text[start.end():]
    next_section = re.search(r"(?m)^\[", tail)
    stop = next_section.start() if next_section else len(tail)
    versions, suffix = tail[:stop], tail[stop:]
    for key in keys:
        old = parsed["versions"].get(key)
        if old is not None and (not isinstance(old, str) or not VERSION.fullmatch(old)):
            raise TrainError(f"{key}: expected a plain version pin")
        replaces_snapshot = old is not None and bool(re.fullmatch(
            re.escape(version) + r"-(?:SNAPSHOT|\d{8}\.\d{6}-\d+)", old, re.IGNORECASE))
        if old and old != version and not replaces_snapshot and version_core(version) <= version_core(old):
            raise TrainError(f"{key}: refusing to replace {old} with {version}")
        if old is not None:
            pattern = rf'(?m)^({re.escape(key)}[ \t]*=[ \t]*)"[^"\n]*"'
            versions, count = re.subn(pattern, lambda match: match[1] + f'"{version}"', versions)
            if count != 1:
                raise TrainError(f"{key}: expected one editable assignment")
        else:
            versions = versions.rstrip("\n") + f'\n{key} = "{version}"\n\n'
    updated = text[:start.end()] + versions + suffix
    expected = tomllib.loads(text)
    expected["versions"].update({key: version for key in keys})
    if tomllib.loads(updated) != expected:
        raise TrainError("The catalog change was not restricted to the approved version keys")
    return updated


def record_publication(repo, definition, payload):
    version = payload["version"]
    release = api(repo_path(repo, f"releases/tags/{encode(version)}"))
    if release["draft"] or release["prerelease"] or git_tag_sha(repo, version) != payload["source_sha"]:
        raise TrainError(f"{repo}: release tag is not a stable publication for the reported SHA")
    marker = f"Release train {payload['train_id']}; catalog {payload['catalog_sha']}."
    if (release.get("body") or "").strip() != marker:
        raise TrainError(f"{repo}: the published release does not match the reported train")
    published_runs = api(repo_path(repo, f"actions/workflows/{encode(definition['publisher_workflow'])}/runs"
                                        f"?event=release&head_sha={payload['source_sha']}&per_page=100"))
    if not any(run["status"] == "completed" and run["conclusion"] == "success"
               for run in published_runs["workflow_runs"]):
        raise TrainError(f"{repo}: the publisher has not succeeded for the reported release")
    if not central_has(definition["artifacts"], version):
        raise TrainError(f"{repo}: published artifacts are not available in Maven Central yet")
    read_catalog(payload["catalog_sha"])
    path = repo_path(CATALOG, "contents/libs.versions.toml")
    file = api(path + "?ref=main")
    current = base64.b64decode(file["content"]).decode("utf-8")
    updated = update_versions(current, definition["catalog_keys"], version)
    if current == updated:
        return
    # Contents API requires the current blob SHA, so a concurrent write cannot be lost.
    # GITHUB_TOKEN is confined to libs.catalog and will not recursively trigger propagation on push.
    from release_train import put_file
    put_file(path, {
        "message": f"Record {repo} {version}",
        "content": base64.b64encode(updated.encode("utf-8")).decode("ascii"),
        "sha": file["sha"], "branch": "main",
    })


def run_command(*command, cwd=None):
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=120, check=False)
    if result.returncode:
        raise TrainError(result.stderr.strip() or f"{command[0]} failed")
    return result.stdout.strip()


def leaf_context():
    org, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
    if org != ORG:
        raise TrainError("Release hooks are restricted to NostrGameEngine")
    definition_env = dict(os.environ, RELEASE_REPOSITORY=repo)
    repo, definition, payload = validated_request(definition_env)
    branch = definition["branch"]
    if os.environ["GITHUB_REF"] != f"refs/heads/{branch}":
        raise TrainError("Release hook must run on the configured release branch")
    if branch_sha(repo, branch) != payload["source_sha"]:
        raise TrainError("Release branch changed since planning")
    source = Path("source")
    if run_command("git", "rev-parse", "HEAD", cwd=source) != payload["source_sha"]:
        raise TrainError("Unexpected source checkout")
    if branch_sha(CATALOG, "main") != payload["catalog_sha"]:
        raise TrainError("Catalog changed since planning")
    if definition.get("publisher") != "github-release":
        raise TrainError("This repository does not yet have a validated publication adapter")
    version = payload["version"]
    native_version_header = definition.get("native_version_header")
    if native_version_header:
        header = (source / native_version_header).read_text(encoding="utf-8")
        native_version = re.search(r'^\s*#define\s+RTC_VERSION\s+"(\d+\.\d+\.\d+)"', header, re.MULTILINE)
        if not native_version or not re.fullmatch(re.escape(native_version[1]) + r"(?:\.\d+|\.nge\d+)?", version):
            raise TrainError("Release version must match the bundled libdatachannel")
    previous = api(repo_path(repo, "releases/latest"), optional=True)
    baseline = previous["tag_name"] if previous else definition.get("baseline_tag")
    if not baseline:
        raise TrainError("A published baseline tag is required before automatic releases")
    if not central_has(definition["artifacts"], baseline.removeprefix("v")):
        raise TrainError("The published baseline is not available in Maven Central")
    comparison = api(repo_path(repo, f"compare/{git_tag_sha(repo, baseline)}...{payload['source_sha']}?per_page=1"))
    if comparison["status"] != "ahead" or version_core(version) <= version_core(baseline.removeprefix("v")):
        raise TrainError("No new commits since publication or target version does not increase")
    files = comparison.get("files", [])
    if 0 < len(files) < 300 and all(file["filename"] in RELEASE_CONTROL_FILES for file in files):
        raise TrainError("Only the release-train wrappers changed since publication")
    if api(repo_path(repo, f"git/ref/tags/{encode(version)}"), optional=True) or central_has_any(definition["artifacts"], version):
        raise TrainError("Version already exists")
    return repo, definition, payload, source


def leaf_catalog_delta(definition, catalog, source):
    pins = {key: key for key in definition.get("pin_keys", [])}
    pins.update(definition.get("pin_aliases", {}))
    if not pins:
        return []
    path = definition.get("catalog_path", "gradle/libs.versions.toml")
    if path not in ("gradle/libs.versions.toml", "libs.versions.toml") or (source / path).is_symlink():
        raise TrainError("Unsafe local catalog path")
    file = source / path
    original = file.read_text(encoding="utf-8")
    previous = tomllib.loads(original)["versions"]
    updated = original
    for pin, owner_key in pins.items():
        if pin not in previous or owner_key not in catalog:
            raise TrainError(f"Cannot align undeclared catalog pin {pin}")
        updated = update_versions(updated, [pin], catalog[owner_key])
    if original == updated:
        return []
    file.write_text(updated, encoding="utf-8")
    return [path]


def prepare_leaf():
    repo, definition, payload, source = leaf_context()
    leaf_catalog_delta(definition, read_catalog(payload["catalog_sha"]), source)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"repository={repo}\n")


def publish_leaf():
    repo, definition, payload, source = leaf_context()
    blocker = workflow_blocker(repo, definition, payload["source_sha"])
    if blocker:
        raise TrainError(f"{repo}: {blocker}")
    repo_full = f"{ORG}/{repo}"
    branch = definition["branch"]
    version = payload["version"]
    sha = payload["source_sha"]
    changed = run_command("git", "diff", "--name-only", cwd=source).splitlines()
    untracked = run_command("git", "ls-files", "--others", "--exclude-standard", cwd=source)
    if untracked or changed not in ([], [definition.get("catalog_path", "gradle/libs.versions.toml")]):
        raise TrainError("Preparation modified something other than the approved catalog file")
    if changed:
        expected = (source / changed[0]).read_bytes()
        identity = payload["train_id"]
        work_branch = f"release-train/{identity}"
        run_command("git", "switch", "-c", work_branch, cwd=source)
        run_command("git", "add", "--", *changed, cwd=source)
        run_command("git", "-c", "user.name=NGE Release Train", "-c", "user.email=release-train@ngengine.org",
                    "commit", "-m", f"Align catalog versions for {version}", cwd=source)
        run_command("git", "-c", "credential.helper=", "-c",
                    "credential.https://github.com.helper=!gh auth git-credential", "push",
                    f"https://github.com/{repo_full}.git", f"HEAD:refs/heads/{work_branch}", cwd=source)
        pr = run_command("gh", "pr", "create", "--repo", repo_full, "--head", work_branch, "--base", branch,
                         "--title", f"Align catalog versions for {version}",
                         "--body", f"Release train {identity}. Import catalog revision {payload['catalog_sha']}.")
        status = api(repo_path(repo, f"pulls/{pr.rsplit('/', 1)[-1]}"))

        def healthy_checks():
            state = api(repo_path(repo, f"pulls/{status['number']}"))
            if state["state"] != "open" or state["head"]["sha"] != status["head"]["sha"]:
                raise TrainError("Catalog PR changed or closed during validation")
            workflow = encode(definition.get("validation_workflow", definition["publisher_workflow"]))
            runs = api(repo_path(repo, f"actions/workflows/{workflow}/runs?event=pull_request"
                                     f"&head_sha={status['head']['sha']}&per_page=1"))["workflow_runs"]
            if not runs or runs[0]["status"] != "completed":
                return False
            if runs[0]["conclusion"] != "success":
                raise TrainError(f"Catalog CI failed; review {runs[0]['html_url']}")
            checks = api(repo_path(repo, f"commits/{status['head']['sha']}/check-runs?per_page=100"))
            # No checks or a truncated response must not be interpreted as a passing suite.
            if not checks["total_count"] or checks["total_count"] > len(checks["check_runs"]):
                return False
            terminal = [check for check in checks["check_runs"] if check["status"] == "completed"]
            if any(check["conclusion"] not in ("success", "neutral", "skipped") for check in terminal):
                raise TrainError(f"Catalog CI failed; review {pr}")
            return (len(terminal) == len(checks["check_runs"])
                    and any(check["conclusion"] == "success" for check in terminal))

        wait_for(healthy_checks, time.monotonic() + 4200, f"{repo} catalog PR checks")
        # GitHub branch rules still apply. Do not select --admin or bypass reviews.
        run_command("gh", "pr", "merge", pr, "--repo", repo_full, "--squash",
                    "--match-head-commit", status["head"]["sha"])

        def merged():
            state = api(repo_path(repo, f"pulls/{status['number']}"))
            if state["merged"]:
                return state["merge_commit_sha"]
            if state["state"] == "closed":
                raise TrainError("Catalog PR was closed without merging")
            return None

        sha = wait_for(merged, time.monotonic() + 4500, f"{repo} catalog PR and its required checks")
        merged_file = api(repo_path(repo, f"contents/{changed[0]}?ref={sha}"))
        if base64.b64decode(merged_file["content"]) != expected:
            raise TrainError("Merged catalog does not match the reviewed preparation")
        commit = api(repo_path(repo, f"compare/{payload['source_sha']}...{sha}?per_page=100"))
        if (commit["status"] != "ahead" or commit["ahead_by"] != 1
                or [file["filename"] for file in commit.get("files", [])] != changed):
            raise TrainError("The merged release SHA includes changes besides the catalog update")
    if branch_sha(repo, branch) != sha:
        raise TrainError("Release branch moved before tagging")
    api(repo_path(repo, "git/refs"), {"ref": f"refs/tags/{version}", "sha": sha})
    run_command("gh", "release", "create", version, "--repo", repo_full, "--verify-tag", "--title", version,
                "--notes", f"Release train {payload['train_id']}; catalog {payload['catalog_sha']}.")
    print(f"Repository publisher dispatched by GitHub release {version} at {sha}")


def notify_catalog():
    org, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
    if org != ORG:
        raise TrainError("Release callbacks are restricted to NostrGameEngine")
    definition = load_manifest(MANIFEST)["repositories"][repo]
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        import json
        run = json.load(stream)["workflow_run"]
    if (run["event"] != "release" or run["conclusion"] != "success"
            or run["path"].partition("@")[0] != f".github/workflows/{definition['publisher_workflow']}"):
        return
    tag = run.get("head_branch")
    if not tag or not VERSION.fullmatch(tag):
        return
    release = api(repo_path(repo, f"releases/tags/{encode(tag)}"), optional=True)
    if not release or release["draft"] or release["prerelease"] or git_tag_sha(repo, tag) != run["head_sha"]:
        return
    marker = re.fullmatch(r"Release train ([a-f0-9]{12}-[A-Za-z0-9_.-]+); catalog ([a-f0-9]{40})\.",
                          (release.get("body") or "").strip())
    if not marker or not marker[1].endswith(f"-{repo}"):
        return
    api(repo_path(CATALOG, "actions/workflows/record-release-train.yml/dispatches"), {
        "ref": "main", "inputs": {
            "repository": repo, "train_id": marker[1], "version": tag,
            "source_sha": run["head_sha"], "catalog_sha": marker[2],
        },
    })


def main():
    mode, = sys.argv[1:]
    if mode == "prepare-leaf":
        prepare_leaf()
        return
    if mode == "publish-leaf":
        publish_leaf()
        return
    if mode == "notify-catalog":
        notify_catalog()
        return
    repo, definition, payload = validated_request(os.environ)
    if mode == "validate-dispatch":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            stream.write(f"repository={repo}\n")
    elif mode == "dispatch":
        if branch_sha(repo, definition["branch"]) != payload["source_sha"]:
            raise TrainError(f"{repo}: configured release branch moved after planning")
        if branch_sha(CATALOG, "main") != payload["catalog_sha"]:
            raise TrainError("Catalog changed since planning; confirm the new pin set before dispatch")
        read_catalog(payload["catalog_sha"])
        workflow = definition.get("workflow", "release-train.yml")
        if workflow != "release-train.yml":
            raise TrainError("Unexpected release workflow in the manifest")
        api(repo_path(repo, f"actions/workflows/{workflow}/dispatches"),
            {"ref": definition["branch"], "inputs": payload})
    elif mode == "record":
        record_publication(repo, definition, payload)
    else:
        raise TrainError("Unknown workflow entry point")


if __name__ == "__main__":
    try:
        main()
    except (TrainError, KeyError) as error:
        sys.exit(f"Release train workflow: {error}")
