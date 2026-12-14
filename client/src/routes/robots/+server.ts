// The robots page is hand-written HTML (./robots.html), served as is at /robots. Prerendered,
// so the build writes it out like the Svelte pages.
import html from "./robots.html?raw";

export const prerender = true;

export const GET = () =>
  new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
