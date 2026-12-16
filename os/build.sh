#!/usr/bin/env bash
# Build the frame OS images (x86-64) on an Apple Silicon Mac with mkosi in Docker.
# Usage: os/build.sh [app|os|full|build|clean]
#   app     only the app extension. Use this for a change in app/ only: about 45 s,
#           and the frame needs no OS update and no restart.
#           No operator key is necessary.
#   os      public OS update only, without a bundled application or installer.
#   full    disk OS and matching app for SSH deployment. Skips the PXE installer.
#   build   also build the PXE installer (default when no argument is given).
#
# Inputs:
#   FRAME_SSH_PUBKEY      operator SSH public key (text). Else read from local/authorized_keys.
#   FRAME_IMAGE_VERSION   image version for os-release. Default: UTC time, YYYYMMDD.HHMMSS.
#   FRAME_PROFILES        optional override for build only. Default: "netboot disk".
#   FRAME_AUTOLOGIN=1     root autologin on the local console (bench debug only).
# Output (out/):
#   photo-frame.efi, photo-frame.version, photo-frame.manifest.json   netboot UKI (PXE, runs from RAM)
#   snponly.efi                                                      iPXE loader, from the Debian ipxe package
#   disk/photo-frame.raw.zst, disk/photo-frame.version               eMMC image for frame-install
#   sysupdate/photo-frame_<ver>.efi, .root.raw.xz, SHA256SUMS        OS update payloads, last 3 versions
#   sysupdate/photo-frame-app_<ver>.raw.xz                           app system extension (disk profile)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
LOCAL="$HERE/local"
OUT="$HERE/out"
PROFILES="${FRAME_PROFILES:-netboot disk}"
OS_ONLY=0
KEEP_VERSIONS=3
CACHE_VOLUME=photo-frame-mkosi-cache
BUILDER_REPO=photo-frame-mkosi-builder
# The builder tag changes when the Containerfile changes.
BUILDER="$BUILDER_REPO:$(shasum -a 256 "$HERE/Containerfile" | cut -c1-12)"

die() { echo "error: $*" >&2; exit 1; }

need_docker() {
  command -v docker >/dev/null || die "docker not found. Install and start OrbStack (or Docker Desktop)."
  docker info >/dev/null 2>&1 || die "docker is not running. Start OrbStack (or Docker Desktop)."
}

cmd_clean() {
  need_docker
  docker volume rm -f "$CACHE_VOLUME" >/dev/null
  docker images -q "$BUILDER_REPO" | sort -u | xargs -r docker rmi -f >/dev/null
  rm -rf "$OUT"
  echo "Removed the package cache volume, the builder image and $OUT"
}

operator_key() {
  local key="${FRAME_SSH_PUBKEY:-}"
  if [ -z "$key" ] && [ -s "$LOCAL/authorized_keys" ]; then key="$(cat "$LOCAL/authorized_keys")"; fi
  [ -n "$key" ] || die "no operator SSH key. Set FRAME_SSH_PUBKEY, or run:
  mkdir -p $LOCAL && cp ~/.ssh/id_ed25519.pub $LOCAL/authorized_keys"
  grep -q 'PRIVATE KEY' <<<"$key" && die "the operator key is a private key. Give the public key."
  grep -Eqv '^(#|$|(ssh-|ecdsa-|sk-)[^ ]+ [A-Za-z0-9+/=]+)' <<<"$key" \
    && die "the operator key is not in OpenSSH public key format"
  printf '%s\n' "$key"
}

cmd_build() {
  need_docker
  local start version builder_platform
  start=$(date +%s)
  builder_platform="linux/$(docker version --format '{{.Server.Arch}}')"
  version="${FRAME_IMAGE_VERSION:-$(date -u +%Y%m%d.%H%M%S)}"
  [[ "$version" =~ ^[A-Za-z0-9._~^-]+$ ]] || die "FRAME_IMAGE_VERSION has characters other than A-Z a-z 0-9 . _ ~ ^ -"

  local public=${FRAME_PUBLIC_BUILD:-0}
  if [[ $public == 1 ]]; then
    [[ $PROFILES == disk || $PROFILES == app ]] || die "public builds support full, os or app"
    unset FRAME_SSH_PUBKEY
    export FRAME_AUTOLOGIN=0
  fi
  # The app extension holds no operator access.
  if [ "$public" != 1 ] && [ "$PROFILES" != app ]; then
    FRAME_SSH_PUBKEY="$(operator_key)"
    export FRAME_SSH_PUBKEY
  fi

  # A stable SSH host key keeps known_hosts valid across builds. It stays on this Mac.
  mkdir -p "$LOCAL"
  if [ "$public" != 1 ] && [ "$PROFILES" != app ] && [ ! -s "$LOCAL/ssh_host_ed25519_key" ]; then
    ssh-keygen -q -t ed25519 -N '' -C photo-frame-host -f "$LOCAL/ssh_host_ed25519_key"
    echo "Created SSH host key $LOCAL/ssh_host_ed25519_key"
  fi

  if ! docker image inspect "$BUILDER" >/dev/null 2>&1; then
    echo "Building builder image $BUILDER"
    docker build -q --platform "$builder_platform" -t "$BUILDER" - < "$HERE/Containerfile" >/dev/null
  fi
  docker volume create "$CACHE_VOLUME" >/dev/null

  # Inputs are copied from a read-only mount into the container file system, so
  # mkosi never reads or writes the macOS bind mount. Only the result is copied out.
  # /out and /var/tmp (the mkosi workspace) are temporary volumes: mkosi builds the
  # app extension with overlayfs, which cannot use the overlayfs root of a container.
  mkdir -p "$OUT"
  rm -rf "$OUT/.incoming"
  if [ "$PROFILES" = app ]; then
    echo "Building the app extension $version"
  else
    echo "Building frame OS $version (profiles: $PROFILES)"
    echo "Note: for a change in app/ only, '$0 app' is sufficient and the frame needs no OS update."
  fi
  docker run --rm --init --privileged --platform "$builder_platform" \
    -v "$REPO:/repo:ro" -v "$CACHE_VOLUME:/cache" -v "$OUT:/export" -v /out -v /var/tmp \
    -e EXPORT_OWNER="$(id -u):$(id -g)" -e OS_ONLY="$OS_ONLY" -e PUBLIC="$public" -e FRAME_SSH_PUBKEY -e VERSION="$version" -e PROFILES="$PROFILES" \
    -e AUTOLOGIN="${FRAME_AUTOLOGIN:-0}" \
    "$BUILDER" bash -euo pipefail -c '
      mkdir -p /work /out /cache/packages
      tar -C /repo --exclude=__pycache__ --exclude="*.pyc" --exclude=.DS_Store \
          --exclude=os/local --exclude=os/out \
          -cf - app os | tar -C /work -xf - --no-same-owner

      # Operator access, outside the repository copy. The app extension has none.
      operator=()
      if [ "$PUBLIC" != 1 ] && [ "$PROFILES" != app ]; then
        secret=/work/operator-tree
        install -d -m 0700 $secret/root/.ssh
        install -d -m 0755 $secret/etc/ssh
        printf "%s\n" "$FRAME_SSH_PUBKEY" > $secret/root/.ssh/authorized_keys
        install -m 0600 /repo/os/local/ssh_host_ed25519_key $secret/etc/ssh/
        install -m 0644 /repo/os/local/ssh_host_ed25519_key.pub $secret/etc/ssh/
        chmod 0600 $secret/root/.ssh/authorized_keys
        operator=(--extra-tree "$secret:/")
      fi

      dependencies=()
      if [ "$OS_ONLY" = 1 ]; then dependencies=(--dependency base); fi
      autologin=no; [ "$AUTOLOGIN" = 1 ] && autologin=yes
      cd /work/os
      mkdir -p /export/.incoming
      for profile in $PROFILES; do
        echo "== profile $profile"
        mkdir -p "/out/$profile"
        mkosi --profile "$profile" --image-version "$VERSION" --output-dir "/out/$profile" \
              --package-cache-dir /cache/packages --environment FRAME_VERSION="$VERSION" --environment FRAME_PUBLIC_BUILD="$PUBLIC" \
              --environment FRAME_OS_ONLY="$OS_ONLY" "${dependencies[@]}" "${operator[@]}" --autologin $autologin \
              --force build
        o="/out/$profile/photo-frame_$VERSION"
        case "$profile" in
          netboot)
            cp "$o.manifest" /export/.incoming/photo-frame.manifest.json
            printf "%s\n" "$VERSION" > /export/.incoming/photo-frame.version
            cp /usr/lib/ipxe/snponly.efi /export/.incoming/snponly.efi
            cp "$o.efi" /export/.incoming/photo-frame.efi ;;
          disk)
            mkdir -p /export/.incoming/sysupdate
            if [ "$OS_ONLY" != 1 ]; then
              mkdir -p /export/.incoming/disk
              cp "$o.raw.zst" /export/.incoming/disk/photo-frame.raw.zst
              printf "%s\n" "$VERSION" > /export/.incoming/disk/photo-frame.version
            fi
            cp "$o.efi" "/export/.incoming/sysupdate/photo-frame_$VERSION.efi"
            # The payload holds only the erofs file system, not the empty rest of the slot,
            # so an update writes less to the eMMC. erofs block size is 2^(byte 1036),
            # block count is a 32-bit value at byte 1060 of the superblock.
            zstd -dqf --sparse "$o.root.raw.zst" -o /tmp/root.raw
            if [ "$PUBLIC" = 1 ]; then
              # Inspect the final image in place, even on small runners.
              dump.erofs --ls --path=/etc/ssh /tmp/root.raw > /tmp/ssh-files
              dump.erofs --ls --path=/root/.ssh /tmp/root.raw >> /tmp/ssh-files
              if grep -E "ssh_host_|authorized_keys" /tmp/ssh-files; then
                echo "Refusing to publish SSH credentials" >&2
                exit 1
              fi
              for file in update.py release.pub; do
                dump.erofs --cat --path=/usr/lib/frame-os/$file /tmp/root.raw > /tmp/inspect
                test -s /tmp/inspect
              done
            fi
            fs_bytes=$(python3 -c "import struct,sys;b=open(sys.argv[1],\"rb\").read(2048);assert b[1024:1028]==bytes.fromhex(\"e2e1f5e0\");print(struct.unpack_from(\"<I\",b,1060)[0]<<b[1036])" /tmp/root.raw)
            echo "root file system: $fs_bytes bytes"
            # systemd-sysupdate 257 writes .zst payloads without decompression. It decompresses .xz.
            head -c "$fs_bytes" /tmp/root.raw | xz -T0 -1 > "/export/.incoming/sysupdate/photo-frame_$VERSION.root.raw.xz"
            rm -f /tmp/root.raw
            if [ "$OS_ONLY" = 1 ]; then continue; fi
            cp "/out/$profile/photo-frame-app.raw.xz" "/export/.incoming/sysupdate/photo-frame-app_$VERSION.raw.xz" ;;
          app)
            mkdir -p /export/.incoming/sysupdate
            cp "/out/$profile/photo-frame-app.raw.xz" "/export/.incoming/sysupdate/photo-frame-app_$VERSION.raw.xz" ;;
          *)
            echo "error: no export rule for profile $profile" >&2; exit 1 ;;
        esac
      done
      # A Linux bind mount preserves the UID of the container writer.
      chown -R "$EXPORT_OWNER" /export/.incoming'

  # Replace the published files. Large images move last, so a reader never sees a mix.
  local inc="$OUT/.incoming"
  for f in photo-frame.manifest.json photo-frame.version snponly.efi photo-frame.efi; do
    [ -e "$inc/$f" ] && mv -f "$inc/$f" "$OUT/"
  done
  if [ -d "$inc/sysupdate" ]; then
    mkdir -p "$OUT/sysupdate"
    mv -f "$inc"/sysupdate/* "$OUT/sysupdate/"
    if [ -d "$inc/disk" ]; then
      mkdir -p "$OUT/disk"
      mv -f "$inc/disk/photo-frame.version" "$inc/disk/photo-frame.raw.zst" "$OUT/disk/"
    fi
    # Keep the newest versions of each payload. Version strings sort by time.
    # The OS and the app extension have separate versions.
    (cd "$OUT/sysupdate"
      shopt -s nullglob
      for kind in 'photo-frame_*.efi' 'photo-frame_*.root.raw.xz' 'photo-frame-app_*.raw.xz'; do
        # Expand only the fixed patterns above.
        # shellcheck disable=SC2086
        printf "%s\n" $kind | sort -r | tail -n +$((KEEP_VERSIONS + 1)) \
          | while read -r old; do rm -f "$old"; done
      done
      shasum -a 256 photo-frame_* photo-frame-app_* > SHA256SUMS)
    if [ "$OS_ONLY" != 1 ]; then
      printf '%s\n' "$version" > "$inc/app.version"
      mv "$inc/app.version" "$OUT/app.version"
    fi
  fi
  rm -rf "$inc"

  echo "Done in $(( $(date +%s) - start ))s: version $version"
  if [ "$OS_ONLY" = 1 ]; then
    echo "OS update assets ready in $OUT/sysupdate"
  elif [ "$PROFILES" = app ]; then
    echo "Next: os/deploy.sh app <frame>"
  elif [[ " $PROFILES " == *" disk "* ]]; then
    echo "Next: os/deploy.sh full <frame>"
  fi
  (cd "$OUT" && ls -l photo-frame.efi snponly.efi disk sysupdate 2>/dev/null) || true
}

case "${1:-build}" in
  build) cmd_build ;;
  app) PROFILES=app; cmd_build ;;
  os) PROFILES=disk; OS_ONLY=1; FRAME_PUBLIC_BUILD=1; cmd_build ;;
  full) PROFILES=disk; cmd_build ;;
  clean) cmd_clean ;;
  *) echo "usage: $0 [app|os|full|build|clean]" >&2; exit 2 ;;
esac
