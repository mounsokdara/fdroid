"""Builds the complete F-Droid recipe for com.mounsokdara.video_player.

The recipe is generated from the release (versionName, build number, commit)
so nobody has to hand-write or hand-edit it. The AllowedAPKSigningKeys value is never typed in: it is read from the signed
release APK itself (see signing_fingerprint), and a change from the previous
recipe's key is refused unless explicitly accepted.

    python3 scripts/generate_recipe.py --apk release.apk [--previous recipe.yml]
        [--tag v1.0.7] [--accept-key-change] [--out recipe.yml]
"""
import argparse
import re
import subprocess
import sys
import urllib.request

source_repo = "https://github.com/mounsokdara/video-player"
default_ndk = "28.2.13676358"

# (suffix digit of versionCode, gradle abi, release asset arch, ffmpeg abi, flutter target platform)
abis = [
    (1, "armeabi-v7a", "armeabi", "armeabi-v7a", "android-arm"),
    (2, "arm64-v8a", "arm64", "arm64-v8a", "android-arm64"),
    (3, "x86_64", "x86_64", "x86_64", "android-x64"),
]

header = """Categories:
  - Local Media Player
License: AGPL-3.0-or-later
AuthorName: Dara Sok Moun
SourceCode: https://github.com/mounsokdara/video-player
IssueTracker: https://github.com/mounsokdara/video-player/issues
Changelog: https://github.com/mounsokdara/video-player/releases

AutoName: Video Player

RepoType: git
Repo: https://github.com/mounsokdara/video-player.git

Builds:
"""

build_block = """  - versionName: {version_name}
    versionCode: {version_code}
    commit: {commit}
    sudo:
      - apt-get update
      - apt-get install -y make gcc libc6-dev
    output: build/app/outputs/flutter-apk/app-{abi}-fdroid-release.apk
    binary: 
      https://github.com/mounsokdara/video-player/releases/download/v%v/Video_Player_%v_{asset}_b-F-Droid.apk
    srclibs:
      - flutter@stable
      - FFmpeg@n7.1
    prebuild:
      - flutterVersion=$(sed -n -E 's/.*flutter-version:[[:space:]]*"?([0-9.]+).*/\\1/p'
        .github/workflows/build-apk.yml | head -n1)
      - '[[ $flutterVersion ]]'
      - git -C $$flutter$$ checkout -f $flutterVersion
      - sed -i -e '/maven {{$/,/^        }}$/d' android/build.gradle.kts
      - sed -i -e '/download\\.flutter\\.io/,+2d' android/settings.gradle.kts
      - export PUB_CACHE=$(pwd)/.pub-cache
      - bash scripts/gen-assets.sh
      - $$flutter$$/bin/flutter config --no-analytics
      - $$flutter$$/bin/flutter pub get --enforce-lockfile
    scandelete:
      - .pub-cache
    build:
      - export PUB_CACHE=$(pwd)/.pub-cache
      - bash scripts/patch-jni-build-id.sh
      - rm -rf .ffmpeg-src && cp -r $$FFmpeg$$ .ffmpeg-src && rm -rf .ffmpeg-src/.git
      - ANDROID_NDK_HOME=$$NDK$$ bash scripts/build_ffmpeg.sh {ffmpeg_abi}
      - $$flutter$$/bin/flutter build apk --release --flavor fdroid --split-per-abi
        --target-platform {target} --dart-define=FDROID=true --dart-define=APP_VERSION=$(cut
        -d+ -f1 version.txt) --dart-define=APP_BUILD=$(cut -d+ -f2 version.txt | tr
        -d '[:space:]')
    ndk: {ndk}

"""

footer = """AllowedAPKSigningKeys: {signing_key}

AutoUpdateMode: Version
UpdateCheckMode: Tags
VercodeOperation:
  - '%c * 10 + 1'
  - '%c * 10 + 2'
  - '%c * 10 + 3'
UpdateCheckData: version.txt|\\+(\\d+)|.|(.+)\\+
CurrentVersion: {version_name}
CurrentVersionCode: {current_code}
"""


def render(version_name, build_number, commit, signing_key, ndk=default_ndk):
    if not re.fullmatch(r"[0-9a-f]{64}", signing_key or ""):
        raise ValueError(f"signing key must be a 64-character lowercase hex SHA-256, got {signing_key!r}")
    builds = "".join(
        build_block.format(
            version_name=version_name, version_code=build_number * 10 + digit, commit=commit,
            abi=abi, asset=asset, ffmpeg_abi=ffmpeg_abi, target=target, ndk=ndk,
        )
        for digit, abi, asset, ffmpeg_abi, target in abis
    )
    tail = footer.format(
        signing_key=signing_key, version_name=version_name, current_code=build_number * 10 + abis[-1][0],
    )
    return header + builds + tail


def missing_ci_scripts(workflow, recipe):
    """Build scripts the release CI's F-Droid job runs that the recipe does not.

    A missing one means F-Droid builds a different APK than the released one. Signing is
    left out: F-Droid copies the signature from the released APK."""
    job = re.search(r"(?ms)^  build-fdroid:\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow)
    if not job:
        raise RuntimeError("build-fdroid job not found in the release workflow")
    ran = set(re.findall(r"\bbash (scripts/[\w.-]+)", job[1])) - {"scripts/sign-apk.sh"}
    return sorted(script for script in ran if f"bash {script}" not in recipe)


def check_ci_steps(recipe, commit):
    url = f"https://raw.githubusercontent.com/mounsokdara/video-player/{commit}/.github/workflows/build-apk.yml"
    with urllib.request.urlopen(url, timeout=60) as response:
        missing = missing_ci_scripts(response.read().decode(), recipe)
    if missing:
        raise RuntimeError(
            "The release CI runs build scripts the recipe does not: " + ", ".join(missing)
            + ". Add them to build_block in scripts/generate_recipe.py."
        )


def signing_fingerprint(apk_path):
    """SHA-256 of the APK's signing certificate (what AllowedAPKSigningKeys expects)."""
    result = subprocess.run(["apksigner", "verify", "--print-certs", apk_path], capture_output=True, text=True)
    out = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0:
        raise RuntimeError(f"apksigner verify failed on {apk_path}:\n{out}")
    found = re.search(r"(?im)^.*certificate\s+sha-?256\s+digest:\s*([0-9a-f]+)\s*$", out)
    if not found:
        raise RuntimeError(f"no certificate SHA-256 digest found for {apk_path}:\n{out}")
    return found[1].lower()


def github_json(url):
    import json
    import os
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
        return json.loads(response.read())


def release_info(tag=""):
    """(versionName, build number, commit) of a release.

    The commit is the one the release assets were built from (the release's
    target_commitish), not what the git tag points at: a release that was
    re-published from a newer commit keeps its old tag, and F-Droid must build
    the commit that produced the signed APKs it compares against."""
    api = "https://api.github.com/repos/mounsokdara/video-player/releases/"
    release = github_json(api + (f"tags/{tag}" if tag else "latest"))
    tag = release["tag_name"]
    if not re.fullmatch(r"v[0-9.]+", tag):
        raise RuntimeError(f"Unexpected release tag {tag!r}")
    commit = release.get("target_commitish", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        refs = subprocess.check_output(
            ["git", "ls-remote", source_repo + ".git", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], text=True
        ).split()
        if not refs:
            raise RuntimeError(f"Tag {tag} not found")
        commit = refs[-2]
    url = f"https://raw.githubusercontent.com/mounsokdara/video-player/{commit}/version.txt"
    with urllib.request.urlopen(url, timeout=60) as response:
        version_name, build_number = response.read().decode().strip().split("+")
    if tag != "v" + version_name:
        raise RuntimeError(f"Tag {tag} does not match version.txt {version_name} at commit {commit}")
    return version_name, int(build_number), commit


def previous_release_key(workdir, current_tag=""):
    """Signing key of the release before the current one (the trust anchor: users can only
    upgrade if the new release is signed by the same key). None if there is no earlier release."""
    import os
    for release in github_json("https://api.github.com/repos/mounsokdara/video-player/releases?per_page=15"):
        if release["tag_name"] == current_tag or release.get("draft") or release.get("prerelease"):
            continue
        assets = [a for a in release["assets"] if a["name"].endswith("_b-F-Droid.apk")] or \
                 [a for a in release["assets"] if a["name"].endswith(".apk")]
        if not assets:
            continue
        path = os.path.join(workdir, "previous-release.apk")
        urllib.request.urlretrieve(assets[0]["browser_download_url"], path)
        return release["tag_name"], signing_fingerprint(path)
    return None


def check_key_change(new_key, previous_recipe, accept, release_key=None):
    """Refuse a signing key that breaks continuity, unless explicitly accepted.

    The reference is the previous release's key when there is one (a stale or wrong key in the
    old recipe must not block, or be trusted); otherwise the previous recipe's key.
    Returns True when the new key differs from the previous recipe's key (recipe gets corrected)."""
    found = re.search(r"^AllowedAPKSigningKeys:\s*(\S+)\s*$", previous_recipe or "", re.M)
    recipe_key = found[1].strip("'\"").lower() if found else None
    reference = release_key or recipe_key
    if reference and reference != new_key and not accept:
        raise RuntimeError(
            "The release is signed with a different key than the previous "
            + ("release" if release_key else "recipe") + f".\n  previous: {reference}\n  release : {new_key}\n"
            "If you really rotated the signing key, run again with accept_new_signing_key / --accept-key-change."
        )
    return recipe_key is not None and recipe_key != new_key


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apk", required=True, help="a signed release APK to read the signing key from")
    parser.add_argument("--previous", help="previous recipe, used for the NDK and the key-change check")
    parser.add_argument("--tag", default="")
    parser.add_argument("--accept-key-change", action="store_true")
    parser.add_argument("--out")
    args = parser.parse_args()
    previous = open(args.previous).read() if args.previous else ""
    version_name, build_number, commit = release_info(args.tag)
    key = signing_fingerprint(args.apk)
    import tempfile
    with tempfile.TemporaryDirectory() as workdir:
        earlier = previous_release_key(workdir, "v" + version_name)
    if earlier:
        print(f"previous release {earlier[0]} is signed with {earlier[1]}", file=sys.stderr)
    check_key_change(key, previous, args.accept_key_change, earlier[1] if earlier else None)
    ndk = (re.search(r"^    ndk: (\S+)$", previous, re.M) or [None, default_ndk])[1]
    text = render(version_name, build_number, commit, key, ndk)
    check_ci_steps(text, commit)
    if args.out:
        with open(args.out, "w") as handle:
            handle.write(text)
        print(f"wrote {args.out}: {version_name} build {build_number} commit {commit} key {key}")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"::error::{error}")
