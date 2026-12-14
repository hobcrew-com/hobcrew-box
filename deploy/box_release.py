"""Only prepare a Hermes pin change, or merge the exact tested change."""
import base64
import json
import os
import re
import subprocess
import urllib.request

REPO = "hobcrew-com/hobcrew-box"
PIN = re.compile(r"^FROM nousresearch/hermes-agent:v(\d+\.\d+\.\d+)-desktop AS pinned$", re.M)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def version(value):
    require(re.fullmatch(r"(?:0|[1-9]\d{0,6})(?:\.(?:0|[1-9]\d{0,6})){2}", value), "Expected a stable version")
    return tuple(map(int, value.split(".")))


def change(source, hermes):
    old = PIN.findall(source)
    require(len(old) == 1 and version(hermes) > version(old[0]), "Not a single forward Hermes change")
    return PIN.sub(f"FROM nousresearch/hermes-agent:v{hermes}-desktop AS pinned", source)


def api(path, method="GET", **body):
    cmd = ["gh", "api", f"repos/{REPO}/{path}", "-X", method]
    if body:
        cmd.extend(["--input", "-"])
    return json.loads(subprocess.check_output(cmd, input=json.dumps(body).encode() if body else None))


def file(ref):
    item = api("contents/Dockerfile?ref=" + ref)
    return base64.b64decode(item["content"]).decode(), item["sha"]


def validate(pr, head, branch, master):
    require(pr["base"]["ref"] == "master" and pr["head"]["repo"]["full_name"] == REPO, "Unexpected repository")
    require(pr["head"]["ref"] == branch and pr["head"]["sha"] == head, "Unreviewed revision")
    require(pr["state"] == "open" and not pr["draft"] and pr["changed_files"] == 1, "Invalid pull request")
    require(pr["base"]["sha"] == master and api("commits/" + head)["parents"][0]["sha"] == master,
            "Base changed, prepare a new revision")
    runs = api("actions/workflows/image.yml/runs?event=pull_request&head_sha=" + head)["workflow_runs"]
    require(runs and runs[0]["conclusion"] == "success" and runs[0]["head_sha"] == head, "Image checks have not passed")


def main():
    hermes, box = os.environ["HERMES"], os.environ["BOX"]
    version(hermes)
    version(box)
    branch = "automation/hermes-" + hermes + "-box-" + box
    title = f"Update Hermes Agent to {hermes} for HobCrew Box {box}"
    latest = version(api("releases/latest")["tag_name"].removeprefix("v"))
    require(version(box) == (*latest[:2], latest[2] + 1), "Unexpected Box patch")
    with urllib.request.urlopen("https://hub.docker.com/v2/repositories/nousresearch/hermes-agent/tags/v"
                                + hermes + "-desktop", timeout=15) as result:
        require(json.load(result)["digest"] == os.environ["DESKTOP"], "Desktop image changed")
    master = api("git/ref/heads/master")["object"]["sha"]
    source, blob = file(master)
    target = change(source, hermes)
    if os.environ["MODE"] == "prepare":
        if api(f"pulls?state=open&head=hobcrew-com:{branch}&base=master"):
            return
        if not api("git/matching-refs/heads/" + branch):
            api("git/refs", "POST", ref="refs/heads/" + branch, sha=master)
        existing, _ = file(branch)
        if existing == source:
            api("contents/Dockerfile", "PUT", branch=branch, message=title,
                content=base64.b64encode(target.encode()).decode(), sha=blob)
        else:
            require(existing == target, "Unexpected branch contents")
        api("pulls", "POST", base="master", head=branch, title=title,
            body="Automated Hermes desktop update. Approval and publication are managed by HobCrew.")
        return

    number, head = os.environ["PR_NUMBER"], os.environ["HEAD_SHA"]
    require(os.environ["MODE"] == "publish" and number.isdigit() and re.fullmatch("[a-f0-9]{40}", head), "Invalid approval")
    pr = api("pulls/" + number)
    validate(pr, head, branch, master)
    require(file(head)[0] == target, "The approved diff must change only the Hermes pin")
    require(not api("git/matching-refs/tags/v" + box), "Tag already exists")
    merged = api(f"pulls/{number}/merge", "PUT", sha=head, merge_method="squash", commit_title=title)
    require(merged["merged"], "Merge failed")
    revision = merged["sha"]
    require(file(revision)[0] == target and api("commits/" + revision)["parents"][0]["sha"] == master, "Concurrent merge")
    api("git/refs", "POST", ref="refs/tags/v" + box, sha=revision)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("revision=" + revision, file=out)


if __name__ == "__main__":
    main()
