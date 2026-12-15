import { expect, test } from "@playwright/test";

for (const width of [390, 1440]) {
  test(
    "review and re-confirm a changed package at " + width + "px",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 920 });
      let mode = "offline";
      let revision = 4;
      const queued: string[] = [];
      const digest = () => String(revision).repeat(64);
      const app = "/app-packages/video-downloader";
      await page.route("**/api/**", async (route) => {
        const request = route.request();
        const path = new URL(request.url()).pathname.replace(
          /^\/api(?:\/v1)?/,
          "",
        );
        let data: unknown = [];
        if (path === "/auth/status") data = { needsSetup: false };
        else if (path === "/auth/me")
          data = {
            id: "test",
            username: "tester",
            role: "administrator",
            csrf: "test",
            language: "da",
          };
        else if (path === "/setup/status") data = { setup_required: false };
        else if (path === "/settings")
          data = {
            display_name: "MediaHub",
            theme: "dark",
            advanced_mode: false,
            visible_navigation: ["/", "/settings"],
            dashboard_sections: [],
          };
        else if (path === "/updates/summary")
          data = { count: 0, items: [], notifications: [] };
        else if (path === "/events/stream")
          return route.fulfill({
            contentType: "text/event-stream",
            body: "retry: 60000\n\n",
          });
        else if (path === app + "/activity") data = { running: 0, waiting: 0 };
        else if (path === app && request.method() === "POST") {
          const approved = request.postDataJSON().confirmedCatalog;
          if (approved !== digest())
            return route.fulfill({
              status: 409,
              json: {
                error: {
                  code: "catalog_changed",
                  message:
                    "Refresh the package catalog and confirm this version again.",
                },
              },
            });
          queued.push(approved);
          data = { operationId: "queued" };
        } else if (path === app)
          data = {
            available: true,
            installed: true,
            running: true,
            ready: true,
            version: "1.4.3",
            state: "succeeded",
            observedAt: Date.now() / 1000,
          };
        else if (path.startsWith("/app-packages/catalog")) {
          data = {
            state: mode,
            source: mode === "online" ? "github" : "cached",
            sequence: revision,
            digest: digest(),
            keyId: "a".repeat(16),
            verifiedAt: 1797345160,
            hostReady: true,
            hubVersion: "0.6.115",
            apps: [
              {
                app: "video-downloader",
                version: "1.4." + revision,
                sha256: "c".repeat(64),
                minimumHub: "0.6.96",
                eligible: mode === "online",
                reason: mode === "online" ? null : "unverified",
              },
            ],
          };
        }
        return route.fulfill({ json: { data, error: null } });
      });
      await page.goto("/store/video-downloader");
      const panel = page.locator(".signed-catalog");
      const action = page.locator(".library-setup button.primary");
      const accept = page.locator(".confirmation-actions button.primary");
      await expect(panel).toContainText("Ingen forbindelse til GitHub");
      await expect(panel).toContainText("Sidst verificeret");
      await expect(panel).toContainText("1.4.4");
      await expect(action).toHaveCount(0);
      mode = "online";
      await panel.getByRole("button", { name: "Opdatér katalog" }).click();
      await expect(action).toBeEnabled();
      await action.click();
      await expect(page.locator(".confirmation-message")).toContainText(
        "1.4.4",
      );
      revision++;
      await accept.click();
      // A separate SSE warning is allowed when the synthetic event stream closes.
      const notices = page.locator(".notification-popup").filter({
        hasText: /Signaturen er bekræftet|godkend versionen igen/,
      });
      await expect(notices).toHaveCount(1);
      await expect(page.getByRole("alert")).toContainText(
        "godkend versionen igen",
      );
      expect(queued).toHaveLength(0);
      await expect(panel).toContainText("1.4.5");
      await action.click();
      await expect(page.locator(".confirmation-message")).toContainText(
        "1.4.5",
      );
      await page.keyboard.press("Escape");
      await expect(accept).toHaveCount(0);
      expect(queued).toHaveLength(0);
      await action.click();
      await accept.click();
      await expect.poll(() => queued).toEqual([digest()]);
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBeLessThanOrEqual(width + 1);
    },
  );
}
