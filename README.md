# Binderkeep
Self-hosted Magic: The Gathering collection tracker. Card data and prices from Scryfall.

## Deploy
1. Create a GitHub repo named `binderkeep`, push these files to `main`, and wait for the Actions build.
2. In Dockge, make a stack with `compose.yaml` (put in your GitHub name, lowercase).
3. Private repo: first run `docker login ghcr.io` with a token that has `read:packages`.
4. Open `http://SERVER:8590`. Update later with Dockge's update button.

No login is built in: keep it on your LAN or Tailscale. Back up `data/`.

## Roadmap
Decks and missing cards, wishlists, CSV export, value chart, camera scanning.
