"""Builds the complete F-Droid recipe for com.mounsokdara.video_player.

The recipe is generated from the release (versionName, build number, commit)
so nobody has to hand-write or hand-edit it. Run it directly to print one:
    python3 scripts/generate_recipe.py 1.0.7 16 <commit> [signing_key] [ndk]
"""
import sys

default_signing_key = "fd5c65cc4aba8e32aea3182b5ab8ebc4c0b52e9f0861a8dfca721d02c71b7db6"
default_ndk = "28.2.13676358"

# (suffix digit of versionCode, gradle abi, release asset arch, ffmpeg abi, flutter target platform)
abis = [
    (1, "armeabi-v7a", "armeabi", "armeabi-v7a", "android-arm"),
    (2, "arm64-v8a", "arm64", "arm64-v8a", "android-arm64"),
    (3, "x86_64", "x86_64", "x86_64", "android-x64"),
]

header = """Categories:
  - Local Media Player
License: GPL-3.0-or-later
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


def render(version_name, build_number, commit, signing_key=default_signing_key, ndk=default_ndk):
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


if __name__ == "__main__":
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    sys.stdout.write(render(
        sys.argv[1], int(sys.argv[2]), sys.argv[3],
        *(sys.argv[4:6] if len(sys.argv) > 4 else []),
    ))
