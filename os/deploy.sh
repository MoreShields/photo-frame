#!/usr/bin/env bash
# Push a built release over SSH. No server, network updater or remote agent.
set -euo pipefail
cd "$(dirname "$0")"
die() { echo "deploy: $*" >&2; exit 1; }
[[ $# == 2 && ( $1 == app || $1 == full ) ]] || die "usage: os/deploy.sh app|full FRAME|--all"
mode=$1
targets=()
if [[ $2 == --all ]]; then
  [[ -f local/frames ]] || die "list one frame name per line in os/local/frames"
  while read -r name || [[ -n $name ]]; do
    [[ -z $name || $name == \#* ]] || targets+=("$name")
  done < local/frames
  [[ ${#targets[@]} -gt 0 ]] || die "empty fleet"
else
  targets+=("$2")
fi
for name in "${targets[@]}"; do
  [[ $name =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "invalid frame name: $name"
done

out=$PWD/out/sysupdate
if [[ $mode == full ]]; then
  version=$(cat out/disk/photo-frame.version)
else
  version=$(cat out/app.version)
fi
[[ $version =~ ^[A-Za-z0-9][A-Za-z0-9._~^-]*$ ]] || die "invalid version"
files=("photo-frame-app_$version.raw.xz")
if [[ $mode == full ]]; then
  files+=("photo-frame_$version.efi" "photo-frame_$version.root.raw.xz")
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for file in "${files[@]}"; do
  awk -v file="$file" '$2 == file {print; n++} END {exit n != 1}' "$out/SHA256SUMS" >> "$tmp/checks" ||
    die "missing checksum for $file, rebuild the release"
done
(cd "$out" && shasum -a 256 -c "$tmp/checks")
cp mkosi.profiles/disk/mkosi.extra/usr/lib/frame-os/app/10-app.transfer "$tmp/"
export COPYFILE_DISABLE=1
ssh_opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=5 -o ServerAliveInterval=10)
if [[ -f local/ssh_config ]]; then ssh_opts+=(-F "$PWD/local/ssh_config"); fi

remote() {
  # The validated target and command are supplied by the operator.
  # shellcheck disable=SC2029
  ssh "${ssh_opts[@]}" "root@$name" "set -eu; test \"\$(hostname)\" = '$name' || { echo 'wrong frame' >&2; exit 1; }; $1"
}

deploy() (
  set -e
  local dir current i run
  echo "== $name: $mode $version"
  dir=$(remote 'mktemp -d /var/tmp/frame-deploy.XXXXXXXX')
  [[ $dir =~ ^/var/tmp/frame-deploy\.[a-zA-Z0-9]+$ ]] || die "unexpected staging path"
  trap 'remote "rm -rf -- $dir" || echo "Check $name:$dir for leftover files" >&2' EXIT
  tar --format=ustar -cf - -C "$tmp" checks 10-app.transfer -C "$PWD/deploy" apply os \
    -C "$out" "${files[@]}" | remote "cd $dir; tar -xf -"
  run="cd $dir; sh apply $version"
  if [[ $mode == full ]]; then
    remote "$run stage"
    # shellcheck disable=SC2016 # Read the running version on the frame.
    current=$(remote '. /etc/os-release; echo "$IMAGE_VERSION"')
    if [[ $current != "$version" ]]; then
      remote 'systemctl reboot --no-block'
      sleep 12
      for ((i=0; i<40; i++)); do
        if remote "$run booted" 2>/dev/null; then break; fi
        sleep 4
      done
      remote "$run booted" || die "$name did not confirm the new boot"
    fi
  fi
  remote "$run app"
  echo "== $name verified"
)
for name in "${targets[@]}"; do deploy; done
