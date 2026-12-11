"""Candidate execution on the persistent scheduler, without Git write credentials."""

import json
import re
import time

from release_train import (
    CATALOG, TrainError, api, branch_sha, central_has, encode, git_tag_sha, missing_staging_artifacts,
    publisher_runs, read_catalog, repo_path, require_candidate_staging_credentials, save_state, wait_for,
)


RELAY = "dispatch-release-candidate.yml"
REPO_WORKFLOW = "release-candidate.yml"


def require_adapters(plan):
    missing = []
    for row in plan["repositories"]:
        if row["decision"] != "release":
            continue
        workflow = api(repo_path(row["repo"], f"actions/workflows/{REPO_WORKFLOW}"), optional=True)
        if (not workflow or workflow.get("state") != "active"
                or not api(repo_path(row["repo"], f"contents/.github/workflows/{REPO_WORKFLOW}?ref={row['head']}"),
                           optional=True)):
            missing.append(f"{row['repo']} ({row['branch']})")
    if missing:
        raise TrainError("Release candidate workflows are missing: " + ", ".join(missing))


def find_run(repo, workflow, identity, ref):
    encoded_workflow = encode(workflow)
    data = api(repo_path(repo, f"actions/workflows/{encoded_workflow}/runs"
                              f"?event=workflow_dispatch&branch={encode(ref)}&per_page=100"))
    return next((run for run in data["workflow_runs"]
                 if run.get("display_title") == identity and run.get("event") == "workflow_dispatch"
                 and run.get("head_branch") == ref), None)


def wait_run(repo, workflow, identity, ref, deadline, callback=None):
    def completed():
        run = find_run(repo, workflow, identity, ref)
        if not run:
            return None
        if callback:
            callback(run["id"])
        if run["status"] != "completed":
            return None
        if run["conclusion"] != "success":
            raise TrainError(f"{repo}: workflow {identity} did not succeed")
        return run

    return wait_for(completed, deadline, f"{repo} workflow {identity}")


def execute_candidate(config, path, state, timeout, *, promote=False, progress):
    plan = state["plan"]
    phase = "promote" if promote else "stage"
    if not promote:
        require_adapters(plan)
    for row in plan["repositories"]:
        if row["decision"] != "release":
            continue
        repo = row["repo"]
        record = state["steps"].setdefault(repo, {})
        if record.get(phase + "_complete"):
            continue
        version = row["proposed"]
        stable_tag = row["tag_prefix"] + version
        candidate_tag = stable_tag + "-RC"
        request = f"{state['id']}-{repo}-{phase}"
        deadline = time.monotonic() + timeout
        if branch_sha(repo, row["branch"]) != row["head"]:
            raise TrainError(f"{repo}: branch changed after planning")
        if promote:
            if not record.get("stage_complete") or git_tag_sha(repo, candidate_tag) != record.get("candidate_sha"):
                raise TrainError(f"{repo}: tested candidate tag has changed")
            if missing_staging_artifacts(row["artifacts"], version):
                raise TrainError(f"{repo}: tested artifacts are no longer available")
        if not record.get(phase + "_sent"):
            record[phase + "_sent"] = True
            save_state(path, state)
            # A network failure has an uncertain dispatch outcome; do not silently repeat a mutation.
            api(repo_path(CATALOG, f"actions/workflows/{RELAY}/dispatches"), {"ref": "main", "inputs": {
                "request": request, "operation": phase, "repository": repo, "branch": row["branch"],
                "source_sha": row["head"], "catalog_sha": plan["catalog"],
                "version": version, "tag_prefix": row["tag_prefix"],
                "versions": json.dumps(state["versions"], separators=(",", ":"), sort_keys=True),
                "candidate_sha": record.get("candidate_sha", ""),
            }})
        progress(repo, "preparing" if not promote else "publishing")
        wait_run(CATALOG, RELAY, f"Candidate {request}", "main", deadline,
                 lambda run_id: progress(repo, "checking", run_id))
        if not promote:
            run = wait_run(repo, REPO_WORKFLOW, f"Candidate {request}", candidate_tag, deadline,
                           lambda run_id: progress(repo, "staging", run_id))
            require_candidate_staging_credentials(repo, run)
            sha = git_tag_sha(repo, candidate_tag)
            if run["head_sha"] != sha or not re.fullmatch(r"[a-f0-9]{40}", sha):
                raise TrainError(f"{repo}: candidate workflow did not run at the candidate tag")
            wait_for(lambda: not missing_staging_artifacts(row["artifacts"], version), deadline,
                     f"{repo} staging artifacts")
            record["candidate_sha"] = sha
        else:
            sha = record["candidate_sha"]
            if git_tag_sha(repo, stable_tag) != sha:
                raise TrainError(f"{repo}: final tag does not match the tested candidate")

            def available():
                runs = publisher_runs(repo, row["publisher_workflow"], stable_tag, sha)
                if runs and all(run["status"] == "completed" for run in runs) and not any(
                        run["conclusion"] == "success" for run in runs):
                    raise TrainError(f"{repo}: final publisher failed")
                if not any(run["conclusion"] == "success" for run in runs):
                    return False
                progress(repo, "central")
                return central_has(row["artifacts"], version)

            wait_for(available, deadline, f"{repo} Maven Central publication", interval=120)
            progress(repo, "catalog")
            keys = config["repositories"][repo]["catalog_keys"]
            last_request = 0

            def catalog_updated():
                nonlocal last_request
                versions = read_catalog("main")
                if all(versions.get(key) == version for key in keys):
                    return True
                if time.monotonic() - last_request >= 120 or not last_request:
                    api(repo_path(CATALOG, "actions/workflows/record-release-train.yml/dispatches"), {
                        "ref": "main", "inputs": {"repository": repo, "train_id": request.removesuffix("-promote"),
                                                 "version": version, "source_sha": sha, "catalog_sha": plan["catalog"]},
                    })
                    last_request = time.monotonic()
                return False

            wait_for(catalog_updated, deadline, f"{repo} catalog update", interval=60)
        record[phase + "_complete"] = True
        save_state(path, state)
        progress(repo, "done" if promote else "staged")
