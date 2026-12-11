"""Restricted GitHub Actions entry point for candidate tags and verified promotion."""

import base64
import json
import os
from pathlib import Path
import re
import sys

from release_train import (
    CATALOG, ORG, VERSION, TrainError, align_catalog_pins, api, branch_sha, catalog_pin_bindings,
    catalog_version_owners, central_has_any, encode, git_tag_sha, load_manifest, local_catalog_path,
    missing_staging_artifacts, native_version_preflight, published_source_sha, read_catalog, repo_path,
    require_candidate_staging_credentials, version_core,
)


WORKFLOW = "dispatch-release-candidate.yml"
REPO_WORKFLOW = "release-candidate.yml"
MANIFEST = Path(__file__).with_name("release-train.toml")


def stable(version):
    return (isinstance(version, str) and len(version) <= 64 and VERSION.fullmatch(version)
            and not re.search(r"(?i)-(?:snapshot|rc)(?:[.\-]|$)", version))


def validated(env, cfg):
    if (env["GITHUB_REPOSITORY"] != f"{ORG}/{CATALOG}" or env["GITHUB_REF"] != "refs/heads/main"
            or env["GITHUB_WORKFLOW_REF"] != f"{ORG}/{CATALOG}/.github/workflows/{WORKFLOW}@refs/heads/main"):
        raise TrainError("Only the protected catalog candidate dispatcher may perform this operation")
    repo, operation = env["TARGET_REPOSITORY"], env["OPERATION"]
    definition = cfg["repositories"].get(repo)
    if not definition or operation not in ("stage", "promote"):
        raise TrainError("Invalid candidate operation or repository")
    branch = env["TARGET_BRANCH"]
    if repo == cfg["root"]:
        if env.get("ALLOWED_ENGINE_BRANCH") != branch or not branch:
            raise TrainError("Engine publication is not configured for this branch")
    elif branch != definition["branch"]:
        raise TrainError("Invalid release branch")
    request = env["REQUEST_ID"]
    if not re.fullmatch(r"[a-f0-9]{12}-" + re.escape(repo) + "-" + operation, request):
        raise TrainError("Invalid candidate request identifier")
    version, prefix = env["VERSION"], env["TAG_PREFIX"]
    if not stable(version) or prefix not in ("", "v"):
        raise TrainError("Invalid candidate version or tag format")
    versions = json.loads(env["CANDIDATE_VERSIONS"])
    owners = catalog_version_owners(cfg["repositories"])
    if (not isinstance(versions, dict) or not versions.keys() <= owners.keys()
            or not all(stable(value) for value in versions.values())
            or any(versions.get(key) != version for key in definition["catalog_keys"])):
        raise TrainError("Invalid candidate catalog pins")
    source, catalog, sha = (env[key] for key in ("SOURCE_SHA", "CATALOG_SHA", "CANDIDATE_SHA"))
    if (not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, catalog))
            or (not re.fullmatch(r"[a-f0-9]{40}", sha) if operation == "promote" else bool(sha))):
        raise TrainError("Invalid source, catalog or candidate commit")
    final = prefix + version
    return dict(repo=repo, operation=operation, branch=branch, request=request, version=version, versions=versions,
                source=source, catalog=catalog, sha=sha, final=final, tag=final + "-RC", definition=definition)


def prepare_commit(request):
    repo, definition, source = (request[key] for key in ("repo", "definition", "source"))
    pins = catalog_pin_bindings(definition)
    if not pins:
        return source
    path = local_catalog_path(definition)
    blob = api(repo_path(repo, f"contents/{path}?ref={source}"))
    if blob.get("type") != "file" or blob.get("encoding") != "base64" or blob.get("path") != path:
        raise TrainError("Invalid source version catalog")
    original = base64.b64decode(blob["content"]).decode("utf-8")
    pins_at_candidate = read_catalog(request["catalog"]) | request["versions"]
    aligned = align_catalog_pins(original, pins, pins_at_candidate)
    if original == aligned:
        return source
    parent = api(repo_path(repo, f"git/commits/{source}"))
    tree = api(repo_path(repo, "git/trees"), {"base_tree": parent["tree"]["sha"], "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": aligned},
    ]})
    return api(repo_path(repo, "git/commits"), {
        "message": f"Align staging catalog for {request['version']}",
        "tree": tree["sha"], "parents": [source],
    })["sha"]


def ref_path(repo, tag):
    return repo_path(repo, f"git/ref/tags/{encode(tag)}")


def guard_mutation(request):
    repo, source, definition = (request[key] for key in ("repo", "source", "definition"))
    if branch_sha(repo, request["branch"]) != source:
        raise TrainError("The source branch moved after candidate planning")
    latest = api(repo_path(repo, "releases/latest"), optional=True)
    if latest:
        previous = latest["tag_name"].removeprefix("v")
        previous_sha = published_source_sha(repo, definition, latest)
        compare = api(repo_path(repo, f"compare/{previous_sha}...{source}?per_page=1"))
        if compare["status"] != "ahead" or version_core(request["version"]) <= version_core(previous):
            raise TrainError("The candidate must advance the last GitHub release")
    final = request["final"]
    if (api(ref_path(repo, final), optional=True) or api(repo_path(repo, f"releases/tags/{encode(final)}"), optional=True)
            or central_has_any(definition["artifacts"], request["version"])):
        raise TrainError("The final version already exists; it cannot be overwritten")
    if native := native_version_preflight(repo, definition, source, request["version"]):
        raise TrainError(native)


def stage(request):
    guard_mutation(request)
    repo, tag, source = (request[key] for key in ("repo", "tag", "source"))
    if (not api(repo_path(repo, f"contents/.github/workflows/{REPO_WORKFLOW}?ref={source}"), optional=True)
            or api(repo_path(repo, f"releases/tags/{encode(tag)}"), optional=True)):
        raise TrainError("The candidate workflow is missing or the candidate tag has a GitHub Release")
    sha = prepare_commit(request)
    if api(ref_path(repo, tag), optional=True):
        api(repo_path(repo, f"git/refs/tags/{encode(tag)}"), {"sha": sha, "force": True}, method="PATCH")
    else:
        api(repo_path(repo, "git/refs"), {"ref": f"refs/tags/{tag}", "sha": sha})


def dispatch(request):
    repo, tag = request["repo"], request["tag"]
    if request["operation"] != "stage":
        raise TrainError("Only candidates are dispatched directly")
    api(repo_path(repo, f"actions/workflows/{REPO_WORKFLOW}/dispatches"), {"ref": tag, "inputs": {
        "request": request["request"],
    }})


def promote(request):
    guard_mutation(request)
    repo, tag, final, sha = (request[key] for key in ("repo", "tag", "final", "sha"))
    stage_id = request["request"].removesuffix("-promote") + "-stage"
    runs = api(repo_path(repo, f"actions/workflows/{REPO_WORKFLOW}/runs?event=workflow_dispatch"
                              f"&branch={encode(tag)}&head_sha={sha}&per_page=100"))["workflow_runs"]
    successful_run = next((run for run in runs if
            run["display_title"] == f"Candidate {stage_id}" and run["event"] == "workflow_dispatch"
            and run["head_sha"] == sha and run["head_branch"] == tag
            and run["status"] == "completed" and run["conclusion"] == "success"), None)
    if git_tag_sha(repo, tag) != sha or successful_run is None:
        raise TrainError("No matching successful candidate exists")
    require_candidate_staging_credentials(repo, successful_run)
    if missing_staging_artifacts(request["definition"]["artifacts"], request["version"]):
        raise TrainError("Candidate artifacts are missing from staging")
    api(repo_path(repo, "git/refs"), {"ref": f"refs/tags/{final}", "sha": sha})
    identity = request["request"].removesuffix("-promote")
    api(repo_path(repo, "releases"), {
        "tag_name": final, "name": final, "draft": False, "prerelease": False,
        "body": f"Release train {identity}; catalog {request['catalog']}.",
    })


if __name__ == "__main__":
    operation = sys.argv[1]
    request = validated(os.environ, load_manifest(MANIFEST))
    if operation == "validate":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            print(f"repository={request['repo']}", file=handle)
    elif operation == "dispatch" or operation == request["operation"]:
        {"stage": stage, "promote": promote, "dispatch": dispatch}[operation](request)
    else:
        raise TrainError("The workflow action does not match the candidate request")
