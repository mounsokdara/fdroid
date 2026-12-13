import datetime
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

token_page = "https://gitlab.com/-/user_settings/personal_access_tokens?state=active&sort=expires_asc"
source_repo = "https://github.com/mounsokdara/video-player"
recipe_path = "metadata/com.mounsokdara.video_player.yml"
local_path = "fdroid/" + recipe_path
project_url = "https://gitlab.com/api/v4/projects/mounsokdara%2Ffdroid"
gitlab_token = os.environ.get("gitlab_token", "")


def log(message, level=""):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
    print(f"::{level}::{message}" if level else f"[{stamp}] {message}", flush=True)


def fail(message):
    log(message, "error")
    sys.exit(1)


def token_error(reason):
    fail(f"GitLab token {reason}. Revoke it at {token_page} then make a new one with api scope and save it as the gitlab_token secret")


def gitlab(url, payload=None, allow_missing=False):
    headers = {"PRIVATE-TOKEN": gitlab_token, "Content-Type": "application/json"}
    body = json.dumps(payload).encode() if payload else None
    log(f"GitLab {'POST' if payload else 'GET'} {url}")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            token_error(f"is expired, revoked, missing permission (HTTP {error.code})")
        if error.code == 404 and allow_missing:
            return None
        fail(f"GitLab HTTP {error.code}: {error.read().decode()[:300]}")


def check_token():
    if not gitlab_token:
        token_error("is missing")
    info = json.loads(gitlab("https://gitlab.com/api/v4/personal_access_tokens/self"))
    if not info.get("active") or info.get("revoked"):
        token_error("is not active")
    if info.get("expires_at"):
        days_left = (datetime.date.fromisoformat(info["expires_at"]) - datetime.date.today()).days
        if days_left <= 7:
            log(f"GitLab token expires in {days_left} days, replace it at {token_page}", "warning")
        else:
            log(f"GitLab token ok, {days_left} days left")


def latest_release():
    tag = os.environ.get("release_tag", "")
    if not tag:
        with urllib.request.urlopen(source_repo + "/releases/latest", timeout=60) as response:
            tag = response.geturl().rsplit("/", 1)[-1]
    if not re.fullmatch(r"v[0-9.]+", tag):
        fail(f"Unexpected release tag {tag!r}")
    refs = subprocess.check_output(
        ["git", "ls-remote", source_repo + ".git", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], text=True
    ).split()
    if not refs:
        fail(f"Tag {tag} not found")
    commit = refs[-2]
    version_url = f"https://raw.githubusercontent.com/mounsokdara/video-player/{commit}/version.txt"
    with urllib.request.urlopen(version_url, timeout=60) as response:
        version_name, build_number = response.read().decode().strip().split("+")
    if tag != "v" + version_name:
        fail(f"Tag {tag} does not match version.txt {version_name}")
    log(f"Latest release {tag}, versionName {version_name}, build {build_number}, commit {commit}")
    return version_name, int(build_number), commit


def update_recipe(version_name, build_number, commit):
    with open(local_path) as handle:
        recipe = handle.read()
    old_code = int(re.search(r"^CurrentVersionCode: (\d+)$", recipe, re.M)[1])
    new_code = build_number * 10 + 3
    if new_code < old_code:
        fail(f"versionCode would go down from {old_code} to {new_code}")
    recipe = re.sub(r"(- versionName: )\S+", lambda m: m[1] + version_name, recipe)
    recipe = re.sub(r"(\n    versionCode: )(\d+)", lambda m: m[1] + str(build_number * 10 + int(m[2]) % 10), recipe)
    recipe = re.sub(r"(\n    commit: )\S+", lambda m: m[1] + commit, recipe)
    recipe = re.sub(r"(?m)^(CurrentVersion: ).*$", lambda m: m[1] + version_name, recipe)
    recipe = re.sub(r"(?m)^(CurrentVersionCode: ).*$", lambda m: m[1] + str(new_code), recipe)
    with open(local_path, "w") as handle:
        handle.write(recipe)
    log(f"Recipe updated, versionCode {old_code} to {new_code}")
    return recipe


def head_commit():
    return json.loads(gitlab(project_url + "/repository/commits/master"))["id"]


def push_recipe(recipe, version_name):
    file_url = f"{project_url}/repository/files/{urllib.parse.quote(recipe_path, safe='')}/raw?ref=master"
    remote = gitlab(file_url, allow_missing=True)
    if remote is not None and remote.decode() == recipe:
        log("GitLab already up to date")
        return head_commit()
    action = {"action": "create" if remote is None else "update", "file_path": recipe_path, "content": recipe}
    created = gitlab(
        project_url + "/repository/commits",
        {
            "branch": "master",
            "commit_message": f"Update Video Player to {version_name}",
            "author_name": "mounsokdara",
            "author_email": "mounsokdara@gmail.com",
            "actions": [action],
        },
    )
    commit_id = json.loads(created)["id"]
    log(f"GitLab updated to {version_name} in commit {commit_id}")
    return commit_id


finished = ("success", "failed", "canceled", "skipped", "manual")


def find_pipeline(commit_id):
    for attempt in range(20):
        found = json.loads(gitlab(f"{project_url}/pipelines?sha={commit_id}"))
        if found:
            return found[0]
        log(f"Waiting for a pipeline on {commit_id[:8]}")
        time.sleep(15)
    fail(f"No GitLab pipeline for {commit_id}")


def pipeline_jobs(pipeline_id):
    return json.loads(gitlab(f"{project_url}/pipelines/{pipeline_id}/jobs?per_page=100"))


def show_trace(job):
    raw = gitlab(f"{project_url}/jobs/{job['id']}/trace", allow_missing=True) or b""
    lines = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|\r", "", raw.decode(errors="replace")).splitlines()
    print(f"::group::{job['name']} ({job['status']})")
    stop_token = os.urandom(16).hex()
    print(f"::stop-commands::{stop_token}")
    print("\n".join(lines), flush=True)
    print(f"::{stop_token}::")
    print("::endgroup::", flush=True)
    if job["status"] == "failed":
        problems = [line for line in lines if re.search(r"ERROR|WARNING|differ|DOES NOT VERIFY", line)]
        log(f"{job['name']} failed: {job['web_url']}", "error")
        for line in problems[-8:]:
            log(f"{job['name']}: {line[-300:]}", "error")


def follow(commit_id):
    pipeline = find_pipeline(commit_id)
    log(f"Following {pipeline['web_url']}")
    seen = {}
    deadline = time.time() + 80 * 60
    while True:
        status = json.loads(gitlab(f"{project_url}/pipelines/{pipeline['id']}"))["status"]
        for job in pipeline_jobs(pipeline["id"]):
            if seen.get(job["id"]) != job["status"]:
                seen[job["id"]] = job["status"]
                log(f"Job {job['name']}: {job['status']}")
        if status in finished:
            break
        if time.time() > deadline:
            fail(f"Pipeline still {status} after 80 minutes: {pipeline['web_url']}")
        time.sleep(45)
    for job in pipeline_jobs(pipeline["id"]):
        show_trace(job)
    if status != "success":
        fail(f"GitLab pipeline {status}: {pipeline['web_url']}")
    log("GitLab pipeline passed", "notice")


def main():
    check_token()
    if sys.argv[1:] == ["follow"]:
        follow(os.environ.get("gitlab_commit") or head_commit())
        return
    release_name, release_build, release_commit = latest_release()
    commit_id = push_recipe(update_recipe(release_name, release_build, release_commit), release_name)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a") as handle:
            handle.write(f"gitlab_commit={commit_id}\n")


try:
    main()
except Exception as error:
    traceback.print_exc()
    fail(f"{type(error).__name__}: {error}")
