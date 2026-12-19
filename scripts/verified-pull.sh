#!/usr/bin/env bash
# Updates the deployment only to an image whose build provenance verifies.
#
#	scripts/verified-pull.sh            # the latest release
#	scripts/verified-pull.sh edge       # the newest build of main
#	scripts/verified-pull.sh 0.2.0 --up # a version, then restart on it
#	scripts/verified-pull.sh --truenas APP   # a TrueNAS custom app named APP
#
# It pulls the tag, reads the digest it resolved to, and asks GitHub's
# attestation of that digest three things: was it built in this repository,
# by .github/workflows/image.yml, from main, on a GitHub-hosted runner. Only
# then does it write the digest into .env as HORAE_IMAGE, which compose.yaml
# reads, so what runs is the exact image that was checked and not whatever
# the tag points at later. If the check fails, .env is left alone and
# nothing is restarted.
#
# A TrueNAS custom app has no .env: TrueNAS keeps its compose configuration.
# With --truenas the digest goes there instead. Every service of the app that
# runs this image is changed to the digest, through the TrueNAS API, and
# TrueNAS redeploys the app unless it is stopped. Run it as root; this file
# is all it needs, not the repository.
#
# Needs docker and gh (https://cli.github.com), with gh signed in or GH_TOKEN
# set. Any token will do: the attestations are public. TrueNAS does not ship
# gh: unpack its Linux release into a dataset and put that on PATH.
set -euo pipefail

repo=mikecb/horae
image=ghcr.io/$repo
var=HORAE_IMAGE

usage() {
	echo "usage: $0 [tag] [--up | --truenas APP]" >&2
	exit 2
}

tag=latest
up=false
app=
while [ $# -gt 0 ]; do
	case "$1" in
	--up) up=true ;;
	--truenas) shift; app=${1:-}; [ -n "$app" ] || usage ;;
	-*) usage ;;
	*) tag=$1 ;;
	esac
	shift
done
if $up && [ -n "$app" ]; then usage; fi

for tool in docker gh ${app:+python3}; do
	command -v "$tool" >/dev/null || { echo "$0: $tool is not installed" >&2; exit 1; }
done

docker pull --quiet "$image:$tag" >/dev/null
digest=$(docker image inspect "$image:$tag" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
	sed -n "s|^$image@||p" | head -n 1)
case "$digest" in
sha256:*) ;;
*) echo "$0: could not read the digest of $image:$tag" >&2; exit 1 ;;
esac

echo "$image:$tag is $digest"
if ! gh attestation verify "oci://$image@$digest" \
	--repo "$repo" \
	--signer-workflow "$repo/.github/workflows/image.yml" \
	--source-ref refs/heads/main \
	--deny-self-hosted-runners; then
	echo "$0: provenance did not verify; nothing is changed" >&2
	exit 1
fi

if [ -n "$app" ]; then
	exec python3 - "$app" "$image" "$digest" <<'PY'
import re
import sys

try:
    from truenas_api_client import Client
except ImportError:  # before TrueNAS 24.10
    from middlewared.client import Client

app, image, digest = sys.argv[1:]
pinned = f"{image}@{digest}"
# This image under any tag or digest, bare or as a ${VAR:-default}, and not
# another image whose name starts the same.
ours = re.compile(r"(?<![\w./])" + re.escape(image) + r"(?=$|[:@}])")
found = changed = 0


def pin(node):
    global found, changed
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "image" and isinstance(value, str) and ours.search(value):
                found += 1
                if value != pinned:
                    node[key] = pinned
                    changed += 1
            else:
                pin(value)
    elif isinstance(node, list):
        for value in node:
            pin(value)


try:
    with Client() as client:
        if not client.call("app.get_instance", app)["custom_app"]:
            sys.exit(f"{app} is not a custom app; nothing is changed")
        config = client.call("app.config", app)
        pin(config)
        if not found:
            sys.exit(
                f"no service of {app} runs {image}; nothing is changed. If the app "
                "includes a compose file from a dataset, pin the image in that file."
            )
        if not changed:
            print(f"{app} already runs {pinned}")
            sys.exit(0)
        client.call("app.update", app, {"custom_compose_config": config}, job=True)
except Exception as error:  # the API's own errors, which name what is wrong
    sys.exit(f"{app}: {error}")
print(f"Pinned {changed} service(s) of {app} to {pinned}")
PY
fi

cd "$(dirname "$0")/.."

# Replace the line if it is there, add it if not, and keep everything else.
touch .env
tmp=$(mktemp .env.XXXXXX)
grep -v "^$var=" .env >"$tmp" || true
echo "$var=$image@$digest" >>"$tmp"
chmod --reference=.env "$tmp" 2>/dev/null || chmod 600 "$tmp"
mv "$tmp" .env
echo "Pinned $var in .env"

if $up; then
	docker compose up -d
fi
