import { expect } from "storybook/test";
import preview from "./.storybook/preview";
import { HubAppCard } from "../src/hub-frame";
import { Link } from "react-router-dom";
const meta = preview.meta({
  component: HubAppCard,
  tags: ["ai-generated"],
  decorators: [
    (Story) => (
      <div className="hub-app-grid reference-app-grid">
        <Story />
      </div>
    ),
  ],
});
export const Setup = meta.story({
  args: {
    entry: {
      id: "org.mediahub.mediavpn",
      name: "MediaVPN",
      status: "unknown",
      configured: false,
      statusLabel: "Not set up",
      description: "Manage VPN connections and app access.",
    },
    children: (
      <div className="hub-card-footer">
        <Link className="hub-card-action" to="/store/mediavpn">
          Set up MediaVPN
        </Link>
      </div>
    ),
  },
  play: async ({ canvas }) => {
    await expect(canvas.getByRole("link")).toHaveAttribute(
      "href",
      "/store/mediavpn",
    );
  },
});
export const Installed = meta.story({
  args: {
    entry: {
      id: "org.mediahub.plex",
      name: "Plex",
      status: "healthy",
      configured: true,
      statusLabel: "Healthy",
      description: "Your media library and streaming server.",
    },
    children: (
      <div className="hub-card-footer">
        <a
          className="hub-card-action"
          href="https://plex.example/"
          rel="noopener noreferrer"
          target="_blank"
        >
          Open Plex ↗
        </a>
      </div>
    ),
  },
});
