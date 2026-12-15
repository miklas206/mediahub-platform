import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, it, expect } from "vitest";
import { setLanguage } from "./i18n";
import { CopySummary, working } from "./storage-copy-view";

const job = {
  operationId: "a".repeat(32),
  sha256: "f".repeat(64),
  bytes: 39000,
  files: 5,
  source: "/source",
  destination: "/destination",
  requiredBytes: 78000,
  freeBytes: 100000,
};
afterEach(() => setLanguage("en"));
describe("Jellyfin data copy", () => {
  it("shows size, reserve, source checksum and destination before approval", () => {
    setLanguage("da");
    const html = renderToStaticMarkup(
      <CopySummary job={{ ...job, phase: "review" }} />,
    );
    for (const text of [
      "Gennemgå før kopiering",
      "Behov inkl. reserve",
      "Ledig plads",
      job.sha256,
      job.source,
      job.destination,
    ])
      expect(html).toContain(text);
    expect(html).not.toContain("Ens SHA-256");
  });
  it("shows matching checksums only after verifying the copy", () => {
    setLanguage("da");
    for (const phase of ["failed", "interrupted", "ready", "cancelled"]) {
      const html = renderToStaticMarkup(
        <CopySummary job={{ ...job, phase, copySha256: job.sha256 }} />,
      );
      expect(html.includes("Ens SHA-256")).toBe(phase === "ready");
    }
  });
  it("reports partial work and errors in Danish", () => {
    setLanguage("da");
    const html = renderToStaticMarkup(
      <CopySummary
        job={{
          ...job,
          phase: "failed",
          message: "The destination is not empty. Choose another folder.",
          partial: true,
        }}
      />,
    );
    expect(html).toContain("Målmappen er ikke tom.");
    expect(html).toContain("delvis kopi");
  });
  it("announces progress and the separate activation step", () => {
    const html = renderToStaticMarkup(
      <CopySummary job={{ ...job, phase: "copying", processedBytes: 24880 }} />,
    );
    expect(html).toContain("<progress");
    expect(html).toContain('value="24880"');
    expect(working("copying")).toBe(true);
    expect(working("ready")).toBe(false);
    expect(working("activating")).toBe(true);
  });
});
