#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
version=$(<"$repo_root/VERSION")
if [[ ! $version =~ ^(0|[1-9][0-9]*)$ ]]; then
    printf 'VERSION must contain a nonnegative integer.\n' >&2
    exit 1
fi

docker build --build-arg "VERSION=$version" \
    --tag "imap-openai-tunnel-mcp:$version" "$repo_root"
