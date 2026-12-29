#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_root"

repository=${GITHUB_REPOSITORY:-pbarvinko/imap-openai-tunnel-mcp}
registry="ghcr.io/${repository,,}"
source_url="${GITHUB_SERVER_URL:-https://github.com}/$repository"
release_branch=refs/heads/main
version_pattern='^(0|[1-9][0-9]{0,17})$'
image_format='{{.Manifest.Digest}} {{with .Manifest.Annotations}}{{index . "org.opencontainers.image.version"}} {{index . "org.opencontainers.image.revision"}}{{end}}'

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

# Treat registry and authentication errors as errors, not as permission to overwrite a tag.
inspect_image() {
    local result
    if result=$(LC_ALL=C docker buildx imagetools inspect --format "$image_format" "$1" 2>&1); then
        printf '%s\n' "$result"
        return
    fi
    case "$result" in
        *": not found"|*"manifest unknown"*|*"name unknown"*) return 0 ;;
    esac
    fail "$result"
}

if [[ $# -eq 1 && $1 == --help ]]; then
    printf 'Usage: %s [--resume vN]\n' "${0##*/}"
    exit
fi

if [[ $# -eq 2 && $1 == --resume && $2 =~ ^v[1-9][0-9]{0,17}$ ]]; then
    tag=$2
    version=${tag#v}
    revision=$(git rev-parse --verify "refs/tags/$tag^{commit}") ||
        fail "Fetch or create the release tag $tag before resuming."
    [[ $(git show "$revision:VERSION") == "$version" ]] ||
        fail "$tag does not match the VERSION in its source commit."
elif [[ $# -ne 0 ]]; then
    fail "Usage: ${0##*/} [--resume vN]"
fi

docker buildx version >/dev/null

if [[ $# -eq 0 ]]; then
    [[ $(git symbolic-ref --quiet HEAD) == "$release_branch" ]] ||
        fail "Start a new release on main."
    status=$(git status --porcelain)
    [[ -z $status ]] || fail "Start a new release with a clean working tree."
    head=$(git rev-parse HEAD)
    remote_main=$(git ls-remote --exit-code origin "$release_branch")
    [[ ${remote_main%%$'\t'*} == "$head" ]] ||
        fail "Sync main with origin/main before starting a release."

    current_version=$(<VERSION)
    [[ $current_version =~ $version_pattern ]] || fail "VERSION must contain a nonnegative release number."
    [[ $current_version != 999999999999999999 ]] || fail "VERSION has reached the maximum release number."
    if [[ $current_version != 0 ]]; then
        latest=$(inspect_image "$registry:latest")
        read -r _ latest_version _ <<< "$latest"
        [[ $latest_version == "$current_version" ]] ||
            fail "Finish release v$current_version with --resume before starting a new release."
    fi

    version=$((current_version + 1))
    tag=v$version
    git show-ref --verify --quiet "refs/tags/$tag" &&
        fail "Tag $tag already exists. Use --resume $tag to continue it."
    printf '%s\n' "$version" > VERSION
    if ! git add -- VERSION || ! git commit -m "release version $version" -- VERSION; then
        git restore --source=HEAD --staged --worktree -- VERSION
        fail "Could not commit the version bump."
    fi
    revision=$(git rev-parse HEAD)
    git tag "$tag" "$revision"
fi

printf 'Publishing %s from %s. Retry with --resume %s if interrupted.\n' "$registry:$version" "$revision" "$tag"
tag_ref=refs/tags/$tag
remote_tag=$(git ls-remote --refs origin "$tag_ref")
if [[ -z $remote_tag ]]; then
    [[ $(git rev-parse "$release_branch") == "$revision" ]] ||
        fail "The unpublished release commit must be the tip of local main."
    git push --atomic origin "$revision:$release_branch" "$tag_ref:$tag_ref"
else
    local_tag=$(git rev-parse "$tag_ref")
    [[ ${remote_tag%%$'\t'*} == "$local_tag" ]] ||
        fail "The local tag $tag differs from origin."
fi

numbered_image=$registry:$version
numbered=$(inspect_image "$numbered_image")
if [[ -z $numbered ]]; then
    git archive "$revision" |
        docker buildx build --platform linux/amd64,linux/arm64 \
            --build-arg "VERSION=$version" --build-arg "REVISION=$revision" \
            --build-arg "SOURCE_URL=$source_url" \
            --annotation "index:org.opencontainers.image.source=$source_url" \
            --annotation "index:org.opencontainers.image.version=$version" \
            --annotation "index:org.opencontainers.image.revision=$revision" \
            --tag "$numbered_image" --push -
    numbered=$(inspect_image "$numbered_image")
fi

read -r digest image_version image_revision <<< "$numbered"
[[ $digest =~ ^sha256:[0-9a-f]{64}$ && $image_version == "$version" && $image_revision == "$revision" ]] ||
    fail "Cannot verify the digest and source commit of $numbered_image."

# Keep historical retries from promoting their images over newer releases.
remote_tags=$(git ls-remote --refs --tags --sort=-version:refname origin 'refs/tags/v[0-9]*')
newest_version=
while read -r _ ref; do
    remote_version=${ref#refs/tags/v}
    if [[ $remote_version =~ $version_pattern ]]; then
        newest_version=$remote_version
        break
    fi
done <<< "$remote_tags"
[[ -n $newest_version ]] || fail "Cannot identify the newest release tag on origin."
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
    {
        printf 'tag=%s\nimage=%s\ndigest=%s\n' "$tag" "$numbered_image" "$digest"
        if [[ $newest_version == "$version" ]]; then
            echo 'newest=true'
        else
            echo 'newest=false'
        fi
    } >> "$GITHUB_OUTPUT"
fi
if [[ $newest_version != "$version" ]]; then
    printf 'Published %s. Only the newest release can update :latest.\n' "$numbered_image"
    exit
fi

latest=$(inspect_image "$registry:latest")
read -r latest_digest latest_version _ <<< "$latest"
if [[ $latest_digest != "$digest" ]]; then
    [[ -z $latest || $latest_version =~ $version_pattern ]] ||
        fail "Cannot verify the version of $registry:latest."
    if [[ -n $latest ]] && ((latest_version > version)); then
        fail "$registry:latest already points to a newer version."
    fi
    docker buildx imagetools create --tag "$registry:latest" "$registry@$digest"
fi
printf 'Published %s and %s:latest.\n' "$numbered_image" "$registry"
