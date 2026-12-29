# Quizify standalone (Docker, no Home Assistant)

This fork packs [Quizify](https://github.com/mholzi/quizify) by Markus Holzhäuser
into a single Docker container that runs without Home Assistant. Questions,
TV view, phone pages and game logic are Quizify's own; the container adds an
**auto host**, so a quiz night needs no admin page and no TV remote:

1. The TV opens `http://<server-ip>:8090/quizify/dashboard` once and shows the
   lobby with a QR code.
2. Players scan the code and join on their phones.
3. In the lobby every phone has a **Categories** button. A category is dropped
   when more than half of the players deselect it. The TV shows
   "17 of 18 categories · without K-Pop".
4. As soon as at least 2 players are in and nobody new joined (or voted) for
   15 seconds, the game starts by itself: all remaining categories, all
   difficulties, Lightning round, Hot Seat, power-ups and the final wager.
5. Every normal question gets 25 seconds; after each reveal the game moves on
   by itself after 12 seconds.
6. The final results stay on screen for 90 seconds, then a fresh lobby opens.
   Phones offer to rejoin with the name already filled in.

What needs Home Assistant is not available: spoken announcements (TTS), party
lights and music on speakers. Seasonal packs (Christmas, Halloween, Carnival
...) are only offered in their season.

## Run it

```bash
mkdir quizify && cd quizify
curl -O https://raw.githubusercontent.com/bjberry80/quizify_docker/main/standalone/docker-compose.yml
mkdir data && sudo chown 568:568 data
docker compose up -d
```

Then open `http://<server-ip>:8090/quizify/dashboard` on the TV. Use the IP
address (or a `.local`/`.lan` name): the QR code takes the address from the TV.

To build the image yourself instead, clone this repository and run
`docker build -t quizify:local .` in its root.

## Settings

Put them in a `.env` file next to `docker-compose.yml`.

| Variable | Default | Meaning |
|---|---|---|
| `QUIZIFY_LANGUAGE` | `de` | Question and UI language (`de`, `en`, `es`, `fr`, `nl` as far as packs exist) |
| `QUIZIFY_AUTO` | `1` | Auto host on; `0` = classic mode with the admin page |
| `QUIZIFY_AUTO_MIN_PLAYERS` | `2` | Players needed for the automatic start |
| `QUIZIFY_AUTO_QUIET` | `15` | Seconds without a new join or vote before the start |
| `QUIZIFY_AUTO_ROUNDS` | `20` | Questions per game (1-50) |
| `QUIZIFY_TIMER` | `25` | Seconds per normal question; `0` = Quizify's 20/15/10 s by difficulty |
| `QUIZIFY_AUTO_REVEAL` | `12` | Seconds on the answer reveal |
| `QUIZIFY_AUTO_FINALE` | `90` | Seconds of final results before a new lobby |
| `QUIZIFY_EXCLUDE` | | Packs that never play, e.g. `k-pop-de,monarchie-tratsch-de` |
| `QUIZIFY_SEASONAL` | `0` | `1` = offer seasonal packs all year |
| `QUIZIFY_ADMIN_PIN` | | PIN for `/quizify/pair`, which pairs a phone as host for the admin page |
| `QUIZIFY_ALLOWED_HOSTS` | | Extra host names behind a reverse proxy, e.g. `quiz.example.com` |

Data (statistics, admin token) lives in `./data`. Delete
`data/admin_token.json` and restart to sign out every paired host.

## Kurz auf Deutsch

Fernseher auf `http://<server-ip>:8090/quizify/dashboard`, Spieler scannen den
QR-Code. Ab 2 Spielern und 15 Sekunden ohne neue Anmeldung startet das Spiel
von selbst. In der Lobby kann jeder am Handy Kategorien abwählen, die Mehrheit
entscheidet. Alle Einstellungen stehen in der Tabelle oben und kommen in eine
`.env` neben der `docker-compose.yml`.

## How it works

`standalone/quizify_server.py` starts Quizify's own standalone server
(`scripts/dev_server.py`, `StandaloneRuntime`) and adds the auto host, the
category vote, PIN pairing and a small overlay script on the TV and phone
pages. It does not change any file under `custom_components/`, so the fork can
follow upstream with a plain merge.

## License

MIT, like Quizify. Quizify is © Markus Holzhäuser; see `LICENSE`.
