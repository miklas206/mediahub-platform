import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, it, expect } from "vitest";
import { setLanguage } from "./i18n";
import { CatalogPanel, eligible, type Channel } from "./signed-catalog";

const entry = {
  app: "video-downloader",
  version: "1.4.7",
  sha256: "2".repeat(64),
  minimumHub: "0.6.96",
  eligible: true,
  reason: null,
};
const channel: Channel = {
  source: "github",
  state: "online",
  digest: "a".repeat(64),
  sequence: 10,
  keyId: "1".repeat(16),
  publishedAt: 1797345100,
  verifiedAt: 1797345160,
  checkedAt: 1797345200,
  apps: [entry, { ...entry, app: "plex-gpu-transcoder" }],
  hostReady: true,
  hubVersion: "0.6.115",
};
function render(change: Partial<Channel> = {}, plexId?: string) {
  setLanguage("da");
  return renderToStaticMarkup(
    <MemoryRouter>
      <CatalogPanel
        catalog={{ ...channel, ...change }}
        loading={false}
        feedback={false}
        error=""
        check={async () => {}}
        plexId={plexId}
      />
    </MemoryRouter>,
  );
}
afterEach(() => setLanguage("en"));
describe("signed package offers", () => {
  it("only links to an eligible package or a registered Plex server", () => {
    const html = render();
    expect(html).toContain("Signaturen er bekræftet");
    expect(html).toContain("Video Downloader · 1.4.7");
    expect(html).toContain('href="/store/video-downloader"');
    expect(html).toContain(entry.sha256);
    expect(html).not.toContain("#plex-acceleration");
    expect(render({}, "server 1")).toContain(
      "/apps/server%201#plex-acceleration",
    );
  });
  it.each(["offline", "rejected", "cache-error", "cached", "bundled"] as const)(
    "keeps the previous release and date visible without links for %s",
    (state) => {
      const html = render({ state, source: "cached" }, "server");
      expect(html).toContain("Sidst verificeret");
      expect(html).toContain("Kun visning");
      expect(html).toContain("1.4.7");
      expect(html).not.toContain("href=");
    },
  );
  it("separates the date on the installation medium from a live check", () => {
    const html = render({
      state: "bundled",
      source: "bundled",
      verifiedAt: null,
    });
    expect(html).toContain("Medfølger i MediaHub");
    expect(html).not.toContain("Sidst verificeret");
  });
  it("blocks malformed responses, errors and unsupported packages", () => {
    expect(eligible(channel, entry.app)).toBe(true);
    for (const change of [
      { hostReady: false },
      { digest: "b" },
      { source: "cached" as const },
      { apps: [] },
    ]) {
      expect(eligible({ ...channel, ...change }, entry.app)).toBe(false);
    }
    expect(eligible(channel, entry.app, "timeout")).toBe(false);
    expect(eligible(undefined, entry.app)).toBe(false);
    expect(render({ apps: [{ ...entry, app: "constructor" }] })).not.toContain(
      "href=",
    );
  });
  it("explains the required and installed versions for a blocked package", () => {
    const html = render({
      apps: [{ ...entry, minimumHub: "77.0.0", reason: "hub" }],
    });
    expect(html).toContain(
      "Kræver MediaHub 77.0.0 eller nyere. Serveren kører 0.6.115.",
    );
    expect(html).not.toContain("href=");
  });
});
