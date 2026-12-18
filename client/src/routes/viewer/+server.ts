// The viewer page is hand-written HTML (./viewer.html), served as is at /viewer. Prerendered,
// so the build writes it out like the Svelte pages.
import html from "./viewer.html?raw";

export const prerender = true;

export const GET = () =>
  new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
