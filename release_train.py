#!/usr/bin/env python3
"""Plan or resume an NGE release train. Planning never makes API mutations."""

import argparse
import base64
import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid


ORG = "NostrGameEngine"
CATALOG = "libs.catalog"
RELAY_WORKFLOW = "dispatch-release-train.yml"
CENTRAL = "https://repo.maven.apache.org/maven2"
NGE_STAGING = "https://maven.ngengine.org/staging"
CENTRAL_ATTEMPTS = 6
DEFAULT_RELEASE_TIMEOUT = 48 * 60 * 60
VERSION = re.compile(r"[0-9][0-9A-Za-z]*(?:[.-][0-9A-Za-z]+)*\Z")
IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]+\Z")
RTC_SUBMODULE_URL = "https://github.com/paullouisageneau/libdatachannel.git"
RTC_PUBLIC_HEADER = "/repos/paullouisageneau/libdatachannel/contents/include/rtc/version.h?ref="
RELEASE_CONTROL_FILES = {
    ".github/workflows/release-train.yml",
    ".github/workflows/release-train-receipt.yml",
}


class TrainError(RuntimeError):
    pass


class GitHubRequestError(TrainError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def api(path, payload=None, *, optional=False, method="POST", token=None):
    public_header_read = payload is None and re.fullmatch(re.escape(RTC_PUBLIC_HEADER) + r"[a-f0-9]{40}", path)
    if not path.startswith("/repos/" + ORG + "/") and not public_header_read:
        raise TrainError("Only NostrGameEngine repositories are allowed")
    command = ["gh", "api", "-H", "X-GitHub-Api-Version: 2026-03-10", path]
    request = None
    if payload is not None:
        command.extend(["--method", method, "--input", "-"])
        request = json.dumps(payload)
    attempts = 3 if payload is None else 1
    for attempt in range(attempts):
        try:
            result = subprocess.run(command, input=request, capture_output=True, text=True, timeout=60, check=False,
                                    env=None if token is None else {**os.environ, "GH_TOKEN": token})
            break
        except subprocess.TimeoutExpired:
            if attempt + 1 == attempts:
                raise
            time.sleep(2 ** (attempt + 1))
    if result.returncode:
        details = result.stderr.strip()
        response = re.search(r"^gh: (?:[^\n]* \(HTTP ([0-9]{3})\)|HTTP ([0-9]{3}))\Z", details, re.MULTILINE)
        status = int(response[1] or response[2]) if response else None
        if optional and status == 404:
            return None
        raise GitHubRequestError(details or f"GitHub request failed: {path}", status)
    return json.loads(result.stdout) if result.stdout.strip() else None


def put_file(path, payload):
    if path != repo_path(CATALOG, "contents/libs.versions.toml") or payload.get("branch") != "main":
        raise TrainError("Catalog writes are restricted to libs.versions.toml on main")
    return api(path, payload, method="PUT")


def repo_path(repo, path):
    if not IDENTIFIER.fullmatch(repo):
        raise TrainError(f"Invalid repository: {repo}")
    return f"/repos/{ORG}/{repo}/{path}"


def encode(value):
    return urllib.parse.quote(value, safe="")


def load_manifest(path):
    with path.open("rb") as stream:
        cfg = tomllib.load(stream)
    if not cfg.get("repositories") or cfg.get("root") not in cfg["repositories"]:
        raise TrainError("The manifest must declare a root repository")
    for repo, item in cfg["repositories"].items():
        if not IDENTIFIER.fullmatch(repo):
            raise TrainError(f"Invalid repository: {repo}")
        if not item.get("branch") or not item.get("artifacts"):
            raise TrainError(f"{repo}: branch and artifacts are required")
        for coordinate in item["artifacts"]:
            artifact_paths(coordinate, "0.0.0")
        for version, artifacts in item.get("historical_artifacts", {}).items():
            if not VERSION.fullmatch(version) or not artifacts or not set(artifacts) <= set(item["artifacts"]):
                raise TrainError(f"{repo}: invalid historical artifact list for {version}")
    return cfg


def catalog_version_owners(repositories):
    owners = {}
    for repo, definition in repositories.items():
        for key in definition.get("catalog_keys", []):
            if key in owners:
                raise TrainError(f"Catalog key {key} has more than one release owner")
            owners[key] = repo
    return owners


def repository_dependencies(repo, definition, owners):
    dependencies = set(definition.get("depends_on", []))
    for key in catalog_pin_bindings(definition).values():
        if key not in owners:
            raise TrainError(f"{repo}: catalog pin {key} has no release owner")
        dependencies.add(owners[key])
    return dependencies


def order_repositories(repositories, root):
    ordered, active, done = [], set(), set()
    owners = catalog_version_owners(repositories)

    def visit(repo):
        if repo in active:
            raise TrainError(f"Dependency cycle includes {repo}")
        if repo in done:
            return
        if repo not in repositories:
            raise TrainError(f"Missing dependency repository {repo}")
        active.add(repo)
        dependencies = repository_dependencies(repo, repositories[repo], owners)
        if repo == root:
            dependencies.update(repositories[root].get("additional_repositories", []))
        for dependency in sorted(dependencies):
            visit(dependency)
        active.remove(repo)
        done.add(repo)
        ordered.append(repo)

    visit(root)
    return ordered


def maven_artifact_paths(coordinate, version):
    parts = coordinate.split(":")
    if len(parts) not in (2, 3, 4) or any(not IDENTIFIER.fullmatch(x) or x in (".", "..") for x in parts):
        raise TrainError(f"Invalid Maven coordinate: {coordinate}")
    group, artifact = parts[:2]
    extension = parts[2] if len(parts) >= 3 else "jar"
    classifier = f"-{parts[3]}" if len(parts) == 4 else ""
    stem = f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}"
    return f"{stem}.pom", f"{stem}{classifier}.{extension}"


def artifact_paths(coordinate, version):
    return set(maven_artifact_paths(coordinate, version))


def central_has(coordinates, version):
    paths = {path for coordinate in coordinates for path in artifact_paths(coordinate, version)}
    for path in sorted(paths):
        request = urllib.request.Request(f"{CENTRAL}/{path}", method="HEAD")
        for attempt in range(CENTRAL_ATTEMPTS):
            try:
                with urllib.request.urlopen(request, timeout=20) as result:
                    if not 200 <= result.status < 300:
                        return False
                break
            except urllib.error.HTTPError as error:
                error.close()
                if error.code == 404:
                    return False
                if error.code not in (429, 502, 503, 504) or attempt + 1 == CENTRAL_ATTEMPTS:
                    raise TrainError(f"Maven Central HTTP {error.code} while verifying {path}") from error
                retry_after = (error.headers or {}).get("Retry-After", "")
                delay = 2 ** (attempt + 1)
                if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) < 6:
                    delay = max(delay, int(retry_after))
                if delay > 60:
                    raise TrainError(f"Maven Central requested a retry after {delay} seconds while verifying "
                                     f"{path}; try again later") from error
                time.sleep(delay)
    return True


def central_has_any(coordinates, version):
    poms = dict.fromkeys(":".join(coordinate.split(":", 2)[:2]) + ":pom" for coordinate in coordinates)
    return any(central_has([pom], version) for pom in poms)


def missing_staging_artifacts(coordinates, version):
    if not VERSION.fullmatch(version) or re.search(r"(?i)-(?:snapshot|rc)(?:[.-]|$)", version):
        raise TrainError("Staging uses the final Maven version, without an RC or snapshot suffix")
    missing = []
    for path in sorted({path for coordinate in coordinates for path in artifact_paths(coordinate, version)}):
        url = f"{NGE_STAGING}/{path}"
        try:
            request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "NGE-Release-Train/1.0"})
            with urllib.request.urlopen(request, timeout=15) as result:
                if result.geturl() != url or not 200 <= result.status < 300:
                    raise TrainError(f"Unexpected Maven staging response while checking {path}")
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 404:
                missing.append(path)
            else:
                raise TrainError(f"Maven staging HTTP {error.code} while checking {path}") from error
    return missing


def baseline_artifacts(definition, published_version):
    return definition.get("historical_artifacts", {}).get(published_version, definition["artifacts"])


def branch_sha(repo, branch):
    return api(repo_path(repo, f"commits/{encode(branch)}"))["sha"]


def git_tag_sha(repo, tag):
    tag_ref = api(repo_path(repo, f"git/ref/tags/{encode(tag)}"))
    target = tag_ref["object"]
    while target["type"] == "tag":
        target = api(repo_path(repo, f"git/tags/{target['sha']}"))["object"]
    if target["type"] != "commit":
        raise TrainError(f"{repo}: {tag} does not identify a commit")
    return target["sha"]


def published_source_sha(repo, definition, release):
    """Use the source parent of a train release's isolated catalog-only commit."""
    tag = release["tag_name"]
    sha = git_tag_sha(repo, tag)
    if not catalog_pin_bindings(definition) or not re.fullmatch(
            rf"Release train [a-f0-9]{{12}}-{re.escape(repo)}; catalog [a-f0-9]{{40}}\.",
            (release.get("body") or "").strip()):
        return sha
    version = tag.removeprefix("v")
    commit = api(repo_path(repo, f"git/commits/{sha}"))
    parents = commit.get("parents", [])
    if commit.get("message") != f"Align staging catalog for {version}" or len(parents) != 1:
        return sha
    parent = parents[0]["sha"]
    comparison = api(repo_path(repo, f"compare/{parent}...{sha}?per_page=1"))
    if (comparison.get("status") != "ahead" or comparison.get("ahead_by") != 1
            or [entry["filename"] for entry in comparison.get("files", [])] != [local_catalog_path(definition)]):
        raise TrainError(f"{repo}: the previous candidate commit is not a catalog-only change")
    return parent


def require_candidate_staging_credentials(repo, run):
    """A skipped publisher is not proof of staging, even if old artifacts exist."""
    jobs = api(repo_path(repo, f"actions/runs/{run['id']}/attempts/{run.get('run_attempt', 1)}/jobs?per_page=100"))
    if not any(
        job.get("name") == "NGE staging credentials" and job.get("conclusion") == "success"
        and any(step.get("name") == "Staging credentials configured" and step.get("conclusion") == "success"
                for step in (job.get("steps") or []))
        for job in jobs["jobs"]
    ):
        raise TrainError(f"{repo}: release candidate was skipped or did not verify staging credentials; promotion is blocked")


def publisher_runs(repo, workflow, tag, sha):
    runs = api(repo_path(repo, f"actions/workflows/{encode(workflow)}/runs"
                              f"?event=release&head_sha={sha}&per_page=100"))["workflow_runs"]
    # Different versions can point to the same commit, but each must publish its own artifacts.
    return [run for run in runs if run.get("event") == "release"
            and run.get("head_branch") == tag and run.get("head_sha") == sha]


def read_catalog(ref):
    data = api(repo_path(CATALOG, f"contents/libs.versions.toml?ref={encode(ref)}"))
    return tomllib.loads(base64.b64decode(data["content"]).decode("utf-8"))["versions"]


def native_header_version(header):
    native_version = re.search(r'^\s*#define\s+RTC_VERSION\s+"(\d+\.\d+\.\d+)"', header, re.MULTILINE)
    return native_version[1] if native_version else None


def native_version_blocker(header, version):
    base = native_header_version(header)
    if not base:
        return "Unable to read the bundled libdatachannel version"
    if not re.fullmatch(re.escape(base) + r"(?:\.\d+|\.nge\d+)?", version):
        return f"Release must match bundled libdatachannel {base}; supply a repository-specific --version"
    return None


def read_native_version_header(repo, definition, sha):
    if repo != "libdatachannel-java" or definition["native_version_header"] != "jni/libdatachannel/include/rtc/version.h":
        raise TrainError("No read-only preflight for the configured native version header")
    submodule = api(repo_path(repo, f"contents/jni/libdatachannel?ref={encode(sha)}"), optional=True)
    if (not submodule or submodule.get("submodule_git_url") != RTC_SUBMODULE_URL or
            not re.fullmatch(r"[a-f0-9]{40}", submodule.get("sha", ""))):
        raise TrainError("Unable to resolve the trusted libdatachannel submodule")
    header = api(RTC_PUBLIC_HEADER + submodule["sha"], optional=True)
    if not header or header.get("encoding") != "base64":
        raise TrainError("Unable to read the pinned libdatachannel version header")
    return base64.b64decode(header["content"]).decode("utf-8")


def native_version_preflight(repo, definition, sha, version):
    if not definition.get("native_version_header"):
        return None
    try:
        return native_version_blocker(read_native_version_header(repo, definition, sha), version)
    except TrainError as error:
        return str(error)


def next_native_version(base, previous):
    existing = re.fullmatch(re.escape(base) + r"\.(nge)?(\d+)", previous)
    if existing:
        return f"{base}.{existing[1] or ''}{int(existing[2]) + 1}"
    return base + (".nge1" if ".nge" in previous else ".1")


def version_core(value):
    # ANGLE uses calendar versions, while forked libraries use a local NGE revision.
    calendar = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value)
    if calendar:
        return tuple(int(field) for field in calendar.groups()), 0
    match = re.match(r"[0-9]+(?:\.[0-9]+)*", value)
    if not match:
        raise TrainError(f"Cannot compare version {value}")
    fields = [int(x) for x in match.group().split(".")]
    while len(fields) > 1 and fields[-1] == 0:
        fields.pop()
    revision = re.fullmatch(r"[.-]nge(\d+)", value[match.end():], re.IGNORECASE)
    return tuple(fields), int(revision[1]) if revision else 0


def update_versions(text, keys, version):
    if not keys or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", key) or key.lower().endswith("snapshot") for key in keys):
        raise TrainError("Only declared stable version keys are writable")
    if not isinstance(version, str) or not VERSION.fullmatch(version) or "SNAPSHOT" in version.upper():
        raise TrainError("Expected a stable version pin")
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


def catalog_pin_bindings(definition):
    pins = {key: key for key in definition.get("pin_keys", [])}
    pins.update(definition.get("pin_aliases", {}))
    return pins


def local_catalog_path(definition):
    path = definition.get("catalog_path", "gradle/libs.versions.toml")
    if path not in ("gradle/libs.versions.toml", "libs.versions.toml"):
        raise TrainError("Unsafe local catalog path")
    return path


def align_catalog_pins(text, pins, catalog):
    previous = tomllib.loads(text).get("versions")
    if not isinstance(previous, dict):
        raise TrainError("Catalog is missing its versions table")
    for pin, owner_key in pins.items():
        if pin not in previous or owner_key not in catalog:
            raise TrainError(f"Cannot align undeclared catalog pin {pin}")
        text = update_versions(text, [pin], catalog[owner_key])
    return text


def read_repository_catalog(repo, definition, sha):
    path = local_catalog_path(definition)
    file = api(repo_path(repo, f"contents/{path}?ref={encode(sha)}"), optional=True)
    if not isinstance(file, dict) or file.get("type") != "file" or file.get("encoding") != "base64":
        raise TrainError(f"Cannot read {path} at the planned commit")
    return base64.b64decode(file["content"]).decode("utf-8")


def catalog_coverage_issues(text, root, repositories, ordered):
    """Find owned artifacts in the source catalog that the allowed release graph cannot verify."""
    source = tomllib.loads(text)
    owners = catalog_version_owners(repositories)
    bindings = catalog_pin_bindings(repositories[root])
    artifacts = {repo: {tuple(coordinate.split(":")[:2]) for coordinate in item["artifacts"]}
                 for repo, item in repositories.items()}
    issues = []
    for section in ("libraries", "plugins"):
        entries = source.get(section, {})
        if not isinstance(entries, dict):
            raise TrainError(f"Expected a catalog table for {section}")
        for alias, item in sorted(entries.items()):
            if not isinstance(item, (dict, str)):
                raise TrainError(f"{section}.{alias}: invalid catalog alias")
            if section == "plugins":
                group = item.partition(":")[0] if isinstance(item, str) else item["id"]
                name = group + ".gradle.plugin"
            else:
                if isinstance(item, str):
                    coordinate = item
                else:
                    coordinate = item.get("module") or f"{item.get('group', '')}:{item.get('name', '')}"
                group, _, name = coordinate.partition(":")
                name = name.split(":", 1)[0]
            if group != "org.ngengine" and not group.startswith("org.ngengine."):
                continue
            requested = item.get("version") if isinstance(item, dict) else None
            key = requested.get("ref") if isinstance(requested, dict) else None
            key = key.removesuffix("Snapshot") if isinstance(key, str) else None
            owner = owners.get(bindings.get(key, key))
            if owner is None:
                issues.append(f"{section}.{alias}: {group}:{name} has no audited version owner")
            elif owner not in ordered:
                issues.append(f"{section}.{alias}: {owner} is outside the release graph")
            elif (group, name) not in artifacts[owner]:
                issues.append(f"{section}.{alias}: {group}:{name} is missing from {owner}'s publication checks")
    return issues


def preview_catalog_pins(repo, definition, sha, catalog, source=None):
    pins = catalog_pin_bindings(definition)
    if not pins:
        return
    try:
        source = read_repository_catalog(repo, definition, sha) if source is None else source
        align_catalog_pins(source, pins, catalog)
    except (ValueError, KeyError) as error:
        raise TrainError(f"Invalid local catalog {path}: {error}") from error


def workflow_blocker(repo, definition, source_sha):
    dispatch = definition.get("workflow", "release-train.yml")
    publisher = definition["publisher_workflow"]
    for role, name in (("Release", dispatch), ("Publisher", publisher),
                       ("Catalog receipt", "release-train-receipt.yml"),
                       ("Catalog validation", definition.get("validation_workflow"))):
        if not name or (role == "Catalog validation" and name in (dispatch, publisher)):
            continue
        workflow = api(repo_path(repo, f"actions/workflows/{encode(name)}"), optional=True)
        if workflow is None:
            return f"{role} workflow is not installed ({name})"
        if workflow.get("state") != "active":
            return f"{role} workflow is not active ({name}: {workflow.get('state', 'unknown')})"
        if role != "Catalog receipt" and not api(
                repo_path(repo, f"contents/.github/workflows/{encode(name)}?ref={source_sha}"), optional=True):
            return f"{role} workflow is absent on the configured release branch ({name})"
    return None


def next_release_version(previous, files):
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", previous):
        following_day = datetime.date.fromisoformat(previous) + datetime.timedelta(days=1)
        today = datetime.datetime.now(datetime.timezone.utc).date()
        return max(following_day, today).isoformat()
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?(.*)", previous)
    if not match:
        raise TrainError(f"Cannot increment {previous}; supply a version override")
    major, minor, patch = (int(match[i] or 0) for i in range(1, 4))
    suffix = match[4]
    # Compatibility signals win; use a patch by default when the scope is uncertain.
    substantial = len(files) >= 25 or any(
        file.get("status") == "removed" and file["filename"].endswith((".java", ".kt"))
        and "/src/main/" in "/" + file["filename"] for file in files
    )
    if substantial or patch == 0 and match[3] is None:
        return f"{major}.{minor + 1}" + (".0" if match[3] is not None else "") + suffix
    return f"{major}.{minor}.{patch + 1}{suffix}"


def build_plan(cfg, batch, overrides, *, inspect=None, engine_branch=None, candidate=False, exclude_root=False):
    repositories = cfg["repositories"]
    unknown = overrides.keys() - repositories.keys()
    if unknown:
        raise TrainError(f"Unknown version override: {', '.join(sorted(unknown))}")
    rows = []
    root = cfg["root"]
    ordered = order_repositories(repositories, root)
    unavailable = set()
    for repo in ordered:
        if inspect:
            inspect(repo)
        item = repositories[repo]
        branch = engine_branch if repo == root and engine_branch is not None else item["branch"]
        row = dict(repo=repo, branch=branch, head=branch_sha(repo, branch), previous="–", proposed="–", tag_prefix="",
                   decision="blocked", reason="", workflow=item.get("workflow", "release-train.yml"),
                   artifacts=item["artifacts"], catalog_keys=item.get("catalog_keys", []),
                   publisher_workflow=item.get("publisher_workflow"))
        rows.append(row)
        if repo == root and exclude_root:
            row.update(decision="skip", reason="Engine publication is not enabled on this train", catalog_keys=[])
            continue
        release = api(repo_path(repo, "releases/latest"), optional=True)
        if release is None and candidate:
            row.update(proposed=overrides.get(repo, batch or item.get("seed_version", "0.1.0")),
                       reason="First GitHub release")
            if not item.get("catalog_keys") or not item.get("publisher_workflow"):
                row["reason"] = "No validated publication adapter for this repository"
                continue
            if central_has_any(item["artifacts"], row["proposed"]):
                row["reason"] = "Target version already exists in Maven Central; choose a different seed"
                continue
            row.update(decision="release")
            continue
        if release is None and not item.get("baseline_tag"):
            # Standalone projects bootstrap via the candidate flow. A direct train can
            # proceed without them, but a consumer must never use an unpublished dependency.
            if (repo in repositories[root].get("additional_repositories", [])
                    and item.get("seed_version") and repo not in overrides):
                row.update(decision="skip", reason="First release requires a candidate")
                unavailable.add(repo)
                continue
            row["reason"] = "No published release or audited baseline tag"
            continue
        tag = release["tag_name"] if release else item["baseline_tag"]
        row["tag_prefix"] = "v" if tag.startswith("v") else ""
        previous = tag.removeprefix("v")
        row["previous"] = previous
        if not VERSION.fullmatch(previous) or not central_has(baseline_artifacts(item, previous), previous):
            row["reason"] = f"Last tag {tag} does not have all required Central artifacts"
            continue
        baseline = published_source_sha(repo, item, release) if candidate and release else git_tag_sha(repo, tag)
        row["baseline"] = baseline
        if baseline == row["head"]:
            row.update(proposed=previous, decision="skip", reason="No new commits since the published tag")
            continue
        comparison = api(repo_path(repo, f"compare/{baseline}...{row['head']}?per_page=1"))
        row["ahead"] = comparison["ahead_by"]
        if comparison["status"] != "ahead":
            row["reason"] = "The release branch does not descend from the published tag"
            continue
        files = comparison.get("files", [])
        if 0 < len(files) < 300 and all(file["filename"] in RELEASE_CONTROL_FILES for file in files):
            row.update(proposed=previous, decision="skip", reason="Only release-train workflows changed")
            continue
        try:
            proposed = overrides.get(repo) or batch or next_release_version(previous, files)
            if candidate and repo not in overrides and not batch and item.get("native_version_header"):
                base = native_header_version(read_native_version_header(repo, item, row["head"]))
                if base:
                    proposed = next_native_version(base, previous)
        except (TrainError, ValueError):
            row["reason"] = f"Cannot increment {previous}; supply a version override"
            continue
        row["proposed"] = proposed
        if version_core(proposed) <= version_core(previous):
            row["reason"] = "Version must increase; supply a repository-specific --version"
            continue
        blocker = native_version_preflight(repo, item, row["head"], proposed)
        if blocker:
            row["reason"] = blocker
            continue
        if not item.get("catalog_keys"):
            row["reason"] = "No stable catalog key is configured"
            continue
        if not item.get("publisher_workflow"):
            row["reason"] = "No validated publication adapter for this repository"
            continue
        target = row["tag_prefix"] + proposed if candidate else proposed
        if api(repo_path(repo, f"git/ref/tags/{encode(target)}"), optional=True) or central_has_any(item["artifacts"], proposed):
            row["reason"] = "Target version already exists"
            continue
        blocker = None if candidate else workflow_blocker(repo, item, row["head"])
        if blocker:
            row["reason"] = blocker
            continue
        row.update(decision="release", reason=f"{row['ahead']} new commit(s)")
    catalog = branch_sha(CATALOG, "main")
    catalog_versions = read_catalog(catalog)
    projected = dict(catalog_versions)
    owners = catalog_version_owners(repositories)
    blockers = []
    root_source = None
    if not exclude_root and repositories[root].get("audit_catalog"):
        try:
            root_source = read_repository_catalog(root, repositories[root], rows[-1]["head"])
            blockers.extend(f"{root}: {issue}" for issue in
                            catalog_coverage_issues(root_source, root, repositories, set(ordered)))
        except (TrainError, ValueError, KeyError) as error:
            blockers.append(f"{root}: unable to verify catalog coverage: {error}")
    for row in rows:
        repo = row["repo"]
        if row["decision"] == "skip":
            if repo in unavailable:
                # A stable catalog pin means this is no longer an unpublished project.
                snapshot = repositories[repo]["seed_version"] + "-SNAPSHOT"
                if any(catalog_versions.get(key) != snapshot for key in row["catalog_keys"]):
                    blockers.append(f"{repo}: missing release baseline for the current catalog pin")
                continue
            missing = [key for key in row["catalog_keys"] if catalog_versions.get(key) != row["previous"]]
            if missing:
                blockers.append(f"{repo}: reconcile {', '.join(missing)} with the published {row['previous']}")
                row["reason"] += f"; catalog out of date ({', '.join(missing)})"
                unavailable.add(repo)
        elif row["decision"] == "blocked":
            unavailable.add(repo)
        elif row["decision"] == "release":
            definition = repositories[repo]
            unresolved = sorted(repository_dependencies(repo, definition, owners) & unavailable)
            if unresolved:
                row.update(decision="waiting", reason=f"Waiting for {', '.join(unresolved)}")
                unavailable.add(repo)
                continue
            try:
                preview_catalog_pins(repo, definition, row["head"], projected, root_source if repo == root else None)
            except TrainError as error:
                row.update(decision="blocked", reason=f"Catalog alignment would fail: {error}")
                unavailable.add(repo)
                continue
            projected.update({key: row["proposed"] for key in row["catalog_keys"]})
    return dict(batch=batch, catalog=catalog, repositories=rows, blockers=blockers)


def plan_is_blocked(plan):
    return bool(plan.get("blockers")) or any(row["decision"] in ("blocked", "waiting") for row in plan["repositories"])


def show_plan(plan):
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")
    print("| # | Repository | Branch | Published | Target | Plan | Reason |")
    print("|---|---|---|---|---|---|---|")
    for i, row in enumerate(plan["repositories"], 1):
        print("| " + " | ".join(cell(x) for x in (i, row["repo"], row["branch"], row["previous"],
                                                 row["proposed"], row["decision"], row["reason"])) + " |")
    if plan.get("blockers"):
        print("\nCatalog prerequisites:")
        for blocker in plan["blockers"]:
            print(f"- {blocker}")


@contextlib.contextmanager
def locked_state(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    if lock_path == path:
        lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise TrainError(f"Another release train holds {lock_path}") from error
        yield


def save_state(path, state):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=f".{path.name}.", suffix=".tmp",
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # A durable dispatch intent needs the directory entry as well as file contents.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def find_relay_run(identity):
    data = api(repo_path(CATALOG, f"actions/workflows/{RELAY_WORKFLOW}/runs"
                                 "?event=workflow_dispatch&branch=main&per_page=100"))
    for run in data["workflow_runs"]:
        if run["display_title"] == f"Dispatch {identity}":
            return run["id"]
    return None


def wait_for(check, deadline, description, *, interval=20):
    while (remaining := deadline - time.monotonic()) > 0:
        result = check()
        if result:
            return result
        time.sleep(min(interval, remaining))
    raise TrainError(f"Timed out waiting for {description}; resume using the same state file")


def execute(path, state, timeout, *, progress=None):
    def report(repo, phase, run_id=None):
        if progress:
            progress(repo, phase, run_id)

    plan = state["plan"]
    if plan_is_blocked(plan):
        raise TrainError("The plan contains blockers; nothing was dispatched")
    for row in plan["repositories"]:
        repo = row["repo"]
        if row["decision"] == "skip":
            continue
        record = state["progress"].get(repo)
        if record and record.get("finished"):
            continue
        deadline = time.monotonic() + timeout
        identity = f"{state['id']}-{repo}"
        if record is None:
            report(repo, "preparing")
            if branch_sha(repo, row["branch"]) != row["head"]:
                raise TrainError(f"{repo}: release branch moved since planning")
            record = {"identity": identity, "catalog_sha": state["catalog"]}
            state["progress"][repo] = record
            # Persist dispatch intent before the API call. Never automatically repeat an ambiguous dispatch.
            save_state(path, state)
            # The server token is catalog-only. The protected workflow owns the separate publishing credential.
            try:
                result = api(repo_path(CATALOG, f"actions/workflows/{RELAY_WORKFLOW}/dispatches"), {
                    "ref": "main", "inputs": {
                        "repository": repo,
                        "train_id": identity, "version": row["proposed"], "source_sha": row["head"],
                        "catalog_sha": record["catalog_sha"],
                    },
                })
            except GitHubRequestError as error:
                if error.status in (401, 403, 404, 422):
                    # The dispatch endpoint rejected this request before accepting a workflow run.
                    # Reset only this intent, and require a new operator invocation after correction.
                    del state["progress"][repo]
                    save_state(path, state)
                    raise TrainError(f"{repo}: dispatch rejected ({error}); correct the cause and resume") from error
                raise
            if result and result.get("workflow_run_id"):
                record["relay_run"] = result["workflow_run_id"]
                save_state(path, state)
        if not record.get("relay_run"):
            record["relay_run"] = wait_for(lambda: find_relay_run(identity), deadline,
                                           f"{repo} catalog workflow {identity}")
            save_state(path, state)
        print(f"{repo}: waiting for catalog workflow {record['relay_run']}", flush=True)
        report(repo, "checking", record["relay_run"])

        def successful_relay():
            run = api(repo_path(CATALOG, f"actions/runs/{record['relay_run']}"))
            if run["display_title"] != f"Dispatch {identity}" or run["event"] != "workflow_dispatch":
                raise TrainError(f"{repo}: unexpected catalog run returned by GitHub")
            if run["status"] != "completed":
                return False
            if run["conclusion"] != "success":
                raise TrainError(f"{repo}: {run['conclusion']} ({run['html_url']}); downstream releases not started")
            return True

        wait_for(successful_relay, deadline, f"{repo} catalog validation and publisher dispatch")
        report(repo, "publishing")

        def publisher_and_central_ready():
            tag = row["proposed"]
            release = api(repo_path(repo, f"releases/tags/{encode(tag)}"), optional=True)
            if not release or release["draft"] or release["prerelease"]:
                return False
            if (release.get("body") or "").strip() != f"Release train {identity}; catalog {record['catalog_sha']}.":
                raise TrainError(f"{repo}: {tag} belongs to a different publication")
            sha = git_tag_sha(repo, tag)
            runs = publisher_runs(repo, row["publisher_workflow"], tag, sha)
            successful = next((run for run in runs
                               if run["status"] == "completed" and run["conclusion"] == "success"), None)
            if successful is not None:
                record["published_sha"] = sha
                report(repo, "central", successful.get("id"))
                return central_has(row["artifacts"], tag)
            if runs and all(run["status"] == "completed" for run in runs):
                raise TrainError(f"{repo}: publication workflow did not succeed")
            if runs:
                report(repo, "publishing", runs[0].get("id"))
            return False

        wait_for(publisher_and_central_ready, deadline, f"{repo} publisher and Maven Central artifacts", interval=120)
        report(repo, "catalog")

        def verified_catalog():
            sha = branch_sha(CATALOG, "main")
            versions = read_catalog(sha)
            if all(versions.get(key) == row["proposed"] for key in row["catalog_keys"]):
                return sha
            return None

        # A completion callback can arrive before Maven Central replication. After independently confirming
        # availability, the scheduler may ask the catalog-only recorder to reconcile the same stable version.
        def verify_or_reconcile_catalog():
            verified = verified_catalog()
            now = time.time()
            if not verified and now - record.get("record_requested_at", 0) >= 120:
                # Recording the same validated release is safe to retry; publication is not.
                api(repo_path(CATALOG, "actions/workflows/record-release-train.yml/dispatches"), {
                    "ref": "main", "inputs": {
                        "repository": repo, "train_id": identity, "version": row["proposed"],
                        "source_sha": record["published_sha"], "catalog_sha": record["catalog_sha"],
                    },
                })
                record["record_requested_at"] = now
                save_state(path, state)
            return verified

        state["catalog"] = wait_for(verify_or_reconcile_catalog, deadline, f"{repo} catalog update", interval=60)
        record["finished"] = True
        save_state(path, state)
        report(repo, "done")
        print(f"{repo}: {row['proposed']} verified in Maven Central and catalog", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", help="Target version for repositories with pending commits")
    parser.add_argument("--version", action="append", default=[], metavar="REPO=VERSION")
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("release-train.toml"))
    parser.add_argument("--execute", action="store_true", help="Publish: without this flag only read-only planning runs")
    parser.add_argument("--dry-run", action="store_true", help="Explicitly request read-only planning")
    parser.add_argument("--check-staging", action="store_true",
                        help="Read-only check of the planned release artifacts on NGE staging")
    parser.add_argument("--state", type=Path, default=Path("release-train-state.json"))
    parser.add_argument("--timeout", type=int, default=DEFAULT_RELEASE_TIMEOUT,
                        help="Maximum wait per repo in seconds (default: 48 hours)")
    args = parser.parse_args()
    if args.execute and (args.dry_run or args.check_staging):
        parser.error("--execute cannot be combined with a read-only mode")
    if not VERSION.fullmatch(args.batch) or args.batch.upper().endswith("-SNAPSHOT") or args.timeout < 1:
        parser.error("Use a stable version and a positive timeout")
    overrides = {}
    for override in args.version:
        repo, sep, version = override.partition("=")
        if not sep or not VERSION.fullmatch(version) or version.upper().endswith("-SNAPSHOT") or repo in overrides:
            parser.error("--version requires a unique REPO=stable-version")
        overrides[repo] = version
    if not args.execute:
        plan = build_plan(load_manifest(args.manifest), args.batch, overrides)
        show_plan(plan)
        if args.check_staging:
            if plan_is_blocked(plan):
                raise TrainError("The plan contains blockers; staging was not checked")
            missing = False
            for row in plan["repositories"]:
                if row["decision"] != "release":
                    continue
                paths = missing_staging_artifacts(row["artifacts"], row["proposed"])
                print(f"{row['repo']} {row['proposed']}: {len(paths)} missing staged artifact(s)" if paths else
                      f"{row['repo']} {row['proposed']}: all expected artifacts are on NGE staging")
                for path in paths:
                    print(f"  {NGE_STAGING}/{path}")
                missing |= bool(paths)
            if missing:
                raise TrainError("The staging inventory is incomplete")
        return
    if not os.environ.get("GH_TOKEN"):
        parser.error("Set GH_TOKEN to the dedicated catalog Actions credential before using --execute")
    with locked_state(args.state):
        if args.state.exists():
            state = json.loads(args.state.read_text())
            if state["plan"]["batch"] != args.batch or state["overrides"] != overrides:
                raise TrainError("This state file belongs to a different batch or version mapping")
        else:
            plan = build_plan(load_manifest(args.manifest), args.batch, overrides)
            if plan_is_blocked(plan):
                show_plan(plan)
                raise TrainError("The plan contains blockers; nothing was dispatched")
            state = {"id": uuid.uuid4().hex[:12], "plan": plan, "catalog": plan["catalog"],
                     "overrides": overrides, "progress": {},
                     "created": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            save_state(args.state, state)
        show_plan(state["plan"])
        execute(args.state, state, args.timeout)


if __name__ == "__main__":
    try:
        main()
    except (TrainError, urllib.error.URLError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Release train: {error}")
