"""Crow Acres score server. Standard library only.

Run without arguments to serve. For housekeeping, run inside the container:
  scores.py families           show the families and their codes
  scores.py players            list players
  scores.py newcode NAME       give a player a new private code
  scores.py remove NAME        delete a player and all of their scores
  scores.py password           set the password of the manage page, read from standard input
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
from contextlib import closing, contextmanager
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get('CROW_DATA', '/data'))
DB = DATA / 'scores.db'
BACKUPS = DATA / 'backups'
KEEP_BACKUPS = 14
MAX_BODY = 96 * 1024
MAX_PLAYERS = 40  # in one family
MAX_ALL = 200  # in all families, and without one
MAX_FAMILIES = 30
MAX_RESULTS = 100  # in one request
MAX_SCORE = 20000
ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'  # no I, L, O or U
WORDS = ('apple barn berry bird blue brook carrot cedar clover corn creek daisy farm fence field fox garden gate '
         'goose grass green hay hill honey kite lake lamb leaf maple meadow melon mill moon nest oak orchard owl '
         'pasture peach pear pine plum pond pony pumpkin rain red robin rose seed silo sky spring star straw stream '
         'sun tractor tulip turnip wheat willow wind yellow').split()
EPOCH = date(1970, 1, 1)
CHEERS = 'caw', 'corn', 'feather'
CHEERS_A_DAY = 5  # that one player can send, to everybody together
CORN_A_DAY, CORN_EACH, CORN_MIN = 10, 20, 40  # fill the barn: most corn a day for each player, and the goal for a week
BARN_START = 20822  # Monday, January 4, 2027: the first week with a prize. The week before is for practice
RECAP_START = 20822  # the first Monday with a recap of the week before
PRIZES = {1: 3, 2: 2, 3: 1}  # Crow helpers for each place in the weekly challenge
FIRST = 'Our family'

SCHEMA = """
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code TEXT NOT NULL,         -- as the manager typed it
  plain TEXT NOT NULL UNIQUE, -- the same without case, spaces or dashes
  closed INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS player(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code_hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL, seen INTEGER NOT NULL, save TEXT,
  family INTEGER REFERENCES family(id) ON DELETE SET NULL);  -- the one the player plays with now
CREATE TABLE IF NOT EXISTS member(  -- every family a player was ever in
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  since INTEGER NOT NULL,
  gone INTEGER NOT NULL DEFAULT 0,  -- 1 after the player left or was removed
  name TEXT,                  -- what this family calls the player, when that's another name
  PRIMARY KEY(player, family)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS result(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, puzzle TEXT NOT NULL,
  score INTEGER NOT NULL, miss INTEGER NOT NULL, ms INTEGER NOT NULL,
  day INTEGER NOT NULL,       -- the player's own calendar day of the first solve, in days since 1970
  received INTEGER NOT NULL,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  PRIMARY KEY(player, kind, puzzle, family)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prize(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,      -- the Monday, in days since 1970
  rank INTEGER NOT NULL, helps INTEGER NOT NULL,
  family INTEGER REFERENCES family(id) ON DELETE SET NULL,
  UNIQUE(player, week, family));
CREATE TABLE IF NOT EXISTS login(  -- devices that stay logged in to the manage page
  token TEXT PRIMARY KEY,     -- a hash
  password TEXT NOT NULL,     -- the password hash it was made for
  used INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS cheer(  -- a caw, a corn or a feather for somebody in the same family
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sender INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  receiver INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  day INTEGER NOT NULL,       -- the sender's own calendar day, in days since 1970
  sent INTEGER NOT NULL,
  seen INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS cheer_receiver ON cheer(receiver, seen);
CREATE INDEX IF NOT EXISTS cheer_sender ON cheer(sender, day);
CREATE TABLE IF NOT EXISTS quiet(  -- players who turned cheers off
  player INTEGER PRIMARY KEY REFERENCES player(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS barn(  -- the corn a family collects together in one week
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,      -- the Monday, in days since 1970
  goal INTEGER NOT NULL, full INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(family, week)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS filled(  -- who helped to fill a barn: one Hint for each week
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,
  PRIMARY KEY(player, week)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS award(  -- one funny award for everyone who played in a week, for the Monday recap
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,      -- the Monday that the week started on, in days since 1970
  award TEXT NOT NULL,        -- a key of AWARDS
  n INTEGER NOT NULL,         -- the number in its text
  PRIMARY KEY(family, week, player)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS recap(  -- who saw the recap of a week
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  week INTEGER NOT NULL,
  PRIMARY KEY(player, family, week)) WITHOUT ROWID;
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


@contextmanager
def change(db):
    """Everything in this block happens, or nothing does. No other request can write in between."""
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise


def columns(db, table):
    return [r['name'] for r in db.execute(f'PRAGMA table_info({table})')]


def new_code():
    return f'{secrets.choice(WORDS)}-{secrets.choice(WORDS)}-{secrets.randbelow(900) + 100}'


def add_family(db, name, code):
    now = int(time.time())
    return db.execute('INSERT INTO family(name, name_key, code, plain, created) VALUES(?,?,?,?,?)',
                      (name, name.casefold(), code, plain(code), now)).lastrowid


def setup():
    os.umask(0o077)
    try:
        BACKUPS.mkdir(parents=True, exist_ok=True)
        writable = os.access(DATA, os.W_OK) and os.access(BACKUPS, os.W_OK)
    except PermissionError:
        writable = False
    if not writable:
        sys.exit("The server can't write to the data folder. In the folder with docker-compose.yml, run: "
                 "sudo chown -R 1000:1000 data")
    with closing(connect()) as db:
        db.execute('PRAGMA journal_mode=WAL')
        # Up to version 17 there was one family, with its code in a setting.
        single = 'family' not in columns(db, 'result') and bool(columns(db, 'result'))
        # Up to version 28 a player was in one family at a time.
        alone = bool(columns(db, 'member')) and 'gone' not in columns(db, 'member')
        if single or alone:
            copy_to(BACKUPS / f'before-families-{int(time.time())}.db')
        with change(db):
            if alone:
                db.execute('ALTER TABLE member RENAME TO old_member')
                db.execute('ALTER TABLE prize RENAME TO old_prize')
            if single:
                db.execute('ALTER TABLE result RENAME TO old_result')
                db.execute('ALTER TABLE prize RENAME TO old_prize')
            for statement in re.sub(r'--.*', '', SCHEMA).split(';'):
                db.execute(statement)
            if single:
                code = db.execute("SELECT value FROM setting WHERE name='family'").fetchone()[0]
                first = add_family(db, FIRST, code)
                db.execute('ALTER TABLE player ADD COLUMN family INTEGER REFERENCES family(id) ON DELETE SET NULL')
                db.execute('UPDATE player SET family=?', (first,))
                db.execute('INSERT INTO member SELECT id, family, created, 0, NULL FROM player')
                db.execute("""INSERT INTO result SELECT player, kind, puzzle, score, miss, ms, day, received, ?
                    FROM old_result""", (first,))
                db.execute('INSERT INTO prize SELECT player, week, rank, helps, ? FROM old_prize', (first,))
                db.execute('DROP TABLE old_result')
                db.execute('DROP TABLE old_prize')
                db.execute("DELETE FROM setting WHERE name='family'")
            if alone:
                db.execute("""INSERT INTO member SELECT player, old_member.family, since, player.family IS NOT old_member.family, NULL
                    FROM old_member JOIN player ON player.id=player""")
                db.execute('INSERT INTO prize SELECT player, week, rank, helps, family FROM old_prize')
                db.execute('DROP TABLE old_member')
                db.execute('DROP TABLE old_prize')
            # The last week that has its winners. Weeks from before the challenge existed get none.
            new = db.execute("INSERT OR IGNORE INTO setting VALUES('week', ?)", (str(last_over(server_day())),)).rowcount
            if new and not single:
                add_family(db, FIRST, new_code())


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


def clean_name(text, most=14):
    name = ' '.join(unicodedata.normalize('NFC', text).split())
    if not 1 <= len(name) <= most:
        raise Problem(400, f'Use a name with 1 to {most} letters.')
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


def family_of(db, me):
    """The family a player plays with now, as the game shows it, or None."""
    row = me['family'] and db.execute('SELECT id, name FROM family WHERE id=?', (me['family'],)).fetchone()
    return dict(row) if row else None


SHOWN = 'coalesce(member.name, player.name)'  # a player's name in one family


def families_of(db, me):
    """The family a player plays with now, and every family the player belongs to, with the player's own name and score
    there. The first name is the one in the family of now."""
    out, name = [], db.execute('SELECT name FROM player WHERE id=?', (me['id'],)).fetchone()[0]
    for f in db.execute("""SELECT id, family.name, member.name AS mine FROM family JOIN member ON member.family=family.id
            WHERE player=? AND NOT gone AND NOT closed ORDER BY name_key""", (me['id'],)).fetchall():
        called = f['mine'] or name
        rank, mine = next(((rank, r) for rank, r in ranked(db, f['id']) if r['id'] == me['id']), (None, None))
        out.append({'id': f['id'], 'name': f['name'], 'me': called, 'rank': rank, 'score': mine['score'] if mine else 0})
    now = next((f['me'] for f in out if f['id'] == me['family']), name)
    return {'name': now, 'family': family_of(db, me), 'families': out}


def free_name(db, me, family, name):
    """Two players in one family can't have the same name there."""
    for r in db.execute(f"""SELECT {SHOWN} AS name FROM member JOIN player ON player.id=player
            WHERE member.family=? AND NOT gone AND player<>?""", (family, me)).fetchall():
        if r['name'].casefold() == name.casefold():
            raise Problem(409, 'Someone in this family has that name. Pick another one.')


def call(db, me, family, name):
    """Sets the name of a player in one family. The name in other families stays."""
    free_name(db, me, family, name)
    db.execute("""UPDATE member SET name=nullif(?, (SELECT name FROM player WHERE id=player))
        WHERE player=? AND family=?""", (name, me, family))


def put_in(db, me, family, name):
    """Makes a player a member of a family, also after leaving it."""
    if not db.execute('SELECT 1 FROM member WHERE player=? AND family=? AND NOT gone', (me, family)).fetchone():
        if db.execute('SELECT count(*) FROM member WHERE family=? AND NOT gone', (family,)).fetchone()[0] >= MAX_PLAYERS:
            raise Problem(403, 'The family is full.')
        db.execute("""INSERT INTO member(player, family, since) VALUES(?,?,?) ON CONFLICT DO UPDATE SET gone=0""", (me, family, int(time.time())))
    call(db, me, family, name)


def settle(db):
    """Moves each player whose family is closed or left to the newest other one. A player without any gets none."""
    db.execute("""UPDATE player SET family=(SELECT family.id FROM member JOIN family ON family.id=member.family
            WHERE member.player=player.id AND NOT gone AND NOT closed ORDER BY since DESC, family.id DESC LIMIT 1)
        WHERE NOT EXISTS (SELECT 1 FROM member JOIN family ON family.id=member.family
            WHERE member.player=player.id AND member.family=player.family AND NOT gone AND NOT closed)""")


def join(db, data, who):
    tries.check(who)
    typed, family = plain(text_field(data, 'family')), None
    for row in db.execute('SELECT id, plain FROM family WHERE NOT closed').fetchall():
        if hmac.compare_digest(typed, row['plain']):
            family = row['id']
    if not family:
        tries.wrong(who)
        raise Problem(403, "That family code isn't right.")
    name, code, now = clean_name(text_field(data, 'name')), private(text_field(data, 'code')), int(time.time())
    if not code:
        raise Problem(400, 'Something is missing. Try again.')
    try:
        with change(db):
            if not db.execute('SELECT 1 FROM family WHERE id=? AND NOT closed', (family,)).fetchone():
                raise Problem(403, "That family code isn't right.")
            # The phone makes the private code, so a join that is sent twice still gives one player.
            row = db.execute('SELECT id FROM player WHERE code_hash=?', (hashed(code),)).fetchone()
            if row:
                me = row['id']
            else:
                if db.execute('SELECT count(*) FROM player').fetchone()[0] >= MAX_ALL:
                    raise Problem(403, 'The game is full.')
                me = db.execute('INSERT INTO player(name, name_key, code_hash, created, seen) VALUES(?,?,?,?,?)',
                                (name, name.casefold(), hashed(code), now, now)).lastrowid
            put_in(db, me, family, name)
            db.execute('UPDATE player SET family=? WHERE id=?', (family, me))
    except sqlite3.IntegrityError:
        raise Problem(409, 'That name is taken. Pick another one.') from None
    return families_of(db, {'id': me, 'family': family})


def leave(db, data, who, code):
    """The scores stay behind, and count again when the player comes back."""
    with change(db):
        me = player(db, code)
        # Older versions of the game don't say which family.
        db.execute('UPDATE member SET gone=1 WHERE player=? AND family=?', (me['id'], data.get('family') if whole(
            data.get('family'), 1, 2 ** 53) else me['family']))
        settle(db)
    return families_of(db, player(db, code))


def switch(db, data, who, code):
    """Plays with another family that the player belongs to. That needs no family code."""
    family = data.get('family')
    with change(db):
        me = player(db, code)
        if not (whole(family, 1, 2 ** 53) and db.execute("""SELECT 1 FROM member JOIN family ON family.id=member.family
                WHERE player=? AND family.id=? AND NOT gone AND NOT closed""", (me['id'], family)).fetchone()):
            raise Problem(409, "You're not in that family now.")
        db.execute('UPDATE player SET family=? WHERE id=?', (family, me['id']))
    return families_of(db, player(db, code))


def rename(db, data, who, code):
    """With more than one family, or another name in this one, only the name in the family of now changes."""
    name = clean_name(text_field(data, 'name'))
    try:
        with change(db):
            me = player(db, code)
            mine = db.execute('SELECT family, name FROM member WHERE player=? AND NOT gone', (me['id'],)).fetchall()
            if me['family'] and (len(mine) > 1 or mine[0]['name']):
                call(db, me['id'], me['family'], name)
            else:
                for r in mine:
                    free_name(db, me['id'], r['family'], name)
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
        ok = re.fullmatch(r'[0-9]{1,4}', puzzle)
    elif kind == 'day':
        ok = re.fullmatch(r'[0-9]{5}', puzzle) and int(puzzle) <= day <= int(puzzle) + 1
    else:
        ok = kind == 'hol' and re.fullmatch(r'(winter|valentine|easter|july4|halloween|harvest)20[0-9]{2}-[0-4]', puzzle)
    ms = r.get('ms')
    return (kind, puzzle, r['score'], r['miss'], ms if whole(ms, 0, 10 ** 9) else 10 ** 9, day) if ok else None


GOLDS = 160  # Golden Corn puzzles in the game
LEVELS = 4000
OUTFITS = 12
SHARED = 'done', 'fits', 'wins', 'barns', 'gold', 'clean', 'feathers', 'days', 'best', 'hols', 'streak', 'tally', 'aided', 'visits'  # the parts of a save that all devices of a player have in common


SAVER = 7  # days between two missed days that the streak saver forgives


def good_streak(s, today):
    """A run of days: the last one, how many were played, and the missed ones that were forgiven. None when it can't be real."""
    if not (isinstance(s, dict) and whole(s.get('last'), 0, today + 1) and whole(s.get('n'), 0, s['last'] + 1)):
        return None
    last, n, skips = s['last'], s['n'], s.get('skips')
    if not (n and isinstance(skips, list) and all(whole(x, 1, last - 1) for x in skips) and skips == sorted(set(skips))
            and (not skips or skips[0] > last - n - len(skips) + 1 > 0)):
        skips = []
    return last, n, skips


def joined_streak(old, new, today):
    """The latest run of days. Runs that touch, overlap or miss one forgivable day become one."""
    runs = sorted(r for r in (good_streak(old, today), good_streak(new, today)) if r)
    last, n, skips = runs[-1] if runs else (0, 0, [])
    if len(runs) == 2 and runs[0][1] and n:
        (end, count, gaps), first = runs[0], last - n - len(skips) + 1
        start = end - count - len(gaps) + 1
        missed = end + 1
        if missed == first - 1 and all(abs(missed - x) >= SAVER for x in gaps + skips):
            n, skips = count + n, [*gaps, missed, *skips]
        elif missed >= first:
            # A day that either device played was not missed
            skips = sorted({x for x in gaps if x < first or x in skips} | {x for x in skips if not start <= x <= end or x in gaps})
            n = last - min(start, first) + 1 - len(skips)
    return {'last': last, 'n': n, 'skips': skips} if skips else {'last': last, 'n': n}


def joined_tally(old, new, numbers=4):
    """Hints and helpers, or Assists: what each device earned and used. Or the owl visits it had. Every number only grows, so the highest one is the latest."""
    out = {}
    for tally in (old, new):
        for device, row in tally.items() if isinstance(tally, dict) else ():
            size = 2 if device == 'base' else numbers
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
    if aided := joined_tally(old.get('aided'), new.get('aided'), 2):
        out['aided'] = aided
    if visits := joined_tally(old.get('visits'), new.get('visits'), 1):
        out['visits'] = visits
    for key in ('done', 'fits', 'wins', 'barns', 'gold', 'clean', 'feathers'):
        a, b = old.get(key), new.get(key, [])
        if isinstance(a, list) and isinstance(b, list):
            out[key] = b + [x for x in a if x not in b]
    if best := max([x for x in (old.get('best'), new.get('best')) if whole(x, 0, today + 1)], default=0):
        out['best'] = best
    else:
        out.pop('best', None)
    a, b = old.get('hols'), new.get('hols')
    if isinstance(a, dict) and isinstance(b, dict):
        out['hols'] = {k: (b.get(k) or []) + [x for x in a.get(k) or [] if x not in (b.get(k) or [])] for k in {**a, **b}}
    return out


def with_days(save, old, results, today):
    """Lists the daily puzzles of the last weeks that are solved, on time or later. The game offers the others as missed dailies."""
    days = {int(puzzle) for kind, puzzle, _ in results if kind == 'day'}
    for part in (save, old):
        if isinstance(part, dict) and isinstance(part.get('days'), list):
            days.update(d for d in part['days'] if type(d) is int)
    save['days'] = sorted(d for d in days if today - 40 < d <= today + 1)
    if not save['days']:
        del save['days']
    return save


def with_stats(save, results):
    """Adds what the results show: the puzzles without a mistake, and the longest run of daily puzzles.
    This fills in the time before the game counted these itself."""
    clean = save.get('clean') if isinstance(save.get('clean'), list) else []
    more = [puzzle for _, puzzle, miss in results if not miss and puzzle not in clean]
    if more:
        save['clean'] = clean + more
    best = run = last = 0
    for day in sorted({int(puzzle) for kind, puzzle, _ in results if kind == 'day'}):
        run, last = run + 1 if day == last + 1 else 1, day
        best = max(best, run)
    if best > save.get('best', 0):
        save['best'] = best
    return save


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
    want = data.get('cheers')  # only when the player changed the setting
    if want not in (None, True, False):
        raise Problem(400, 'Bad request.')
    close_weeks(db)
    now = int(time.time())
    rows = [(r.get('fam'), row) for r in results if (row := good_result(r, now // 86400))]
    with change(db):  # reading and writing the save must not mix with another request
        me = player(db, code)
        families = {r[0] for r in db.execute('SELECT family FROM member WHERE player=?', (me['id'],))}
        barns = set()
        for family, row in rows:
            # The phone notes the family at the moment of the solve. Older versions of the game don't.
            family = me['family'] if family is None else family
            if type(family) is not int or family not in families:
                continue
            # A daily or holiday puzzle that counts in one family doesn't count in the next one too.
            if row[0] != 'level' and db.execute('SELECT 1 FROM result WHERE player=? AND kind=? AND puzzle=? AND family<>?',
                                                (me['id'], *row[:2], family)).fetchone():
                continue
            # Levels keep the best score. Daily and holiday puzzles count the first time only.
            db.execute("""INSERT INTO result VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE
                SET score=excluded.score, miss=excluded.miss, ms=excluded.ms
                WHERE kind='level' AND (excluded.score>score OR excluded.score=score AND excluded.ms<ms)""",
                       (me['id'], *row, now, family))
            barns.add((family, monday_of(row[-1])))
        for family, monday in barns:
            fill_barn(db, family, monday, now // 86400)
        if save:
            solved = db.execute('SELECT kind, puzzle, min(miss) FROM result WHERE player=? GROUP BY kind, puzzle', (me['id'],))
            solved, old = [tuple(r) for r in solved], json.loads(me['save'] or 'null')
            save = with_days(with_stats(merged(old, save, now // 86400), solved), old, solved, now // 86400)
            save = json.dumps(save, separators=(',', ':'))
            if len(save) > MAX_BODY:
                raise Problem(413, 'Too much to save.')
        db.execute('UPDATE player SET seen=?, save=coalesce(?, save) WHERE id=?', (now, save or None, me['id']))
        if want is not None:
            set_cheers(db, me['id'], want)
    # The phone adds each prize once, and notes the week in its save.
    # With prizes from two families in one week, it's the best one.
    prizes = db.execute('SELECT week, min(rank) AS rank, max(helps) AS helps FROM prize WHERE player=? GROUP BY week ORDER BY week', (me['id'],))
    # What the player did on other devices. The phone adds it to its own game.
    whole_save = json.loads(save or me['save'] or 'null') or {}
    return {**families_of(db, me), 'prizes': [dict(r) for r in prizes],
            'save': {k: whole_save[k] for k in SHARED if k in whole_save},
            'filled': [r[0] for r in db.execute('SELECT week FROM filled WHERE player=? ORDER BY week', (me['id'],))],
            'cheers': takes_cheers(db, me['id']), 'cheered': new_cheers(db, me['id'])}


def restore(db, data, who, code):
    me = player(db, code)
    return {**families_of(db, me), 'save': json.loads(me['save'] or 'null')}


def takes_cheers(db, me):
    return not db.execute('SELECT 1 FROM quiet WHERE player=?', (me,)).fetchone()


def set_cheers(db, me, on):
    if on:
        db.execute('DELETE FROM quiet WHERE player=?', (me,))
    else:
        db.execute('INSERT OR IGNORE INTO quiet VALUES(?)', (me,))
        db.execute('DELETE FROM cheer WHERE receiver=? AND NOT seen', (me,))


def cheers_left(db, me, day):
    # Later days count too, so a changed date on the phone doesn't give more.
    sent = db.execute('SELECT count(*) FROM cheer WHERE sender=? AND day>=?', (me, day)).fetchone()[0]
    return max(0, CHEERS_A_DAY - sent)


def new_cheers(db, me):
    """What the player hasn't seen yet, with the name of the sender in that family. Only while both are still in it."""
    rows = db.execute(f"""SELECT cheer.id, kind, {SHOWN} AS name, family.name AS family FROM cheer
        JOIN player ON player.id=sender JOIN family ON family.id=cheer.family AND NOT closed
        JOIN member ON member.player=sender AND member.family=cheer.family AND NOT member.gone
        JOIN member AS mine ON mine.player=receiver AND mine.family=cheer.family AND NOT mine.gone
        WHERE receiver=? AND NOT cheer.seen ORDER BY cheer.id LIMIT 200""", (me,))
    return [dict(r) for r in rows]


def cheer(db, data, who, code):
    """Sends a cheer to somebody in the family of now. It gives no points and no prizes."""
    to, kind, day, now = data.get('to'), data.get('kind'), data.get('day'), server_day()
    if kind not in CHEERS or not isinstance(to, str):
        raise Problem(400, 'Bad request.')
    if not whole(day, now - 1, now + 1):  # the player's own calendar day
        raise Problem(400, 'Check the date on this phone.')
    with change(db):  # two phones can't both send the last one
        me = player(db, code)
        family = family_of(db, me)
        if not family:
            raise Problem(409, "You're not in a family.")
        folk = {r['name'].casefold(): r['id'] for r in db.execute(f"""SELECT player.id, {SHOWN} AS name FROM member
            JOIN player ON player.id=player WHERE member.family=? AND NOT gone""", (family['id'],))}
        to = folk.get(to.casefold())  # a family has each name once
        if to in (None, me['id']) or me['id'] not in folk.values():
            raise Problem(404, "That player isn't in this family now.")
        if not takes_cheers(db, to):
            raise Problem(409, 'That player has cheers turned off.')
        left = cheers_left(db, me['id'], day)
        if not left:
            raise Problem(429, 'No cheers left today. You get 5 new ones tomorrow.')
        db.execute('INSERT INTO cheer(sender, receiver, family, kind, day, sent) VALUES(?,?,?,?,?,?)',
                   (me['id'], to, family['id'], kind, day, int(time.time())))
    return {'left': left - 1}


def cheers(db, data, who, code):
    """Marks cheers as seen. The answer has the ones that no other device of the player showed before."""
    ids = data.get('ids')
    if not isinstance(ids, list) or len(ids) > 200 or not all(whole(i, 1, 2 ** 53) for i in ids):
        raise Problem(400, 'Bad request.')
    with change(db):
        me = player(db, code)
        fresh = [i for i in dict.fromkeys(ids)
                 if db.execute('UPDATE cheer SET seen=? WHERE id=? AND receiver=? AND NOT seen', (int(time.time()), i, me['id'])).rowcount]
    return {'ids': fresh}


def old_cheers():
    """Seen cheers go after a week. Cheers for somebody who never opens the game go after 60 days."""
    now = int(time.time())
    with closing(connect()) as db:
        db.execute('DELETE FROM cheer WHERE sent<? AND seen OR sent<?', (now - 7 * 86400, now - 60 * 86400))


DAILY = "kind='day' AND CAST(puzzle AS INTEGER) BETWEEN ? AND ?"


def ranked(db, family, where='1', *args):
    """The players who belong to a family, with their rank. Best score first. The faster player wins a tie."""
    rows = db.execute(f"""SELECT player.id, {SHOWN} AS name, sum(score) AS score, sum(ms) AS ms, count(*) AS n
        FROM result JOIN player ON player.id=result.player
            JOIN member ON member.player=result.player AND member.family=result.family AND NOT gone
        WHERE result.family=? AND {where}
        GROUP BY player.id ORDER BY score DESC, ms, lower({SHOWN})""", (family, *args)).fetchall()
    out = []
    for i, r in enumerate(rows):
        same = i and (r['score'], r['ms']) == (rows[i - 1]['score'], rows[i - 1]['ms'])
        out.append((out[-1][0] if same else i + 1, r))
    return out


def golden_corn(save):
    """How many Golden Corn challenges a player won. It's for show only, so it comes straight from the save."""
    try:
        won = json.loads(save or 'null')['gold']
        return len({k for k in won if whole(k, 0, GOLDS - 1)})
    except (KeyError, TypeError, ValueError):
        return 0


def badges(save):
    """How many badges a player has: one for every 50 levels, and 6 special ones. For show only, like golden_corn."""
    try:
        s = json.loads(save or 'null')
    except ValueError:
        return 0
    if not isinstance(s, dict):
        return 0

    def count(key, ok):
        return len({x for x in s[key] if ok(x)}) if isinstance(s.get(key), list) else 0

    def text(x):
        return isinstance(x, str)

    streak = s['streak'].get('n') if isinstance(s.get('streak'), dict) else 0
    best = max([n for n in (s.get('best'), streak) if whole(n, 0, 99999)], default=0)
    return (count('done', lambda x: whole(x, 0, LEVELS - 1)) // 50 + (best >= 7) + (best >= 30)
            + (golden_corn(save) >= 10) + (count('clean', text) >= 100) + (count('feathers', text) >= 10)
            + (count('fits', text) >= OUTFITS))


def close_weeks(db):
    """Gives out the prizes of every week that is over, once. A family needs at least 2 players that week."""
    end, last = last_over(server_day()), "SELECT CAST(value AS INTEGER) FROM setting WHERE name='week'"
    if db.execute(last).fetchone()[0] >= end:
        return
    with change(db):
        families = [r[0] for r in db.execute('SELECT id FROM family WHERE NOT closed')]
        for monday in range(db.execute(last).fetchone()[0] + 7, end + 1, 7):
            for family in families:
                places = ranked(db, family, DAILY, monday, monday + 6)
                if len(places) > 1:
                    db.executemany('INSERT INTO prize VALUES(?,?,?,?,?)',
                                   [(r['id'], monday, rank, PRIZES[rank], family) for rank, r in places if rank in PRIZES])
            db.execute("UPDATE setting SET value=? WHERE name='week'", (str(monday),))


def corn_of(db, family, monday):
    """The corn that each player added in one week: 1 for each new puzzle, with a limit for each day.
    A puzzle that counted in another family before isn't new."""
    return dict(tuple(r) for r in db.execute("""SELECT player, sum(n) FROM (
            SELECT player, min(?, count(*)) AS n FROM result AS r
            WHERE family=? AND day BETWEEN ? AND ? AND NOT EXISTS(
                SELECT 1 FROM result AS o WHERE o.player=r.player AND o.kind=r.kind AND o.puzzle=r.puzzle
                    AND (o.received, o.family)<(r.received, r.family) AND o.family<>r.family)
            GROUP BY player, day) GROUP BY player""", (CORN_A_DAY, family, monday, monday + 6)))


def barn_of(db, family, monday):
    """The goal of one week, and if the barn is full. The goal stays the same all week. None for a family of one."""
    if db.execute('SELECT count(*) FROM member WHERE family=? AND NOT gone', (family,)).fetchone()[0] < 2:
        return None
    folk = db.execute("""SELECT count(DISTINCT player) FROM result JOIN member USING(player, family)
        WHERE family=? AND NOT gone AND day BETWEEN ? AND ?""", (family, monday - 14, monday - 1)).fetchone()[0]
    db.execute('INSERT OR IGNORE INTO barn(family, week, goal) VALUES(?,?,?)', (family, monday, max(CORN_MIN, CORN_EACH * folk)))
    return db.execute('SELECT goal, full FROM barn WHERE family=? AND week=?', (family, monday)).fetchone()


def fill_barn(db, family, monday, today):
    """Notes a full barn, and everyone who helped. Late scores still count for last week."""
    if monday < max(BARN_START, monday_of(today) - 7):
        return
    barn = barn_of(db, family, monday)
    if not barn:
        return
    corn = corn_of(db, family, monday)
    if barn['full'] or sum(corn.values()) >= barn['goal']:
        db.execute('UPDATE barn SET full=1 WHERE family=? AND week=?', (family, monday))
        db.executemany('INSERT OR IGNORE INTO filled VALUES(?,?)', [(who, monday) for who in corn])


def show_barn(db, family, monday, who):
    barn = barn_of(db, family, monday)
    if not barn:
        return None
    corn = corn_of(db, family, monday)
    total = sum(corn.values())
    return {'corn': total, 'goal': barn['goal'], 'mine': corn.get(who, 0),
            'full': bool(barn['full']) or total >= barn['goal'], 'practice': monday < BARN_START}


# The awards of the Monday recap: a picture of the game, a title and a text. Only kind ones.
# These need something that the player did: a column of week_of and how much of it.
SPECIALS = {
    'tornado': ('corn-i', 'Corn Tornado', '{n} puzzles in one week. The field needs a nap.', 'puzzles', 30),
    'tidy': ('star', 'Tidy Talons', '{n} puzzles without a mistake. Very shiny.', 'clean', 5),
    'rooster': ('cal', 'Daily Rooster', 'All 7 daily puzzles. Even the sun was impressed.', 'dailies', 7),
    'zoomy': ('feather', 'Zoomy Crow', 'Solved a puzzle in under a minute. The corn saw a blur.', 'quick', 1),
    'thinker': ('bulb', 'Deep Thinker', 'Never gives up on a puzzle. The owl took notes.', 'slow', 1),
    'snack': ('sack', 'Snack Attack', '{n} puzzles in one day. Somebody hide the corn.', 'busy', 15),
    'weekend': ('straw-hat', 'Weekend Crow', '{n} puzzles on the weekend. In slippers, we hope.', 'weekend', 5),
    'monday': ('crow-l', 'Monday Hero', 'Played on Monday. Mondays are still talking about it.', 'monday', 1),
    'regular': ('barn-i', 'Regular at the Barn', 'Stopped by on {n} days. Your perch is still warm.', 'days', 5),
    'party': ('gift', 'Party Crow', 'Played a holiday puzzle. Brought their own hat.', 'party', 1),
}
# These fit everyone who played.
GENERICS = {
    'beak': ('crow', 'Golden Beak', 'Shines in the dark. Very handy for midnight corn.'),
    'snacks': ('corn-i', 'Head of Snacks', 'In charge of all corn. Takes the job very seriously.'),
    'captain': ('crow-p', 'Captain Caw', 'One caw, and the whole field stands up straight.'),
    'friend': ('straw-hat', "Scarecrow's Best Friend", 'They talk for hours. Mostly about hats.'),
    'dancer': ('barn-i', 'Barn Dancer', 'The hens are still trying to learn those steps.'),
    'fluffy': ('feather', 'Fluffiest Feathers', 'Looks great, even in the wind.'),
    'puddle': ('crow-b', 'Puddle Jumper', 'No puddle was safe. Big splashes, big smiles.'),
    'giggles': ('crow-k', 'Chief of Giggles', 'Even the owl laughed. Once.'),
    'tractor': ('crow-m', 'Tractor Pilot', 'Nobody knows who gave a crow the keys.'),
    'sunflower': ('star', 'Sunflower Scout', 'Found the best seat in the whole field.'),
    'nest': ('loot-button', 'Nest Decorator', 'Two shiny buttons and a spoon. Lovely taste.'),
    'whisperer': ('corn-i', 'Corn Whisperer', 'The corn whispers back. We try not to ask.'),
}
AWARDS = {**SPECIALS, **GENERICS}


def week_of(db, family, monday):
    """What everybody in a family did in one week."""
    return db.execute("""SELECT r.player, sum(n) AS puzzles, sum(clean) AS clean, sum(daily) AS dailies, max(quick) AS quick,
            max(slow) AS slow, max(n) AS busy, sum(n * (day >= :monday + 5)) AS weekend, max(day = :monday) AS monday,
            count(*) AS days, max(party) AS party
        FROM (SELECT player, day, count(*) AS n, sum(miss = 0) AS clean, max(ms BETWEEN 1 AND 59999) AS quick,
                sum(kind = 'day' AND CAST(puzzle AS INTEGER) = day) AS daily,
                max(ms BETWEEN 300000 AND 86400000) AS slow, max(kind = 'hol') AS party
            FROM result WHERE family = :family AND day BETWEEN :monday AND :monday + 6 GROUP BY player, day) AS r
        JOIN member ON member.player = r.player AND member.family = :family AND NOT gone
        GROUP BY r.player ORDER BY r.player""", {'family': family, 'monday': monday}).fetchall()


def give_awards(db, family, monday):
    """Gives everyone who played that week one award. It never changes, so every device shows the same ones.
    Somebody whose scores come late gets one later."""
    def missing():
        folk, have = week_of(db, family, monday), {r[0]: r[1] for r in db.execute(
            'SELECT player, award FROM award WHERE family=? AND week=?', (family, monday))}
        return [r for r in folk if r['player'] not in have] if len(folk) > 1 else [], set(have.values())

    if not missing()[0]:
        return
    with change(db):  # two phones can ask at the same time
        left, used = missing()
        turn, rows = monday // 7, []
        keys = list(SPECIALS)
        for i in range(len(keys)):  # every week starts with another award
            key = keys[(turn * 3 + i) % len(keys)]
            column, least = SPECIALS[key][3:]
            able = [r for r in left if r[column] >= least]
            if key not in used and able:
                best = max(able, key=lambda r: r[column])  # the first one of equals
                left.remove(best)
                rows.append((best['player'], family, monday, key, best[column]))
        keys = list(GENERICS)
        keys = [keys[(turn * 5 + i) % len(keys)] for i in range(len(keys))]
        free = [k for k in keys if k not in used]
        for i, r in enumerate(left):
            rows.append((r['player'], family, monday, free[i] if i < len(free) else keys[(i - len(free)) % len(keys)], 0))
        db.executemany('INSERT INTO award VALUES(?,?,?,?,?)', rows)


def show_recap(db, family, monday, who):
    """The recap of the week before this Monday. None before the first one, and when fewer than 2 people played."""
    if not RECAP_START <= monday <= server_day():
        return None
    week = monday - 7
    give_awards(db, family, week)
    rows = db.execute(f"""SELECT player.id, {SHOWN} AS name, award, n FROM award JOIN player ON player.id=award.player
            JOIN member ON member.player=award.player AND member.family=award.family AND NOT gone
        WHERE award.family=? AND week=? ORDER BY lower({SHOWN}), player.id""", (family, week)).fetchall()
    rows = [r for r in rows if r['award'] in AWARDS]  # a newer version can know more
    if len(rows) < 2:
        return None
    # Somebody who joined after that week doesn't get the window, but can open it.
    new = db.execute("""SELECT 1 FROM member WHERE player=? AND family=? AND since<? AND NOT EXISTS(
        SELECT 1 FROM recap WHERE recap.player=member.player AND recap.family=member.family AND week=?)""",
                     (who, family, (monday + 1) * 86400, week)).fetchone()
    return {'week': week, 'new': bool(new), 'list': [
        {'name': r['name'], 'icon': AWARDS[r['award']][0], 'title': AWARDS[r['award']][1],
         'line': AWARDS[r['award']][2].format(n=f"{r['n']:,}"), 'me': r['id'] == who} for r in rows]}


def recap(db, data, who, code):
    """Notes that a player saw a recap. New is true for the first of the player's devices only."""
    family, week = data.get('family'), data.get('week')
    if not whole(family, 1, 2 ** 53) or not whole(week, 0, 10 ** 6):
        raise Problem(400, 'Bad request.')
    with change(db):
        me = player(db, code)
        if not db.execute('SELECT 1 FROM member JOIN award USING(family) WHERE member.player=? AND family=? AND NOT gone AND week=?',
                          (me['id'], family, week)).fetchone():
            raise Problem(409, 'No recap for this week.')
        new = db.execute('INSERT OR IGNORE INTO recap VALUES(?,?,?)', (me['id'], family, week)).rowcount
    return {'new': bool(new)}


def board(db, data, who, code):
    me, day, now = player(db, code), data.get('day'), server_day()
    if not whole(day, now - 1, now + 1):  # the player's own calendar day
        raise Problem(400, 'Check the date on this phone.')
    family = family_of(db, me)
    if not family:
        raise Problem(409, "You're not in a family.")
    close_weeks(db)
    monday = monday_of(day)

    shown = {r['id']: (golden_corn(r['save']), badges(r['save'])) for r in db.execute(
        'SELECT id, save FROM player JOIN member ON player=id WHERE member.family=? AND NOT gone', (family['id'],))}

    quiet = {me['id'], *(r[0] for r in db.execute('SELECT player FROM quiet'))}

    def top(*args):  # the times themselves stay on the server
        return [{'rank': rank, 'name': r['name'], 'score': r['score'], 'n': r['n'], 'gold': shown[r['id']][0],
                 'badges': shown[r['id']][1], 'me': r['id'] == me['id']}
                for rank, r in ranked(db, family['id'], *args)]

    before = db.execute(f"""SELECT player.id, {SHOWN} AS name, rank, helps
        FROM prize JOIN player ON player.id=prize.player
            JOIN member ON member.player=prize.player AND member.family=prize.family AND NOT gone
        WHERE week=? AND prize.family=? ORDER BY rank, lower({SHOWN})""", (monday - 7, family['id'])).fetchall()
    closed = int(db.execute("SELECT value FROM setting WHERE name='week'").fetchone()[0])
    return {'family': family, 'today': top(DAILY, day, day), 'week': top(DAILY, monday, monday + 6), 'all': top(),
            'last': [{'rank': r['rank'], 'name': r['name'], 'me': r['id'] == me['id']} for r in before],
            'soon': closed < monday - 7 and len(ranked(db, family['id'], DAILY, monday - 7, monday - 1)) > 1,
            'friends': [r['name'] for _, r in ranked(db, family['id']) if r['id'] not in quiet],  # who can get a cheer
            'barn': show_barn(db, family['id'], monday, me['id']),
            'recap': show_recap(db, family['id'], monday, me['id']),
            'cheers': cheers_left(db, me['id'], day), 'cheered': new_cheers(db, me['id'])}


# The manage page. One password, kept as a slow hash. A login lasts until an hour without use.
# With "Keep me logged in" it lasts until 120 days without use, and also after a restart. Its token is
# in a cookie that no script can read. A new password ends every login.
SESSION = 3600
KEEP = 120 * 86400
COOKIE = 'crow-manage'
login_tries, login_lock = Tries(each=5, total=30), threading.Lock()
sessions = {}  # hash of the login's token: when it was last used, and the password hash it was made for


def password_hash(password, salt):
    return salt + ':' + hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()


def stored_password(db):
    row = db.execute("SELECT value FROM setting WHERE name='manage'").fetchone()
    return row and row[0]


def login(db, data, who):
    with login_lock:  # one at a time, so many tries at once can't get past the limit or fill the memory
        login_tries.check(who)
        stored = stored_password(db)
        if not stored:
            raise Problem(503, 'No password is set yet.')
        if not hmac.compare_digest(password_hash(text_field(data, 'password'), stored.split(':')[0]), stored):
            login_tries.wrong(who)
            raise Problem(403, "That password isn't right.")
        now, token = time.monotonic(), secrets.token_urlsafe(32)
        if data.get('keep') is True:
            with change(db):
                db.execute('DELETE FROM login WHERE used<? OR password<>?', (int(time.time()) - KEEP, stored))
                db.execute('INSERT INTO login VALUES(?,?,?)', (hashed(token), stored, int(time.time())))
            return {'token': token}
        for old in [k for k, (used, _) in sessions.items() if used < now - SESSION]:
            del sessions[old]
        sessions[hashed(token)] = now, stored
        return {'token': token}


def managing(db, token):
    with login_lock:
        key, now = hashed(token), time.monotonic()
        if db.execute('UPDATE login SET used=? WHERE token=? AND password=? AND used>=?',
                      (int(time.time()), key, stored_password(db), int(time.time()) - KEEP)).rowcount:
            return
        used, stored = sessions.get(key, (None, None))
        if used is None or used < now - SESSION or stored != stored_password(db):
            sessions.pop(key, None)
            raise Problem(401, 'Log in again.')
        sessions[key] = now, stored


def logout(db, tokens):
    with login_lock:
        for token in tokens:
            sessions.pop(hashed(token), None)
            db.execute('DELETE FROM login WHERE token=?', (hashed(token),))
    return {}


def overview(db):
    """What the manage page shows."""
    # Each player's latest day with a new puzzle, and how many that day in all families together
    solved = {r['player']: {'day': r['day'], 'solved': r['solved']} for r in db.execute(
        """SELECT player, day, count(DISTINCT kind || ' ' || puzzle) AS solved FROM result AS r
           WHERE day=(SELECT max(day) FROM result WHERE player=r.player) GROUP BY player""")}
    active = lambda r: {'seen': r['seen'], **solved.get(r['id'], {'day': 0, 'solved': 0})}
    families = []
    for f in db.execute('SELECT * FROM family ORDER BY closed, name_key').fetchall():
        scored = {r['id']: r for _, r in ranked(db, f['id'])}
        players = [{'id': r['id'], 'name': r['name'], 'own': r['own'], **active(r),
                    'score': scored[r['id']]['score'] if r['id'] in scored else 0,
                    'n': scored[r['id']]['n'] if r['id'] in scored else 0}
                   for r in db.execute(f"""SELECT id, {SHOWN} AS name, player.name AS own, seen FROM player JOIN member ON player=id
                       WHERE member.family=? AND NOT gone AND NOT ? ORDER BY lower({SHOWN})""", (f['id'], f['closed']))]
        families.append({'id': f['id'], 'name': f['name'], 'code': f['code'], 'closed': bool(f['closed']), 'players': players})
    others = db.execute('SELECT id, name, name AS own, seen FROM player WHERE family IS NULL ORDER BY name_key')
    return {'families': families, 'others': [{**dict(r), **active(r)} for r in others]}


def family_code(data):
    code = text_field(data, 'code').strip()
    if len(code) > 30 or len(plain(code)) < 8 or not re.fullmatch(r'[A-Za-z0-9 -]+', code):
        raise Problem(400, 'Use a code with 8 to 30 plain letters and numbers.')
    return code


def manage(db, data, who, token):
    managing(db, token)
    do = data.get('do')

    def the(table, key):
        """The family or player the request is about."""
        value = data.get(key)
        row = whole(value, 1, 2 ** 53) and db.execute(f'SELECT * FROM {table} WHERE id=?', (value,)).fetchone()
        if not row:
            raise Problem(404, 'That is gone. Load the page again.')
        return row

    if do in ('reset', 'delete'):  # these can't be undone from the page
        copy_to(BACKUPS / f'undo-{time.time_ns()}.db')
        trim('undo-*.db')
    with change(db):
        if do == 'add':
            name = clean_name(text_field(data, 'name'), 20)
            code = family_code(data) if data.get('code') else new_code()
            if db.execute('SELECT count(*) FROM family').fetchone()[0] >= MAX_FAMILIES:
                raise Problem(403, 'There are too many families.')
            taken(db, name=name, code=code)
            add_family(db, name, code)
        elif do == 'rename':
            family, name = the('family', 'family'), clean_name(text_field(data, 'name'), 20)
            taken(db, family['id'], name=name)
            db.execute('UPDATE family SET name=?, name_key=? WHERE id=?', (name, name.casefold(), family['id']))
        elif do == 'code':
            family = the('family', 'family')
            code = family_code(data) if data.get('code') else new_code()
            taken(db, family['id'], code=code)
            db.execute('UPDATE family SET code=?, plain=? WHERE id=?', (code, plain(code), family['id']))
        elif do == 'close':
            family = the('family', 'family')['id']
            if db.execute('SELECT 1 FROM member WHERE family=?', (family,)).fetchone():
                db.execute('UPDATE family SET closed=1 WHERE id=?', (family,))
                settle(db)
            else:  # nobody was ever in it
                db.execute('DELETE FROM family WHERE id=?', (family,))
        elif do == 'open':
            db.execute('UPDATE family SET closed=0 WHERE id=?', (the('family', 'family')['id'],))
            settle(db)
        elif do == 'put':
            family = the('family', 'family')
            if family['closed']:
                raise Problem(409, 'Open this family first.')
            one = the('player', 'player')
            put_in(db, one['id'], family['id'], clean_name(text_field(data, 'name')) if data.get('name') else one['name'])
            settle(db)
        elif do == 'remove':
            db.execute('UPDATE member SET gone=1 WHERE player=? AND family=?',
                       (the('player', 'player')['id'], the('family', 'family')['id']))
            settle(db)
        elif do == 'reset':
            family = the('family', 'family')['id']
            db.execute('DELETE FROM result WHERE family=?', (family,))
            db.execute('UPDATE prize SET family=NULL WHERE family=?', (family,))  # helpers that were won still arrive
            for table in 'barn', 'award', 'recap':
                db.execute(f'DELETE FROM {table} WHERE family=?', (family,))
        elif do == 'delete':
            if the('player', 'player')['family']:
                raise Problem(409, 'Remove this player from the family first.')
            db.execute('DELETE FROM player WHERE id=?', (data['player'],))
        elif do != 'list':
            raise Problem(400, 'Bad request.')
    return overview(db)


def taken(db, me=0, name=None, code=None):
    if name and db.execute('SELECT 1 FROM family WHERE name_key=? AND id<>?', (name.casefold(), me)).fetchone():
        raise Problem(409, 'Another family has that name.')
    if code and db.execute('SELECT 1 FROM family WHERE plain=? AND id<>?', (plain(code), me)).fetchone():
        raise Problem(409, 'Another family has that code.')


class Handler(BaseHTTPRequestHandler):
    cookie = None  # to send with the answer
    protocol_version = 'HTTP/1.1'
    server_version, sys_version = 'crow', ''
    timeout = 15

    def do_GET(self):
        self.reply(*((200, {'ok': True}) if self.path == '/api/health' else (404, {'error': 'Not found.'})))

    def do_POST(self):
        self.cookie = None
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
            if self.path == '/api/leave':
                return leave(db, data, who, code)
            if self.path == '/api/switch':
                return switch(db, data, who, code)
            if self.path == '/api/sync':
                return sync(db, data, who, code)
            if self.path == '/api/rename':
                return rename(db, data, who, code)
            if self.path == '/api/restore':
                return restore(db, data, who, code)
            if self.path == '/api/board':
                return board(db, data, who, code)
            if self.path == '/api/cheer':
                return cheer(db, data, who, code)
            if self.path == '/api/cheers':
                return cheers(db, data, who, code)
            if self.path == '/api/recap':
                return recap(db, data, who, code)
            kept = self.kept()
            if self.path == '/api/manage/login':
                out = login(db, data, who)
                if data.get('keep') is not True:
                    return out
                self.keep(out['token'], KEEP)
                return {}  # the page has no use for this token
            if self.path == '/api/manage/logout':
                self.keep('', 0)
                return logout(db, [t for t in (code, kept) if t])
            if self.path == '/api/manage':
                out = manage(db, data, who, code or kept)
                if kept and not code:
                    self.keep(kept, KEEP)  # 120 more days
                return out
        raise Problem(404, 'Not found.')

    def kept(self):
        for part in self.headers.get('Cookie', '').split(';'):
            name, _, value = part.strip().partition('=')
            if name == COOKIE and re.fullmatch(r'[A-Za-z0-9_-]{43}', value):
                return value
        return ''

    def keep(self, token, seconds):
        self.cookie = f'{COOKIE}={token}; Path=/api/manage; Max-Age={seconds}; Secure; HttpOnly; SameSite=Strict'

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if self.cookie and status == 200:
            self.send_header('Set-Cookie', self.cookie)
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


def copy_to(file):
    part = file.with_suffix('.part')
    part.unlink(missing_ok=True)
    with closing(connect()) as db, closing(sqlite3.connect(part)) as copy:
        db.backup(copy)
        if copy.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('bad backup')
    part.rename(file)


def trim(names):
    for old in sorted(BACKUPS.glob(names))[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)


def backup(day=None):
    """Writes today's copy, unless it exists, and drops the oldest copies."""
    file = BACKUPS / f'scores-{day or date.today()}.db'
    if not file.exists():
        copy_to(file)
    trim('scores-*.db')


def close_weeks_now():
    with closing(connect()) as db:
        close_weeks(db)


def chores():
    while True:
        for job in (backup, close_weeks_now, old_cheers):
            try:
                job()
            except Exception as e:
                print(job.__name__, 'failed', type(e).__name__, e, flush=True)
        time.sleep(3600)


def command(args):
    with closing(connect()) as db:
        if args == ['families']:
            for r in db.execute('SELECT name, code, closed FROM family ORDER BY id DESC'):
                print(f"{r['name']}{' (closed)' if r['closed'] else ''}: {r['code']}")
            return None
        if args == ['password']:
            password = sys.stdin.readline().rstrip('\n')
            if not 8 <= len(password) <= 100:
                sys.exit('Use a password with 8 to 100 characters.')
            db.execute("INSERT OR REPLACE INTO setting VALUES('manage', ?)",
                       (password_hash(password, secrets.token_hex(16)),))
            return print('Password set.')
        if args == ['players']:
            for r in db.execute("""SELECT player.name, seen, family.name AS family,
                                   (SELECT count(*) FROM result WHERE player=player.id) AS n
                                   FROM player LEFT JOIN family ON family.id=player.family ORDER BY player.name_key"""):
                print(f"{r['name']}: {r['family'] or 'no family'}, {r['n']} results, last seen {EPOCH + timedelta(seconds=r['seen'])}")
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
