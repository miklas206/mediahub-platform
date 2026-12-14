import type { PackageStatus } from "./app-package";
import type { AppInfo } from "./contracts";

export const clientHelp =
  "MediaSeed is online. qBittorrent is unavailable. Open MediaSeed and check the VPN connection and torrent client.";

export function packageReadiness(data?: PackageStatus, failed = false) {
  const installed = data?.installed ?? data?.state === "succeeded";
  const unknown = { installed, status: "unknown", label: "Status unavailable" };
  if (failed || !data || data.state === "unavailable") return unknown;
  if (["queued", "running"].includes(data.state))
    return { installed, status: "unknown", label: "Installation in progress" };
  if (!installed)
    return {
      installed,
      status: "unknown",
      label:
        data.state === "failed"
          ? "Installation failed"
          : data.state === "succeeded"
            ? "Installation missing"
            : "Not installed",
    };
  if (data.running === false)
    return { installed, status: "stopped", label: "Stopped" };
  if (data.running === true && data.ready === true)
    return { installed, status: "healthy", label: "Ready" };
  if (data.running === true && data.ready === false)
    return { installed, status: "degraded", label: "Running · not ready" };
  return unknown;
}

// Accept the old short links and registered installation IDs. Unknown IDs
// must never select the Seedbox wizard by default.
export function setupPath(id: string, apps: AppInfo[] = []) {
  const registered = apps.find(
    (app) => app.id === id && !app.isMock,
  )?.packageId;
  const key = (registered || id).replace(/^org\.mediahub\./, "");
  switch (key) {
    case "plex":
    case "jellyfin":
    case "seedbox":
      return "/apps/install/" + key;
    case "mediaseed":
    case "mediavpn":
    case "mediaupload":
    case "video-downloader":
    case "fjordhub":
      return "/store/" + key;
    default:
      return null;
  }
}
