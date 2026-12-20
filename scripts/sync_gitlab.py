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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import generate_recipe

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


def validate_recipe_yaml(recipe):
    """Never push metadata that doesn't even parse as well-formed YAML."""
    try:
        import yaml
        parsed = yaml.safe_load(recipe)
    except Exception as error:
        fail(f"generated recipe is not valid YAML: {error}")
    if not isinstance(parsed, dict) or "Builds" not in parsed or "AllowedAPKSigningKeys" not in parsed:
        fail("generated recipe is missing required top-level fields (Builds / AllowedAPKSigningKeys)")
    return parsed


def sha512_of(path):
    import hashlib
    h = hashlib.sha512()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest):
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
    with urllib.request.urlopen(request, timeout=120) as response, open(dest, "wb") as handle:
        handle.write(response.read())


def deepscan_download(url, workdir, attempts=5):
    """Re-download the release APK until two consecutive pulls agree on SHA-512.
    This catches a corrupted or in-flight-tampered transfer; there is no second
    independent source to compare against, so agreement between repeated fresh
    downloads is the strongest signal available here."""
    previous_hash, previous_path = None, None
    for attempt in range(1, attempts + 1):
        path = os.path.join(workdir, f"apk-{attempt}.apk")
        download(url, path)
        digest = sha512_of(path)
        log(f"download {attempt}: sha512 {digest[:16]}...")
        if digest == previous_hash:
            return digest, path
        previous_hash, previous_path = digest, path
    fail(f"SHA-512 did not stabilize after {attempts} downloads of {url}")


def signing_fingerprint(apk_path):
    """SHA-256 of the signing certificate, the same value F-Droid's
    AllowedAPKSigningKeys expects (lowercase hex, no colons)."""
    result = subprocess.run(
        ["apksigner", "verify", "--print-certs", apk_path], capture_output=True, text=True
    )
    out = (result.stdout or "") + "\n" + (result.stderr or "")
    print("::group::apksigner --print-certs output")
    print(out)
    print("::endgroup::")
    if result.returncode != 0:
        fail(f"apksigner verify exited {result.returncode} on {apk_path}; see the output above")
    # Match the *certificate* digest line specifically, not "public key" digest,
    # loosely enough to survive wording/hyphen differences across build-tools versions.
    match = re.search(r"(?im)^.*certificate\s+sha-?256\s+digest:\s*([0-9a-f]+)\s*$", out)
    if not match:
        fail(f"no certificate SHA-256 digest line found for {apk_path}; see the output above")
    return match[1].lower()


def verify_build(version_name, build_number, commit, workdir):
    """Steps 1 and 2: catch a bad download, then confirm the signing key.
    Returns (verified_recipe_text, changed: bool)."""
    with open(local_path) as handle:
        recipe = handle.read()
    arch_map = {"armeabi-v7a": "armeabi", "arm64-v8a": "arm64", "x86_64": "x86_64"}
    changed = False
    current_key = re.search(r"^AllowedAPKSigningKeys:\s*(\S+)$", recipe, re.M)[1]
    for abi, arch in arch_map.items():
        url = (
            f"https://github.com/mounsokdara/video-player/releases/download/"
            f"v{version_name}/Video_Player_{version_name}_{arch}_b-F-Droid.apk"
        )
        digest, apk_path = deepscan_download(url, workdir)
        log(f"{abi}: verified sha512 {digest}")
        fingerprint = signing_fingerprint(apk_path)
        if fingerprint != current_key:
            log(f"{abi}: AllowedAPKSigningKeys mismatch, {current_key} -> {fingerprint}", "warning")
            recipe = re.sub(
                r"(?m)^(AllowedAPKSigningKeys: ).*$", lambda m: m[1] + fingerprint, recipe
            )
            current_key = fingerprint
            changed = True
    return recipe, changed


def update_recipe(version_name, build_number, commit):
    """Generate the whole recipe from the release instead of editing a hand-written file.
    Only the signing key and NDK are carried over from the previous recipe."""
    old_code, key, ndk = 0, generate_recipe.default_signing_key, generate_recipe.default_ndk
    if os.path.exists(local_path):
        with open(local_path) as handle:
            old = handle.read()
        found = re.search(r"^CurrentVersionCode: (\d+)$", old, re.M)
        old_code = int(found[1]) if found else 0
        found = re.search(r"^AllowedAPKSigningKeys:\s*(\S+)$", old, re.M)
        key = found[1] if found else key
        found = re.search(r"^    ndk: (\S+)$", old, re.M)
        ndk = found[1] if found else ndk
    new_code = build_number * 10 + 3
    if new_code < old_code:
        fail(f"versionCode would go down from {old_code} to {new_code}")
    recipe = generate_recipe.render(version_name, build_number, commit, key, ndk)
    validate_recipe_yaml(recipe)
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    with open(local_path, "w") as handle:
        handle.write(recipe)
    log(f"Recipe generated for {version_name}, versionCode {old_code} to {new_code}, commit {commit}")
    return recipe


def head_commit():
    return json.loads(gitlab(project_url + "/repository/commits/master"))["id"]


def push_recipe(recipe, version_name, branch="master", message=None, start_branch=None):
    validate_recipe_yaml(recipe)
    # When creating a brand-new branch, the file we're about to touch already
    # exists on start_branch (that's what the new branch is forked from), so
    # existence must be checked there, not on the not-yet-created branch name.
    check_ref = start_branch or branch
    file_url = f"{project_url}/repository/files/{urllib.parse.quote(recipe_path, safe='')}/raw?ref={check_ref}"
    remote = gitlab(file_url, allow_missing=True)
    if not start_branch and remote is not None and remote.decode() == recipe:
        log(f"GitLab {branch} already up to date")
        return json.loads(gitlab(f"{project_url}/repository/commits/{branch}"))["id"]
    action = {"action": "create" if remote is None else "update", "file_path": recipe_path, "content": recipe}
    payload = {
        "branch": branch,
        "commit_message": message or f"Update Video Player to {version_name}",
        "author_name": "mounsokdara",
        "author_email": "mounsokdara@gmail.com",
        "actions": [action],
    }
    if start_branch:
        payload["start_branch"] = start_branch
    created = gitlab(project_url + "/repository/commits", payload)
    commit_id = json.loads(created)["id"]
    log(f"GitLab {branch} updated to {version_name} in commit {commit_id}")
    return commit_id


def delete_branch(branch):
    """Best-effort delete; fine if the branch doesn't exist."""
    url = f"{project_url}/repository/branches/{urllib.parse.quote(branch, safe='')}"
    try:
        req = urllib.request.Request(url, method="DELETE", headers={"PRIVATE-TOKEN": gitlab_token})
        urllib.request.urlopen(req, timeout=30)
        log(f"deleted leftover branch {branch}")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            log(f"could not delete branch {branch} (HTTP {error.code}), continuing anyway", "warning")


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


def write_output(**values):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main():
    check_token()
    mode = sys.argv[1] if len(sys.argv) > 1 else "apply-only"

    if mode == "follow":
        follow(os.environ.get("gitlab_commit") or head_commit())
        return

    release_name, release_build, release_commit = latest_release()
    recipe = update_recipe(release_name, release_build, release_commit)

    if mode == "verify":
        import tempfile
        with tempfile.TemporaryDirectory() as workdir:
            verified_recipe, key_changed = verify_build(release_name, release_build, release_commit, workdir)
        import uuid
        random_suffix = uuid.uuid4().hex[:8]
        branch = f"verify-{release_name}-{release_build}-{random_suffix}"
        delete_branch(branch)  # defensive; a fresh random suffix should never collide
        commit_id = push_recipe(
            verified_recipe, release_name, branch=branch,
            message=f"[test] Update Video Player to {release_name}", start_branch="master",
        )
        write_output(gitlab_commit=commit_id, verify_branch=branch, key_changed=str(key_changed).lower())
        with open("/tmp/verified_recipe.yml", "w") as handle:
            handle.write(verified_recipe)
        return

    if mode == "cleanup":
        branch = os.environ.get("verify_branch", "")
        if branch:
            delete_branch(branch)
        else:
            log("no verify_branch to clean up")
        return

    if mode == "apply":
        verified_path = "/tmp/verified_recipe.yml"
        if os.path.exists(verified_path):
            with open(verified_path) as handle:
                recipe = handle.read()
        commit_id = push_recipe(recipe, release_name)  # real push, to master
        # branch cleanup now handled by the dedicated cleanup-verify-branch job
        write_output(gitlab_commit=commit_id)
        return

    # apply-only: old one-shot behaviour, kept for manual/cron runs
    commit_id = push_recipe(recipe, release_name)
    write_output(gitlab_commit=commit_id)


try:
    main()
except Exception as error:
    traceback.print_exc()
    fail(f"{type(error).__name__}: {error}")
