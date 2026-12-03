# Wathiq server (Cloudflare Workers + D1)

Built bundle of the Wathiq server and web app — the source code is private.
Free plan, no card: Workers static assets (the app), D1 (listings, photos, PDFs).

Deploy: Cloudflare dashboard → Workers & Pages → Create → Import a repository →
this repository → **Root directory: `server`** → Deploy.

Optional settings (Worker → Settings → Variables and secrets):

| Name | Use |
|---|---|
| `ADMIN_TOKEN` | password for the `/admin` dashboard |
| `INVITE_CODES` | comma-separated codes required to sign up (empty = open sign-up) |
| `ANTHROPIC_API_KEY` | enables the AI description rewrite |
| `PUBLIC_ORIGIN` | custom domain, e.g. `https://wathiq.sa` |

Map data is read from the GitHub Pages copy (updated weekly by the `map-data` workflow).
