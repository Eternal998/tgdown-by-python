#!/usr/bin/env bash
# Verify the exact single-platform tarballs that fnOS users will import.
set -euo pipefail
image=$1
output=$2
version=$(tr -d '\r\n' < app/version.txt)
tag="v$version"
mkdir -p "$output"
for arch in amd64 arm64; do
  echo "Checking linux/$arch for $tag"
  docker pull --platform "linux/$arch" "$image"
  archive="$output/tgdown-fnos-linux-$arch-$tag.tar.gz"
  docker image save --platform "linux/$arch" "$image" | gzip -1 > "$archive"
  docker image rm "$image"
  docker load -i "$archive"
  test "$(docker image inspect --platform "linux/$arch" --format '{{.Architecture}}' "$image")" = "$arch"
  cid=$(docker run -d --pull never --network none --platform "linux/$arch" "$image")
  ready=false
  for attempt in {1..24}; do
    if docker exec "$cid" python -c 'import json,sys,urllib.request as u; r=json.load(u.urlopen("http://127.0.0.1:8080/api/health",timeout=3)); assert r["ok"] and r["version"]==sys.argv[1]; print(r)' "$version"; then
      ready=true
      break
    fi
    sleep 3
  done
  if [[ "$ready" != true ]]; then docker logs "$cid"; exit 1; fi
  docker rm -f "$cid"
  docker image rm "$image"
done
