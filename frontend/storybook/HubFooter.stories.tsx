import { expect } from "storybook/test";
import preview from "./.storybook/preview";
import { HubFooter } from "../src/hub-frame";
const meta = preview.meta({ component: HubFooter, tags: ["ai-generated"] });
export const CssCheck = meta.story({
  args: { version: "0.6.115" },
  play: async ({ canvas }) => {
    await expect(
      getComputedStyle(canvas.getByRole("contentinfo")).display,
    ).toBe("flex");
  },
});
export const Loading = meta.story({});
