#!/usr/bin/env python3
"""Trusted release-train workflow entry points. Never execute caller-provided code."""

import base64
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from release_train import (
    CATALOG, ORG, RELEASE_CONTROL_FILES, TrainError, VERSION, align_catalog_pins, api, baseline_artifacts,
    branch_sha, catalog_pin_bindings, central_has, central_has_any, encode, git_tag_sha, load_manifest,
    local_catalog_path, native_version_preflight, preview_catalog_pins, publisher_runs, read_catalog, repo_path,
    update_versions, version_core, wait_for, workflow_blocker,
)


MANIFEST = Path(__file__).with_name("release-train.toml")
# These are the stable formats ordered by version_core, including calendar and fork releases.
MANUAL_VERSION = re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]+(?:\.[0-9]+)*(?:[.-]nge[0-9]+)?)", re.I)


def valid_manual_version(repo, version):
    # Box3D publishes its mixed-precision variant with the suffix in the Maven version.
    return bool(MANUAL_VERSION.fullmatch(version) or
                (repo == "box3d4j" and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-mixed", version)))


def validated_request(environ, *, recording=False):
    repo = environ["RELEASE_REPOSITORY"]
    definition = load_manifest(MANIFEST)["repositories"].get(repo)
    if not definition:
        raise TrainError("Repository is not in the release train allowlist")
    version = environ["RELEASE_VERSION"]
    if not VERSION.fullmatch(version) or "SNAPSHOT" in version.upper():
        raise TrainError("Invalid stable version")
    if not re.fullmatch(r"[a-f0-9]{40}", environ["SOURCE_SHA"]):
        raise TrainError("SOURCE_SHA must be a Git commit SHA")
    manual_tag = environ.get("MANUAL_TAG")
    if manual_tag:
        if not recording or environ.get("RELEASE_TRAIN_ID") or environ.get("CATALOG_SHA"):
            raise TrainError("Manual receipts are only valid for catalog recording without train metadata")
        if manual_tag not in (version, "v" + version) or len(version) > 64 or not valid_manual_version(repo, version):
            raise TrainError("Invalid stable manual release tag")
        return repo, definition, dict(manual_tag=manual_tag, version=version, source_sha=environ["SOURCE_SHA"])
    release_id = environ["RELEASE_TRAIN_ID"]
    if not re.fullmatch(r"[a-f0-9]{12}-" + re.escape(repo), release_id):
        raise TrainError("Invalid train step identifier")
    if not re.fullmatch(r"[a-f0-9]{40}", environ["CATALOG_SHA"]):
        raise TrainError("CATALOG_SHA must be a Git commit SHA")
    return repo, definition, dict(train_id=release_id, version=version,
                                 source_sha=environ["SOURCE_SHA"], catalog_sha=environ["CATALOG_SHA"])


def record_publication(repo, definition, payload):
    version = payload["version"]
    if "manual_tag" in payload:
        tag = payload["manual_tag"]
        release = api(repo_path(repo, f"releases/tags/{encode(tag)}"))
        if release["tag_name"] != tag or (release.get("body") or "").strip().startswith("Release train "):
            raise TrainError(f"{repo}: expected a manual release for the exact tag")
    else:
        marker = f"Release train {payload['train_id']}; catalog {payload['catalog_sha']}."
        releases = [(tag, api(repo_path(repo, f"releases/tags/{encode(tag)}"), optional=True))
                    for tag in (version, "v" + version)]
        matching = [(tag, release) for tag, release in releases
                    if release and (release.get("body") or "").strip() == marker]
        if len(matching) != 1:
            raise TrainError(f"{repo}: the published release does not match the reported train")
        tag, release = matching[0]
    if release["draft"] or release["prerelease"] or git_tag_sha(repo, tag) != payload["source_sha"]:
        raise TrainError(f"{repo}: release tag is not a stable publication for the reported SHA")
    published_runs = publisher_runs(repo, definition["publisher_workflow"], tag, payload["source_sha"])
    if not any(run["status"] == "completed" and run["conclusion"] == "success"
               for run in published_runs):
        raise TrainError(f"{repo}: the publisher has not succeeded for the reported release")
    if "manual_tag" not in payload:
        read_catalog(payload["catalog_sha"])
    path = repo_path(CATALOG, "contents/libs.versions.toml")
    file = api(path + "?ref=main")
    current = base64.b64decode(file["content"]).decode("utf-8")
    updated = update_versions(current, definition["catalog_keys"], version)
    if current == updated:
        return
    # Manual releases have no scheduler to reconcile an early notification during Central replication.
    attempts = 4 if "manual_tag" in payload else 1
    for attempt in range(attempts):
        if central_has(definition["artifacts"], version):
            break
        if attempt + 1 == attempts:
            raise TrainError(f"{repo}: published artifacts are not available in Maven Central yet")
        time.sleep(30)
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


def release_context(central=False):
    full_repo = os.environ["GITHUB_REPOSITORY"]
    ref = os.environ["GITHUB_REF"]
    if central:
        expected_workflow = f"{ORG}/{CATALOG}/.github/workflows/dispatch-release-train.yml@refs/heads/main"
        if (full_repo != f"{ORG}/{CATALOG}" or ref != "refs/heads/main"
                or os.environ.get("GITHUB_WORKFLOW_REF") != expected_workflow):
            raise TrainError("The central publisher must run in the catalog dispatcher on main")
        repo, definition, payload = validated_request(os.environ)
    else:
        org, name = full_repo.split("/", 1)
        if org != ORG:
            raise TrainError("Release hooks are restricted to NostrGameEngine")
        repo, definition, payload = validated_request(dict(os.environ, RELEASE_REPOSITORY=name))
        if ref != f"refs/heads/{definition['branch']}":
            raise TrainError("Release hook must run on the configured release branch")
    branch = definition["branch"]
    if branch_sha(repo, branch) != payload["source_sha"]:
        raise TrainError("Release branch changed since planning")
    if branch_sha(CATALOG, "main") != payload["catalog_sha"]:
        raise TrainError("Catalog changed since planning")
    if definition.get("publisher") != "github-release":
        raise TrainError("This repository does not yet have a validated publication adapter")
    version = payload["version"]
    blocker = native_version_preflight(repo, definition, payload["source_sha"], version)
    if blocker:
        raise TrainError(blocker)
    previous = api(repo_path(repo, "releases/latest"), optional=True)
    baseline = previous["tag_name"] if previous else definition.get("baseline_tag")
    if not baseline:
        raise TrainError("A published baseline tag is required before automatic releases")
    baseline_version = baseline.removeprefix("v")
    if not central_has(baseline_artifacts(definition, baseline_version), baseline_version):
        raise TrainError("The published baseline is not available in Maven Central")
    comparison = api(repo_path(repo, f"compare/{git_tag_sha(repo, baseline)}...{payload['source_sha']}?per_page=1"))
    if comparison["status"] != "ahead" or version_core(version) <= version_core(baseline.removeprefix("v")):
        raise TrainError("No new commits since publication or target version does not increase")
    files = comparison.get("files", [])
    if 0 < len(files) < 300 and all(file["filename"] in RELEASE_CONTROL_FILES for file in files):
        raise TrainError("Only the release-train wrappers changed since publication")
    if api(repo_path(repo, f"git/ref/tags/{encode(version)}"), optional=True) or central_has_any(definition["artifacts"], version):
        raise TrainError("Version already exists")
    return repo, definition, payload


def prepare_leaf():
    repo, definition, payload = release_context()
    preview_catalog_pins(repo, definition, payload["source_sha"], read_catalog(payload["catalog_sha"]))


def write_outputs(**outputs):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in outputs.items():
            print(f"{key}={value}", file=stream)


def prepare_publisher():
    repo, definition, payload = release_context(central=True)
    blocker = workflow_blocker(repo, definition, payload["source_sha"])
    if blocker:
        raise TrainError(f"{repo}: {blocker}")
    workflow = encode(definition.get("workflow", "release-train.yml"))
    query = (f"actions/workflows/{workflow}/runs?event=workflow_dispatch"
             f"&branch={encode(definition['branch'])}&head_sha={payload['source_sha']}&per_page=100")

    def verified_leaf():
        for run in api(repo_path(repo, query))["workflow_runs"]:
            if (run["display_title"] == f"Release train {payload['train_id']}"
                    and run["event"] == "workflow_dispatch" and run["head_branch"] == definition["branch"]
                    and run["head_sha"] == payload["source_sha"] and run["status"] == "completed"):
                if run["conclusion"] != "success":
                    raise TrainError(f"{repo}: repository validation failed: {run['html_url']}")
                return True
        return False

    wait_for(verified_leaf, time.monotonic() + 900, f"{repo} repository validation")
    write_outputs(repository=repo)


def catalog_delta(repo, definition, payload):
    pins = catalog_pin_bindings(definition)
    if not pins:
        return None
    path = local_catalog_path(definition)
    file = api(repo_path(repo, f"contents/{path}?ref={payload['source_sha']}"))
    if (file.get("type") != "file" or file.get("encoding") != "base64"
            or file.get("path") != path or not re.fullmatch(r"[a-f0-9]{40}", file.get("sha", ""))):
        raise TrainError("Invalid catalog source file")
    original = base64.b64decode(file["content"]).decode("utf-8")
    updated = align_catalog_pins(original, pins, read_catalog(payload["catalog_sha"]))
    if original == updated:
        return None
    return path, file["sha"], updated.encode("utf-8")


def stage_publisher():
    repo, definition, payload = release_context(central=True)
    delta = catalog_delta(repo, definition, payload)
    if not delta:
        write_outputs(pr_number="", pr_head="")
        return
    path, blob, expected = delta
    work_branch = f"release-train/{payload['train_id']}"
    message = f"Align catalog versions for {payload['version']}"
    api(repo_path(repo, "git/refs"), {"ref": f"refs/heads/{work_branch}", "sha": payload["source_sha"]})
    commit = api(repo_path(repo, f"contents/{path}"), {
        "branch": work_branch, "message": message, "sha": blob,
        "content": base64.b64encode(expected).decode("ascii"),
    }, method="PUT")["commit"]["sha"]
    pr = api(repo_path(repo, "pulls"), {
        "base": definition["branch"], "head": work_branch, "title": message,
        "body": f"Release train {payload['train_id']}. Import catalog revision {payload['catalog_sha']}.",
    })
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or pr["head"]["sha"] != commit or not isinstance(pr["number"], int):
        raise TrainError("Catalog PR does not match the created commit")
    write_outputs(pr_number=pr["number"], pr_head=commit)


def catalog_pr_payload():
    number, head = os.environ.get("CATALOG_PR_NUMBER", ""), os.environ.get("CATALOG_PR_HEAD", "")
    if not (number or head):
        return None
    if not re.fullmatch(r"[1-9][0-9]*", number) or not re.fullmatch(r"[a-f0-9]{40}", head):
        raise TrainError("Invalid catalog PR number or head")
    return number, head


def checked_catalog_pr(repo, definition, payload, number, head):
    state = api(repo_path(repo, f"pulls/{number}"))
    if (state["head"]["sha"] != head or state["head"]["ref"] != f"release-train/{payload['train_id']}"
            or state["head"]["repo"]["full_name"] != f"{ORG}/{repo}"
            or state["base"]["ref"] != definition["branch"] or state["base"]["repo"]["full_name"] != f"{ORG}/{repo}"):
        raise TrainError("Catalog PR changed during validation")
    return state


def catalog_checks_passed(repo, definition, payload, number, head):
    state = checked_catalog_pr(repo, definition, payload, number, head)
    if state["state"] != "open":
        raise TrainError("Catalog PR was closed before validation completed")
    workflow = encode(definition.get("validation_workflow", definition["publisher_workflow"]))
    runs = api(repo_path(repo, f"actions/workflows/{workflow}/runs?event=pull_request"
                              f"&head_sha={head}&per_page=1"))["workflow_runs"]
    if not runs or runs[0]["status"] != "completed":
        return False
    if runs[0]["conclusion"] != "success":
        raise TrainError(f"Catalog CI failed; review {runs[0]['html_url']}")
    checks = api(repo_path(repo, f"commits/{head}/check-runs?per_page=100"))
    if not checks["total_count"] or checks["total_count"] > len(checks["check_runs"]):
        return False
    terminal = [check for check in checks["check_runs"] if check["status"] == "completed"]
    if any(check["conclusion"] not in ("success", "neutral", "skipped") for check in terminal):
        raise TrainError(f"Catalog CI failed; review {state['html_url']}")
    return len(terminal) == len(checks["check_runs"]) and any(check["conclusion"] == "success" for check in terminal)


def wait_catalog_pr():
    repo, definition, payload = release_context(central=True)
    pr = catalog_pr_payload()
    if pr:
        wait_for(lambda: catalog_checks_passed(repo, definition, payload, *pr),
                 time.monotonic() + 4200, f"{repo} catalog PR checks")


def verify_catalog_commit(repo, baseline, head, delta):
    path, _, expected = delta
    file = api(repo_path(repo, f"contents/{path}?ref={head}"))
    if base64.b64decode(file["content"]) != expected:
        raise TrainError("Catalog commit does not match the reviewed preparation")
    commit = api(repo_path(repo, f"compare/{baseline}...{head}?per_page=100"))
    if (commit["status"] != "ahead" or commit["ahead_by"] != 1
            or [changed["filename"] for changed in commit.get("files", [])] != [path]):
        raise TrainError("The release SHA includes changes besides the catalog update")


def finish_publisher():
    repo, definition, payload = release_context(central=True)
    repo_full = f"{ORG}/{repo}"
    branch, version, sha = definition["branch"], payload["version"], payload["source_sha"]
    delta = catalog_delta(repo, definition, payload)
    pr = catalog_pr_payload()
    if bool(delta) != bool(pr):
        raise TrainError("Expected an exact catalog PR for the prepared pin update")
    if pr:
        number, head = pr
        verify_catalog_commit(repo, payload["source_sha"], head, delta)
        if not catalog_checks_passed(repo, definition, payload, number, head):
            raise TrainError("Catalog PR checks are not complete")
        # GitHub branch rules still apply. Do not select --admin or bypass reviews.
        run_command("gh", "pr", "merge", number, "--repo", repo_full, "--squash", "--match-head-commit", head)

        def merged():
            state = checked_catalog_pr(repo, definition, payload, number, head)
            if state["merged"]:
                return state["merge_commit_sha"]
            if state["state"] == "closed":
                raise TrainError("Catalog PR was closed without merging")
            return None

        sha = wait_for(merged, time.monotonic() + 3000, f"{repo} catalog PR merge")
        verify_catalog_commit(repo, payload["source_sha"], sha, delta)
    if branch_sha(CATALOG, "main") != payload["catalog_sha"]:
        raise TrainError("Catalog changed before tagging")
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
    if not tag or not VERSION.fullmatch(tag.removeprefix("v")):
        return
    release = api(repo_path(repo, f"releases/tags/{encode(tag)}"), optional=True)
    if not release or release["draft"] or release["prerelease"] or git_tag_sha(repo, tag) != run["head_sha"]:
        return
    body = (release.get("body") or "").strip()
    version = tag.removeprefix("v")
    inputs = dict(repository=repo, version=version, source_sha=run["head_sha"])
    if body.startswith("Release train "):
        marker = re.fullmatch(rf"Release train ([a-f0-9]{{12}}-{re.escape(repo)}); catalog ([a-f0-9]{{40}})\.", body)
        if not marker:
            raise TrainError(f"{repo}: invalid release train metadata")
        inputs.update(train_id=marker[1], catalog_sha=marker[2])
    else:
        if len(version) > 64 or not valid_manual_version(repo, version):
            return
        inputs["manual_tag"] = tag
    token = os.environ.get("RELEASE_CATALOG_REPORT_TOKEN")
    if not token:
        raise TrainError("RELEASE_CATALOG_REPORT_TOKEN is required to notify libs.catalog")
    api(repo_path(CATALOG, "actions/workflows/record-release-train.yml/dispatches"), {
        "ref": "main", "inputs": inputs,
    }, token=token)


def main():
    mode, = sys.argv[1:]
    handlers = {"prepare-leaf": prepare_leaf, "prepare-publisher": prepare_publisher,
                "stage-publisher": stage_publisher, "wait-catalog-pr": wait_catalog_pr,
                "finish-publisher": finish_publisher, "notify-catalog": notify_catalog}
    if mode in handlers:
        handlers[mode]()
        return
    repo, definition, payload = validated_request(os.environ, recording=mode == "record")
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
