# Frame OS image (Debian 13 amd64, mkosi)

Builds the OS image for the Intel N100 mini PC on an Apple Silicon Mac.
`os/build.sh full` builds the disk image and matching app for SSH deployment. Running `os/build.sh` without arguments also builds the PXE installer. `os/build.sh app` builds only the app extension, with its own version:

- **netboot:** the installer. A single unified kernel image (UKI) with the whole OS in its initrd. It runs from RAM and loads through PXE ([serve.py](serve.py)). It carries `frame-install`, which writes the disk image to the eMMC. It has no app.
- **disk:** the eMMC image with A/B root slots, boot counting, a persistent `/var` and updates through `systemd-sysupdate`.
- **photo-frame-app:** the app as a system extension (sysext). The disk image includes a copy for offline setup.

## Which build to use

| Change | Build | Deploy from the Mac |
| --- | --- | --- |
| Files in `app/` only | `os/build.sh app` (about 45 seconds) | `os/deploy.sh app FRAME` restarts the app and kiosk without rebooting. |
| Files in `os/` (packages, units, kiosk, OS tools) | `os/build.sh full` (about 3 minutes) | `os/deploy.sh full FRAME` stages the OS, reboots, verifies boot and activates the app. |

The app-only build is the usual loop for app work. Do not use the full build and an OS update for a change in `app/` only.
For the two rows, run both commands on the Mac. See [SSH deployment](#ssh-deployment).

## Parts

- **Distribution:** Debian 13 (trixie) amd64, kernel `linux-image-amd64`, systemd 257
- **Builder:** mkosi 27.1 (upstream release tag) in a native arm64 Debian 13 container. x86-64 package scripts in the image root run through the Rosetta binfmt handler of OrbStack.
- **Boot:** UEFI, Secure Boot off. The UKI is not signed.

## Prerequisites

- Apple Silicon Mac with OrbStack (or Docker Desktop) running, so `docker` works
- Network access to `deb.debian.org` and PyPI
- An operator SSH public key, given in one of two ways:

```sh
mkdir -p os/local
cp ~/.ssh/id_ed25519.pub os/local/authorized_keys   # git-ignored
# or, for one build:
FRAME_SSH_PUBKEY="$(cat ~/.ssh/id_ed25519.pub)" os/build.sh
```

The build fails if no key is given.

## Build

```sh
os/build.sh full     # build the disk OS and matching app for SSH deployment
os/build.sh          # also build the PXE installer
os/build.sh app      # build only the app extension (about 45 seconds)
os/build.sh clean    # remove the builder image, the package cache and out/
```

The first build creates the builder image `photo-frame-mkosi-builder:<hash>` and the
Docker volume `photo-frame-mkosi-cache` (Debian package cache). Repeat builds reuse
both and download no Debian packages. The builder image is rebuilt when `Containerfile` changes.

mkosi works only in the container file system. The script copies the inputs from a
read-only mount and copies the result out at the end.

| Variable | Default | Purpose |
| --- | --- | --- |
| `FRAME_SSH_PUBKEY` | `local/authorized_keys` | Operator public key(s) for `root`. Not used by `os/build.sh app`. |
| `FRAME_IMAGE_VERSION` | UTC time `YYYYMMDD.HHMMSS` | `IMAGE_VERSION` in os-release and the version in the file names inside the build. For `os/build.sh app`, the version of the app extension. |
| `FRAME_PROFILES` | `netboot disk` | Optional override for the no-argument build or `build` command. Explicit `app` and `full` commands ignore it. |
| `FRAME_AUTOLOGIN` | `0` | `1` gives a root shell without a password on the local console (tty1). Bench debug only. |

## Output

All files are in `os/out/` (git-ignored). Large images are replaced last, so a reader never sees a partial build.

| File | Contents |
| --- | --- |
| `photo-frame.efi` | netboot UKI: kernel, microcode, the whole OS as initrd. About 300 MB. |
| `snponly.efi` | iPXE loader from the Debian `ipxe` package. The firmware gets it over TFTP. |
| `photo-frame.version`, `photo-frame.manifest.json` | Version and package manifest of the netboot image |
| `disk/photo-frame.raw.zst` | eMMC image for `frame-install` |
| `sysupdate/` | Update payloads `photo-frame_<ver>.efi`, `photo-frame_<ver>.root.raw.xz` and the app extension `photo-frame-app_<ver>.raw.xz`, plus `SHA256SUMS`. The last 3 versions of each file type are kept. An app-only build adds only a new app extension. |

## SSH deployment

Build first. The deploy script uses the existing local output and requires key-based root SSH with a trusted host key. For each target, the SSH name must match the frame hostname. Use an SSH config alias with `HostName` for a different DNS name or IP. An optional `os/local/ssh_config` is passed to SSH with `-F`. Include `~/.ssh/config` there if needed.

```sh
os/build.sh app
os/deploy.sh app parents-frame
os/deploy.sh app --all

# For OS changes, build the disk and its matching app without rebuilding PXE.
os/build.sh full
os/deploy.sh full --all
```

For `--all`, put one hostname per line in the git-ignored `os/local/frames`. The script updates in order and stops at the first failure. It checks the remote hostname on every connection. The images share a host key, so confirm the target names before deploying.

App deployments use `out/app.version`. Full deployments use `out/disk/photo-frame.version` and the matching app. Rebuild the disk if its app has aged out of the local release set. Use a fresh version for every build. The script checks SHA-256 locally and on the frame, streams the files into a private directory under `/var/tmp` over SSH, and cleans up on exit if the frame is reachable. A full update needs about 600 MiB of temporary space. Only the inactive OS slot is written. The app is activated after the new boot is marked good. A failed boot leaves the old app in place. If a frame goes offline, check the boot version and remove any reported leftover staging directory after reconnecting.

The frame uses `systemd-sysupdate` to import local files. The automatic update and reboot timers are masked. Run a full deployment once to migrate an older installation. App-only deployment works on older images but leaves their OS timers in place. No PXE or HTTP server is needed for updates.

## Boot server and network

[`serve.py`](serve.py) serves `out/` on the Mac: TFTP on UDP 69 (`snponly.efi`, and a generated `autoexec.ipxe`) and HTTP on TCP 8080 (only the netboot UKI and compressed installer disk image). It needs no root and no packages.

```sh
caffeinate -i python3 os/serve.py --interface en0
```

The DHCP server must give the frame `next-server` = the Mac address and boot file `snponly.efi`.
On the pfSense gateway this is a static mapping on CORE for the frame MAC, with this custom Kea JSON
(the netboot fields of a static mapping are not used with Kea):

```json
{"next-server": "<Mac address>", "boot-file-name": "snponly.efi"}
```

## Install to the eMMC

This erases the eMMC. Boot the frame through PXE, then:

```sh
ssh root@<frame> frame-install --yes http://<Mac address>:8080/disk/photo-frame.raw.zst
ssh root@<frame> systemctl reboot
```

`frame-install` runs only from the RAM image. It writes the disk image and puts a "Linux Boot Manager" entry first in the firmware boot order.
The first boot from the eMMC creates `/var` in the rest of the disk.

Then give the frame its name. Each frame on one network must have a different name:

```sh
ssh root@<frame> frame-name kitchen
```

The frame then answers at `kitchen.local`, and the QR code on its settings page opens `http://kitchen.local:8080/settings`.
The name is in `/var/lib/frame-os/name`. OS and app updates keep it. `frame-install` erases it.

## Disk layout and updates

See [Internet updates](releases.md) for signed GitHub releases, the periodic checker and the Settings button. The SSH commands below remain available for bootstrap and recovery.

| Partition | Size | Contents |
| --- | --- | --- |
| `esp` | 1 GiB | systemd-boot and one UKI per installed version |
| `photo-frame_<ver>` | 8 GiB | Root slot, erofs, read-only |
| `photo-frame_<ver>` or `_empty` | 8 GiB | Second root slot |
| `photo-frame-var` | rest | ext4 `/var`: settings, app key, logs. Updates never change it. |

- Each UKI mounts only its own slot (`root=PARTLABEL=photo-frame_<ver>`), so a rollback also rolls back the root file system.
- **Update:** `os/deploy.sh full FRAME` uploads the matching OS and boot image over SSH and writes the unused slot. The new UKI starts with 3 boot tries.
- **Boot assessment:** in a trial boot of a new version, `frame-os-health.service` checks the OS only: `/var` mounted, networkd and SSH active, and the app extension merged if one is installed. If it passes, `systemd-bless-boot` marks the version as good. If it fails, the frame restarts. After 3 failed tries, systemd-boot starts the previous version.
- **Failed boot:** in a trial boot, emergency and rescue mode restart the frame after 30 s, so the fallback needs no power cycle. In a normal boot, the standard shell starts.
- **Test hook:** `touch /var/lib/frame-os/force-health-fail` makes trial boots fail. Remove it after the test.
- **Machine ID:** from the SMBIOS UUID (`systemd.machine_id=firmware`), so it stays the same with a read-only root, and DHCP keeps one lease.

## App as a system extension

The app (`/opt/photo-frame` and its units) is a system extension (sysext),
`photo-frame-app_<ver>.raw`, that `systemd-sysext` merges into `/opt` and `/usr` at boot.

- `mkosi.images/photo-frame-app/` builds the extension in the same mkosi run as the OS. Both are built on the tree from `mkosi.images/base/` (Debian and Python), and the extension holds only the files that it adds to that tree. `build.sh` publishes it in `sysupdate/`.
- The OS has the `photo-frame` user and Python. The extension loads on each frame OS of the same Debian release and architecture: mkosi writes `ID=debian`, `VERSION_ID=13` and `ARCHITECTURE` to its extension-release file, and `systemd-sysext` compares them with os-release. The image version is not compared (`SYSEXT_VERSION_ID` is information only), so the OS and the app have separate versions and an app update needs no OS update.
- An app that needs a new OS file or package also needs that OS on the frame first. No check stops a newer app on an older OS.
- Versions are in `/var/lib/extensions.d/`. The link `/var/lib/extensions/photo-frame-app.raw` selects the active one. Two versions are kept.
- **First boot:** `photo-frame-app-firstboot.service` installs the bundled extension from `/usr/lib/frame-os/bundled` into persistent storage before the first merge. Existing installations keep their active app.
- **Boot start:** `photo-frame-app-start.service` starts the app after the merge, because the merge comes after the boot units are selected.
- **App update:** `os/deploy.sh app FRAME` installs the built extension, merges it, checks the local server and restarts the kiosk. No reboot.
- A bad app does not roll back the OS. There is no automatic app rollback. To go back, point the link to the previous file, then run `systemd-sysext refresh` and restart `photo-frame.service`.

## What the image contains

| Area | Configuration |
| --- | --- |
| Network | systemd-networkd: DHCP on every wired Ethernet port. systemd-resolved, systemd-timesyncd. |
| Wi-Fi (disk image) | `iwd` does the scan, the connection and the password storage (`/var/lib/iwd`, so saved networks stay after an OS update). systemd-networkd gets the address by DHCP (`80-wifi.network`). Wired Ethernet has priority when the two are connected (route metric 1024 before 2048). The D-Bus rule `photo-frame-wifi.conf` lets the `photo-frame` user call iwd, and the Wi-Fi row of the settings page uses it. `systemd-networkd-wait-online` has `--any`: one online interface is sufficient. Check: `ssh frame1 iwctl station list`. |
| Hostname | The frame name from `frame-name <name>` (letters a-z, digits and `-`). `frame-name.service` applies the saved name from `/var/lib/frame-os/name` before the network starts. A frame with no saved name is `photo-frame`. The name is sent in DHCP, and a host name from the DHCP server is not used (`UseHostname=no`). `frame-name` with no argument shows the name. |
| mDNS | systemd-resolved answers for `<host name>.local` on Ethernet and Wi-Fi (`resolved.conf.d/50-frame-mdns.conf`, and `MulticastDNS=yes` in each network file). `frame-name` refuses a name that already answers on the network. If two frames get one name, systemd-resolved adds a number to the mDNS name of the second frame, and its QR code then opens the first frame. Check: `resolvectl status` shows `+mDNS`. |
| Operator access | OpenSSH, `root` with public key only. Password login is off. The SSH host key is created once in `local/ssh_host_ed25519_key` and is the same in every build, so `known_hosts` stays valid. |
| Console | Kernel and getty on the screen (tty0) and on serial `ttyS0` at 115200. Root has no password, so console login is not possible unless `FRAME_AUTOLOGIN=1`. |
| Version | `IMAGE_ID=photo-frame` and `IMAGE_VERSION` in `/usr/lib/os-release` (also in the UKI `.osrel` section) |
| Firmware | `intel-microcode` (early load from the UKI), `firmware-intel-graphics`, `firmware-iwlwifi`, `firmware-realtek` (RTL8111/8125 Ethernet, Realtek Wi-Fi and Bluetooth), `wireless-regdb` |
| App (extension) | `app/` in `/opt/photo-frame/app`, pinned dependencies in `/opt/photo-frame/venv`, and `photo-frame.service`. The server listens on port 8080 of all interfaces (`--host :: --lan`). It serves the kiosk screen (`127.0.0.1`) and clients on the local network: `http://<frame address>:8080/settings`. A client must have a local address (private IPv4, or IPv6 in the network of the frame), and the address in the browser must be the IP address of the frame, its host name, or its host name with `.local`. LAN access has no login and no encryption. |
| Display (disk image) | `frame-display.service` runs the `labwc` compositor with Chromium on tty1 as the user `frame-display`. Chromium shows the app as one app window (`--app`, no tabs or address bar). The labwc rule in `/usr/share/frame-os/labwc/rc.xml` maximizes it with no title bar, so it fills the screen. That file also replaces all default labwc key and mouse bindings (no menus, no window switch, no close key). Chromium also has `--force-app-mode` (the menu on a long press has only cut, copy and paste; no new tab or window, no Inspect), `--disable-pinch` (no zoom), `--disable-features=OverscrollHistoryNavigation` (no back or forward by a swipe) and `--enable-features=OverlayScrollbar` (a thin scrollbar that shows only while the page scrolls). The managed policy `/etc/chromium/policies/managed/frame-os.json` stops the messages that Chromium shows on top of a page: save password, autofill and earlier entries, translate, spelling, sign-in and promotions, permission requests, downloads, print and file dialogs. `--hide-crash-restore-bubble` stops the "Restore pages?" message. Chromium reads the policy at each start; `chrome://policy` shows the result. `AutofillAddressEnabled` and `AutofillCreditCardEnabled` are deprecated names (Chromium 156) that stay in the file with their replacement, `AutofillSettings`. The service waits for the app at `127.0.0.1:8080`. It restarts when Chromium or labwc stops. `kiosk-browser` starts `kanshi` with `/usr/share/frame-os/kanshi/config`. kanshi sets the output scale to 2, so the 2880×1800 panel shows 1440×900 CSS pixels. It sets the scale again each time the screen connects (for example, after the screen power goes off and on). The `frame-blank` cursor theme hides the pointer. The Chromium profile is in `/var/lib/frame-display`. The display has no effect on boot assessment. The console getty on tty1 does not run. Screenshot: `ssh frame1 'setpriv --reuid=frame-display --regid=frame-display --init-groups env XDG_RUNTIME_DIR=/run/user/$(id -u frame-display) WAYLAND_DISPLAY=wayland-0 grim /tmp/shot.png'`. |
| On-screen keyboard (disk image) | `squeekboard` opens when a text field gets focus (Chromium sends the focus through the Wayland text-input protocol) and closes when the focus goes. labwc makes the Chromium window shorter while the keyboard shows. The settings page then moves the focused field into view. `kiosk-keyboard` runs squeekboard while Chromium runs, and starts it again if it stops. All keyboard files are read only in `/usr/share/frame-os/keyboard`: settings (GSettings keyfile backend, `screen-keyboard-enabled=true`), the style (`gtk.css`, colours of the settings page), the key icons and the layouts. Layouts: letters with `@` (text, e-mail, password), letters with `/` and `:` (URL), and a number pad (number, phone, PIN). Chromium ignores `inputmode`; it uses the input `type`. The panel is 300 CSS pixels high (one third of the screen). The keys are 70×58 CSS pixels (about 17×14 mm) with 10 px gaps, so the keyboard is 800 px wide and centered, like a laptop keyboard. |
| App key | `photo-frame-key.service` creates `/var/lib/photo-frame-secrets/icloud-password-key` at the first app start. It is never in the image. |

## Layout

| Path | Purpose |
| --- | --- |
| `build.sh` | Build wrapper for the Mac |
| `Containerfile` | Builder image (mkosi and UKI tools) |
| `serve.py` | TFTP and HTTP boot server for the Mac |
| `mkosi.conf` | OS image: distribution, packages, firmware, hostname, image ID, kernel command line |
| `mkosi.extra/` | OS files for both profiles: network, mDNS, SSH configuration, unit presets, the `photo-frame` user |
| `mkosi.postinst` | Check of the operator key and the SSH host key |
| `mkosi.profiles/app/` | App extension only: no OS image and no OS packages |
| `mkosi.profiles/netboot/` | Installer: output format `uki`, and `frame-install` |
| `mkosi.profiles/disk/` | Frame: disk format, partition definitions (`mkosi.repart/`), `/var` creation, sysupdate transfers, health check, frame name (`frame-name`), Wi-Fi (`iwd`, `80-wifi.network`, D-Bus rule), kiosk display (`usr/lib/frame-os/kiosk*`), labwc configuration and on-screen keyboard files (`usr/share/frame-os/`) |
| `mkosi.images/base/` | Debian and Python tree that the OS image and the app extension are built on |
| `mkosi.images/photo-frame-app/` | App extension: venv, app files, units |
| `local/` | Operator key and SSH host key (git-ignored) |
| `out/` | Build output (git-ignored) |

mkosi reads each of these names automatically: `mkosi.conf` (settings), `mkosi.extra/` (files copied into the image),
`mkosi.profiles/` (build variants of one image) and `mkosi.images/` (more images in the same run).

## Not covered yet

- A failure in the initrd (for example, the root slot is not found) still stops in the initrd emergency shell. The mkosi default initrd has no restart rule. A power cycle starts the fallback.
- Dedicated app health endpoint (internet updates currently probe the home page and service state)
- Configuration as a confext
- Secure Boot signing
- Touch check
- Login and encryption (HTTPS) for the settings page on the local network
- Wi-Fi: no setup network for a phone. The owner joins a network on the frame screen. Hidden and enterprise (802.1X) networks cannot be joined.
- On-screen keyboard: US English layouts only, light colours only. No key to close the keyboard: it closes when the user taps outside a text field.
