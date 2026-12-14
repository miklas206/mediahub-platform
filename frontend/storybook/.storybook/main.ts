import { defineMain } from "@storybook/react-vite/node";

export default defineMain({
  stories: ["../*.stories.@(js|jsx|mjs|ts|tsx)"],
  addons: [
    "@storybook/addon-mcp",
    "@storybook/addon-themes",
    "@storybook/addon-vitest",
  ],
  staticDirs: ["../../public"],
  async viteFinal(config) {
    config.resolve = {
      ...config.resolve,
      dedupe: ["react", "react-dom", "react-router-dom"],
    };
    return config;
  },
  framework: "@storybook/react-vite",
});
