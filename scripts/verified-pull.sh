#!/usr/bin/env bash
# Updates the deployment only to an image whose build provenance verifies.
#
#	scripts/verified-pull.sh            # the latest release
#	scripts/verified-pull.sh edge       # the newest build of main
#	scripts/verified-pull.sh 0.2.0 --up # a version, then restart on it
#
# It pulls the tag, reads the digest it resolved to, and asks GitHub's
# attestation of that digest three things: was it built in this repository,
# by .github/workflows/image.yml, from main, on a GitHub-hosted runner. Only
# then does it write the digest into .env as HORAE_IMAGE, which compose.yaml
# reads, so what runs is the exact image that was checked and not whatever
# the tag points at later. If the check fails, .env is left alone and
# nothing is restarted.
#
# Needs docker and gh (https://cli.github.com), with gh signed in or GH_TOKEN
# set. Any token will do: the attestations are public.
set -euo pipefail
cd "$(dirname "$0")/.."

repo=mikecb/horae
image=ghcr.io/$repo
var=HORAE_IMAGE

tag=latest
up=false
for arg in "$@"; do
	case "$arg" in
	--up) up=true ;;
	-*) echo "usage: $0 [tag] [--up]" >&2; exit 2 ;;
	*) tag=$arg ;;
	esac
done

for tool in docker gh; do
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
	echo "$0: provenance did not verify; .env is unchanged" >&2
	exit 1
fi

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
