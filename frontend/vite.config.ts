import danish from "./src/locales/da.json";
import { join } from "node:path";
import { readFileSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// Include the login chrome in both languages without eagerly loading every admin message.
const entryText = [
  "application.tsx",
  "hub-frame.tsx",
  "notification-popup.tsx",
  "confirmation-dialog.tsx",
]
  .map((file) =>
    readFileSync(new URL("./src/" + file, import.meta.url), "utf8"),
  )
  .join("\n");
const loginTranslations = Object.fromEntries(
  Object.entries(danish).filter(
    ([key]) =>
      entryText.includes(key) ||
      /incorrect username|authenticator|login attempts|recovery code|sign in again/i.test(
        key,
      ),
  ),
);

export default defineConfig({
  define: { __LOGIN_TRANSLATIONS__: JSON.stringify(loginTranslations) },
  test: { include: ["src/**/*.test.{ts,tsx}"] },
  plugins: [
    react(),
    tailwindcss(),
    {
      name: "compress-versioned-assets",
      apply: "build",
      // Vite resolves preload links and CSS references after generateBundle.
      // Compress the final files, including those late substitutions.
      writeBundle({ dir }, bundle) {
        if (!dir) return;
        for (const fileName of Object.keys(bundle)) {
          if (!/^assets\/.*-[a-zA-Z0-9_-]{8}\.(css|js)$/.test(fileName))
            continue;
          const output = join(dir, fileName);
          const contents = readFileSync(output);
          if (contents.length < 1024) continue;
          writeFileSync(output + ".gz", gzipSync(contents, { level: 9 }));
        }
      },
    },
  ],
  server: {
    proxy: { "/api": { target: "http://127.0.0.1:18765", changeOrigin: true } },
  },
});
