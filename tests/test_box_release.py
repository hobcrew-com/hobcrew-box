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
