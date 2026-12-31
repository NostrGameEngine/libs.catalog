import base64
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest import mock
from urllib.error import HTTPError

import release_train_workflow as workflow
from release_train import (
    DEFAULT_RELEASE_TIMEOUT, RTC_PUBLIC_HEADER, RTC_SUBMODULE_URL, TrainError, align_catalog_pins, api,
    artifact_paths, baseline_artifacts,
    build_plan, catalog_coverage_issues, catalog_pin_bindings, central_has, central_has_any,
    execute, load_manifest, locked_state, missing_staging_artifacts, native_version_preflight, order_repositories,
    require_candidate_staging_credentials, save_state, show_plan, update_versions, version_core, wait_for, workflow_blocker,
)
from release_train_workflow import record_publication, validated_request


class ReleaseReceiptTest(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.release = dict(tag_name="v0.18.2", draft=False, prerelease=False, body="Release notes")
        self.run = dict(event="release", status="completed", conclusion="success", head_branch="v0.18.2",
                        head_sha=self.sha, path=".github/workflows/publish.yml")
        self.request = dict(RELEASE_REPOSITORY="mokavm", MANUAL_TAG="v0.18.2", RELEASE_VERSION="0.18.2",
                            SOURCE_SHA=self.sha, RELEASE_TRAIN_ID="", CATALOG_SHA="")
        self.catalog = '[versions]\nmokavm = "0.18.1"\nother = "2.0"\n'
        self.file = dict(content=base64.b64encode(self.catalog.encode()).decode(), sha="c" * 40)

    def notify(self, token="report"):
        event = mock.mock_open(read_data=json.dumps({"workflow_run": self.run}))
        with mock.patch.dict(os.environ, dict(GITHUB_REPOSITORY="NostrGameEngine/mokavm", GITHUB_EVENT_PATH="event",
                                              RELEASE_CATALOG_REPORT_TOKEN=token), clear=True), \
                mock.patch.object(workflow, "open", event, create=True), \
                mock.patch.object(workflow, "api", return_value=self.release) as request, \
                mock.patch.object(workflow, "git_tag_sha", return_value=self.sha):
            workflow.notify_catalog()
        return [call for call in request.call_args_list if len(call.args) > 1]

    def test_manual_callback_dispatches_only_the_catalog_recorder(self):
        self.assertEqual(self.notify(), [mock.call(
            "/repos/NostrGameEngine/libs.catalog/actions/workflows/record-release-train.yml/dispatches",
            {"ref": "main", "inputs": dict(repository="mokavm", version="0.18.2", source_sha=self.sha,
                                           manual_tag="v0.18.2")}, token="report")])
        with self.assertRaisesRegex(TrainError, "RELEASE_CATALOG_REPORT_TOKEN"):
            self.notify(token="")

    def test_ignored_releases_never_need_the_dispatch_credential(self):
        for field in ("draft", "prerelease"):
            with self.subTest(field=field), mock.patch.dict(self.release, {field: True}):
                self.assertEqual([], self.notify(token=""))
        for tag in ("v1.0-RC", "1.0.rc2", "1.0-SNAPSHOT", "1.0-beta.3", "1.0-20260101.123456-1"):
            with self.subTest(tag=tag), mock.patch.dict(self.run, head_branch=tag), \
                    mock.patch.dict(self.release, tag_name=tag):
                self.assertEqual([], self.notify(token=""))
        for change in (dict(event="push"), dict(conclusion="failure"), dict(path=".github/workflows/other.yml")):
            with self.subTest(change=change), mock.patch.dict(self.run, change):
                self.assertEqual([], self.notify(token=""))

    def test_train_marker_is_preserved_and_cannot_be_submitted_as_manual(self):
        self.release["body"] = f"Release train 012345abcdef-mokavm; catalog {'b' * 40}."
        inputs = self.notify()[0].args[1]["inputs"]
        self.assertEqual(dict(repository="mokavm", version="0.18.2", source_sha=self.sha,
                              train_id="012345abcdef-mokavm", catalog_sha="b" * 40), inputs)
        with mock.patch.object(workflow, "api", return_value=self.release), \
                self.assertRaisesRegex(TrainError, "expected a manual release"):
            record_publication(*validated_request(self.request, recording=True))
        self.release["body"] = self.release["body"].replace("mokavm", "other")
        with self.assertRaisesRegex(TrainError, "invalid release train metadata"):
            self.notify()

    def test_train_recorder_still_verifies_the_pinned_catalog_revision(self):
        catalog_sha = "b" * 40
        self.release["body"] = f"Release train 012345abcdef-mokavm; catalog {catalog_sha}."
        request = dict(self.request, MANUAL_TAG="", RELEASE_TRAIN_ID="012345abcdef-mokavm", CATALOG_SHA=catalog_sha)
        with mock.patch.object(workflow, "api", side_effect=[None, self.release, self.file]), \
                mock.patch.object(workflow, "git_tag_sha", return_value=self.sha), \
                mock.patch("release_train.api", return_value={"workflow_runs": [self.run]}), \
                mock.patch.object(workflow, "read_catalog") as read, \
                mock.patch.object(workflow, "central_has", return_value=True), \
                mock.patch("release_train.put_file") as write:
            record_publication(*validated_request(request, recording=True))
        read.assert_called_once_with(catalog_sha)
        write.assert_called_once()

    def test_manual_input_is_record_only_and_preserves_known_version_formats(self):
        with self.assertRaises(TrainError):
            validated_request(self.request)
        for change in (dict(MANUAL_TAG="0.18.1"), dict(CATALOG_SHA="b" * 40), dict(SOURCE_SHA="HEAD"),
                       dict(RELEASE_TRAIN_ID="012345abcdef-mokavm"), dict(RELEASE_REPOSITORY="other"),
                       dict(MANUAL_TAG="1.0-RC", RELEASE_VERSION="1.0-RC")):
            with self.subTest(change=change), self.assertRaises(TrainError):
                validated_request(self.request | change, recording=True)
        for version in ("0.18.2", "0.11", "2026-05-09", "1.7.5-nge2", "0.24.1.nge10"):
            request = dict(self.request, MANUAL_TAG=version, RELEASE_VERSION=version)
            self.assertEqual(version, validated_request(request, recording=True)[2]["version"])

    def test_only_box3d_accepts_manual_mixed_precision_receipts(self):
        request = dict(self.request, MANUAL_TAG="v0.1.0-mixed", RELEASE_VERSION="0.1.0-mixed")
        with self.assertRaises(TrainError):
            validated_request(request, recording=True)
        request["RELEASE_REPOSITORY"] = "box3d4j"
        self.assertEqual("0.1.0-mixed", validated_request(request, recording=True)[2]["version"])

    def test_manual_recorder_waits_for_artifacts_and_writes_only_the_declared_pin(self):
        publication = validated_request(self.request, recording=True)
        with mock.patch.object(workflow, "api", side_effect=[self.release, self.file]) as read, \
                mock.patch.object(workflow, "git_tag_sha", return_value=self.sha), \
                mock.patch("release_train.api", return_value={"workflow_runs": [self.run]}) as runs, \
                mock.patch.object(workflow, "central_has", side_effect=[False, True]) as central, \
                mock.patch.object(workflow.time, "sleep") as sleep, mock.patch("release_train.put_file") as write:
            record_publication(*publication)
        self.assertEqual(read.call_args_list[0].args, ("/repos/NostrGameEngine/mokavm/releases/tags/v0.18.2",))
        self.assertIn("/actions/workflows/publish.yml/runs?", runs.call_args.args[0])
        central.assert_called_with(publication[1]["artifacts"], "0.18.2")
        sleep.assert_called_once_with(30)
        write.assert_called_once()
        path, data = write.call_args.args
        self.assertEqual("/repos/NostrGameEngine/libs.catalog/contents/libs.versions.toml", path)
        self.assertEqual(("main", self.file["sha"]), (data["branch"], data["sha"]))
        self.assertEqual(self.catalog.replace("0.18.1", "0.18.2"), base64.b64decode(data["content"]).decode())

    def test_manual_recorder_never_writes_unverified_repeated_or_older_versions(self):
        publication = validated_request(self.request, recording=True)
        with mock.patch.object(workflow, "git_tag_sha", return_value=self.sha) as tag, \
                mock.patch("release_train.api", return_value={"workflow_runs": [self.run]}), \
                mock.patch.object(workflow, "central_has", return_value=False), \
                mock.patch.object(workflow.time, "sleep"), mock.patch("release_train.put_file") as write:
            for change in (dict(tag_name="0.18.2"), dict(prerelease=True), dict(draft=True)):
                with self.subTest(change=change), mock.patch.object(workflow, "api", return_value=self.release | change), \
                        self.assertRaises(TrainError):
                    record_publication(*publication)
            with mock.patch.object(workflow, "api", return_value=self.release), self.assertRaises(TrainError):
                tag.return_value = "b" * 40
                record_publication(*publication)
            tag.return_value = self.sha
            with mock.patch.object(workflow, "api", return_value=self.release), \
                    mock.patch.dict(self.run, conclusion="failure"), self.assertRaises(TrainError):
                record_publication(*publication)
            with mock.patch.object(workflow, "api", side_effect=[self.release, self.file]), \
                    self.assertRaisesRegex(TrainError, "Maven Central"):
                record_publication(*publication)
            for old in ("0.18.2", "0.18.3"):
                data = self.catalog.replace("0.18.1", old)
                file = dict(self.file, content=base64.b64encode(data.encode()).decode())
                with mock.patch.object(workflow, "api", side_effect=[self.release, file]):
                    if old == "0.18.2":
                        record_publication(*publication)
                    else:
                        with self.assertRaisesRegex(TrainError, "refusing to replace"):
                            record_publication(*publication)
        write.assert_not_called()


class PublisherWorkflowTest(unittest.TestCase):
    def test_candidate_requires_credentials_check_on_its_exact_attempt(self):
        run = {"id": 12345, "run_attempt": 2}
        step = {"name": "Staging credentials configured", "conclusion": "skipped"}
        jobs = {"jobs": [{"name": "NGE staging credentials", "conclusion": "success", "steps": [step]}]}
        with mock.patch("release_train.api", return_value=jobs) as fetch:
            with self.assertRaisesRegex(TrainError, "promotion is blocked"):
                require_candidate_staging_credentials("bech32", run)
            step["conclusion"] = "success"
            require_candidate_staging_credentials("bech32", run)
            fetch.assert_called_with("/repos/NostrGameEngine/bech32/actions/runs/12345/attempts/2/jobs?per_page=100")

    def test_publisher_rejects_other_workflows_and_refs_before_accessing_github(self):
        approved = dict(GITHUB_REPOSITORY="NostrGameEngine/libs.catalog", GITHUB_REF="refs/heads/main",
                        GITHUB_WORKFLOW_REF="NostrGameEngine/libs.catalog/.github/workflows/dispatch-release-train.yml@refs/heads/main")
        for key, bad in (("GITHUB_REPOSITORY", "NostrGameEngine/ngengine"),
                         ("GITHUB_REF", "refs/heads/next2"),
                         ("GITHUB_WORKFLOW_REF", "NostrGameEngine/libs.catalog/.github/workflows/other.yml@refs/heads/main")):
            with self.subTest(key=key), mock.patch.dict(os.environ, dict(approved, **{key: bad}), clear=True), \
                    mock.patch.object(workflow, "branch_sha") as branch, \
                    self.assertRaisesRegex(TrainError, "catalog dispatcher on main"):
                workflow.release_context(central=True)
            branch.assert_not_called()

    def test_stage_only_updates_the_reviewed_catalog_path_and_opens_a_pr(self):
        payload = dict(source_sha="a" * 40, catalog_sha="b" * 40, version="0.3.0",
                       train_id="0123abcdef45-ngengine")
        staged = "c" * 40
        delta = ("gradle/libs.versions.toml", "d" * 40, b'[versions]\ndep = "0.3.0"\n')
        with mock.patch.object(workflow, "release_context", return_value=("ngengine", {"branch": "next2"}, payload)), \
                mock.patch.object(workflow, "catalog_delta", return_value=delta), \
                mock.patch.object(workflow, "api", side_effect=[{}, {"commit": {"sha": staged}},
                                                               {"head": {"sha": staged}, "number": 42}]) as api_call, \
                mock.patch.object(workflow, "write_outputs") as write:
            workflow.stage_publisher()

        create_branch, update_file, open_pr = api_call.call_args_list
        self.assertEqual("/repos/NostrGameEngine/ngengine/git/refs", create_branch.args[0])
        self.assertEqual("refs/heads/release-train/0123abcdef45-ngengine", create_branch.args[1]["ref"])
        self.assertEqual("/repos/NostrGameEngine/ngengine/contents/gradle/libs.versions.toml", update_file.args[0])
        self.assertEqual({"method": "PUT"}, update_file.kwargs)
        self.assertEqual(delta[2], base64.b64decode(update_file.args[1]["content"]))
        self.assertEqual("/repos/NostrGameEngine/ngengine/pulls", open_pr.args[0])
        self.assertEqual("next2", open_pr.args[1]["base"])
        write.assert_called_once_with(pr_number=42, pr_head=staged)

    def test_publisher_never_tags_with_missing_or_unapproved_pin_update(self):
        payload = dict(source_sha="a" * 40, version="0.3.0")
        delta = ("gradle/libs.versions.toml", "b" * 40, b"updated")
        for pr, message in ((None, "exact catalog PR"), (("42", "c" * 40), "checks are not complete")):
            with self.subTest(pr=pr), \
                    mock.patch.object(workflow, "release_context", return_value=("ngengine", {"branch": "next2"}, payload)), \
                    mock.patch.object(workflow, "catalog_delta", return_value=delta), \
                    mock.patch.object(workflow, "catalog_pr_payload", return_value=pr), \
                    mock.patch.object(workflow, "verify_catalog_commit"), \
                    mock.patch.object(workflow, "catalog_checks_passed", return_value=False), \
                    mock.patch.object(workflow, "api") as api_call, mock.patch.object(workflow, "run_command") as command, \
                    self.assertRaisesRegex(TrainError, message):
                workflow.finish_publisher()
            api_call.assert_not_called()
            command.assert_not_called()


class ReleasePlanTest(unittest.TestCase):
    def test_candidate_checks_use_the_staging_host_and_final_artifact_version(self):
        requested = []

        def exists(request, **_):
            self.assertEqual("HEAD", request.get_method())
            url = request.full_url
            requested.append(url)
            if url.endswith("-natives-linux.jar"):
                raise HTTPError(url, 404, "Missing", None, io.BytesIO())
            return contextlib.nullcontext(mock.Mock(status=200, **{"geturl.return_value": url}))

        with mock.patch("release_train.urllib.request.urlopen", side_effect=exists):
            self.assertEqual(["org/ngengine/example/1.2.3/example-1.2.3-natives-linux.jar"],
                             missing_staging_artifacts(["org.ngengine:example:jar:natives-linux"], "1.2.3"))
            self.assertTrue(all(url.startswith("https://maven.ngengine.org/staging/") for url in requested))
            self.assertIn("https://maven.ngengine.org/staging/org/ngengine/example/1.2.3/example-1.2.3.pom",
                          requested)
            for version in ("1.2.3-RC", "1.2.3-SNAPSHOT"):
                with self.assertRaisesRegex(TrainError, "final Maven version"):
                    missing_staging_artifacts(["org.ngengine:example"], version)

    def test_server_wait_can_outlast_a_day_of_maven_replication(self):
        elapsed = 0
        checks = 0

        def artifact_visible():
            nonlocal checks
            checks += 1
            return elapsed >= 25 * 60 * 60

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        with mock.patch("release_train.time.monotonic", side_effect=lambda: elapsed), \
                mock.patch("release_train.time.sleep", side_effect=advance):
            self.assertTrue(wait_for(artifact_visible, DEFAULT_RELEASE_TIMEOUT, "Maven Central", interval=120))
        self.assertEqual(25 * 60 * 60, elapsed)
        self.assertEqual(751, checks)

    def test_state_with_lock_suffix_is_not_created_by_locking(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "train.lock"
            with locked_state(path):
                self.assertFalse(path.exists())
                with self.assertRaisesRegex(TrainError, "Another release train"):
                    with locked_state(path):
                        self.fail("An existing lock was ignored")
                save_state(path, {"progress": {}})
            self.assertEqual({"progress": {}}, json.loads(path.read_text()))

    def test_state_save_syncs_data_and_directory_without_clobbering_neighbor(self):
        synced_types = []
        real_sync = os.fsync

        def capture_sync(fd):
            synced_types.append(stat.S_IFMT(os.fstat(fd).st_mode))
            real_sync(fd)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "train.json"
            other_file = path.with_suffix(".tmp")
            other_file.write_text("unrelated", encoding="utf-8")
            with mock.patch("release_train.os.fsync", side_effect=capture_sync):
                save_state(path, {"dispatch": "attempted"})
            self.assertEqual([stat.S_IFREG, stat.S_IFDIR], synced_types)
            self.assertEqual({"dispatch": "attempted"}, json.loads(path.read_text()))
            self.assertEqual("unrelated", other_file.read_text())
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertCountEqual([path, other_file], path.parent.iterdir())

    def test_interrupted_state_replace_leaves_previous_state_and_no_scratch_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "train.json"
            save_state(path, {"status": "previous"})
            with mock.patch("release_train.os.replace", side_effect=OSError("test failure")):
                with self.assertRaisesRegex(OSError, "test failure"):
                    save_state(path, {"status": "new"})
            self.assertEqual({"status": "previous"}, json.loads(path.read_text()))
            self.assertEqual([path], list(path.parent.iterdir()))

    def test_resume_recovers_an_accepted_dispatch_when_the_response_was_lost(self):
        commit, catalog = "a" * 40, "b" * 40
        row = dict(repo="ngengine", decision="release", branch="next2", head=commit,
                   proposed="0.3.0", workflow="release-train.yml")
        identity = "0123abcdef45-ngengine"
        state = dict(id="0123abcdef45", plan={"repositories": [row]}, catalog=catalog, progress={})

        with TemporaryDirectory() as directory:
            path = Path(directory) / "train.json"

            def lost_response(url, payload):
                self.assertTrue(url.endswith("/dispatch-release-train.yml/dispatches"))
                self.assertEqual(identity, payload["inputs"]["train_id"])
                persisted = json.loads(path.read_text())["progress"]["ngengine"]
                self.assertEqual({"identity": identity, "catalog_sha": catalog}, persisted)
                raise TimeoutError("dispatch response lost")

            with mock.patch("release_train.branch_sha", return_value=commit), \
                    mock.patch("release_train.api", side_effect=lost_response), \
                    self.assertRaisesRegex(TimeoutError, "dispatch response lost"):
                execute(path, state, 10)

            run = {"id": 42, "display_title": f"Dispatch {identity}"}
            failure = dict(run, event="workflow_dispatch", status="completed", conclusion="failure",
                           html_url="https://example.test/42")
            with mock.patch("release_train.api", side_effect=[{"workflow_runs": [run]}, failure]) as request, \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(TrainError, "downstream"):
                execute(path, json.loads(path.read_text()), 10)
            self.assertTrue(all(len(call.args) == 1 for call in request.call_args_list))
            self.assertEqual(42, json.loads(path.read_text())["progress"]["ngengine"]["relay_run"])

    def test_explicit_github_dispatch_rejection_can_resume_after_correction(self):
        commit, catalog = "a" * 40, "b" * 40
        row = dict(repo="ngengine", decision="release", branch="next2", head=commit,
                   proposed="0.3.0", workflow="release-train.yml")
        identity = "0123abcdef45-ngengine"
        for status in (401, 403, 404, 422, 502):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                path = Path(directory) / "train.json"
                previous = dict(identity="0123abcdef45-nge-platforms", finished=True)
                state = dict(id="0123abcdef45", plan={"repositories": [row]}, catalog=catalog,
                             progress={"nge-platforms": previous})

                def reject(command, **kwargs):
                    pending = json.loads(path.read_text())["progress"]
                    self.assertEqual(identity, pending["ngengine"]["identity"])
                    self.assertEqual(identity, json.loads(kwargs["input"])["inputs"]["train_id"])
                    error = f"gh: HTTP {status}" if status == 403 else f"gh: dispatch error (HTTP {status})"
                    return subprocess.CompletedProcess(command, 1, "", error + "\n")

                with mock.patch("release_train.branch_sha", return_value=commit), \
                        mock.patch("release_train.subprocess.run", side_effect=reject) as request, \
                        self.assertRaisesRegex(TrainError, fr"HTTP {status}"):
                    execute(path, state, 10)
                request.assert_called_once()
                saved = json.loads(path.read_text())
                self.assertEqual(previous, saved["progress"]["nge-platforms"])
                self.assertEqual(catalog, saved["catalog"])
                self.assertEqual(status == 502, "ngengine" in saved["progress"])

                def stop_at_first_request(url, payload=None):
                    if status == 502:
                        self.assertIsNone(payload)
                        self.assertIn("/dispatch-release-train.yml/runs?", url)
                    else:
                        self.assertTrue(url.endswith("/dispatch-release-train.yml/dispatches"))
                        self.assertEqual(identity, payload["inputs"]["train_id"])
                    raise TimeoutError("end of test")

                with mock.patch("release_train.branch_sha", return_value=commit), \
                        mock.patch("release_train.api", side_effect=stop_at_first_request) as request, \
                        self.assertRaisesRegex(TimeoutError, "end of test"):
                    execute(path, saved, 10)
                request.assert_called_once()

    def test_dependencies_release_before_consumers_and_are_not_duplicated(self):
        manifest = {"engine": {"pin_keys": ["alpha", "beta"]},
                    "A": {"catalog_keys": ["alpha"], "depends_on": ["B"]},
                    "B": {"catalog_keys": ["beta"]}}
        self.assertEqual(["B", "A", "engine"], order_repositories(manifest, "engine"))

    def test_meshoptimizer_ships_with_the_engine_without_an_engine_version_pin(self):
        manifest = load_manifest(Path(__file__).with_name("release-train.toml"))
        repositories = manifest["repositories"]
        root = manifest["root"]
        order = order_repositories(repositories, root)
        name = "meshoptimizer4j"
        self.assertEqual(1, order.count(name))
        self.assertLess(order.index(name), order.index(root))
        self.assertNotIn(name, catalog_pin_bindings(repositories[root]))
        definition = repositories[name]
        self.assertEqual(["org.ngengine:meshoptimizer4j"], definition["artifacts"])
        self.assertEqual("publish.yml", definition["publisher_workflow"])
        self.assertEqual("build.yml", definition["validation_workflow"])

        source = Path(__file__).with_name("libs.versions.toml").read_text()
        catalog = tomllib.loads(source)
        for alias, key in [(name, name), (name + "-snapshot", name + "Snapshot")]:
            entry = catalog["libraries"][alias]
            self.assertEqual(definition["artifacts"][0], entry["module"])
            self.assertEqual(key, entry["version"]["ref"])
        updated = update_versions(source, definition["catalog_keys"], "99.0.0")
        versions = tomllib.loads(updated)["versions"]
        self.assertEqual("99.0.0", versions[name])
        self.assertEqual(catalog["versions"][name + "Snapshot"], versions[name + "Snapshot"])

    def test_box3d_and_ngegl_ship_once_without_becoming_engine_dependencies(self):
        manifest = load_manifest(Path(__file__).with_name("release-train.toml"))
        repositories = manifest["repositories"]
        root = manifest["root"]
        order = order_repositories(repositories, root)
        self.assertEqual(set(repositories), set(order))
        source = Path(__file__).with_name("libs.versions.toml").read_text()
        catalog = tomllib.loads(source)
        for repo, count in (("box3d4j", 2), ("ngegl", 14)):
            with self.subTest(repo=repo):
                definition = repositories[repo]
                self.assertEqual(1, order.count(repo))
                self.assertLess(order.index(repo), order.index(root))
                self.assertNotIn(repo, repositories[root]["depends_on"])
                self.assertNotIn(repo, catalog_pin_bindings(repositories[root]))
                self.assertEqual(count, len(set(definition["artifacts"])))
                modules = {":".join(a.split(":")[:2]) for a in definition["artifacts"]}
                for key in (repo, repo + "Snapshot"):
                    published = {entry["module"] for entry in catalog["libraries"].values()
                                 if isinstance(entry, dict) and entry.get("version", {}).get("ref") == key}
                    self.assertEqual(modules, published)
                seed = definition["seed_version"]
                updated = tomllib.loads(update_versions(source, definition["catalog_keys"], seed))
                self.assertEqual(seed, updated["versions"][repo])
                self.assertEqual(seed + "-SNAPSHOT", updated["versions"][repo + "Snapshot"])

    def test_first_candidate_does_not_block_unrelated_direct_releases(self):
        library = dict(branch="main", artifacts=["org.ngengine:library"], catalog_keys=["library"],
                       publisher_workflow="publish.yml", seed_version="0.1.0")
        engine = dict(branch="next2", artifacts=["org.ngengine:engine"], catalog_keys=["engine"],
                      publisher_workflow="build.yml", additional_repositories=["library"])
        cfg = {"root": "engine", "repositories": {"engine": engine, "library": library}}
        catalog = {"library": "0.1.0-SNAPSHOT"}
        with mock.patch("release_train.branch_sha", return_value="a" * 40), \
                mock.patch("release_train.read_catalog", return_value=catalog), \
                mock.patch("release_train.api", return_value=None), \
                mock.patch("release_train.central_has_any", return_value=False):
            candidate = build_plan(cfg, None, {}, candidate=True, exclude_root=True)["repositories"][0]
            self.assertEqual(("library", "release", "0.1.0"),
                             (candidate["repo"], candidate["decision"], candidate["proposed"]))
            direct = build_plan(cfg, "0.3.0", {}, exclude_root=True)
            self.assertEqual("skip", direct["repositories"][0]["decision"])
            self.assertFalse(direct["blockers"])
            with mock.patch.dict(catalog, library="0.1.0"):
                self.assertTrue(build_plan(cfg, "0.3.0", {}, exclude_root=True)["blockers"])
            explicit = build_plan(cfg, "0.3.0", {"library": "0.1.0"}, exclude_root=True)
            self.assertEqual("blocked", explicit["repositories"][0]["decision"])
            engine["depends_on"] = engine.pop("additional_repositories")
            required = build_plan(cfg, "0.3.0", {}, exclude_root=True)
            self.assertEqual("blocked", required["repositories"][0]["decision"])

    def test_lnurl_build_uses_the_published_platforms_pin(self):
        repositories = load_manifest(Path(__file__).with_name("release-train.toml"))["repositories"]
        self.assertIn("nge-platforms", order_repositories(repositories, "lnurl4j")[:-1])
        source = '[versions]\nngePlatform = "0.2.4"\nngePlatformSnapshot = "0.3.0-SNAPSHOT"\nbech32 = "1.2.1"\n'
        updated = align_catalog_pins(source, catalog_pin_bindings(repositories["lnurl4j"]),
                                     {"ngePlatform": "0.3.0", "bech32": "1.2.2"})
        self.assertEqual(source.replace("0.2.4", "0.3.0").replace("1.2.1", "1.2.2"), updated)

    def test_malformed_graph_fails_closed(self):
        for manifest in ({"A": {"depends_on": ["B"]}}, {"A": {"depends_on": ["A"]}},
                         {"A": {"pin_keys": ["unowned"]}},
                         {"A": {"catalog_keys": ["shared"]}, "B": {"catalog_keys": ["shared"]}}):
            with self.assertRaises(TrainError):
                order_repositories(manifest, "A")

    def test_catalog_coverage_checks_version_owners_and_artifacts(self):
        repositories = {
            "engine": {"artifacts": ["org.ngengine:core"], "catalog_keys": ["engine"],
                       "pin_aliases": {"myLibrary": "library"}, "depends_on": ["compiler"]},
            "library": {"artifacts": ["org.ngengine:library:aar"], "catalog_keys": ["library"]},
            "compiler": {"artifacts": ["org.ngengine.compiler:org.ngengine.compiler.gradle.plugin:pom"],
                         "catalog_keys": ["compiler"]},
            "isolated": {"artifacts": ["org.ngengine:isolated"], "catalog_keys": ["isolated"]},
        }
        graph = set(order_repositories(repositories, "engine"))
        catalog = '''
[libraries]
own = { module = "org.ngengine:core", version.ref = "engine" }
supported = { module = "org.ngengine:library", version.ref = "myLibrarySnapshot" }
external = "org.jmonkeyengine:native-directories:0.1.1"

[plugins]
compiler = { id = "org.ngengine.compiler", version.ref = "compiler" }
'''
        self.assertEqual([], catalog_coverage_issues(catalog, "engine", repositories, graph))
        broken = catalog.replace('[plugins]', '''
hardcoded = "org.ngengine:hardcoded:0.1.0"
unconnected = { module = "org.ngengine:isolated", version.ref = "isolated" }
unchecked = { group = "org.ngengine", name = "new-library-part", version.ref = "library" }

[plugins]
new-plugin = { id = "org.ngengine.new", version.ref = "unknown" }
''')
        self.assertEqual([
            "libraries.hardcoded: org.ngengine:hardcoded has no audited version owner",
            "libraries.unchecked: org.ngengine:new-library-part is missing from library's publication checks",
            "libraries.unconnected: isolated is outside the release graph",
            "plugins.new-plugin: org.ngengine.new:org.ngengine.new.gradle.plugin has no audited version owner",
        ], catalog_coverage_issues(broken, "engine", repositories, graph))

    def test_dry_run_blocks_a_new_internal_alias_even_when_engine_is_unchanged(self):
        cfg = {"root": "ngengine", "repositories": {"ngengine": {
            "audit_catalog": True, "branch": "next2", "artifacts": ["org.ngengine:nge-core"],
            "catalog_keys": ["ngengine"],
        }}}
        fixture = '[libraries]\nnewLib = { module = "org.ngengine:new-lib", version.ref = "unmapped" }\n'
        document = {"type": "file", "encoding": "base64", "content": base64.b64encode(fixture.encode()).decode()}
        with mock.patch("release_train.branch_sha", return_value="a" * 40), \
                mock.patch("release_train.git_tag_sha", return_value="a" * 40), \
                mock.patch("release_train.central_has", return_value=True), \
                mock.patch("release_train.read_catalog", return_value={"ngengine": "0.2.0"}), \
                mock.patch("release_train.api", side_effect=[{"tag_name": "0.2.0"}, document]) as api:
            plan = build_plan(cfg, "0.3.0", {})
            self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))
            self.assertIn("newLib", plan["blockers"][0])
            api.reset_mock()
            with self.assertRaisesRegex(TrainError, "nothing was dispatched"):
                execute(None, {"plan": plan}, 5)
            api.assert_not_called()

    def test_marketplace_marker_only_requires_its_pom(self):
        self.assertEqual({"test/org/example/0.1.0/example-0.1.0.pom"},
                         artifact_paths("test.org:example:pom", "0.1.0"))

    def test_engine_legacy_baseline_does_not_exempt_runtime_modules_or_plugins(self):
        engine = load_manifest(Path(__file__).with_name("release-train.toml"))["repositories"]["ngengine"]
        self.assertEqual(["org.ngengine:jme3-core", "org.ngengine:nge-core"], baseline_artifacts(engine, "0.2.0"))
        future = baseline_artifacts(engine, "0.3.0")
        self.assertEqual(engine["artifacts"], future)
        for module in ("jme3-lwjgl3", "jme3-basis-plugin", "jme3-nativeimage-plugin",
                       "nge-android", "nge-gui", "nge-nav", "nge-web", "nge-world2d"):
            self.assertIn(f"org.ngengine:{module}", future)
        self.assertEqual(2, sum(x.endswith(".gradle.plugin:pom") for x in future))

        available = mock.MagicMock()
        available.__enter__.return_value.status = 200

        def find(request, **_):
            if request.full_url.endswith("/nge-world2d-0.3.0.jar"):
                raise HTTPError(request.full_url, 404, "Missing runtime module", {}, None)
            return available

        with mock.patch("release_train.urllib.request.urlopen", side_effect=find):
            self.assertFalse(central_has(future, "0.3.0"))

    def test_transitive_compiler_and_parent_artifacts_are_required(self):
        repositories = load_manifest(Path(__file__).with_name("release-train.toml"))["repositories"]
        for module in ("jso-apis", "jso-impl", "metaprogramming-impl", "relocated-libs-asm", "tooling"):
            self.assertIn(f"org.ngengine:mokavm-{module}", repositories["mokavm"]["artifacts"])
        self.assertIn("org.ngengine.chicory:chicory:pom", repositories["chicory"]["artifacts"])

    def test_angle_checks_every_native_classifier_and_deduplicates_the_pom(self):
        coords = load_manifest(Path(__file__).with_name("release-train.toml"))["repositories"]["angle-builder"]["artifacts"]
        available = mock.MagicMock()
        available.__enter__.return_value.status = 200
        with mock.patch("release_train.urllib.request.urlopen", return_value=available) as request:
            self.assertTrue(central_has(coords, "2026-05-09"))
        names = {call.args[0].full_url.rsplit("/", 1)[1] for call in request.call_args_list}
        stem = "angle-natives-2026-05-09"
        self.assertEqual({f"{stem}.pom", f"{stem}.jar"} | {
            f"{stem}-natives-{suffix}.jar" for suffix in
            ("linux", "linux-arm64", "windows", "windows-arm64", "macos", "macos-arm64")
        }, names)
        self.assertEqual(8, request.call_count)

        def find(request, **_):
            if request.full_url.endswith("-natives-windows-arm64.jar"):
                raise HTTPError(request.full_url, 404, "Missing classifier", {}, None)
            return available

        with mock.patch("release_train.urllib.request.urlopen", side_effect=find):
            self.assertFalse(central_has(coords, "2026-05-09"))
        with mock.patch("release_train.central_has", return_value=False) as exists:
            self.assertFalse(central_has_any(coords, "2026-05-09"))
        exists.assert_called_once_with(["org.ngengine:angle-natives:pom"], "2026-05-09")

    def test_central_backoff_is_read_only_and_respects_retry_after(self):
        limited = HTTPError("https://repo.maven.apache.org", 429, "Rate limited", {"Retry-After": "5"}, None)
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        with mock.patch("release_train.urllib.request.urlopen", side_effect=[limited, response]) as request, \
                mock.patch("release_train.time.sleep") as sleep:
            self.assertTrue(central_has(["org.ngengine:example-pom:pom"], "0.1.0"))
        self.assertTrue(all(call.args[0].method == "HEAD" for call in request.call_args_list))
        sleep.assert_called_once_with(5)

    def test_persistent_rate_limiting_is_not_treated_as_an_absent_artifact(self):
        limited = HTTPError("https://repo.maven.apache.org", 429, "Rate limited", {}, None)
        with mock.patch("release_train.urllib.request.urlopen", side_effect=limited) as request, \
                mock.patch("release_train.time.sleep") as sleep, \
                self.assertRaisesRegex(TrainError, r"Maven Central HTTP 429 .*example-0\.1\.0\.pom"):
            central_has(["org.ngengine:example:pom"], "0.1.0")
        self.assertEqual(6, request.call_count)
        self.assertEqual([2, 4, 8, 16, 32], [call.args[0] for call in sleep.call_args_list])

    def test_calendar_and_fork_revision_versions_sort_numerically(self):
        self.assertLess(version_core("2026-05-09"), version_core("2026-12-11"))
        self.assertLess(version_core("0.24.1.nge9"), version_core("0.24.1.nge10"))
        self.assertLess(version_core("1.7.5-nge2"), version_core("1.7.5-nge3"))
        self.assertEqual(version_core("0.3"), version_core("0.3.0"))

    def test_native_version_preflight_uses_the_pinned_submodule_and_only_reads(self):
        wrapper, native = "a" * 40, "b" * 40
        definition = {"native_version_header": "jni/libdatachannel/include/rtc/version.h"}
        submodule = {"sha": native, "submodule_git_url": RTC_SUBMODULE_URL}
        header = {"content": base64.b64encode(b'#define RTC_VERSION "0.24.6"\n').decode(), "encoding": "base64"}
        with mock.patch("release_train.api", side_effect=[submodule, header, submodule, header]) as request:
            self.assertIn("bundled libdatachannel 0.24.6",
                          native_version_preflight("libdatachannel-java", definition, wrapper, "0.24.1.nge10"))
            self.assertIsNone(native_version_preflight("libdatachannel-java", definition, wrapper, "0.24.6.nge1"))
        self.assertEqual([
            mock.call(f"/repos/NostrGameEngine/libdatachannel-java/contents/jni/libdatachannel?ref={wrapper}", optional=True),
            mock.call(RTC_PUBLIC_HEADER + native, optional=True),
        ] * 2, request.call_args_list)
        with mock.patch("release_train.subprocess.run") as request, self.assertRaises(TrainError):
            api(RTC_PUBLIC_HEADER + native, {"content": "not allowed"}, method="PUT")
        request.assert_not_called()

    def test_dry_run_uses_read_only_and_marks_existing_as_skipped(self):
        cfg = {"root": "ngengine", "repositories": {
            "ngengine": {"branch": "next2", "artifacts": ["org.ngengine:nge-core"], "catalog_keys": ["ngengine"]}
        }}
        with mock.patch("release_train.branch_sha", return_value="a" * 40), \
                mock.patch("release_train.git_tag_sha", return_value="a" * 40), \
                mock.patch("release_train.central_has", return_value=True), \
                mock.patch("release_train.read_catalog", return_value={"ngengine": "0.2.0"}), \
                mock.patch("release_train.api", return_value={"tag_name": "0.2.0"}) as api:
            plan = build_plan(cfg, "0.3.0", {})
        self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))
        line, = plan["repositories"]
        self.assertEqual("skip", line["decision"])
        self.assertEqual("0.2.0", line["proposed"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            show_plan(plan)
        self.assertIn("No new commits", output.getvalue())

    def test_execute_never_dispatches_a_plan_with_blockers(self):
        for plan in ({"repositories": [{"decision": "blocked"}]},
                     {"repositories": [{"decision": "waiting"}]},
                     {"repositories": [{"decision": "skip"}], "blockers": ["stale pin"]}):
            with mock.patch("release_train.api") as api, self.assertRaises(TrainError):
                execute(None, {"plan": plan}, 10)
            api.assert_not_called()

    def test_dry_run_checks_pins_using_each_planned_dependency_release(self):
        dependency = {
            "branch": "master", "artifacts": ["org.ngengine:library"], "catalog_keys": ["library"],
            "publisher_workflow": "build.yml",
        }
        engine = {
            "branch": "next2", "artifacts": ["org.ngengine:engine"], "catalog_keys": ["engine"],
            "publisher_workflow": "build.yml", "pin_aliases": {"engineLibrary": "library"},
        }
        cfg = {"root": "engine", "repositories": {"library": dependency, "engine": engine}}
        source = "a" * 40
        path = f"/repos/NostrGameEngine/engine/contents/gradle/libs.versions.toml?ref={source}"

        for pin, expected in (("0.3.0", "release"), ("0.4.0", "blocked"),
                              (None, "blocked"), ("0.3.0", "waiting")):
            fixture = "[versions]\n" + (f'engineLibrary = "{pin}"\n' if pin else "")

            def read(url, *, optional=False):
                if url.endswith("/releases/latest"):
                    return {"tag_name": "0.2.0"}
                if "/compare/" in url:
                    return {"status": "ahead", "ahead_by": 1, "files": [{"filename": "src/Main.java"}]}
                if url.endswith("/git/ref/tags/0.3.0"):
                    return None
                self.assertEqual(path, url)
                return {"type": "file", "encoding": "base64",
                        "content": base64.b64encode(fixture.encode()).decode()}

            def blocker(repo, definition, sha):
                return "Release workflow is not installed" if repo == "library" and expected == "waiting" else None

            with self.subTest(pin=pin, expected=expected), mock.patch("release_train.branch_sha", return_value=source), \
                    mock.patch("release_train.git_tag_sha", return_value="b" * 40), \
                    mock.patch("release_train.central_has", return_value=True), \
                    mock.patch("release_train.central_has_any", return_value=False), \
                    mock.patch("release_train.workflow_blocker", side_effect=blocker), \
                    mock.patch("release_train.read_catalog", return_value={"library": "0.2.0", "engine": "0.2.0"}), \
                    mock.patch("release_train.api", side_effect=read) as request:
                before, after = build_plan(cfg, "0.3.0", {})["repositories"]
                self.assertEqual(("engine", expected), (after["repo"], after["decision"]))
                if expected == "blocked":
                    self.assertIn("Catalog alignment would fail", after["reason"])
                if expected == "waiting":
                    self.assertEqual(("library", "blocked"), (before["repo"], before["decision"]))
                    self.assertEqual("Waiting for library", after["reason"])
                    self.assertFalse(any(call.args[0] == path for call in request.call_args_list))
                else:
                    self.assertEqual(("library", "release"), (before["repo"], before["decision"]))
                    request.assert_any_call(path, optional=True)
                self.assertTrue(all(len(call.args) == 1 for call in request.call_args_list))

    def test_inactive_publisher_blocks_releasing_without_writing(self):
        with mock.patch("release_train.api", side_effect=[
                {"state": "active"}, {"path": "release-train.yml"}, {"state": "disabled_inactivity"}]) as api:
            blocker = workflow_blocker("bolt11", {"publisher_workflow": "build.yml"}, "b" * 40)
        self.assertIn("Publisher workflow is not active", blocker)
        self.assertIn("disabled_inactivity", blocker)
        self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))

    def test_workflow_preflight_requires_the_receipt_and_a_validated_branch(self):
        active = {"state": "active"}
        file = {"type": "file"}
        publisher = {"publisher_workflow": "build.yml", "validation_workflow": "check.yml"}
        with mock.patch("release_train.api", side_effect=[active, file, active, file, None]):
            self.assertIn("Catalog receipt workflow is not installed",
                          workflow_blocker("bolt11", publisher, "a" * 40))
        with mock.patch("release_train.api", side_effect=[active, file, active, file, active, active, None]):
            self.assertIn("Catalog validation workflow is absent",
                          workflow_blocker("bolt11", publisher, "a" * 40))
        with mock.patch("release_train.api", side_effect=[active, file, active, file, active, active, file]):
            self.assertIsNone(workflow_blocker("bolt11", publisher, "a" * 40))

    def test_resume_waits_for_the_publisher_and_catalog_without_dispatching_twice(self):
        commit, before, after = "a" * 40, "b" * 40, "c" * 40
        row = dict(repo="ngengine", decision="release", branch="next2", proposed="0.3.0",
                   artifacts=["org.ngengine:nge-core"], catalog_keys=["ngengine"], publisher_workflow="main.yml")
        record = dict(relay_run=42, catalog_sha=before)
        state = dict(id="0123abcdef45", plan={"repositories": [row]}, catalog=before,
                     progress={"ngengine": record})
        release = dict(draft=False, prerelease=False, body=f"Release train 0123abcdef45-ngengine; catalog {before}.")
        success = dict(status="completed", conclusion="success", event="release", head_branch="0.3.0", head_sha=commit)
        relay_success = dict(status="completed", conclusion="success", event="workflow_dispatch",
                             display_title="Dispatch 0123abcdef45-ngengine")

        def wait(check, deadline, description, **_):
            value = check()
            if not value:
                value = check()
            self.assertTrue(value, description)
            return value

        with mock.patch("release_train.api", side_effect=[relay_success, release, {"workflow_runs": [success]}, {}]) as api, \
                mock.patch("release_train.git_tag_sha", return_value=commit), \
                mock.patch("release_train.central_has", return_value=True), \
                mock.patch("release_train.branch_sha", side_effect=[before, after]), \
                mock.patch("release_train.read_catalog", side_effect=[{"ngengine": "0.2.0"}, {"ngengine": "0.3.0"}]), \
                mock.patch("release_train.wait_for", side_effect=wait), mock.patch("release_train.save_state"), \
                contextlib.redirect_stdout(io.StringIO()):
            execute(None, state, 10)
        writes = [call.args[0] for call in api.call_args_list if len(call.args) > 1]
        self.assertEqual(["/repos/NostrGameEngine/libs.catalog/actions/workflows/record-release-train.yml/dispatches"], writes)
        self.assertTrue(record["finished"])
        self.assertEqual(after, state["catalog"])

    def test_receipt_rejects_a_publisher_run_for_another_tag_at_the_same_commit(self):
        repo, sha = "library", "a" * 40
        payload = dict(version="0.3.0", source_sha=sha, train_id="0123abcdef45-library", catalog_sha="b" * 40)
        release = dict(draft=False, prerelease=False,
                       body=f"Release train {payload['train_id']}; catalog {payload['catalog_sha']}.")
        older_publisher = dict(status="completed", conclusion="success", event="release",
                               head_branch="0.2.0", head_sha=sha)
        with mock.patch("release_train_workflow.api", side_effect=[release, None]), \
                mock.patch("release_train_workflow.git_tag_sha", return_value=sha), \
                mock.patch("release_train.api", return_value={"workflow_runs": [older_publisher]}), \
                mock.patch("release_train_workflow.central_has") as central, \
                self.assertRaisesRegex(TrainError, "publisher has not succeeded"):
            record_publication(repo, {"publisher_workflow": "publish.yml"}, payload)
        central.assert_not_called()

    def test_downstream_dispatch_requires_central_and_updated_catalog_after_resume(self):
        version = "0.3.0"
        before, middle, after = "a" * 40, "b" * 40, "c" * 40
        library, engine = "library", "ngengine"
        candidates = [dict(repo=repo, decision="release", branch="main", proposed=version,
                           artifacts=[f"org.ngengine:{repo}"], catalog_keys=[repo],
                           workflow="release-train.yml", publisher_workflow="publish.yml", head=letter * 40)
                      for repo, letter in [(library, "d"), (engine, "e")]]
        state = dict(id="0123abcdef45", plan={"repositories": [candidates[0],
                     {"repo": "unchanged", "decision": "skip"}, candidates[1]]}, catalog=before, progress={})
        success = dict(status="completed", conclusion="success")
        dispatches, central_checks = {}, []
        catalog = {"sha": before}
        pins = {before: {}, middle: {library: version}, after: {library: version, engine: version}}
        publishers, central = set(), set()
        published_sha = "f" * 40

        def branch_sha(repo, branch):
            self.assertEqual("main", branch)
            if repo == "libs.catalog":
                return catalog["sha"]
            return next(row["head"] for row in candidates if row["repo"] == repo)

        def api(path, payload=None, **_):
            _, _, _, repo, suffix = path.split("/", 4)
            if suffix == "actions/workflows/dispatch-release-train.yml/dispatches":
                self.assertEqual("libs.catalog", repo)
                inputs = payload["inputs"]
                target = inputs["repository"]
                self.assertNotIn(target, dispatches)
                if target == engine:
                    self.assertIn(library, central_checks)
                    self.assertEqual(middle, inputs["catalog_sha"])
                dispatches[target] = inputs
                return {"workflow_run_id": len(dispatches)}
            if suffix.startswith("actions/runs/"):
                self.assertEqual("libs.catalog", repo)
                inputs = list(dispatches.values())[int(suffix.rsplit("/", 1)[-1]) - 1]
                return dict(success, event="workflow_dispatch", display_title="Dispatch " + inputs["train_id"])
            if suffix == f"releases/tags/{version}":
                inputs = dispatches[repo]
                body = f"Release train {inputs['train_id']}; catalog {inputs['catalog_sha']}."
                return dict(draft=False, prerelease=False, body=body)
            if suffix.startswith("actions/workflows/publish.yml/runs?"):
                runs = [dict(success, event="release", head_branch="0.2.0", head_sha=published_sha)]
                if repo in publishers:
                    runs.append(dict(success, event="release", head_branch=version, head_sha=published_sha))
                return {"workflow_runs": runs}
            if suffix == "actions/workflows/record-release-train.yml/dispatches":
                self.assertEqual("libs.catalog", repo)
                self.assertIn(payload["inputs"]["repository"], central)
                return None
            self.fail(f"Unexpected API call: {path}")

        def central_has(artifacts, tag):
            self.assertEqual(version, tag)
            artifact, = artifacts
            repo = artifact.split(":")[1]
            central_checks.append(repo)
            return repo in central

        def wait_once(check, deadline, description, **_):
            result = check()
            if not result:
                raise TrainError(f"Timed out waiting for {description}")
            return result

        with TemporaryDirectory() as directory, mock.patch("release_train.api", side_effect=api), \
                mock.patch("release_train.branch_sha", side_effect=branch_sha), \
                mock.patch("release_train.git_tag_sha", return_value=published_sha), \
                mock.patch("release_train.central_has", side_effect=central_has), \
                mock.patch("release_train.read_catalog", side_effect=pins.__getitem__), \
                mock.patch("release_train.wait_for", side_effect=wait_once), contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "train.json"
            with self.assertRaisesRegex(TrainError, "publisher and Maven Central"):
                execute(path, state, 10)
            self.assertEqual([library], list(dispatches))
            self.assertEqual([], central_checks)

            publishers.update((library, engine))
            with self.assertRaisesRegex(TrainError, "Maven Central"):
                execute(path, json.loads(path.read_text(encoding="utf-8")), 10)
            self.assertEqual([library], list(dispatches))

            central.add(library)
            with self.assertRaisesRegex(TrainError, "catalog update"):
                execute(path, json.loads(path.read_text(encoding="utf-8")), 10)
            self.assertEqual([library], list(dispatches))

            catalog["sha"] = middle
            with self.assertRaisesRegex(TrainError, "Maven Central"):
                execute(path, json.loads(path.read_text(encoding="utf-8")), 10)
            self.assertEqual([library, engine], list(dispatches))

            central.add(engine)
            catalog["sha"] = after
            execute(path, json.loads(path.read_text(encoding="utf-8")), 10)
            finished = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(after, finished["catalog"])
            self.assertTrue(all(row["finished"] for row in finished["progress"].values()))

    def test_relay_does_not_accept_unregistered_repositories_or_shell_input(self):
        request = dict(RELEASE_REPOSITORY="nge-platforms", RELEASE_TRAIN_ID="0123abcdef45-nge-platforms",
                       RELEASE_VERSION="0.3.0", SOURCE_SHA="a" * 40, CATALOG_SHA="b" * 40)
        self.assertEqual("nge-platforms", validated_request(request)[0])
        for change in ({"RELEASE_REPOSITORY": "unregistered"},
                       {"RELEASE_VERSION": "0.3.0\nmalformed"},
                       {"SOURCE_SHA": "HEAD"}):
            with self.assertRaises(TrainError):
                validated_request(request | change)

    def test_receipt_updates_only_version_values_and_preserves_comments(self):
        source = '[versions]\nngePlatform = "0.2.6" # Stable\nother = "8.0.0"\n\n[libraries]\nx = "x:y:1"\n'
        self.assertEqual(source.replace("0.2.6", "0.3.0"), update_versions(source, ["ngePlatform"], "0.3.0"))
        with self.assertRaises(TrainError):
            update_versions(source, ["ngePlatform"], "0.2.5")
        with self.assertRaises(TrainError):
            update_versions(source, ["ngePlatformSnapshot"], "0.3.0")
        timestamped = source.replace("0.2.6", "0.3.0-20261020.203124-146")
        self.assertEqual(source.replace("0.2.6", "0.3.0"), update_versions(timestamped, ["ngePlatform"], "0.3.0"))


if __name__ == "__main__":
    unittest.main()
