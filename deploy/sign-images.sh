#!/usr/bin/env bash
# Sign runner images by digest with cosign, so `evalry node-check` (item S4) and the review can tell who built what a node runs.
# Usage: COSIGN_KEY=/path/cosign.key deploy/sign-images.sh registry.internal/evalry/java@sha256:<digest> ...
# Verify with the matching public key: EVALRY_COSIGN_PUBKEY=/path/cosign.pub evalry node-check
# Signing pushes a signature to the registry, so run it from the build pipeline that already has push rights. Never run it from a
# developer laptop with a production key, and keep the private key out of the repository. Not run in CI yet: needs cosign and a key.
set -euo pipefail
: "${COSIGN_KEY:?set COSIGN_KEY to the private key file (or a KMS URI) held by the build pipeline}"
[ "$#" -gt 0 ] || { echo "usage: $0 image@sha256:<digest> ..." >&2; exit 2; }
for image in "$@"; do
  case "$image" in
    *@sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "refusing $image: sign by digest, a tag can move after it is signed" >&2; exit 2 ;;
  esac
  cosign sign --yes --key "$COSIGN_KEY" "$image"
  cosign verify --key "${COSIGN_KEY%.key}.pub" "$image" >/dev/null && echo "signed and verified: $image"
done
