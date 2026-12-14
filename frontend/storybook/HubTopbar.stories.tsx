import { expect } from "storybook/test";
import preview from "./.storybook/preview";
import { HubTopbar } from "../src/hub-frame";
const meta = preview.meta({ component: HubTopbar, tags: ["ai-generated"] });
export const Account = meta.story({
  args: { username: "Demo", displayName: "MediaHub" },
  play: async ({ canvas }) => {
    await expect(
      canvas.getByRole("link", { name: "Account settings" }),
    ).toHaveAttribute("href", "/settings");
  },
});
