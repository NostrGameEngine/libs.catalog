"""Exercise the security boundary and scheduler without creating external releases."""

import json
from pathlib import Path
import socketserver
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from release_train import TrainError, next_native_version, next_release_version, published_source_sha, save_state

from . import candidates, common, web, worker


ORIGIN = "https://release.example.test"
MANAGER = "123456"
EMPTY_STATUS = {"current": None, "last_release": None, "real_enabled": False, "can_resume": False}


class WebTest(unittest.TestCase):
    def setUp(self):
        branches_api = web.github_json
        self.enterContext(mock.patch.object(web, "github_json", side_effect=lambda url, **args:
                          [{"name": "master"}, {"name": "next2"}] if url == web.ENGINE_BRANCHES else
                          branches_api(url, **args)))
        self.settings = dict(origin=ORIGIN, allowed={MANAGER}, client_id="test-client", oauth_secret="test-secret",
                             session_key="s" * 64)
        self.app = web.create_app(self.settings)
        self.app.config.update(TESTING=True, SERVER_NAME=urlsplit(ORIGIN).hostname)
        self.client = self.app.test_client()

    def get(self, route):
        return self.client.get(route, base_url=ORIGIN)

    def post(self, route, data, origin=ORIGIN):
        headers = {} if origin is None else {"Origin": origin}
        return self.client.post(route, base_url=ORIGIN, data=data, headers=headers)

    def session(self, *, expires=None):
        with self.client.session_transaction() as state:
            state.update(actor=MANAGER, login="manager", csrf="known", expires=expires or time.time() + 60)

    def oauth(self, user_id, *, state_valid=True, scope="", pending_expired=False):
        start = self.get("/auth/start")
        query = parse_qs(urlsplit(start.location).query)
        self.assertEqual("S256", query["code_challenge_method"][0])
        self.assertEqual(f"{ORIGIN}/auth/callback", query["redirect_uri"][0])
        self.assertIn("HttpOnly", start.headers["Set-Cookie"])
        self.assertIn("Secure", start.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", start.headers["Set-Cookie"])
        if pending_expired:
            with self.client.session_transaction() as state:
                state["oauth"] = dict(state["oauth"], expires=time.time() - 1)
        with mock.patch.object(web, "github_json", side_effect=[{"access_token": "ephemeral", "scope": scope},
                                                                 {"id": user_id, "login": "engine-user"}]) as remote:
            state = query["state"][0] if state_valid else "wrong"
            response = self.get(f"/auth/callback?state={state}&code=abc")
        if not state_valid or pending_expired:
            remote.assert_not_called()
        return response

    def test_anonymous_activity_but_no_commands(self):
        with mock.patch.object(web, "read_status", return_value=EMPTY_STATUS), \
                mock.patch.object(web, "scheduler_request") as schedule:
            self.assertEqual(200, self.get("/activity").status_code)
            home = self.get("/")
            self.assertIn(b"Sign in with GitHub", home.data)
            self.assertNotIn(b"Start release", home.data)
            self.assertIn("frame-ancestors 'none'", home.headers["Content-Security-Policy"])
            self.assertEqual("no-store", home.headers["Cache-Control"])
            self.assertEqual(403, self.post("/release", {"version": "0.3.0"}).status_code)
            self.assertEqual(403, self.post("/release/resume", {}).status_code)
        schedule.assert_not_called()

    def test_public_only_can_run_without_oauth_or_a_token(self):
        self.client = web.create_app(dict(origin=ORIGIN, public_only=True)).test_client()
        with mock.patch.object(web, "github_json", return_value={"tag_name": "0.2.0",
                                                                  "published_at": "2026-01-02T03:04:05Z"}) as upstream, \
                mock.patch.object(web, "scheduler_request") as schedule:
            self.assertEqual(200, self.get("/healthz").status_code)
            self.assertIn(b"0.2.0", self.get("/").data)
            self.assertIn(b"0.2.0", self.get("/activity").data)
            upstream.assert_called_once_with(web.LATEST_RELEASE)
            self.assertEqual(403, self.get("/auth/start").status_code)
            self.assertEqual(403, self.get("/auth/callback").status_code)
            self.assertEqual(403, self.post("/release", {"version": "0.3.0"}).status_code)
            schedule.assert_not_called()

    def test_returning_to_the_public_page_renders_persisted_progress(self):
        running = dict(EMPTY_STATUS, current=dict(
            version="0.3.0", status="running", dry_run=False, message="Release in progress",
            steps=[dict(repo="ngengine", phase="central", version="0.3.0", run_id=42)],
            events=[dict(repo="ngengine", phase="central", time="2026-12-11T12:00:00+00:00")]))
        with mock.patch.object(web, "read_status", return_value=running):
            first = self.get("/").data
            other_browser = self.app.test_client()
            activity = other_browser.get("/activity", base_url=ORIGIN).data
        for html in (first, activity):
            self.assertIn(b"Waiting for Maven Central", html)
            self.assertIn(b"ngengine/actions/runs/42", html)
            self.assertIn(b"12:00:00 UTC", html)

    def test_oauth_skips_token_exchange_when_state_is_wrong_or_expired(self):
        self.assertEqual(403, self.oauth(int(MANAGER), state_valid=False).status_code)
        self.assertEqual(403, self.oauth(int(MANAGER), pending_expired=True).status_code)

    def test_oauth_matches_numeric_id_and_never_keeps_the_access_token(self):
        self.assertEqual(403, self.oauth(999).status_code)
        self.assertEqual(403, self.oauth(int(MANAGER), scope="repo").status_code)
        self.assertEqual(303, self.oauth(int(MANAGER)).status_code)
        with self.client.session_transaction() as state:
            self.assertEqual(MANAGER, state["actor"])
            self.assertNotIn("ephemeral", json.dumps(dict(state)))
        with mock.patch.object(web, "read_status", return_value=EMPTY_STATUS):
            page = self.get("/").data
        self.assertIn(b'name="dry_run" value="yes">', page)

    def test_preview_requires_origin_csrf_and_a_known_branch(self):
        self.session()
        with mock.patch.object(web, "scheduler_request", return_value={"status": 202}) as schedule:
            values = dict(csrf="known", branch="next2", dry_run="yes")
            self.assertEqual(403, self.post("/release", values, origin="https://other.example.test").status_code)
            self.assertEqual(403, self.post("/release", values, origin=None).status_code)
            self.assertEqual(403, self.post("/release", dict(values, csrf="wrong")).status_code)
            self.assertEqual(400, self.post("/release", dict(values, branch="other")).status_code)
            self.assertEqual(400, self.post("/release/stage", dict(values, job="bad")).status_code)
            schedule.assert_not_called()
            self.assertEqual(303, self.post("/release", values).status_code)
            schedule.assert_called_once_with(dict(actor=MANAGER, action="preview", branch="next2", dry_run=True))
            self.assertEqual(303, self.post("/release/stage", {"csrf": "known", "job": "a" * 32,
                                                                 "version-box2d4j": "3.1.2"}).status_code)
            self.assertEqual({"box2d4j": "3.1.2"}, schedule.call_args.args[0]["overrides"])

    def test_expired_session_and_wrong_host_cannot_trigger_actions(self):
        self.session(expires=time.time() - 1)
        with mock.patch.object(web, "scheduler_request") as schedule:
            self.assertEqual(403, self.post("/release", {"csrf": "known"}).status_code)
            response = self.client.get("/", base_url="https://wrong.example.test")
            self.assertEqual(400, response.status_code)
        schedule.assert_not_called()


class SchedulerTest(unittest.TestCase):
    CONFIG = {"root": "test", "repositories": {"test": {}}}
    PLAN = {"batch": None, "repositories": [{"repo": "test", "decision": "release", "proposed": "0.3.0",
                                           "head": "b" * 40, "catalog_keys": ["test"],
                                           "branch": "main", "previous": "0.2.0", "reason": "New commits"}],
            "catalog": "a" * 40}

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.private, self.public = root / "private", root / "public.json"
        self.private.mkdir()
        self.request = dict(actor=MANAGER, action="preview", branch="master", dry_run=True)
        self.service = self.new_service()

    def new_service(self, enabled=True):
        return worker.Scheduler(self.private, self.public, {MANAGER}, enabled, self.CONFIG)

    def action(self, operation, service=None, **values):
        service = service or self.service
        return service.accept(dict(actor=MANAGER, action=operation, job=service.job["id"], **values))

    def preview(self, *, dry_run=False, service=None):
        service = service or self.service
        self.assertEqual(202, service.accept(dict(self.request, dry_run=dry_run))["status"])
        with mock.patch.object(worker, "build_plan", return_value=self.PLAN):
            service.run_once()
        self.assertEqual("awaiting-stage", service.job["status"])

    def test_dry_runs_are_persistent_and_never_dispatch(self):
        self.assertEqual(202, self.service.accept(self.request)["status"])
        self.assertEqual(409, self.service.accept(self.request)["status"])
        recovered = self.new_service()
        self.assertTrue(recovered.ready.is_set())
        with mock.patch.object(worker, "build_plan", return_value=self.PLAN), \
                mock.patch.object(worker, "execute_candidate") as execute:
            recovered.run_once()
            self.assertEqual("awaiting-stage", recovered.job["status"])
            self.assertEqual(202, self.action("stage", recovered, overrides={})["status"])
            recovered.run_once()
        execute.assert_not_called()
        view = json.loads(self.public.read_text())["current"]
        self.assertEqual("complete", view["status"])
        self.assertEqual("planned", view["steps"][0]["phase"])
        self.assertNotIn("actor", view)
        self.assertNotIn("overrides", view)

    def test_live_engine_release_requires_the_train_branch(self):
        config = {"root": "engine", "repositories": {"engine": {"branch": "next2"}}}
        service = worker.Scheduler(self.private, self.public, {MANAGER}, True, config, allow_engine=True)
        self.assertEqual(400, service.accept(dict(self.request, dry_run=False))["status"])
        self.assertEqual(202, service.accept(dict(self.request, branch="next2", dry_run=False))["status"])

    def test_new_repository_requires_review_of_a_fresh_preview(self):
        self.preview()
        original = self.service.job["id"]
        config = {"root": "test", "repositories": {"test": {"additional_repositories": ["library"]},
                                                   "library": {}}}
        recovered = worker.Scheduler(self.private, self.public, {MANAGER}, True, config)
        self.assertEqual(202, self.action("stage", recovered, overrides={})["status"])
        self.assertNotEqual(original, recovered.job["id"])
        self.assertFalse(recovered.job["dry_run"])
        self.assertEqual("preview", recovered.job["operation"])
        rows = self.PLAN["repositories"]
        plan = dict(self.PLAN, repositories=[dict(rows[0], repo="library", catalog_keys=["library"]), *rows])
        with mock.patch.object(worker, "build_plan", return_value=plan), \
                mock.patch.object(worker, "execute_candidate") as execute:
            recovered.run_once()
        execute.assert_not_called()
        self.assertEqual("awaiting-stage", recovered.job["status"])
        self.assertEqual(["library", "test"], [item["repo"] for item in recovered.job["steps"]])
        stale = dict(actor=MANAGER, action="stage", job=original, overrides={})
        self.assertEqual(409, recovered.accept(stale)["status"])

    def test_restart_reuses_exact_dispatch_state_and_progress_is_public(self):
        self.preview()
        self.assertEqual(409, self.action("promote")["status"])
        self.assertEqual(202, self.action("stage", overrides={})["status"])

        def partial(config, path, state, timeout, *, promote, progress):
            self.assertFalse(promote)
            state["steps"]["test"] = {"relay_run": 42}
            save_state(path, state)
            progress("test", "staging", 7)
            raise SystemExit("simulation of process exit")

        with mock.patch.object(worker, "build_plan", return_value=self.PLAN), \
                mock.patch.object(worker, "execute_candidate", side_effect=partial), self.assertRaises(SystemExit):
            self.service.run_once()
        self.assertEqual("staging", json.loads(self.public.read_text())["current"]["steps"][0]["phase"])
        recovered = self.new_service()

        def finish(config, path, state, timeout, *, promote, progress):
            self.assertEqual(self.service.state_path(), path)
            self.assertEqual(42, state["steps"]["test"]["relay_run"])
            progress("test", "done" if promote else "staged")

        with mock.patch.object(worker, "build_plan") as plan, mock.patch.object(recovered, "refresh_latest"), \
                mock.patch.object(worker, "execute_candidate", side_effect=finish):
            recovered.run_once()
            self.assertEqual("awaiting-promotion", recovered.job["status"])
            self.assertEqual(202, self.action("promote", recovered)["status"])
            recovered.run_once()
        plan.assert_not_called()
        view = json.loads(self.public.read_text())["current"]
        self.assertEqual("complete", view["status"])
        self.assertEqual("done", view["steps"][0]["phase"])
        self.assertNotIn("relay_run", json.dumps(view))

    def test_control_socket_disallows_real_jobs_if_off_and_accepts_dry_jobs(self):
        path = self.private / "test.sock"
        with socketserver.UnixStreamServer(str(path), worker.SchedulerHandler) as server:
            server.scheduler = self.new_service(enabled=False)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with mock.patch.object(common, "SOCKET_PATH", path):
                    self.assertEqual(403, common.scheduler_request(dict(self.request, actor="999"))["status"])
                    self.preview(service=server.scheduler)
                    job = server.scheduler.job["id"]
                    self.assertEqual(403, common.scheduler_request(dict(actor=MANAGER, action="stage", job=job,
                                                                        overrides={}))["status"])
                    self.assertEqual(409, common.scheduler_request(self.request)["status"])
            finally:
                server.shutdown()
                thread.join()

    def test_interrupted_publication_must_resume_the_existing_job(self):
        self.preview()
        self.assertEqual(202, self.action("stage", overrides={})["status"])
        state = self.service.state_path()
        with mock.patch.object(worker, "build_plan", return_value=self.PLAN), \
                mock.patch.object(worker, "execute_candidate", side_effect=RuntimeError("private error details")), \
                self.assertLogs(worker.LOG, level="ERROR"):
            self.service.run_once()
        public = json.loads(self.public.read_text())
        self.assertTrue(public["can_resume"])
        self.assertNotIn("private error details", json.dumps(public))
        self.assertEqual(409, self.service.accept(self.request)["status"])
        self.assertEqual(202, self.action("resume")["status"])
        self.assertEqual(state, self.service.state_path())


class CandidateTests(unittest.TestCase):
    def test_patch_and_minor_suggestions_preserve_style(self):
        self.assertEqual("0.2.2-nge4", next_release_version("0.2.1-nge4", []))
        removed = [{"status": "removed", "filename": "src/main/java/OldApi.java"}]
        self.assertEqual("0.3.0", next_release_version("0.2.1", removed))
        self.assertEqual("0.3", next_release_version("0.2", []))
        self.assertRegex(next_release_version("2026-05-09", []), r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual("0.24.6.nge1", next_native_version("0.24.6", "0.24.1.nge9"))

    def test_published_candidate_baseline_uses_the_verified_source_parent(self):
        tagged, parent = "a" * 40, "b" * 40
        release = {"tag_name": "v1.0.0", "body": "Release train 0123abcdef45-library; catalog " + "c" * 40 + "."}
        commit = {"message": "Align staging catalog for 1.0.0", "parents": [{"sha": parent}]}
        comparison = {"status": "ahead", "ahead_by": 1, "files": [{"filename": "gradle/libs.versions.toml"}]}
        with mock.patch("release_train.git_tag_sha", return_value=tagged), \
                mock.patch("release_train.api", side_effect=[commit, comparison]):
            self.assertEqual(parent, published_source_sha("library", {"pin_keys": ["dependency"]}, release))

    def test_unverified_or_moved_candidate_cannot_be_promoted(self):
        row = dict(repo="box2d4j", branch="master", head="b" * 40, decision="release", proposed="3.1.2",
                   tag_prefix="", artifacts=["org.ngengine:box2d4j"])
        state = dict(id="a" * 12, plan=dict(catalog="c" * 40, repositories=[row]), steps={}, versions={})
        with mock.patch.object(candidates, "api") as api, \
                mock.patch.object(candidates, "branch_sha", return_value=row["head"]), \
                mock.patch.object(candidates, "git_tag_sha", return_value="e" * 40):
            for record in ({}, {"stage_complete": True, "candidate_sha": "f" * 40}):
                state["steps"]["box2d4j"] = record
                with self.assertRaisesRegex(TrainError, "candidate tag has changed"):
                    candidates.execute_candidate({}, None, state, 10, promote=True, progress=mock.Mock())
            api.assert_not_called()
