import { defineConfig } from "vitest/config";
import adapter from "@sveltejs/adapter-static";
import { sveltekit } from "@sveltejs/kit/vite";
import tailwindcss from "@tailwindcss/vite";

// The pages call the server that served them (see src/lib/api.ts). In dev that
// is Vite, so proxy the API routes to the real server (release/, on :5000) and
// the browser only ever talks to the Vite origin, the one VS Code auto-forwards.
// Override the target with API_SERVER if the server runs elsewhere.
const API_SERVER = process.env.API_SERVER ?? "http://doodlebot-ai-live-server:5000/";
const apiProxy = Object.fromEntries(
  // NB: proxy the admin *API* subpaths individually, not the `/admin` prefix —
  // `/admin` itself is the SvelteKit admin page route and must not be proxied.
  [
    "/client",
    "/sketch",
    "/resource",
    "/events",
    "/admin/events",
    "/admin/sketch",
    "/admin/vectorization",
    "/admin/sessions",
    "/admin/test-draw",
    // The robots API, called by static/robots.html and static/viewer.html (in dev,
    // open them as /robots.html and /viewer.html).
    "/api",
  ].map((path) => [path, { target: API_SERVER, changeOrigin: true }]),
);

export default defineConfig({
  server: {
    host: "0.0.0.0",
    proxy: apiProxy,
  },
  plugins: [
    tailwindcss(),
    sveltekit({
      compilerOptions: {
        // Force runes mode for the project, except for libraries. Can be removed in svelte 6.
        runes: ({ filename }) =>
          filename.split(/[/\\]/).includes("node_modules") ? undefined : true,
      },
      adapter: adapter(),
      inlineStyleThreshold: -1,
      output: {
        bundleStrategy: "inline"
      },
    }),
  ],
  test: {
    expect: { requireAssertions: true },
    projects: [
      {
        extends: "./vite.config.ts",
        test: {
          name: "server",
          environment: "node",
          include: ["src/**/*.{test,spec}.{js,ts}"],
          exclude: ["src/**/*.svelte.{test,spec}.{js,ts}"],
        },
      },
    ],
  },
});
