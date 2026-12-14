# MediaHub

MediaHub is the hub for MediaSeed, MediaVPN, Plex, Jellyfin, Cloudflare and the optional FjordHub integration. Healthcheck is built in. The Overview shows app health, downloads, tracker account data and VPN use when the relevant apps are configured.

Release source: [miklas206/mediahub-platform](https://github.com/miklas206/mediahub-platform), branch `main`. The separate beta repository is [miklas206/fjordcopy](https://github.com/miklas206/fjordcopy).

## First installation

| Host | Start here | First usable feature |
|---|---|---|
| Windows with Docker Desktop | [Download and review the PowerShell installer](docs/install.md#windows-with-docker-desktop) | Create an administrator and open Settings → Healthcheck on this PC. This is a local Core and Agent preview. |
| Proxmox | [Create a new guest](docs/install.md#proxmox) | Open Apps, choose Jellyfin, review the new media folders and install it. The guest also prepares Plex, MediaSeed, MediaVPN and the host updater. |
| Prepared Linux with a separate mounted data disk | [Review the host checks](docs/install.md#advanced-prepared-linux-host-installation), then run `sudo sh install.sh --hub-stack` in a reviewed checkout | Create an administrator, review storage and choose an app. VPN use requires working TUN access and your own profile. |

Already installed? Use **Settings → Updates** on managed Linux or [the Windows update command](docs/install.md#update-an-existing-windows-installation). Keep the original folder, volumes and CA. For an empty library, add a test file you own and scan the selected folder in the app.

## Runtime and storage

The hub stack runs the Core and local Agent in one process, behind an HTTPS passthrough proxy. Its Docker socket access and installation policies are privileged host capabilities. Independent MediaSeed and MediaVPN applications have separate Compose projects, data and credentials. Remote Agents remain supported.

Media mounts are external to the hub database and app data. Reinstalling the hub must preserve those mounts and their contents. Configure the existing movie, series, other-media and download paths explicitly; never format, recursively change ownership, or delete a media directory during app cleanup.

Uninstalling an app removes its saved settings, accounts, VPN profiles and app-owned databases. Reinstallation starts with a fresh setup. Media files and downloads remain on their existing storage. Host provisioning, TLS and Hub integration identities remain available to prepare the next installation. Updates continue to preserve app settings.

A fresh installation opens the administrator setup wizard. App data and accounts are not copied from beta. The managed Linux installer prepares separate Compose projects for MediaSeed and MediaVPN. A registered URL alone does not install an app. See [app management](docs/app-runtime.md) and [installation](docs/install.md).

## Updates

Build from an authenticated checkout when repository access is required. The hub's `release_repository` setting and host updater's `sourceRepository` policy must both select `miklas206/mediahub-platform`.

Private source updates support a dedicated read-only GitHub deploy key through `MEDIAHUB_SOURCE_GIT_REPOSITORY` and `MEDIAHUB_SOURCE_GIT_SSH_DIR`. Keep host verification enabled and private keys outside source archives. The encrypted GitHub-token flow is also available. Hub source updates and independent app updates are separate operations.

Normal upgrades keep rollback snapshots of the database, secrets, runtime policies and pinned images. Destructive fresh reinstalls require explicit authorization and verification that external media remains intact before old app state is removed.

## Development and attribution

Use [pyproject.toml](pyproject.toml), [requirements.lock](requirements.lock) and [frontend/package.json](frontend/package.json). Run focused Python tests, TypeScript, relevant frontend tests and builds. Keep secrets, production data, logs and media outside Git and build contexts.

This release promotes the MediaHub beta implementation while retaining the MediaHub history and Apache-2.0 [license](LICENSE). FjordHub inspired the hub-oriented organization and remains an independently managed optional app.

Administrators can connect SMB3 NAS storage and create LAN-only Windows shares in **Settings → Storage**. See the [storage guide](docs/windows-folder-access.md) for setup, prerequisites, Windows mapping and rollback.
