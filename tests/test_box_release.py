import unittest
from unittest.mock import patch
from deploy.box_release import change, validate, version, REPO


class ReleaseTests(unittest.TestCase):
    def test_only_desktop_pin_changes(self):
        old = "FROM nousresearch/hermes-agent:v1.0.9-desktop AS pinned\nRUN true\n"
        self.assertEqual(change(old, "1.0.10"), old.replace("1.0.9", "1.0.10"))
        for bad in ["1.0.9", "1.0.8", "1.0.11-rc.2", "latest", "1.0.10\nRUN bad"]:
            with self.assertRaises(ValueError):
                change(old, bad)
        with self.assertRaises(ValueError):
            change(old * 2, "2.0.0")
        with self.assertRaises(ValueError):
            version("1.00.3")

    @patch("deploy.box_release.api")
    def test_exact_revision_and_ci(self, api):
        pr = dict(base=dict(ref="master", sha="base"), head=dict(repo=dict(full_name=REPO), ref="branch", sha="head"),
                  state="open", draft=False, changed_files=1)
        for override in [dict(changed_files=2), dict(draft=True), dict(head=dict(pr["head"], sha="edited"))]:
            with self.assertRaises(ValueError):
                validate({**pr, **override}, "head", "branch", "base")
        for result in ["failure", "success"]:
            api.side_effect = [dict(parents=[dict(sha="base")]), dict(workflow_runs=[dict(head_sha="head", conclusion=result)])]
            if result == "failure":
                with self.assertRaises(ValueError):
                    validate(pr, "head", "branch", "base")
            else:
                validate(pr, "head", "branch", "base")

    def test_prepare_through_tag_with_no_external_writes(self):
        import base64
        import io
        import os
        import tempfile
        from pathlib import Path
        from deploy.box_release import main

        source = Path("Dockerfile").read_text()
        # The candidate is synthetic. No upstream release needs to be pending.
        head = "b" * 40
        candidate = "9999999.0.0"
        branch = "automation/hermes-" + candidate + "-box-1.0.1"
        files = {"base": source}
        writes = []

        def github(path, method="GET", **body):
            if method != "GET":
                writes.append((method, path))
            if path == "releases/latest":
                return dict(tag_name="v1.0.0")
            if path == "git/ref/heads/master":
                return dict(object=dict(sha="base"))
            if path.startswith("contents/") and method == "GET":
                data = files[path.split("=", 1)[1]].encode()
                return dict(content=base64.b64encode(data).decode(), sha="blob")
            if path.startswith(("git/matching-refs/", "pulls?")):
                return []
            if path == "git/refs":
                if body["ref"] == "refs/heads/" + branch:
                    files[branch] = files[body["sha"]]
                else:
                    self.assertEqual(body, dict(ref="refs/tags/v1.0.1", sha="merge"))
                return {}
            if path == "contents/Dockerfile":
                files[head] = base64.b64decode(body["content"]).decode()
                return {}
            if path == "pulls":
                return dict(number=7)
            if path == "pulls/7":
                return dict(base=dict(ref="master", sha="base"), head=dict(repo=dict(full_name=REPO),
                            ref=branch, sha=head), state="open", draft=False, changed_files=1)
            if path.startswith("commits/"):
                return dict(parents=[dict(sha="base")])
            if path.startswith("actions/workflows/"):
                return dict(workflow_runs=[dict(head_sha=head, conclusion="success")])
            if path == "pulls/7/merge":
                files["merge"] = files[body["sha"]]
                return dict(merged=True, sha="merge")
            self.fail(path)

        with tempfile.TemporaryDirectory() as tmp, patch("deploy.box_release.api", github), \
                patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b'{"digest":"test"}')), \
                patch("subprocess.check_output", side_effect=AssertionError("unexpected external command")), \
                patch.dict(os.environ, HERMES=candidate, BOX="1.0.1", DESKTOP="test", MODE="prepare",
                           GITHUB_OUTPUT=tmp + "/out", HEAD_SHA=head, PR_NUMBER="7"):
            main()
            os.environ["MODE"] = "publish"
            main()
            self.assertEqual(Path(tmp + "/out").read_text(), "revision=merge\n")
        self.assertEqual(writes, [("POST", "git/refs"), ("PUT", "contents/Dockerfile"), ("POST", "pulls"),
                                  ("PUT", "pulls/7/merge"), ("POST", "git/refs")])

    def test_rehearsal_is_read_only_and_shares_the_image_tests(self):
        from pathlib import Path
        workflows = Path(".github/workflows")
        check = (workflows / "box-check.yml").read_text()
        standalone = Path(".github/actions/standalone/action.yml").read_text()
        build = Path(".github/actions/build-box/action.yml").read_text()
        image = (workflows / "image.yml").read_text()
        for source in [check, standalone, build]:
            for forbidden in ["packages: write", "docker push", "gh release create", "workflows/image.yml"]:
                self.assertNotIn(forbidden, source)
        for source in [check, image]:
            self.assertIn("uses: ./.github/actions/build-box", source)
            self.assertIn("uses: ./.github/actions/standalone", source)
        # A reusable workflow prefixes its job name and breaks the required check.
        self.assertIn("  standalone:\n    name: Standalone compatibility\n", image)
        self.assertIn("tests/standalone-vm.sh", standalone)
        self.assertEqual(standalone.count("      shell: bash"), standalone.count("      run: "))
        self.assertIn("docker push", image)
        self.assertNotIn("secrets.", build)
        self.assertEqual(build.count("      shell: bash"), build.count("      run: "))
