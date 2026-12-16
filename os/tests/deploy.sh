#!/usr/bin/env bash
# Exercise the real packaging, target checks, failure handling and cleanup without a frame.
set -euo pipefail
cd "$(dirname "$0")/.."
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
export TEST_ROOT="$t" PATH="$t/bin:$PATH"
mkdir -p "$t"/{bin,local,out/disk,out/sysupdate}
cp -R deploy.sh deploy "$t/"
app=mkosi.profiles/disk/mkosi.extra/usr/lib/frame-os/app
mkdir -p "$t/$app"
cp "$app"/*.transfer "$t/$app/"
cd "$t"
printf 'one\ntwo\n' > local/frames
echo 2 > out/app.version
echo 1 > out/disk/photo-frame.version
(cd out/sysupdate
 for f in photo-frame_1.efi photo-frame_1.root.raw.xz photo-frame-app_{1,2}.raw.xz; do echo "$f" > "$f"; done
 shasum -a 256 photo-* > SHA256SUMS)
cat > bin/ssh <<'SH'
#!/usr/bin/env bash
set -eu
target=${@: -2:1}
export FRAME=${target#root@}
cmd=${!#}
echo "$FRAME $cmd" >> "$TEST_ROOT/log"
# Map the remote staging path back into the test directory, never run a reboot.
case "$cmd" in
  *'mktemp -d'*) mkdir "$TEST_ROOT/stage"; echo /var/tmp/frame-deploy.test ;;
  *'systemctl reboot'*) touch "$TEST_ROOT/rebooted" ;;
  *'etc/os-release'*) echo 0 ;;
  *) bash -c "${cmd//\/var\/tmp\/frame-deploy.test/$TEST_ROOT\/stage}" ;;
esac
SH
cat > bin/hostname <<'SH'
#!/bin/sh
echo "${WRONG_HOST:-$FRAME}"
SH
printf '#!/bin/sh\nexit 0\n' > bin/sleep
chmod +x bin/*
cat > deploy/apply <<'SH'
set -eu
shasum -a 256 -c checks
test -f 10-app.transfer
test -f "photo-frame-app_$1.raw.xz"
case "$2" in
  app) test "$FRAME" != "${FAIL_ON:-}" ;;
  stage) test -f "photo-frame_$1.efi"; test -f "photo-frame_$1.root.raw.xz"; test -f os/10-root.transfer ;;
  booted) test -f "$TEST_ROOT/rebooted" ;;
  *) exit 1 ;;
esac
SH
./deploy.sh app --all
test ! -e stage && test ! -e rebooted || exit 1
grep -q 'two .*apply 2 app' log
./deploy.sh full one
test -f rebooted
test ! -e stage
: > log
if FAIL_ON=one ./deploy.sh app --all; then exit 1; fi
test ! -e stage
if grep -q '^two ' log; then exit 1; fi
if WRONG_HOST=other ./deploy.sh app one; then exit 1; fi
rm -rf stage
: > log
echo damaged > out/sysupdate/photo-frame-app_2.raw.xz
if ./deploy.sh app one; then exit 1; fi
test ! -s log
echo 'Deployment tests passed'
