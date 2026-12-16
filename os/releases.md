# Internet updates

The frame checks [the latest stable release](https://github.com/MoreShields/photo-frame/releases/latest) shortly after boot and about every six hours, with up to five minutes of jitter. Failed checks retry after about 15 minutes. In **Settings**, tap the refresh icon to check immediately. When an update is available, the button changes to a download icon. Tap it and confirm. The installed version appears beside the QR code at the bottom of the page. Keep the frame powered. The display restarts and the frame may reboot. Checks alone never install anything.

## Enable existing frames

Once per older frame, build and deploy a local full image from this revision or later using [SSH deployment](README.md#ssh-deployment). New local disk installs already include the updater. The settings row stays hidden when no updater service is present. A local build dated later than a release can already be ahead of the channel.

The existing trusted-LAN model applies. Anyone able to use the local settings page can initiate a signed update, including a possible reboot. The portal sends only status, check and install commands to a root-owned Unix socket. Clients cannot choose versions, URLs, files or shell commands.

## Publish from GitHub

1. Keep the repository public so frames can fetch releases without storing tokens. Configure the Actions secret `FRAME_RELEASE_KEY` with the Ed25519 PEM corresponding to [release.pub](mkosi.profiles/disk/mkosi.extra/usr/lib/frame-os/release.pub). Back up the signing key securely. Changing this trust anchor requires a transition release signed with the old key or a local full deployment.
2. From [Frame release](https://github.com/MoreShields/photo-frame/actions/workflows/release.yml), select **Run workflow** on main. Choose the release kind below. The default is **app**.
3. The workflow runs tests, builds in a clean checkout and signs in a separate job. It creates a draft tagged `vYYYYMMDD.HHMMSS` (UTC) and publishes it as latest after upload. Inspect failed drafts before retrying. Keep releases available while any manifest references their files.

| Kind | When to use it | New payloads | On a frame already current on the other component |
| --- | --- | --- | --- |
| **app** | Portal, slideshow or provider changes | App extension | Restarts the app and display without rebooting |
| **os** | Kernel, drivers, updater or system services | Root filesystem and UKI | Reboots and keeps the installed app |
| **full** | First release or coordinated changes | All three | Reboots and activates the new app after a healthy boot |

Each release also carries one signed manifest. A single-component release verifies the previous manifest and retains the other component’s version and hashes. Frames compare each component independently, so a newer local build of one cannot hide an update to the other. A frame behind on both downloads both even when the latest release is app-only. The portal presents one update action.

**Upgrade path for the original updater.** Before using **os** alone, install a **full** release from this revision or later on frames running OS `20261216.054009`. That initial updater rejects manifests where the OS version exceeds the app version. An app-only release works with that updater but cannot replace it. Frames that miss the transition can catch up after the next app or full release, or via a local full deployment.

Keep extensions compatible with the installed Debian 13 runtime. A new OS must still merge the previous extension during trial boot. The OS-only build skips the app subimage and produces no provisioning disk. For local development use [SSH deployment](README.md#ssh-deployment).

**Never upload a normal local disk build.** It contains SSH credentials. The public workflow disables autologin, omits operator credentials and checks the resulting root. Only update payloads are published. Before the first internet OS upgrade the updater preserves the existing host key and authorized keys in root-only storage under `/var/lib/frame-ssh`. A public root by itself is unsuitable for provisioning a blank disk.

## Verification and recovery

The frame downloads `releases/latest/download/frame.signed` over HTTPS. Its first 64 bytes are an Ed25519 signature over the remaining JSON. Both the publisher and frame validate the signature, format, timestamp versions, exact filenames and SHA-256 values. The frame fetches only needed files from fixed versioned URLs and checks every digest before staging.

The installer uses the [same transfers as SSH](deploy/apply). It stages the inactive root and trial UKI, then waits for the boot counter to be cleared before activating the saved extension. A fallback boot retains the previous app. A failed extension activation attempts to restore the old link and restart the services. Secure Boot and unattended recovery from initrd failures remain separate work.

Check `journalctl -u frame-update.service -b` and `systemctl status frame-os-health.service` on the frame. Allow at least 1 GiB free under /var for current payloads. Avoid concurrent SSH and internet deployments. Use a new version for fixes, since the updater skips downgrades.
