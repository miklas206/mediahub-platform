import { definePreview } from "@storybook/react-vite";
import addonThemes, { withThemeByDataAttribute } from "@storybook/addon-themes";
import { MemoryRouter } from "react-router-dom";
import "../../src/styles.css";
import "../../src/phase2.css";
import "../../src/security.css";
import "../../src/checkboxes.css";
import "../../src/workspace-redesign.css";
import "../../src/reference-workspace.css";
import "../../src/sidebar-themes.css";
import "../../src/navigation-layouts.css";
import "../../src/select-controls.css";
import "../../src/brand-icons.css";
import "../../src/responsive-workspace.css";
import "../../src/hub-home.css";
export default definePreview({
  addons: [addonThemes()],
  parameters: { layout: "fullscreen" },
  decorators: [
    withThemeByDataAttribute({
      themes: { Midnight: "midnight-glass", Classic: "classic" },
      defaultTheme: "Midnight",
      attributeName: "data-look",
    }),
    (Story) => (
      <MemoryRouter>
        <div className="workspace">
          <Story />
        </div>
      </MemoryRouter>
    ),
  ],
});
