# Midway of Madness — Item & Hero Reference

Static reference site for Dota 2's **Midway of Madness** (`dark_carnival`) event: all 29 heroes, 27 antiques, 148 base items, 176 souvenirs, hero-exclusive highlights, and recursive item build trees.

## Run locally

```bash
python3 -m http.server 8000
```

Then open [http://localhost:8000](http://localhost:8000).

## Deploy to GitHub Pages

1. Push this repository to GitHub (branch `main`).
2. In your repository settings, go to **Settings → Pages**.
3. Under **Build and deployment**, set **Source** to **Deploy from a branch**, select **`main`** and **`/ (root)`**, then save.

All asset paths (`data.json`, `icons/*`) are relative and `.nojekyll` is included, so it works on both root domains and `https://<user>.github.io/<repo>/`.

## Refresh data after a Dota 2 update

```bash
python3 scripts/update_data.py
```

This sparse-clones `SteamDatabase/GameTracking-Dota2`, extracts `midway_of_madness_raw.json`, rebuilds `data.json`, downloads any missing icons, prunes unused icons, and removes the temporary `gt/` folder automatically.

Optional flags:
- `--keep-gt` — keep the `gt/` checkout after building
- `--skip-sync` — reuse an existing `gt/` checkout without running git

## Layout

- `index.html`, `data.json`, `icons/` — static GitHub Pages site
- `midway_of_madness_raw.json` — full raw KV1/KV3 dump of the event files
- `scripts/update_data.py` — one-command updater for raw data, `data.json`, and `icons/`

## Disclaimer

This project (code, data-extraction scripts, and UI) was generated with AI using **Antigravity** (powered by **Claude Opus 5.5** and **Gemini 4 Neon**). Dota 2 game data and assets belong to Valve Corporation.
