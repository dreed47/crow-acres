<img src="icon.svg" width="72" height="72" alt="">

# Crow Acres

A crow logic puzzle for your phone, tablet or computer. You host it yourself, and your family and friends play together. No ads, no accounts, no tracking.

<p>
<img src="docs/puzzle.png" width="24%" alt="A half-solved puzzle: a 9 by 9 board of colored squares with three crows and white X marks">
<img src="docs/win.png" width="24%" alt="The win screen, with a crow playing a trumpet, the score and a new badge">
<img src="docs/board.png" width="24%" alt="The family scores for this week, with four players">
<img src="docs/badges.png" width="24%" alt="My stats: levels solved, perfect wins, best streak, golden corns and badges">
</p>

## How to play

Place one crow in every row, every column and every color. Crows can't touch, not even at the corners.

- Tap a square to mark it with an X.
- Double-tap a square to place a crow.
- A wrong crow costs one corn. You have three.

A short first lesson shows you how.

## Features

- 4,000 levels that get harder, plus a daily puzzle and holiday puzzles
- Missed dailies from the last 30 days, just for fun
- Golden Corn: one-corn challenges
- Hints and Crow helpers that you earn
- A wrong crow shows you right away why it was wrong
- A Share button for your daily result, without spoilers
- Family scores for today, this week and all time, with weekly prizes
- Cheers: send a caw, a corn or a feather to someone in your family, up to 5 a day
- Monday recap: everyone who played last week gets one funny award
- Fill the barn: each family collects corn together every week, and a full barn gives a Hint to everyone who helped
- Several separate families on one server
- Badges, streaks, crow outfits, and an owl that visits now and then with a few tricks, with an owl book to fill
- A What's new window with the latest updates
- Works offline after the first visit, and installs like an app on iPhone, iPad and Android
- One player can use several devices

<img src="docs/tablet.png" width="50%" alt="The puzzle on a tablet, with a bigger board">

## Install

You need a machine that runs [Docker](https://docs.docker.com/engine/install/) with Docker Compose. These steps are for Linux.

1. Get the files:

   ```sh
   git clone https://github.com/dreed47/crow-acres.git
   cd crow-acres
   ```

2. Make the folder for the scores. The score server runs as user 1000, so that user must own it:

   ```sh
   mkdir data
   sudo chown 1000:1000 data
   ```

3. Start the game:

   ```sh
   docker compose up -d --wait
   ```

4. Open `http://localhost:8088` on that machine. The game works right away.

5. Put HTTPS in front of it, as the next section shows. Phones need HTTPS to install the game, to play offline and to use the `/manage` page's **Keep me logged in on this device** option.

### Add HTTPS

Any HTTPS server or tunnel works. Tell the game which one you use, so that it can limit wrong codes for each visitor:

1. Copy the settings file: `cp .env.example .env`
2. In `.env`, set `CROW_VISITOR`:

   | Value | Use it for |
   | --- | --- |
   | `direct` | Nothing in front of the game. The default. |
   | `proxy` | Your own HTTPS server, such as Caddy, that sets `X-Forwarded-For` |
   | `cloudflare` | A Cloudflare Tunnel or the Cloudflare proxy |

3. Run `docker compose up -d --wait` again.

For example, this is a whole [Caddy](https://caddyserver.com) configuration:

```
crows.example.com {
    reverse_proxy localhost:8088
}
```

With `proxy` or `cloudflare`, don't also open port 8088 to the internet. Someone who connects to it directly could fake their address. To change the port, set `CROW_PORT` in `.env`.

## Set up your family

1. Show the first family code, which the server makes for you:

   ```sh
   docker exec crow-acres-scores python3 /app/scores.py families
   ```

2. Set a password for the manage page. Type it, then press Enter. It shows on the screen as you type:

   ```sh
   docker exec -i crow-acres-scores python3 /app/scores.py password
   ```

3. Open `/manage` on your site. There you can add families, change codes, and add or remove players. **Add a player** puts someone who already plays in another family too, with the same name or another one.

4. Send your site's address and the family code to your players. In the game, they open Settings, tap **Play with family**, and enter the code and a name.

Playing without a family works too. Then nothing leaves the device.

## Look after it

- **Update:** run `git pull`, then `docker compose up -d --force-recreate --wait`. Players get the new version the next time they open the game.
- **Backups:** the server saves a copy of the scores each day in `data/backups`, and keeps 14. Copy that folder to another machine now and then.
- **A player lost their private code:** run `docker exec crow-acres-scores python3 /app/scores.py newcode NAME`.
- **Remove a player and their scores:** run `docker exec crow-acres-scores python3 /app/scores.py remove NAME`.

## What the server keeps

For each player who joins a family: the name they picked, their scores and saved game, and when they last played. There is no email address and no password. The game contacts no other site. Visitors' addresses are in the web server's log, which Docker limits to 30 MB.

It is made for a small group: at most 200 players in 30 families.

## Develop

The game is plain HTML, CSS and JavaScript in `site/`, with no build step. The score server is `server/scores.py`, which uses only the Python standard library.

- To run the server tests: `cd server && python3 -m unittest discover -s tests`
- When you change a file in `site/`, raise `VERSION` in `site/sw.js`. If you add news to `site/news.json`, use the same number there.

## Credits

- Inspired by Meowdoku. Crow Acres isn't connected with it or its makers.
- The code, levels and art were made with AI, with [Claude Code](https://claude.com/claude-code).
- The font is [Nunito](https://github.com/googlefonts/nunito), under the [SIL Open Font License](site/fonts/OFL.txt).

## License

[MIT](LICENSE), except the font.
