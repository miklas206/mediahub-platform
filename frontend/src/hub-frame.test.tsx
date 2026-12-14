import { afterEach, expect, test } from "vitest";
import { installationName, externalLabel } from "./hub-frame";
import { setLanguage } from "./i18n";
import { safeAppUrl } from "./app-uptime";

afterEach(() => setLanguage("en"));

test("setup titles identify the app without renaming runtime or uninstall pages", () => {
  expect(installationName("/store/mediaupload/")).toBe("MediaUpload");
  expect(installationName("/store/video-downloader")).toBe("Video Downloader");
  expect(installationName("/apps/install/plex")).toBe("Plex");
  expect(installationName("/apps/install/jellyfin")).toBe("Jellyfin");
  expect(installationName("/store/fjordhub/uninstall")).toBeUndefined();
  expect(installationName("/apps/installed-plex")).toBeUndefined();
});

test("app links carry the selected language without changing third-party URLs", () => {
  setLanguage("da");
  const url = "https://app.example/?mode=light#queue";
  for (const app of [
    "mediaupload",
    "video-downloader",
    "plex-gpu-transcoder",
  ]) {
    expect(safeAppUrl(url, "org.mediahub." + app)).toBe(
      "https://app.example/?mode=light&lang=da#queue",
    );
  }
  expect(safeAppUrl(url, "org.mediahub.jellyfin")).toBe(url);
  expect(externalLabel("org.mediahub.fjordhub", "FjordHub")).toBe(
    "Åbn FjordHub i en ny fane",
  );
  setLanguage("en");
  expect(externalLabel("org.mediahub.plex", "Plex")).toBe(
    "Open Plex in a new tab",
  );
  expect(externalLabel("org.mediahub.mediavpn", "MediaVPN")).toBeUndefined();
});
