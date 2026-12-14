# MediaHub Storybook

Use Node 22.12+ and pnpm. Run `pnpm install --frozen-lockfile` in the frontend first. In this directory run the following commands.

```sh
pnpm install --frozen-lockfile
pnpm exec playwright install chromium --only-shell
pnpm test
pnpm build
pnpm dev
```

Open http://127.0.0.1:6006. The stories import the actual application components and styles. They use local fixtures and an in-memory router. This directory has its own lockfile because the browser addon requires Vitest 4 while the main application uses Vitest 3.
