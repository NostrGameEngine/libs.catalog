"""Own the release credential and durable train state outside the web container."""

import datetime
import json
import logging
import os
from pathlib import Path
import socketserver
import threading
import uuid

from release_train import (DEFAULT_RELEASE_TIMEOUT, TrainError, api, build_plan, locked_state, maven_artifact_paths,
                           order_repositories, plan_is_blocked, repo_path, save_state, show_plan)

from .candidates import execute_candidate
from .common import (PUBLIC_STATUS, SOCKET_PATH, manager_ids, manifest, read_message, secret,
                     send_message, stable_version, validate_request)


LOG = logging.getLogger(__name__)
ACTIVE = {"queued", "running"}
REVIEW = {"awaiting-stage", "awaiting-promotion"}


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class Scheduler:
    def __init__(self, state_dir, public_path, allowed, allow_release, config=None, allow_engine=False):
        self.config = manifest() if config is None else config
        self.allowed = allowed
        self.allow_release = allow_release
        self.allow_engine = allow_engine
        self.state_dir = state_dir
        self.record = state_dir / "dashboard.json"
        self.public_path = public_path
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.data = json.loads(self.record.read_text()) if self.record.exists() else {"job": None, "last_release": None}
        self.persist()
        if self.job and self.job["status"] in ACTIVE:
            self.ready.set()

    @property
    def job(self):
        return self.data["job"]

    def state_path(self):
        return self.state_dir / f"train-{uuid.UUID(hex=self.job['id']).hex}.json"

    def can_resume(self):
        return bool(self.job and self.job["status"] == "failed" and self.job.get("operation") in ("stage", "promote")
                    and self.state_path().exists())

    def persist(self):
        save_state(self.record, self.data)
        job = self.job
        view = None if job is None else {key: job[key] for key in (
            "version", "dry_run", "status", "created", "updated", "steps", "events", "message")}
        if view is not None:
            view.update(id=job["id"], branch=job.get("branch"), blockers=job.get("blockers", []))
        save_state(self.public_path, {"current": view, "last_release": self.data["last_release"],
                                      "can_resume": self.can_resume(), "real_enabled": self.allow_release})

    def queue_preview(self, actor, branch, dry_run, repositories):
        steps = [dict(repo=repo, phase="queued", version=None, run_id=None) for repo in repositories]
        self.data["job"] = dict(id=uuid.uuid4().hex, version="Plan", branch=branch, dry_run=dry_run,
                                operation="preview", actor=actor, status="queued", created=now(),
                                updated=now(), steps=steps, events=[], message="Queued on the release server")

    def accept(self, data):
        data = validate_request(data, self.allowed, self.config["repositories"])
        with self.lock:
            if self.job and self.job["status"] in ACTIVE:
                return {"error": "A release job is already active", "status": 409}
            action = data["action"]
            if action != "preview" and (not self.job or self.job["id"] != data["job"]):
                return {"error": "The release plan changed; reload the dashboard", "status": 409}
            if action == "cancel":
                if self.job["status"] not in REVIEW | {"blocked", "failed"} or self.job.get("operation") == "promote":
                    return {"error": "This release cannot be cancelled", "status": 409}
                self.job.update(status="cancelled", updated=now(), message="Cancelled; no final publication was started.")
                self.persist()
                return {"status": 202}
            if action == "resume":
                if not self.allow_release or not self.can_resume():
                    return {"error": "No release is available to resume", "status": 409}
                self.job.update(status="queued", updated=now(), message="Resuming the existing release")
                self.job["resumed_by"] = data["actor"]
            elif action == "preview":
                if self.allow_engine and not data["dry_run"]:
                    branch = self.config["repositories"][self.config["root"]]["branch"]
                    if data["branch"] != branch:
                        return {"error": f"Use {branch} for engine releases; other branches are dry-run only", "status": 400}
                if self.can_resume() or (self.job and self.job["status"] in REVIEW):
                    return {"error": "Resolve or cancel the current release first", "status": 409}
                order = order_repositories(self.config["repositories"], self.config["root"])
                self.queue_preview(data["actor"], data["branch"], data["dry_run"], order)
            elif action == "stage":
                if self.job["status"] != "awaiting-stage":
                    return {"error": "There is no plan awaiting candidate approval", "status": 409}
                if not self.job["dry_run"] and not self.allow_release:
                    return {"error": "Candidate publication is disabled on this server", "status": 403}
                if not data["overrides"].keys() <= {row["repo"] for row in self.job["plan"]["repositories"]
                                                    if row["decision"] in ("release", "blocked")}:
                    return {"error": "Only repositories marked for release may be edited", "status": 400}
                order = order_repositories(self.config["repositories"], self.config["root"])
                if order != [row["repo"] for row in self.job["plan"]["repositories"]]:
                    # Approval for a saved preview never covers a newly added repository.
                    self.queue_preview(data["actor"], self.job["branch"], self.job["dry_run"], order)
                else:
                    self.job.update(operation="stage", overrides=data["overrides"], status="queued", updated=now(),
                                    message="Candidate approved; verifying the selected versions")
            elif action == "promote":
                if not self.allow_release or self.job["dry_run"] or self.job["status"] != "awaiting-promotion":
                    return {"error": "No verified candidate can be promoted", "status": 409}
                self.job.update(operation="promote", status="queued", updated=now(),
                                message="Final publication approved")
            self.persist()
            self.ready.set()
            return {"status": 202}

    def progress(self, repo, phase, run_id=None):
        with self.lock:
            row = next(item for item in self.job["steps"] if item["repo"] == repo)
            run_id = run_id if type(run_id) is int and run_id > 0 else None
            if run_id is None and phase in {"catalog", "done"} and row["phase"] in {"central", "catalog"}:
                run_id = row["run_id"]
            if row["phase"] == phase and row["run_id"] == run_id:
                return
            row.update(phase=phase, run_id=run_id)
            self.job["updated"] = now()
            self.job["events"] = (self.job["events"] + [dict(time=now(), repo=repo, phase=phase)])[-180:]
            self.persist()

    def set_plan(self, plan):
        with self.lock:
            for row, item in zip(self.job["steps"], plan["repositories"], strict=True):
                if row["repo"] != item["repo"]:
                    raise ValueError("The stored train does not match the current repository order")
                phase = "planned" if item["decision"] == "release" else item["decision"]
                version = item["proposed"] if stable_version(item["proposed"]) else None
                artifacts = [dict(coordinate=coordinate, path=maven_artifact_paths(coordinate, version)[-1])
                             for coordinate in item.get("artifacts", [])] if version else []
                row.update(phase=phase, version=version,
                           previous=item["previous"], reason=item["reason"], artifacts=artifacts,
                           run_id=row["run_id"] if phase == "done" else None)
            self.job.update(plan=plan, blockers=plan.get("blockers", []))
            self.persist()

    def finish(self, status, message):
        with self.lock:
            self.job.update(status=status, message=message, updated=now())
            self.persist()

    def refresh_latest(self):
        root = self.config["root"]
        try:
            release = api(repo_path(root, "releases/latest"), optional=True)
            if not release or not stable_version(release["tag_name"].removeprefix("v")):
                return
            published = datetime.datetime.fromisoformat(release["published_at"]).isoformat(timespec="seconds")
            with self.lock:
                self.data["last_release"] = dict(repo=root, tag=release["tag_name"], published=published)
                self.persist()
        except Exception:
            LOG.warning("Could not refresh the latest public release", exc_info=True)

    def run_once(self):
        with self.lock:
            if not self.job or self.job["status"] not in ACTIVE:
                return
            self.job.update(status="running", updated=now(), message="Checking repository release plans")
            self.persist()
        state_path = self.state_path()
        try:
            operation = self.job["operation"]
            if operation != "preview" and not self.job["dry_run"] and not self.allow_release:
                self.finish("failed", "Real releases are disabled; the existing state was kept")
                return
            if operation == "preview":
                plan = build_plan(self.config, None, {}, candidate=True, engine_branch=self.job["branch"],
                                  exclude_root=not self.allow_engine, inspect=lambda repo: self.progress(repo, "inspecting"))
                show_plan(plan)
                self.set_plan(plan)
                self.finish("awaiting-stage", "Review the proposed versions before continuing.")
                return
            with locked_state(state_path):
                if state_path.exists():
                    durable = json.loads(state_path.read_text())
                    if durable["id"] != self.job["id"][:12] or self.job["dry_run"]:
                        raise TrainError("Stored release job does not match the approved plan")
                elif operation == "stage":
                    original = self.job["plan"]
                    approved_versions = {row["repo"]: row["proposed"] for row in original["repositories"]
                                         if row["decision"] == "release" and stable_version(row["proposed"])}
                    approved_versions.update(self.job["overrides"])
                    plan = build_plan(self.config, None, approved_versions, candidate=True,
                                      engine_branch=self.job["branch"], exclude_root=not self.allow_engine,
                                      inspect=lambda repo: self.progress(repo, "inspecting"))
                    self.set_plan(plan)
                    if plan_is_blocked(plan):
                        self.finish("blocked", "The plan has blockers. Nothing was dispatched.")
                        return
                    if (original["catalog"] != plan["catalog"]
                            or [(row["repo"], row["head"], row["previous"]) for row in original["repositories"]]
                            != [(row["repo"], row["head"], row["previous"]) for row in plan["repositories"]]):
                        self.finish("awaiting-stage", "Sources changed. Review the refreshed plan before continuing.")
                        return
                    if self.job["dry_run"]:
                        self.finish("complete", "Dry run complete. No tags, builds, or publications were started.")
                        return
                    versions = {key: row["proposed"] for row in plan["repositories"] if row["decision"] == "release"
                                for key in row["catalog_keys"]}
                    if not versions:
                        self.finish("complete", "All repositories are up to date.")
                        return
                    durable = dict(id=self.job["id"][:12], plan=plan, versions=versions, steps={})
                    save_state(state_path, durable)
                else:
                    raise TrainError("The verified candidate state is missing")
                execute_candidate(self.config, state_path, durable, DEFAULT_RELEASE_TIMEOUT,
                                  promote=operation == "promote", progress=self.progress)
            if operation == "promote":
                self.refresh_latest()
                self.finish("complete", "Final releases and catalog versions were verified.")
            else:
                self.finish("awaiting-promotion", "Candidate artifacts are available. Test them before promoting.")
        except TrainError as error:
            LOG.exception("Release job %s stopped", self.job["id"])
            self.finish("failed", str(error) if str(error).startswith("Release candidate workflows are missing:") else
                        "The release job stopped. An operator can check the scheduler logs.")
        except Exception:
            LOG.exception("Release job %s stopped", self.job["id"])
            self.finish("failed", "The release job stopped. An operator can check the scheduler logs.")


class SchedulerHandler(socketserver.StreamRequestHandler):
    timeout = 2

    def handle(self):
        try:
            result = self.server.scheduler.accept(read_message(self.rfile))
        except PermissionError:
            result = {"error": "Release manager required", "status": 403}
        except (ValueError, RecursionError, TimeoutError):
            result = {"error": "Invalid release request", "status": 400}
        except Exception:
            LOG.exception("Could not persist a scheduler request")
            result = {"error": "Scheduler unavailable", "status": 503}
        try:
            send_message(self.wfile, result)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    os.environ["GH_TOKEN"] = secret("GH_TOKEN")
    state_dir = Path(os.environ.get("RELEASE_STATE_DIR", "/state"))
    enabled = os.environ.get("RELEASES_ENABLED", "false") == "true"
    allow_engine = os.environ.get("RELEASE_CANDIDATE_ENGINE_ENABLED", "false") == "true"
    with locked_state(state_dir / "dashboard-worker.json"):
        scheduler = Scheduler(state_dir, PUBLIC_STATUS, manager_ids(), enabled, allow_engine=allow_engine)
        if SOCKET_PATH.is_socket():
            SOCKET_PATH.unlink()
        with socketserver.UnixStreamServer(str(SOCKET_PATH), SchedulerHandler) as server:
            server.scheduler = scheduler
            threading.Thread(target=server.serve_forever, daemon=True).start()
            scheduler.refresh_latest()
            while True:
                if not scheduler.ready.wait(timeout=600):
                    scheduler.refresh_latest()
                    continue
                scheduler.ready.clear()
                scheduler.run_once()


if __name__ == "__main__":
    main()
