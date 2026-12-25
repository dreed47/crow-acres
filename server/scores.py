"""Crow Acres score server. Standard library only.

Run without arguments to serve. For housekeeping, run inside the container:
  scores.py family             show the family code
  scores.py family CODE        change the family code
  scores.py players            list players
  scores.py newcode NAME       give a player a new private code
  scores.py remove NAME        delete a player and all of their scores
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import socketserver
import sqlite3
import sys
import threading
import time
import unicodedata
from contextlib import closing
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get('CROW_DATA', '/data'))
DB = DATA / 'scores.db'
BACKUPS = DATA / 'backups'
KEEP_BACKUPS = 14
MAX_BODY = 64 * 1024
MAX_PLAYERS = 40
MAX_RESULTS = 100  # in one request
MAX_SCORE = 20000
ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'  # no I, L, O or U
WORDS = ('apple barn berry bird blue brook carrot cedar clover corn creek daisy farm fence field fox garden gate '
         'goose grass green hay hill honey kite lake lamb leaf maple meadow melon mill moon nest oak orchard owl '
         'pasture peach pear pine plum pond pony pumpkin rain red robin rose seed silo sky spring star straw stream '
         'sun tractor tulip turnip wheat willow wind yellow').split()
EPOCH = date(1970, 1, 1)
PRIZES = {1: 3, 2: 2, 3: 1}  # Crow helpers for each place in the weekly challenge

SCHEMA = """
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS player(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code_hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL, seen INTEGER NOT NULL, save TEXT);
CREATE TABLE IF NOT EXISTS result(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, puzzle TEXT NOT NULL,
  score INTEGER NOT NULL, miss INTEGER NOT NULL, ms INTEGER NOT NULL,
  day INTEGER NOT NULL,       -- the player's own calendar day of the first solve, in days since 1970
  received INTEGER NOT NULL,
  PRIMARY KEY(player, kind, puzzle)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prize(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,      -- the Monday, in days since 1970
  rank INTEGER NOT NULL, helps INTEGER NOT NULL,
  PRIMARY KEY(player, week)) WITHOUT ROWID;
"""


class Problem(Exception):
    """An error the player can read."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def connect():
    db = sqlite3.connect(DB, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def setup():
    os.umask(0o077)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)
        code = f'{secrets.choice(WORDS)}-{secrets.choice(WORDS)}-{secrets.randbelow(900) + 100}'
        db.execute("INSERT OR IGNORE INTO setting VALUES('family', ?)", (code,))
        # The last week that has its winners. Weeks from before the challenge existed get none.
        db.execute("INSERT OR IGNORE INTO setting VALUES('week', ?)", (str(last_over(server_day())),))


def server_day():
    return int(time.time()) // 86400


def monday_of(day):
    return day - (day + 3) % 7


def last_over(day):
    """The Monday of the latest week that can get its winners. A week waits until Tuesday,
    so that its Sunday is over everywhere and phones without internet get some extra time."""
    return monday_of(day - 8)


def plain(text):
    """A family code without case, spaces or dashes."""
    return re.sub(r'[^a-z0-9]', '', text.lower())


def private(text):
    """A private code as printed on the phone, with look-alike letters fixed, or None."""
    code = re.sub(r'[\s-]', '', text).upper().translate(str.maketrans('OIL', '011'))
    return code if len(code) == 12 and all(c in ALPHABET for c in code) else None


def hashed(code):
    # The codes are 60 random bits, so a plain fast hash is enough.
    return hashlib.sha256(code.encode()).hexdigest()


def clean_name(text):
    name = ' '.join(unicodedata.normalize('NFC', text).split())
    if not 1 <= len(name) <= 14:
        raise Problem(400, 'Use a name with 1 to 14 letters.')
    if not all(c.isalnum() or unicodedata.category(c) == 'Mn' or c in " .'’-" for c in name) or not name[0].isalnum():
        raise Problem(400, 'Use only letters and numbers in the name.')
    return name


def text_field(data, key):
    value = data.get(key)
    if not isinstance(value, str) or len(value) > 100:
        raise Problem(400, 'Something is missing. Try again.')
    return value


class Tries:
    """Counts wrong family codes, for each address and in total."""

    def __init__(self, each=10, total=200, window=900):
        self.each, self.total, self.window = each, total, window
        self.log, self.lock = [], threading.Lock()

    def check(self, who):
        with self.lock:
            since = time.monotonic() - self.window
            self.log = [x for x in self.log if x[0] > since]
            if len(self.log) >= self.total or sum(w == who for _, w in self.log) >= self.each:
                raise Problem(429, 'Too many tries. Wait 15 minutes.')

    def wrong(self, who):
        with self.lock:
            self.log.append((time.monotonic(), who))


tries = Tries()


def join(db, data, who):
    tries.check(who)
    family = db.execute("SELECT value FROM setting WHERE name='family'").fetchone()[0]
    if not hmac.compare_digest(plain(text_field(data, 'family')), plain(family)):
        tries.wrong(who)
        raise Problem(403, "That family code isn't right.")
    name, code, now = clean_name(text_field(data, 'name')), private(text_field(data, 'code')), int(time.time())
    if not code:
        raise Problem(400, 'Something is missing. Try again.')
    # The phone makes the private code, so a join that is sent twice still gives one player.
    row = db.execute('SELECT id FROM player WHERE code_hash=?', (hashed(code),)).fetchone()
    try:
        if row:
            db.execute('UPDATE player SET name=?, name_key=? WHERE id=?', (name, name.casefold(), row['id']))
        elif db.execute('SELECT count(*) FROM player').fetchone()[0] >= MAX_PLAYERS:
            raise Problem(403, 'The family is full.')
        else:
            db.execute('INSERT INTO player(name, name_key, code_hash, created, seen) VALUES(?,?,?,?,?)',
                       (name, name.casefold(), hashed(code), now, now))
    except sqlite3.IntegrityError:
        raise Problem(409, 'That name is taken. Pick another one.') from None
    return {'name': name}


def rename(db, data, who, code):
    me, name = player(db, code), clean_name(text_field(data, 'name'))
    try:
        db.execute('UPDATE player SET name=?, name_key=? WHERE id=?', (name, name.casefold(), me['id']))
    except sqlite3.IntegrityError:
        raise Problem(409, 'That name is taken. Pick another one.') from None
    return {'name': name}


def whole(value, low, high):
    return type(value) is int and low <= value <= high


def good_result(r, today):
    """Checks one result. Returns a row to store, or None when it can't be real."""
    if not isinstance(r, dict):
        return None
    kind, puzzle, day = r.get('kind'), r.get('puzzle'), r.get('day')
    if not (isinstance(kind, str) and isinstance(puzzle, str) and whole(day, today - 400, today + 1)
            and whole(r.get('score'), 0, MAX_SCORE) and whole(r.get('miss'), 0, 1000)):
        return None
    if kind == 'level':
        ok = re.fullmatch(r'[0-9]{1,3}', puzzle)
    elif kind == 'day':
        ok = re.fullmatch(r'[0-9]{5}', puzzle) and int(puzzle) <= day <= int(puzzle) + 1
    else:
        ok = kind == 'hol' and re.fullmatch(r'(winter|valentine|easter|july4|halloween|harvest)20[0-9]{2}-[0-4]', puzzle)
    ms = r.get('ms')
    return (kind, puzzle, r['score'], r['miss'], ms if whole(ms, 0, 10 ** 9) else 10 ** 9, day) if ok else None


SHARED = 'done', 'fits', 'wins', 'hols', 'streak', 'tally'  # the parts of a save that all devices of a player have in common


def joined_streak(old, new, today):
    """The latest run of days. Runs that touch or overlap become one."""
    runs = [s for s in (old, new) if isinstance(s, dict) and whole(s.get('last'), 0, today + 1)
            and whole(s.get('n'), 0, s['last'] + 1)]
    if len(runs) < 2:
        return runs[0] if runs else {'last': 0, 'n': 0}
    a, b = sorted(runs, key=lambda s: (s['last'], s['n']))
    if a['n'] and b['n'] and a['last'] >= b['last'] - b['n']:
        return {'last': b['last'], 'n': max(b['n'], b['last'] - a['last'] + a['n'])}
    return {'last': b['last'], 'n': b['n']}


def joined_tally(old, new):
    """Hints and helpers: what each device earned and used. Every number only grows, so the highest one is the latest."""
    out = {}
    for tally in (old, new):
        for device, row in tally.items() if isinstance(tally, dict) else ():
            size = 2 if device == 'base' else 4
            if isinstance(row, list) and len(row) == size and all(whole(x, 0, 10 ** 6) for x in row):
                out[device] = [max(x) for x in zip(row, out.get(device, row))]
    return out


def merged(old, new, today):
    """Keeps everything a player has earned, even when an older phone saves last."""
    if not isinstance(old, dict):
        old = {}
    out = dict(new)
    if 'streak' in old or 'streak' in new:
        out['streak'] = joined_streak(old.get('streak'), new.get('streak'), today)
    if tally := joined_tally(old.get('tally'), new.get('tally')):
        out['tally'] = tally
    for key in ('done', 'fits', 'wins'):
        a, b = old.get(key), new.get(key, [])
        if isinstance(a, list) and isinstance(b, list):
            out[key] = b + [x for x in a if x not in b]
    a, b = old.get('hols'), new.get('hols')
    if isinstance(a, dict) and isinstance(b, dict):
        out['hols'] = {k: (b.get(k) or []) + [x for x in a.get(k) or [] if x not in (b.get(k) or [])] for k in {**a, **b}}
    return out


def player(db, code):
    code = private(code or '')
    row = code and db.execute('SELECT * FROM player WHERE code_hash=?', (hashed(code),)).fetchone()
    if not row:
        raise Problem(401, "That code isn't right. Check each letter.")
    return row


def sync(db, data, who, code):
    results, save = data.get('results', []), data.get('save')
    if not isinstance(results, list) or len(results) > MAX_RESULTS or not isinstance(save, (dict, type(None))):
        raise Problem(400, 'Bad request.')
    close_weeks(db)
    now = int(time.time())
    rows = [r for r in (good_result(r, now // 86400) for r in results) if r]
    db.execute('BEGIN IMMEDIATE')  # reading and writing the save must not mix with another request
    try:
        me = player(db, code)
        for row in rows:
            # Levels keep the best score. Daily and holiday puzzles count the first time only.
            db.execute("""INSERT INTO result VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE
                SET score=excluded.score, miss=excluded.miss, ms=excluded.ms
                WHERE kind='level' AND (excluded.score>score OR excluded.score=score AND excluded.ms<ms)""",
                       (me['id'], *row, now))
        if save:
            save = json.dumps(merged(json.loads(me['save'] or 'null'), save, now // 86400), separators=(',', ':'))
            if len(save) > MAX_BODY:
                raise Problem(413, 'Too much to save.')
        db.execute('UPDATE player SET seen=?, save=coalesce(?, save) WHERE id=?', (now, save or None, me['id']))
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise
    # The phone adds each prize once, and notes the week in its save.
    prizes = db.execute('SELECT week, rank, helps FROM prize WHERE player=? ORDER BY week', (me['id'],))
    # What the player did on other devices. The phone adds it to its own game.
    whole_save = json.loads(save or me['save'] or 'null') or {}
    return {'name': me['name'], 'prizes': [dict(r) for r in prizes],
            'save': {k: whole_save[k] for k in SHARED if k in whole_save}}


def restore(db, data, who, code):
    me = player(db, code)
    return {'name': me['name'], 'save': json.loads(me['save'] or 'null')}


DAILY = "kind='day' AND CAST(puzzle AS INTEGER) BETWEEN ? AND ?"


def ranked(db, where='1', *args):
    """Players with their rank. Best score first. The faster player wins a tie."""
    rows = db.execute(f"""SELECT player.id, name, sum(score) AS score, sum(ms) AS ms, count(*) AS n
        FROM result JOIN player ON player.id=result.player WHERE {where}
        GROUP BY player.id ORDER BY score DESC, ms, name_key""", args).fetchall()
    out = []
    for i, r in enumerate(rows):
        same = i and (r['score'], r['ms']) == (rows[i - 1]['score'], rows[i - 1]['ms'])
        out.append((out[-1][0] if same else i + 1, r))
    return out


def close_weeks(db):
    """Gives out the prizes of every week that is over, once. A week needs at least 2 players."""
    end, last = last_over(server_day()), "SELECT CAST(value AS INTEGER) FROM setting WHERE name='week'"
    if db.execute(last).fetchone()[0] >= end:
        return
    db.execute('BEGIN IMMEDIATE')
    try:
        for monday in range(db.execute(last).fetchone()[0] + 7, end + 1, 7):
            places = ranked(db, DAILY, monday, monday + 6)
            if len(places) > 1:
                db.executemany('INSERT INTO prize VALUES(?,?,?,?)',
                               [(r['id'], monday, rank, PRIZES[rank]) for rank, r in places if rank in PRIZES])
            db.execute("UPDATE setting SET value=? WHERE name='week'", (str(monday),))
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise


def board(db, data, who, code):
    me, day, now = player(db, code), data.get('day'), server_day()
    if not whole(day, now - 1, now + 1):  # the player's own calendar day
        raise Problem(400, 'Check the date on this phone.')
    close_weeks(db)
    monday = monday_of(day)

    def top(*args):  # the times themselves stay on the server
        return [{'rank': rank, 'name': r['name'], 'score': r['score'], 'n': r['n'], 'me': r['id'] == me['id']}
                for rank, r in ranked(db, *args)]

    before = db.execute("""SELECT player.id, name, rank, helps FROM prize JOIN player ON player.id=prize.player
        WHERE week=? ORDER BY rank, name_key""", (monday - 7,)).fetchall()
    closed = int(db.execute("SELECT value FROM setting WHERE name='week'").fetchone()[0])
    return {'today': top(DAILY, day, day), 'week': top(DAILY, monday, monday + 6), 'all': top(),
            'last': [{'rank': r['rank'], 'name': r['name'], 'me': r['id'] == me['id']} for r in before],
            'soon': closed < monday - 7 and len(ranked(db, DAILY, monday - 7, monday - 1)) > 1}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version, sys_version = 'crow', ''
    timeout = 15

    def do_GET(self):
        self.reply(*((200, {'ok': True}) if self.path == '/api/health' else (404, {'error': 'Not found.'})))

    def do_POST(self):
        try:
            self.reply(200, self.answer())
        except Problem as e:
            self.close_connection = True  # the body may be unread
            self.reply(e.status, {'error': str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # keep player data out of the log
            print('error', self.path, type(e).__name__, flush=True)
            self.close_connection = True
            self.reply(500, {'error': 'The server has a problem. Try again later.'})

    def answer(self):
        size = self.headers.get('Content-Length', '')
        if not re.fullmatch(r'[0-9]{1,9}', size) or self.headers.get_content_type() != 'application/json':
            raise Problem(400, 'Bad request.')
        if int(size) > MAX_BODY:
            raise Problem(413, 'Too much to save.')
        body = self.rfile.read(int(size))
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise Problem(400, 'Bad request.')
        who = self.headers.get('X-Real-IP', '')
        code = self.headers.get('Authorization', '').removeprefix('Bearer ')
        with closing(connect()) as db:
            if self.path == '/api/join':
                return join(db, data, who)
            if self.path == '/api/sync':
                return sync(db, data, who, code)
            if self.path == '/api/rename':
                return rename(db, data, who, code)
            if self.path == '/api/restore':
                return restore(db, data, who, code)
            if self.path == '/api/board':
                return board(db, data, who, code)
        raise Problem(404, 'Not found.')

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # the default of 5 drops connections when many phones call at once

    def server_bind(self):  # without the name lookup of HTTPServer, which can hang when DNS is slow
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def backup(day=None):
    """Writes today's copy, unless it exists, and drops the oldest copies."""
    file = BACKUPS / f'scores-{day or date.today()}.db'
    if not file.exists():
        part = file.with_suffix('.part')
        part.unlink(missing_ok=True)
        with closing(connect()) as db, closing(sqlite3.connect(part)) as copy:
            db.backup(copy)
            if copy.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('bad backup')
        part.rename(file)
    for old in sorted(BACKUPS.glob('scores-*.db'))[:-KEEP_BACKUPS]:
        old.unlink()


def close_weeks_now():
    with closing(connect()) as db:
        close_weeks(db)


def chores():
    while True:
        for job in (backup, close_weeks_now):
            try:
                job()
            except Exception as e:
                print(job.__name__, 'failed', type(e).__name__, e, flush=True)
        time.sleep(3600)


def command(args):
    with closing(connect()) as db:
        if args[0] == 'family':
            if len(args) == 2:
                if len(plain(args[1])) < 8:
                    sys.exit('Use at least 8 letters or numbers.')
                db.execute("UPDATE setting SET value=? WHERE name='family'", (args[1],))
            return print(db.execute("SELECT value FROM setting WHERE name='family'").fetchone()[0])
        if args == ['players']:
            for r in db.execute("""SELECT name, seen, (SELECT count(*) FROM result WHERE player=player.id) AS n
                                   FROM player ORDER BY name_key"""):
                print(f"{r['name']}: {r['n']} results, last seen {EPOCH + timedelta(seconds=r['seen'])}")
            return None
        if len(args) == 2 and args[0] in ('newcode', 'remove'):
            key = clean_name(args[1]).casefold()
            if args[0] == 'remove':
                done = db.execute('DELETE FROM player WHERE name_key=?', (key,)).rowcount
                text = 'Removed.'
            else:
                code = ''.join(secrets.choice(ALPHABET) for _ in range(12))
                done = db.execute('UPDATE player SET code_hash=? WHERE name_key=?', (hashed(code), key)).rowcount
                text = '-'.join(code[i:i + 4] for i in (0, 4, 8))
            return print(text) if done else sys.exit('No player has that name.')
    sys.exit(__doc__)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        command(sys.argv[1:])
    else:
        setup()
        threading.Thread(target=chores, daemon=True).start()
        Server(('', int(os.environ.get('PORT', 8000))), Handler).serve_forever()
