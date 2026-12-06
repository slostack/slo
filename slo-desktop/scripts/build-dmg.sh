#!/usr/bin/env bash
# Builds the Slo Desktop DMGs (Apple silicon and Intel) on a Mac and, with --publish, uploads them to GitLab.
#
#   scripts/build-dmg.sh            Build only. Output: slo-desktop/dist/Slo-<version>-<arch>.dmg (+ .sha256)
#   scripts/build-dmg.sh --publish  Build, then publish to the GitLab release of the tag at HEAD.
#
# Run from any directory, on macOS: the DMG format needs hdiutil, which only macOS has, and GitLab's own
# macOS runners need a paid plan. That is why this runs on a developer Mac rather than in the pipeline.
#
# Version: a release tag (vX.Y.Z) at HEAD gives X.Y.Z. Without one, the build is X.Y.Z-dev.<sha> from
# package.json, and --publish refuses.
#
# Publishing stores each DMG as a versioned file in the project's generic package registry
# (packages/generic/slo-desktop/<version>/) and links it from the GitLab release of the tag, under a fixed
# asset path, so the latest release always serves:
#   https://gitlab.com/core-27/slo/-/releases/permalink/latest/downloads/slo-desktop-macos-arm64.dmg
#   https://gitlab.com/core-27/slo/-/releases/permalink/latest/downloads/slo-desktop-macos-x64.dmg
# The release itself is created by the tag pipeline's create-gitlab-release job, so publish after it finishes.
#
# Publishing needs a GitLab token with the `api` scope: GITLAB_TOKEN, or the token glab is logged in with.
# Signing: ad-hoc, not notarized (alpha). macOS asks users to confirm the first launch.
set -euo pipefail

readonly GITLAB_API="${GITLAB_API:-https://gitlab.com/api/v4}"
readonly GITLAB_PROJECT="${GITLAB_PROJECT:-core-27%2Fslo}"
readonly PACKAGE_NAME="slo-desktop"
readonly ARCHES=(arm64 x64)

DESKTOP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly DESKTOP_DIR

fail() {
  echo "build-dmg: $*" >&2
  exit 1
}

usage() {
  sed -n '2,4p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

require_macos() {
  [[ "$(uname -s)" == "Darwin" ]] || fail "DMGs can only be built on macOS (hdiutil)."
  command -v hdiutil >/dev/null || fail "hdiutil not found."
  command -v npm >/dev/null || fail "npm not found."
}

release_tag() {
  git -C "$DESKTOP_DIR" describe --tags --exact-match --match 'v[0-9]*' HEAD 2>/dev/null || true
}

build_version() {
  local tag="$1"
  if [[ -n "$tag" ]]; then
    echo "${tag#v}"
    return
  fi
  local base sha
  base="$(node -p "require('$DESKTOP_DIR/package.json').version")"
  sha="$(git -C "$DESKTOP_DIR" rev-parse --short HEAD)"
  echo "${base}-dev.${sha}"
}

dmg_path() {
  local version="$1" arch="$2"
  echo "$DESKTOP_DIR/dist/Slo-${version}-${arch}.dmg"
}

app_path() {
  local arch="$1"
  # electron-builder names the host-architecture output dist/mac and the others dist/mac-<arch>.
  local candidate
  for candidate in "$DESKTOP_DIR/dist/mac-${arch}/Slo.app" "$DESKTOP_DIR/dist/mac/Slo.app"; do
    if [[ -d "$candidate" ]] && lipo -archs "$candidate/Contents/MacOS/Slo" | grep -qw "$(lipo_arch "$arch")"; then
      echo "$candidate"
      return
    fi
  done
  fail "No packaged Slo.app for $arch under dist/."
}

lipo_arch() {
  case "$1" in
    arm64) echo arm64 ;;
    x64) echo x86_64 ;;
  esac
}

build() {
  local version="$1"
  echo "==> Building Slo Desktop $version"
  cd "$DESKTOP_DIR"
  rm -rf dist
  npm ci
  npm run typecheck
  npm test
  npm run build
  npx electron-builder --mac --config electron-builder.yml --publish never \
    -c.extraMetadata.version="$version"
}

verify() {
  local version="$1" arch dmg
  echo "==> Verifying"
  for arch in "${ARCHES[@]}"; do
    codesign --verify --deep --strict "$(app_path "$arch")"
    dmg="$(dmg_path "$version" "$arch")"
    [[ -f "$dmg" ]] || fail "Missing $dmg"
    hdiutil verify -quiet "$dmg"
    (cd "$(dirname "$dmg")" && shasum -a 256 "$(basename "$dmg")" >"$(basename "$dmg").sha256")
    echo "    $(basename "$dmg")  $(du -h "$dmg" | cut -f1)  ok"
  done
}

gitlab_token() {
  if [[ -n "${GITLAB_TOKEN:-}" ]]; then
    echo "$GITLAB_TOKEN"
    return
  fi
  command -v glab >/dev/null || fail "Set GITLAB_TOKEN (scope: api), or log in with glab."
  glab config get token --host gitlab.com 2>/dev/null || fail "Set GITLAB_TOKEN (scope: api), or log in with glab."
}

gitlab() {
  local method="$1" path="$2"
  shift 2
  curl --fail-with-body --silent --show-error --request "$method" \
    --header "PRIVATE-TOKEN: $TOKEN" "$@" "$GITLAB_API/projects/$GITLAB_PROJECT$path"
}

package_url() {
  local version="$1" file="$2"
  echo "$GITLAB_API/projects/$GITLAB_PROJECT/packages/generic/$PACKAGE_NAME/$version/$file"
}

upload() {
  local version="$1" file="$2"
  gitlab PUT "/packages/generic/$PACKAGE_NAME/$version/$(basename "$file")" --upload-file "$file" >/dev/null
}

arch_label() {
  case "$1" in
    arm64) echo "Apple silicon" ;;
    x64) echo "Intel" ;;
  esac
}

# Replaces the release link with this asset path, so a rerun for the same tag does not add a second one.
link_release_asset() {
  local tag="$1" name="$2" url="$3" asset_path="$4" link_id
  for link_id in $(gitlab GET "/releases/$tag/assets/links" |
    python3 -c 'import json,sys; [print(l["id"]) for l in json.load(sys.stdin) if l.get("direct_asset_url","").endswith(sys.argv[1])]' "$asset_path"); do
    gitlab DELETE "/releases/$tag/assets/links/$link_id" >/dev/null
  done
  gitlab POST "/releases/$tag/assets/links" \
    --data-urlencode "name=$name" \
    --data-urlencode "url=$url" \
    --data-urlencode "direct_asset_path=$asset_path" \
    --data-urlencode "link_type=package" >/dev/null
}

publish() {
  local tag="$1" version="$2" arch dmg file
  TOKEN="$(gitlab_token)"
  gitlab GET "/releases/$tag" >/dev/null 2>&1 ||
    fail "GitLab release $tag does not exist yet. The tag pipeline's create-gitlab-release job creates it; publish after it finishes."
  echo "==> Publishing to GitLab release $tag"
  for arch in "${ARCHES[@]}"; do
    dmg="$(dmg_path "$version" "$arch")"
    file="$(basename "$dmg")"
    upload "$version" "$dmg"
    upload "$version" "$dmg.sha256"
    link_release_asset "$tag" "Slo Desktop for macOS ($(arch_label "$arch")) — alpha" \
      "$(package_url "$version" "$file")" "/slo-desktop-macos-${arch}.dmg"
    echo "    $file"
  done
  echo "==> Done: https://gitlab.com/core-27/slo/-/releases/$tag"
}

main() {
  local publish_requested=false
  case "${1:-}" in
    "") ;;
    --publish) publish_requested=true ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac

  require_macos
  local tag version
  tag="$(release_tag)"
  version="$(build_version "$tag")"
  if [[ "$publish_requested" == true && -z "$tag" ]]; then
    fail "--publish needs a release tag (vX.Y.Z) at HEAD."
  fi
  if [[ "$publish_requested" == true && -n "$(git -C "$DESKTOP_DIR" status --porcelain)" ]]; then
    fail "The working tree has changes; publish only a clean tag."
  fi

  build "$version"
  verify "$version"
  if [[ "$publish_requested" == true ]]; then
    publish "$tag" "$version"
  fi
}

main "$@"
