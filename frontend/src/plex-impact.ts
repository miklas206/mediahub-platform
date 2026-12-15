import { api } from "./api";
import type { RuntimeSnapshot } from "./use-service-snapshot";
import { t } from "./i18n";

export async function playbackImpact(appId: string) {
  try {
    const { report } = await api<RuntimeSnapshot>(
      "/apps/" + encodeURIComponent(appId) + "/runtime",
    );
    const count = report.plex?.activeStreams;
    if (
      report.available &&
      !report.observationHealth &&
      !report.cached &&
      typeof count === "number" &&
      Number.isSafeInteger(count) &&
      count >= 0
    ) {
      return (
        t(
          "Active Plex sessions: {count}. The queue checks again before installation.",
          { count },
        ) + " "
      );
    }
  } catch {
    /* The queue independently checks for activity on the host. */
  }
  return (
    t(
      "Current playback count unavailable. The queue waits for a verified count.",
    ) + " "
  );
}
