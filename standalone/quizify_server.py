#!/usr/bin/env python3
"""Quizify without Home Assistant: entry point of the Docker image.

Builds on the standalone server that Quizify already ships for development
(``scripts/dev_server.py`` + ``StandaloneRuntime``) and adds what a party
setup without Home Assistant needs:

* Auto host (on by default): the TV shows the lobby with the QR code, the game
  starts by itself once enough players joined and nobody new joined for a
  while, advances after every reveal and returns to a fresh lobby after the
  final results. Nobody has to touch the TV or an admin page.
* Category vote: in the lobby every phone gets a "Categories" button; a
  category is dropped when more than half of the players deselect it.
* Host pairing with a PIN (QUIZIFY_ADMIN_PIN) instead of the Home Assistant
  login, page /quizify/pair, for anyone who still wants the admin page.
* Extra allowed host names (QUIZIFY_ALLOWED_HOSTS) for a reverse proxy.
  IP addresses and .local/.lan/... names are always allowed.

Environment variables:
  QUIZIFY_PORT              port inside the container (8080)
  QUIZIFY_DATA_DIR          data directory (/data)
  QUIZIFY_LANGUAGE          question and UI language (de)
  QUIZIFY_ADMIN_PIN         PIN for /quizify/pair (empty = first device becomes host)
  QUIZIFY_ALLOWED_HOSTS     comma separated, e.g. quiz.example.com
  QUIZIFY_AUTO              auto host on (1) or off (0)
  QUIZIFY_AUTO_MIN_PLAYERS  players needed to start (2)
  QUIZIFY_AUTO_QUIET        seconds without a new join before the start (15)
  QUIZIFY_AUTO_ROUNDS       questions per game, 1-50 (20)
  QUIZIFY_AUTO_REVEAL       seconds on the reveal before the next question (12)
  QUIZIFY_AUTO_FINALE       seconds of final results before a new lobby (90)
  QUIZIFY_TIMER             seconds per normal question (25; 0 = Quizify's
                            difficulty-based default 20/15/10 s)
  QUIZIFY_EXCLUDE           packs that never play, comma separated slugs,
                            e.g. k-pop-de,monarchie-tratsch-de
  QUIZIFY_SEASONAL          1 = offer seasonal packs outside their season (0)
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import html
import json
import logging
import os
import sys
import time
from pathlib import Path

APP_DIR = Path(
    os.environ.get("QUIZIFY_APP_DIR", Path(__file__).resolve().parent.parent)
)
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "scripts"))

import dev_server  # noqa: E402  (aus dem Quizify-Repo)
from aiohttp import web  # noqa: E402

from custom_components.quizify.server import origin as q_origin  # noqa: E402
from custom_components.quizify.server.context import APP_CTX_KEY  # noqa: E402

_LOGGER = logging.getLogger("quizify.standalone")

ADMIN_PIN = os.environ.get("QUIZIFY_ADMIN_PIN", "").strip()
EXTRA_HOSTS = {
    h
    for h in (
        q_origin._normalize(x)
        for x in os.environ.get("QUIZIFY_ALLOWED_HOSTS", "").split(",")
    )
    if h
}

# --- extra allowed host names -----------------------------------------------
_orig_configured = q_origin.configured_origin_hosts


def _configured_origin_hosts(runtime):  # type: ignore[no-untyped-def]
    return set(_orig_configured(runtime)) | EXTRA_HOSTS


q_origin.configured_origin_hosts = _configured_origin_hosts

# --- pairing page -----------------------------------------------------------
PAIR_HTML = """<!DOCTYPE html>
<html lang="%(lang)s"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quizify – %(pair_title)s</title>
<style>
 body{font-family:system-ui,sans-serif;background:#12002b;color:#fff;display:flex;
      min-height:100vh;align-items:center;justify-content:center;margin:0}
 form{background:#24104a;padding:2rem;border-radius:1rem;max-width:22rem;width:90%%}
 h1{font-size:1.4rem;margin-top:0} input,button{font-size:1.2rem;width:100%%;
      box-sizing:border-box;padding:.7rem;border-radius:.5rem;border:0;margin-top:.8rem}
 button{background:#ff00ff;color:#fff;font-weight:bold;cursor:pointer}
 #msg{min-height:1.4em;margin-top:.8rem;color:#ffb3ff}
 a{color:#ffb3ff}
</style></head><body>
<form id="f">
 <h1>%(pair_title)s</h1>
 <p>%(hint)s</p>
 <input id="pin" type="password" inputmode="numeric" autocomplete="off" placeholder="PIN" %(pin_attr)s>
 <button type="submit">%(pair_button)s</button>
 <div id="msg"></div>
 <p><a href="/quizify/dashboard">%(pair_tv)s</a></p>
</form>
<script>
var T = %(js)s;
document.getElementById('f').addEventListener('submit', function (e) {
  e.preventDefault();
  var msg = document.getElementById('msg');
  msg.textContent = T.checking;
  fetch('/api/quizify-standalone/pair', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    credentials: 'same-origin', cache: 'no-store',
    body: JSON.stringify({pin: document.getElementById('pin').value})
  }).then(function (r) { return r.json().then(function (b) { return [r.status, b]; }); })
    .then(function (res) {
      var b = res[1];
      if (res[0] === 200 && b.admin_session_token) {
        localStorage.setItem('quizify_admin_session_token', b.admin_session_token);
        msg.textContent = T.paired;
        location.href = '/quizify/admin';
      } else {
        msg.textContent = b.message || T.failed;
      }
    }).catch(function () { msg.textContent = T.no_answer; });
});
</script></body></html>"""


async def pair_page(_request: web.Request) -> web.Response:
    t = _texts()
    hint = t["pin_hint"] if ADMIN_PIN else t["no_pin_hint"]
    pin_attr = "required" if ADMIN_PIN else ""
    js = json.dumps(
        {k: t[k] for k in ("checking", "paired", "failed", "no_answer")},
        ensure_ascii=False,
    ).replace("<", "\\u003c")
    page = PAIR_HTML % {
        "hint": html.escape(hint),
        "pin_attr": pin_attr,
        "js": js,
        "lang": html.escape(LANGUAGE[:2]),
        "pair_title": html.escape(t["pair_title"]),
        "pair_button": html.escape(t["pair_button"]),
        "pair_tv": html.escape(t["pair_tv"]),
    }
    return web.Response(text=page, content_type="text/html")


_pair_lock = asyncio.Lock()


async def pair_api(request: web.Request) -> web.Response:
    ctx = request.app[APP_CTX_KEY]
    blocked = q_origin.check_unauthenticated_post(request, ctx.runtime)
    if blocked is not None:
        return blocked
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    pin = str((body or {}).get("pin", ""))
    async with _pair_lock:  # bremst Durchprobieren aus
        if ADMIN_PIN and not hmac.compare_digest(pin.encode(), ADMIN_PIN.encode()):
            await asyncio.sleep(1.5)
            _LOGGER.warning("Host pairing refused: wrong PIN (ip=%s)", request.remote)
            return web.json_response({"message": _texts()["wrong_pin"]}, status=401)
        token = await ctx.ws_handler._conn.async_pair_admin()
    if not token:
        return web.json_response({"message": _texts()["store_error"]}, status=503)
    _LOGGER.info("Device paired as host (ip=%s)", request.remote)
    return web.json_response(
        {"admin_session_token": token}, headers={"Cache-Control": "no-store"}
    )


async def root_redirect(_request: web.Request) -> web.Response:
    raise web.HTTPFound("/quizify/launcher")


# --- auto host ------------------------------------------------------------
def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, default))))
    except ValueError:
        return default


AUTO_ENABLED = os.environ.get("QUIZIFY_AUTO", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
    "",
)
AUTO_MIN_PLAYERS = _env_int("QUIZIFY_AUTO_MIN_PLAYERS", 2, 1, 50)
AUTO_QUIET = _env_int("QUIZIFY_AUTO_QUIET", 15, 3, 600)
AUTO_ROUNDS = _env_int("QUIZIFY_AUTO_ROUNDS", 20, 1, 50)
AUTO_REVEAL = _env_int("QUIZIFY_AUTO_REVEAL", 12, 3, 300)
AUTO_FINALE = _env_int("QUIZIFY_AUTO_FINALE", 90, 10, 3600)
LANGUAGE = os.environ.get("QUIZIFY_LANGUAGE", "de").strip() or "de"
AUTO_TIMER = _env_int("QUIZIFY_TIMER", 25, 0, 300)
if 0 < AUTO_TIMER < 5:
    AUTO_TIMER = 5
EXCLUDE = {
    x.strip() for x in os.environ.get("QUIZIFY_EXCLUDE", "").split(",") if x.strip()
}
SEASONAL_ALWAYS = os.environ.get("QUIZIFY_SEASONAL", "0").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# Phases in which Quizify waits for the host's Next button.
_WAIT_FOR_HOST = {"ANSWER_REVEAL", "LIGHTNING_RECAP", "HOT_SEAT_REVEAL"}


class AutoHost:
    """Plays the host: watch the lobby, start, advance, reset."""

    def __init__(self, ctx) -> None:  # type: ignore[no-untyped-def]
        self.ctx = ctx
        self.roster: frozenset[str] = frozenset()
        self.roster_changed = time.monotonic()
        self.phase_key: tuple | None = None
        self.phase_since = time.monotonic()
        self.busy = False
        self.task: asyncio.Task | None = None
        # player name -> set of deselected pack slugs
        self.votes: dict[str, set[str]] = {}
        self._packs: dict[str, dict] | None = None

    # -- Hilfen -------------------------------------------------------------
    @property
    def game(self):  # type: ignore[no-untyped-def]
        return self.ctx.game

    @property
    def handler(self):  # type: ignore[no-untyped-def]
        return self.ctx.ws_handler

    def players(self) -> list:
        return [p for p in self.game.get_players() if p.connected]

    def phase(self) -> str:
        ph = self.game.phase
        return getattr(ph, "value", str(ph))

    # -- Kategorien ----------------------------------------------------------
    async def packs(self) -> dict[str, dict]:
        """Votable packs in the game language: slug -> {name, icon, count}."""
        if self._packs is not None:
            return self._packs
        bank = self.game.question_bank
        if not bank.get_pack_versions():
            await self.ctx.runtime.run_in_executor(bank.load_all_categories)
        from datetime import date  # noqa: PLC0415

        from custom_components.quizify.game import seasons  # noqa: PLC0415
        from custom_components.quizify.server import views  # noqa: PLC0415

        today = date.today()
        out: dict[str, dict] = {}
        for slug, meta in bank.get_pack_versions().items():
            if str(meta.get("language", "")) != LANGUAGE or slug in EXCLUDE:
                continue
            if not meta.get("question_count"):
                continue
            if meta.get("season") and not SEASONAL_ALWAYS:
                with contextlib.suppress(Exception):
                    if not seasons.is_in_season(
                        seasons.parse_season(meta["season"]), today
                    ):
                        continue
            try:
                icon = views._pack_icon(meta)[1]
            except Exception:  # noqa: BLE001
                icon = "🎲"
            out[slug] = {
                "name": str(meta.get("name", slug)),
                "icon": icon,
                "count": int(meta.get("question_count", 0)),
            }
        # Seasons change at most daily; caching per lobby is enough.
        self._packs = dict(sorted(out.items(), key=lambda kv: kv[1]["name"].lower()))
        return self._packs

    def _active_votes(self) -> dict[str, set[str]]:
        names = {p.name for p in self.players()}
        return {n: v for n, v in self.votes.items() if n in names}

    def excluded(self, packs: dict[str, dict]) -> set[str]:
        votes = self._active_votes()
        n = len(self.players())
        out = set()
        for slug in packs:
            off = sum(1 for v in votes.values() if slug in v)
            if n and off * 2 > n:
                out.add(slug)
        return out

    def player_for_token(self, token: str):  # type: ignore[no-untyped-def]
        if not token:
            return None
        try:
            name = self.handler.conn.tokens.resolve(token)
        except Exception:  # noqa: BLE001
            return None
        if not name:
            return None
        for p in self.players():
            if p.name == name:
                return p
        return None

    async def categories_view(self, token: str) -> dict:
        packs = await self.packs()
        votes = self._active_votes()
        excl = self.excluded(packs)
        player = self.player_for_token(token)
        mine = self.votes.get(player.name, set()) if player else set()
        n = len(self.players())
        cats = [
            {
                "slug": slug,
                "name": m["name"],
                "icon": m["icon"],
                "count": m["count"],
                "off_votes": sum(1 for v in votes.values() if slug in v),
                "excluded": slug in excl,
                "mine_off": slug in mine,
            }
            for slug, m in packs.items()
        ]
        return {
            "joined": player is not None,
            "phase": self.phase(),
            "players": n,
            "needed": n // 2 + 1,
            "active": len(packs) - len(excl),
            "total": len(packs),
            "categories": cats,
        }

    async def vote(self, token: str, slug: str, off: bool) -> bool:
        if self.phase() != "LOBBY":
            return False
        player = self.player_for_token(token)
        packs = await self.packs()
        if player is None or slug not in packs:
            return False
        mine = self.votes.setdefault(player.name, set())
        if off:
            mine.add(slug)
        else:
            mine.discard(slug)
        # A vote counts as activity: the countdown starts over.
        self.roster_changed = time.monotonic()
        return True

    def start_in(self) -> float | None:
        if self.phase() != "LOBBY" or len(self.players()) < AUTO_MIN_PLAYERS:
            return None
        return max(0.0, AUTO_QUIET - (time.monotonic() - self.roster_changed))

    def status(self) -> dict:
        ph = self.phase()
        out = {
            "enabled": AUTO_ENABLED,
            "phase": ph,
            "players": len(self.players()),
            "min_players": AUTO_MIN_PLAYERS,
            "start_in": None,
            "lobby_in": None,
            "rounds": AUTO_ROUNDS,
        }
        if not AUTO_ENABLED:
            return out
        s = self.start_in()
        out["start_in"] = None if s is None else round(s)
        if ph == "FINALE":
            out["lobby_in"] = round(
                max(0.0, AUTO_FINALE - (time.monotonic() - self.phase_since))
            )
        if ph == "LOBBY" and self._packs is not None:
            excl = self.excluded(self._packs)
            out["cat_total"] = len(self._packs)
            out["cat_active"] = len(self._packs) - len(excl)
            out["cat_off_names"] = [self._packs[x]["name"] for x in sorted(excl)]
        return out

    # -- Schleife -----------------------------------------------------------
    async def run(self) -> None:
        _LOGGER.info(
            "Auto host on: start at %d players after %d s quiet, %d questions, %s s per question, language %s, excluded: %s",
            AUTO_MIN_PLAYERS,
            AUTO_QUIET,
            AUTO_ROUNDS,
            AUTO_TIMER or "default",
            LANGUAGE,
            ", ".join(sorted(EXCLUDE)) or "-",
        )
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Auto host: unexpected error")
            await asyncio.sleep(1)

    async def tick(self) -> None:
        now = time.monotonic()
        roster = frozenset(p.session_id for p in self.players())
        if roster != self.roster:
            # Only new joins restart the quiet period.
            if roster - self.roster:
                self.roster_changed = now
            self.roster = roster
        ph = self.phase()
        key = (ph, getattr(self.game, "round", None))
        if key != self.phase_key:
            self.phase_key = key
            self.phase_since = now
        in_phase = now - self.phase_since
        if self.busy:
            return

        if ph == "LOBBY":
            if self._packs is None:
                await self.packs()
            s = self.start_in()
            if s is not None and s <= 0 and self.game.game_id is None:
                await self._start()
        elif ph in _WAIT_FOR_HOST:
            if in_phase >= AUTO_REVEAL:
                await self._advance(ph)
        elif ph == "PAUSED":
            if in_phase >= 5:
                with contextlib.suppress(Exception):
                    await self.handler.admin_action_resume(self.game)
        elif ph == "FINALE":
            if in_phase >= AUTO_FINALE:
                await self._reset()

    async def _start(self) -> None:
        self.busy = True
        try:
            names = ", ".join(p.name for p in self.players())
            _LOGGER.info(
                "Auto host: starting with %d players (%s)", len(self.players()), names
            )
            packs = await self.packs()
            allowed = [slug for slug in packs if slug not in self.excluded(packs)]
            if not allowed:
                allowed = list(packs)
            off = sorted(set(packs) - set(allowed))
            _LOGGER.info(
                "Auto host: %d of %d packs (without: %s)",
                len(allowed),
                len(packs),
                ", ".join(off) or "-",
            )
            self.handler.cancel_round_tasks()
            self.game.start_game(
                category=None,
                categories=allowed or None,
                difficulty=None,
                num_rounds=AUTO_ROUNDS,
                language=LANGUAGE,
                timer_duration=AUTO_TIMER or None,
                lightning_enabled=True,
                hot_seat_enabled=True,
                powerups_enabled=True,
                wager_enabled=True,
                auto_advance=0,
            )
            await self.handler.after_start_game(self.game)
        except ValueError as err:
            _LOGGER.warning("Auto host: start failed: %s", err)
            self.roster_changed = time.monotonic()
        finally:
            self.busy = False

    async def _advance(self, ph: str) -> None:
        self.busy = True
        try:
            err = await self.handler.advance_round(self.game)
            if err:
                _LOGGER.debug("Auto host: cannot advance in %s (%s)", ph, err)
                self.phase_since = time.monotonic()
        finally:
            self.busy = False

    async def _reset(self) -> None:
        self.busy = True
        try:
            _LOGGER.info("Auto host: final results done, new lobby")
            await self.handler.handle_reset_game(None, self.game)
            self.votes.clear()
            self._packs = None
            self.roster = frozenset()
            self.roster_changed = time.monotonic()
        finally:
            self.busy = False


OVERLAY_JS = r"""
(function () {
  var T = window.QUIZIFY_STANDALONE_TEXT || {};
  function fmt(t, v) { return String(t).replace(/\{(\w+)\}/g, function (m, k) { return v[k] !== undefined ? v[k] : m; }); }
  var tv = location.pathname.indexOf('/dashboard') !== -1;
  var box = document.createElement('div');
  box.style.cssText = 'position:fixed;left:50%;transform:translateX(-50%);z-index:99998;text-align:center;' +
    'font-family:system-ui,sans-serif;font-weight:600;border-radius:28px;display:none;max-width:92vw;' +
    'background:#2b2118;color:#fff;box-shadow:0 6px 24px rgba(0,0,0,.25);' +
    (tv ? 'bottom:4vh;font-size:2.1vw;padding:1vw 2.6vw;' : 'bottom:12px;font-size:15px;padding:8px 16px;white-space:nowrap;');
  var line1 = document.createElement('div'), line2 = document.createElement('div');
  line2.style.cssText = 'font-weight:400;opacity:.8;' + (tv ? 'font-size:1.3vw;margin-top:.3vw;' : 'font-size:12px;');
  box.appendChild(line1); box.appendChild(line2);

  // Kategorie-Knopf + Auswahlfenster (nur Handy)
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.style.cssText = 'position:fixed;left:50%;transform:translateX(-50%);bottom:96px;z-index:99998;display:none;white-space:nowrap;' +
    'font:600 16px system-ui,sans-serif;padding:12px 20px;border-radius:999px;border:0;' +
    'background:#e8897a;color:#2b2118;box-shadow:0 4px 16px rgba(0,0,0,.2);cursor:pointer';
  var sheet = document.createElement('div');
  sheet.style.cssText = 'position:fixed;inset:0;z-index:99999;display:none;background:rgba(250,245,236,.98);' +
    'overflow:auto;font-family:system-ui,sans-serif;color:#2b2118;padding:16px 14px 90px;box-sizing:border-box';
  var head = document.createElement('div');
  head.style.cssText = 'font-size:20px;font-weight:700;margin:4px 4px 4px';
  head.textContent = T.categories;
  var hint = document.createElement('div');
  hint.style.cssText = 'font-size:13px;opacity:.75;margin:0 4px 12px';
  var list = document.createElement('div');
  list.style.cssText = 'display:grid;grid-template-columns:1fr 1fr;gap:8px';
  var done = document.createElement('button');
  done.type = 'button'; done.textContent = T.done;
  done.style.cssText = 'position:fixed;left:14px;right:14px;bottom:14px;padding:14px;border:0;border-radius:14px;' +
    'font:700 17px system-ui,sans-serif;background:#2b2118;color:#fff;cursor:pointer';
  sheet.appendChild(head); sheet.appendChild(hint); sheet.appendChild(list); sheet.appendChild(done);

  document.addEventListener('DOMContentLoaded', function () {
    document.body.appendChild(box);
    if (!tv) { document.body.appendChild(btn); document.body.appendChild(sheet); }
  });

  function token() { try { return localStorage.getItem('quizify_session_token') || ''; } catch (e) { return ''; } }
  function post(url, body) {
    return fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
      credentials: 'same-origin', cache: 'no-store', body: JSON.stringify(body)}).then(function (r) { return r.json(); });
  }
  var cats = null, open = false;
  function render() {
    if (!cats) return;
    hint.textContent = fmt(T.hint, {needed: cats.needed, players: cats.players,
      active: cats.active, total: cats.total});
    list.textContent = '';
    cats.categories.forEach(function (c) {
      var b = document.createElement('button');
      b.type = 'button';
      var on = !c.mine_off;
      b.style.cssText = 'text-align:left;padding:10px;border-radius:12px;font:600 14px system-ui,sans-serif;cursor:pointer;' +
        'border:2px solid ' + (on ? '#e8897a' : '#d6cfc4') + ';background:' + (on ? '#fff' : '#eee7dc') +
        ';color:' + (on ? '#2b2118' : '#8a8075') + (c.excluded ? ';text-decoration:line-through' : '');
      var t = document.createElement('div'); t.textContent = c.icon + ' ' + c.name;
      var sub = document.createElement('div');
      sub.style.cssText = 'font-weight:400;font-size:11px;margin-top:3px;text-decoration:none';
      sub.textContent = (on ? T.mine_on : T.mine_off) +
        (c.off_votes ? ' · ' + fmt(T.votes_off, {n: c.off_votes}) : '') + (c.excluded ? ' · ' + T.dropped : '');
      b.appendChild(t); b.appendChild(sub);
      b.addEventListener('click', function () {
        c.mine_off = !c.mine_off; render();
        post('/api/quizify-standalone/vote', {token: token(), slug: c.slug, off: c.mine_off}).then(load, load);
      });
      list.appendChild(b);
    });
  }
  function load() {
    return post('/api/quizify-standalone/categories', {token: token()}).then(function (d) {
      cats = d;
      var show = !tv && d.joined && d.phase === 'LOBBY';
      btn.style.display = show && !open ? 'block' : 'none';
      btn.textContent = '🗂 ' + fmt(T.button, {active: d.active, total: d.total});
      if (!show && open) { open = false; sheet.style.display = 'none'; }
      if (open) render();
    }).catch(function () {});
  }
  btn.addEventListener('click', function () { open = true; sheet.style.display = 'block'; btn.style.display = 'none'; render(); load(); });
  done.addEventListener('click', function () { open = false; sheet.style.display = 'none'; load(); });

  function show(a, b) {
    line1.textContent = a || ''; line2.textContent = b || '';
    box.style.display = a ? 'block' : 'none';
  }
  var n = 0;
  function tick() {
    n++;
    if (!tv && (open || n % 2 === 0)) load();
    fetch('/api/quizify-standalone/auto', {cache: 'no-store'}).then(function (r) { return r.json(); })
      .then(function (s) {
        if (!s.enabled) return show('');
        var catLine = '';
        if (s.cat_total) {
          catLine = fmt(T.cat_line, {active: s.cat_active, total: s.cat_total}) +
            (s.cat_off_names && s.cat_off_names.length ? ' · ' + fmt(T.without, {names: s.cat_off_names.join(', ')}) : '');
        }
        if (s.phase === 'LOBBY') {
          if (s.start_in !== null) show(fmt(T.starts_in, {s: s.start_in, players: s.players}), catLine);
          else if (tv) {
            show(fmt(T.waiting, {players: s.players, missing: s.min_players - s.players}), catLine);
          } else show('');
        } else if (s.phase === 'FINALE' && s.lobby_in !== null) {
          show(fmt(T.next_round, {s: s.lobby_in}));
        } else show('');
      }).catch(function () { show(''); });
  }
  tick(); setInterval(tick, 1000);
})();
"""


TEXTS = {
    "de": {
        "categories": "Kategorien",
        "done": "Fertig",
        "hint": "Tippe an, was du nicht spielen willst. Eine Kategorie fällt weg, wenn {needed} von {players} Spielern sie abwählen. Gerade aktiv: {active} von {total}.",
        "mine_on": "Du: dabei",
        "mine_off": "Du: abgewählt",
        "votes_off": "{n}× abgewählt",
        "dropped": "fällt weg",
        "button": "Kategorien ({active} von {total})",
        "cat_line": "{active} von {total} Kategorien",
        "without": "ohne {names}",
        "starts_in": "Spiel startet in {s} s  ·  {players} Spieler",
        "waiting": "{players} Spieler  ·  noch {missing} bis zum Start",
        "next_round": "Neue Runde in {s} s",
        "pair_title": "Dieses Gerät als Host koppeln",
        "pair_button": "Koppeln",
        "pair_tv": "Zur TV-Ansicht",
        "pin_hint": "Gib die Host-PIN ein, die in der Konfiguration hinterlegt ist.",
        "no_pin_hint": "Es ist keine PIN gesetzt. Jedes Gerät im Netz kann sich hier als Host koppeln. Setze QUIZIFY_ADMIN_PIN, um das zu verhindern.",
        "checking": "Prüfe …",
        "paired": "Gekoppelt. Weiter zur Host-Ansicht …",
        "failed": "Kopplung fehlgeschlagen.",
        "no_answer": "Keine Antwort vom Server.",
        "wrong_pin": "Falsche PIN.",
        "store_error": "Token-Speicher nicht lesbar.",
    },
    "en": {
        "categories": "Categories",
        "done": "Done",
        "hint": "Tap what you don't want to play. A category is dropped when {needed} of {players} players deselect it. Active now: {active} of {total}.",
        "mine_on": "You: in",
        "mine_off": "You: out",
        "votes_off": "{n}× out",
        "dropped": "dropped",
        "button": "Categories ({active} of {total})",
        "cat_line": "{active} of {total} categories",
        "without": "without {names}",
        "starts_in": "Game starts in {s} s  ·  {players} players",
        "waiting": "{players} players  ·  {missing} more to start",
        "next_round": "New round in {s} s",
        "pair_title": "Pair this device as host",
        "pair_button": "Pair",
        "pair_tv": "Open the TV view",
        "pin_hint": "Enter the host PIN from the configuration.",
        "no_pin_hint": "No PIN is set. Any device on the network can pair as host here. Set QUIZIFY_ADMIN_PIN to prevent that.",
        "checking": "Checking …",
        "paired": "Paired. Opening the host view …",
        "failed": "Pairing failed.",
        "no_answer": "No answer from the server.",
        "wrong_pin": "Wrong PIN.",
        "store_error": "Token store unreadable.",
    },
}


def _texts() -> dict:
    return TEXTS.get(LANGUAGE[:2].lower(), TEXTS["en"])


async def auto_status(request: web.Request) -> web.Response:
    auto: AutoHost | None = request.app.get(AUTO_KEY)
    if auto is None:
        return web.json_response(
            {"enabled": False}, headers={"Cache-Control": "no-store"}
        )
    return web.json_response(auto.status(), headers={"Cache-Control": "no-store"})


async def _auto_json(request: web.Request):  # type: ignore[no-untyped-def]
    auto: AutoHost | None = request.app.get(AUTO_KEY)
    ctx = request.app[APP_CTX_KEY]
    blocked = q_origin.check_unauthenticated_post(request, ctx.runtime)
    if blocked is not None:
        return auto, None, blocked
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    if auto is None:
        return auto, body, web.json_response({"error": "disabled"}, status=404)
    return auto, body, None


async def categories_api(request: web.Request) -> web.Response:
    auto, body, err = await _auto_json(request)
    if err is not None:
        return err
    data = await auto.categories_view(str(body.get("token", "")))
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def vote_api(request: web.Request) -> web.Response:
    auto, body, err = await _auto_json(request)
    if err is not None:
        return err
    ok = await auto.vote(
        str(body.get("token", "")), str(body.get("slug", "")), bool(body.get("off"))
    )
    return web.json_response(
        {"ok": ok}, status=200 if ok else 409, headers={"Cache-Control": "no-store"}
    )


async def overlay_js(_request: web.Request) -> web.Response:
    prefix = (
        "window.QUIZIFY_STANDALONE_TEXT = "
        + json.dumps(_texts(), ensure_ascii=False)
        + ";\n"
    )
    return web.Response(
        text=prefix + OVERLAY_JS,
        content_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


_OVERLAY_PAGES = ("/quizify/dashboard", "/quizify/player")


@web.middleware
async def overlay_middleware(request: web.Request, handler):  # type: ignore[no-untyped-def]
    resp = await handler(request)
    if (
        AUTO_ENABLED
        and request.path.rstrip("/") in _OVERLAY_PAGES
        and isinstance(resp, web.Response)
        and resp.content_type == "text/html"
        and resp.text
        and "</body>" in resp.text
    ):
        resp.text = resp.text.replace(
            "</body>",
            '<script src="/quizify-standalone/overlay.js"></script></body>',
            1,
        )
    return resp


AUTO_KEY: web.AppKey = web.AppKey("quizify_auto_host", object)


async def _start_auto(app: web.Application) -> None:
    if not AUTO_ENABLED:
        return
    auto = AutoHost(app[APP_CTX_KEY])
    app[AUTO_KEY] = auto
    auto.task = asyncio.ensure_future(auto.run())


async def _stop_auto(app: web.Application) -> None:
    auto = app.get(AUTO_KEY)
    if auto is not None and auto.task is not None:
        auto.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await auto.task


_orig_build_app = dev_server.build_app


def build_app(data_dir: Path) -> web.Application:
    app = _orig_build_app(data_dir)
    ctx = app[APP_CTX_KEY]
    # With a PIN, pairing only works through /quizify/pair.
    ctx.ws_handler._conn.allow_open_pairing = not ADMIN_PIN
    app.router.add_get("/", root_redirect)
    app.router.add_get("/quizify/pair", pair_page)
    app.router.add_post("/api/quizify-standalone/pair", pair_api)
    app.router.add_get("/api/quizify-standalone/auto", auto_status)
    app.router.add_get("/quizify-standalone/overlay.js", overlay_js)
    app.router.add_post("/api/quizify-standalone/categories", categories_api)
    app.router.add_post("/api/quizify-standalone/vote", vote_api)
    app.middlewares.append(overlay_middleware)
    # Default language of the TV and player pages.
    with contextlib.suppress(Exception):
        ctx.ha_language = LANGUAGE
    app.on_startup.append(_start_auto)
    app.on_cleanup.insert(0, _stop_auto)
    return app


dev_server.build_app = build_app


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    port = os.environ.get("QUIZIFY_PORT", "8080")
    data_dir = os.environ.get("QUIZIFY_DATA_DIR", "/data")
    _LOGGER.info(
        "Host PIN %s", "set" if ADMIN_PIN else "NOT set (first device becomes host)"
    )
    if EXTRA_HOSTS:
        _LOGGER.info("Extra allowed hosts: %s", ", ".join(sorted(EXTRA_HOSTS)))
    return dev_server.main(
        ["--host", "0.0.0.0", "--port", port, "--data-dir", data_dir]
    )


if __name__ == "__main__":
    raise SystemExit(main())
