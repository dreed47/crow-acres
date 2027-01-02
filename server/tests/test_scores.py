"""Runs the score server against a temporary folder. Run: python3 -m unittest discover -s server/tests"""
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TEMP = tempfile.TemporaryDirectory()
os.environ['CROW_DATA'] = TEMP.name
sys.path.insert(0, str(Path(__file__).parent.parent))
import scores  # noqa: E402

A, B, C = 'AAAABBBBCCCC', 'DDDDEEEEFFFF', '000011112222'
TODAY = int(time.time()) // 86400


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert scores.DB.is_relative_to(TEMP.name) and scores.BACKUPS.is_relative_to(TEMP.name)
        scores.setup()
        cls.server = scores.Server(('127.0.0.1', 0), scores.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        with scores.closing(scores.connect()) as db:
            db.execute('DELETE FROM player')
            db.execute('DELETE FROM family')
            self.home = {'id': scores.add_family(db, 'Our family', 'Barn-fox-123'), 'name': 'Our family'}
            db.execute("DELETE FROM setting WHERE name='manage'")
            db.execute('DELETE FROM login')
            db.execute("UPDATE setting SET value=? WHERE name='week'", (scores.last_over(TODAY),))
        scores.tries, scores.login_tries = scores.Tries(), scores.Tries(each=5, total=30)
        scores.sessions.clear()

    def post(self, path, data, code='', ip='1.1.1.1', raw=None, **headers):
        link = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        link.request('POST', '/api/' + path, raw if raw is not None else json.dumps(data),
                     {'Content-Type': 'application/json', 'X-Real-IP': ip, 'Authorization': 'Bearer ' + code, **headers})
        r = link.getresponse()
        out = r.status, json.loads(r.read())
        link.close()
        return out

    def join(self, name='Dave', code=A, family='barn fox 123', **k):
        return self.post('join', {'name': name, 'code': code, 'family': family}, **k)

    def seat(self, me, rank=None, score=0):
        """The answer for a player who is only in Our family."""
        return {'family': self.home, 'families': [{**self.home, 'me': me, 'rank': rank, 'score': score}]}

    def families(self, code=A):
        out = self.post('restore', {}, code)[1]
        return out['family'] and out['family']['name'], [(f['name'], f['rank'], f['score']) for f in out['families']]

    def rows(self, what='kind, puzzle, score, miss, ms, day'):
        with scores.closing(scores.connect()) as db:
            return [tuple(r) for r in db.execute(f'SELECT {what} FROM result ORDER BY 1, 2')]

    def result(self, **k):
        return {'kind': 'level', 'puzzle': '4', 'score': 3000, 'miss': 0, 'ms': 5000, 'day': TODAY, **k}

    def test_join(self):
        self.assertEqual(self.join('  Dave   R '), (200, {'name': 'Dave R', **self.seat('Dave R')}))
        self.assertEqual(self.join('Dave R')[0], 200)  # sent twice
        self.assertEqual(self.join('dave r', B)[0], 409)
        self.assertEqual(self.join('Zoë', B)[0], 200)
        self.assertEqual(self.join('Sam', C, 'barn-fox-124')[0], 403)
        for bad in ('', ' ', 'x' * 15, '<b>', 'a\u202eb', '😀', 5, None):
            self.assertEqual(self.join(bad, C)[0], 400, bad)
        for bad in ('', 'short', 'U' * 12, None):
            self.assertEqual(self.join('Sam', bad)[0], 400, bad)

    def test_health(self):  # Docker restarts the server when this fails
        for path, status in (('/api/health', 200), ('/api/other', 404)):
            link = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
            link.request('GET', path)
            self.assertEqual(link.getresponse().status, status)
            link.close()

    def test_codes_are_not_stored(self):
        self.join()
        with scores.closing(scores.connect()) as db:
            self.assertNotIn(A, str([tuple(r) for r in db.execute('SELECT * FROM player')]))

    def test_wrong_family_code_limit(self):
        for _ in range(10):
            self.assertEqual(self.join(family='nope')[0], 403)
        self.assertEqual(self.join()[0], 429)
        self.assertEqual(self.join(ip='2.2.2.2')[0], 200)
        self.assertEqual(self.post('sync', {}, A)[0], 200)  # players already in are not locked out

    def test_full(self):
        for i in range(scores.MAX_PLAYERS):
            self.assertEqual(self.join(f'P{i}', f'{i:012d}')[0], 200)
        self.assertEqual(self.join('Late', A)[0], 403)

    def test_results(self):
        self.join()
        sync = lambda *r: self.assertEqual(self.post('sync', {'results': list(r)}, A)[0], 200)
        day, hol = self.result(kind='day', puzzle=str(TODAY)), self.result(kind='hol', puzzle='winter2026-3')
        sync(self.result(), day, hol)
        sync(self.result(), day, hol)
        self.assertEqual(len(self.rows()), 3)
        sync(self.result(score=2000), self.result(score=4000, miss=1, day=TODAY + 1), {**day, 'score': 9000}, {**hol, 'score': 9000})
        self.assertEqual({r[0]: r[2] for r in self.rows()}, {'level': 4000, 'day': 3000, 'hol': 3000})
        self.assertEqual(self.rows()[-1][-1], TODAY)
        sync(self.result(score=4000, ms=4000))
        self.assertEqual(self.rows()[-1][4], 4000)

    def test_bad_results_are_dropped(self):
        self.join()
        bad = [None, 5, {}, self.result(score=-1), self.result(score=10 ** 6), self.result(score='1'), self.result(score=True),
               self.result(score=1.5), self.result(puzzle='x'), self.result(puzzle=4), self.result(kind='boss'), self.result(kind=[]),
               self.result(day=TODAY + 2), self.result(day=1), self.result(kind='day', puzzle=str(TODAY - 5)),
               self.result(kind='hol', puzzle='winter2026-5'), self.result(puzzle='4\n'), self.result(puzzle='10000')]
        self.assertEqual(self.post('sync', {'results': bad + [self.result(puzzle='7'), self.result(puzzle='1999')]}, A)[0], 200)
        self.assertEqual([r[1] for r in self.rows()], ['1999', '7'])

    def test_players_are_separate(self):
        self.join()
        self.join('Sam', B)
        self.post('sync', {'results': [self.result()], 'save': {'lv': 1}}, A)
        self.post('sync', {'results': [self.result(score=10)], 'save': {'lv': 2}}, B)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.post('restore', {}, B)[1], {'name': 'Sam', **self.seat('Sam', 2, 10), 'save': {'lv': 2, 'clean': ['4']}})

    def test_rename(self):
        self.join()
        self.join('Sam', B)
        self.post('sync', {'results': [self.result()], 'save': {'lv': 1}}, A)
        self.assertEqual(self.post('rename', {'name': ' Robin  R '}, A), (200, {'name': 'Robin R'}))
        self.assertEqual(self.post('rename', {'name': 'robin r'}, A), (200, {'name': 'robin r'}))
        self.assertEqual(self.post('restore', {}, A)[1], {'name': 'robin r', **self.seat('robin r', 1, 3000), 'save': {'lv': 1, 'clean': ['4']}})
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.post('rename', {'name': 'SAM'}, A)[0], 409)
        for bad in ('', '<b>', 'x' * 15, None):
            self.assertEqual(self.post('rename', {'name': bad}, A)[0], 400, bad)
        self.assertEqual(self.post('rename', {'name': 'Eve'}, C)[0], 401)
        self.assertEqual(self.post('sync', {}, A)[1]['name'], 'robin r')
        self.assertEqual(self.post('rename', {'name': 'Dave'}, B)[0], 200)  # the old name is free again

    def test_restore(self):
        self.join()
        self.assertEqual(self.post('restore', {}, A), (200, {'name': 'Dave', **self.seat('Dave'), 'save': None}))
        self.post('sync', {'save': {'lv': 3, 'done': [0, 1, 2], 'fits': ['santa'], 'hols': {'winter2026': [0, 1]}}}, A)
        self.post('sync', {'save': {'lv': 5, 'done': [0, 4], 'fits': [], 'hols': {'winter2026': [2], 'easter2027': [1]}}}, A)
        self.post('sync', {}, A)
        self.assertEqual(self.post('restore', {}, 'aaaa-bbbb cccc')[1]['save'], {
            'lv': 5, 'done': [0, 4, 1, 2], 'fits': ['santa'], 'hols': {'winter2026': [2, 0, 1], 'easter2027': [1]}})
        for bad in ('', B, 'x', 'AAAABBBBCCC'):
            self.assertEqual(self.post('restore', {}, bad)[0], 401)
            self.assertEqual(self.post('sync', {}, bad)[0], 401)

    def test_two_devices(self):
        self.join()
        sync = lambda **save: self.post('sync', {'save': save}, A)[1]['save']
        first = sync(lv=3, done=[0, 1, 2], wins=[5], streak={'last': TODAY - 1, 'n': 4},
                     tally={'base': [5, 2], 'P': [3, 1, 0, 0]})
        self.assertEqual(first['done'], [0, 1, 2])
        self.assertNotIn('lv', first)
        # The second device played later days, and knows nothing about the first one
        out = sync(lv=9, done=[3], wins=[], streak={'last': TODAY, 'n': 1}, tally={'base': [4, 3], 'T': [1, 0, 0, 1]})
        self.assertEqual(sorted(out['done']), [0, 1, 2, 3])
        self.assertEqual(out['wins'], [5])
        self.assertEqual(out['streak'], {'last': TODAY, 'n': 5})
        self.assertEqual(out['tally'], {'base': [5, 3], 'P': [3, 1, 0, 0], 'T': [1, 0, 0, 1]})
        # An old save can't take anything back, and a sync without a save still gets the answer
        self.assertEqual(sync(done=[0], streak={'last': 0, 'n': 0}, tally={'P': [2, 0, 0, 0]})['tally'], out['tally'])
        self.assertEqual(self.post('sync', {}, A)[1]['save']['streak'], out['streak'])
        for junk in ([], 'x', {'P': 'x'}, {'P': [1]}, {'P': [-1, 0, 0, 0]}, {'P': [True, 0, 0, 0]}):
            self.assertEqual(sync(tally=junk)['tally'], out['tally'])
        # Assists merge the same way, and an older game that doesn't know them keeps them
        self.assertEqual(sync(aided={'P': [1, 3]})['aided'], {'P': [1, 3]})
        self.assertEqual(sync(aided={'P': [0, 2], 'T': [2, 0]})['aided'], {'P': [1, 3], 'T': [2, 0]})
        self.assertEqual(sync(done=[0])['aided'], {'P': [1, 3], 'T': [2, 0]})
        for junk in ([], 'x', {'P': 'x'}, {'P': [9]}, {'P': [9, 9, 9, 9]}, {'P': [-1, 9]}, {'P': [True, 9]}):
            self.assertEqual(sync(aided=junk)['aided'], {'P': [1, 3], 'T': [2, 0]})
        # Owl visits too
        self.assertEqual(sync(visits={'P': [3]})['visits'], {'P': [3]})
        self.assertEqual(sync(visits={'P': [2], 'T': [1]})['visits'], {'P': [3], 'T': [1]})
        self.assertEqual(sync(done=[0])['visits'], {'P': [3], 'T': [1]})
        for junk in ([], 'x', {'P': 9}, {'P': [9, 9]}, {'P': [-1]}):
            self.assertEqual(sync(visits=junk)['visits'], {'P': [3], 'T': [1]})
        for junk in ([], {'last': TODAY + 9, 'n': 1}, {'last': 'x', 'n': 2}, {'last': 3, 'n': 99}):
            self.assertEqual(sync(streak=junk)['streak'], out['streak'])

    def test_missed_dailies(self):
        self.join()
        sync = lambda code=A, results=(), **save: self.post('sync', {'results': list(results), 'save': save}, code)
        day = lambda n: self.result(kind='day', puzzle=str(n), day=n, miss=1)
        self.assertNotIn('days', sync(done=[])[1]['save'])
        # An older game doesn't send the list: the results fill it in, but not the old ones
        self.assertEqual(sync(results=[day(TODAY - 2), day(TODAY - 60)], done=[1])[1]['save']['days'], [TODAY - 2])
        # Two devices add up
        self.assertEqual(sync(days=[TODAY - 9])[1]['save']['days'], [TODAY - 9, TODAY - 2])
        self.assertEqual(sync(days=[TODAY - 5, TODAY - 9])[1]['save']['days'], [TODAY - 9, TODAY - 5, TODAY - 2])
        self.assertEqual(sync(done=[1])[1]['save']['days'], [TODAY - 9, TODAY - 5, TODAY - 2])
        for junk in ('x', None, 7, {}, [None, 'x', 1.5, True, [], TODAY - 50, TODAY + 5, 10 ** 30]):
            status, got = sync(days=junk)
            self.assertEqual((status, got['save']['days']), (200, [TODAY - 9, TODAY - 5, TODAY - 2]))
        self.join('Ann', B)
        self.assertNotIn('days', sync(B, done=[])[1]['save'])

    def test_stats(self):
        self.join()
        day = lambda n, **k: self.result(kind='day', puzzle=str(n), day=n, **k)
        old = [day(TODAY - n, miss=n % 2) for n in (9, 8, 7, 3, 2)] + [self.result(puzzle='4'), self.result(puzzle='5', miss=1)]
        out = self.post('sync', {'results': old, 'save': {'done': [4, 5]}}, A)[1]['save']  # a game from before the stats
        self.assertEqual(sorted(out['clean']), sorted([str(TODAY - 8), str(TODAY - 2), '4']))
        self.assertEqual(out['best'], 3)
        # Two devices add up, and nothing gets lost or counted twice
        out = self.post('sync', {'save': {'clean': ['4', '7'], 'best': 5}}, A)[1]['save']
        self.assertEqual(sorted(out['clean']), sorted([str(TODAY - 8), str(TODAY - 2), '4', '7']))
        self.assertEqual(out['best'], 5)
        self.assertEqual(self.post('sync', {'save': {'clean': [], 'best': 1}}, A)[1]['save']['best'], 5)
        for junk in ('x', -1, None, True, [], 10 ** 9):
            status, got = self.post('sync', {'save': {'best': junk, 'clean': junk}}, A)
            self.assertEqual((status, got['save']['best']), (200, 5))
            self.assertIn('4', got['save']['clean'])
        # Someone else's results stay out of it
        self.join('Ann', B)
        self.assertNotIn('clean', self.post('sync', {'save': {'done': []}}, B)[1]['save'])

    def test_full_save_fits(self):
        """2,000 levels with 10 years of dailies and holiday puzzles, then every level with 1 year. All of them perfect."""
        self.join()
        days = [str(TODAY - n) for n in range(3650)]
        hols = [f'halloween20{y}-{k}' for y in range(26, 36) for k in range(5)]
        save = {'done': list(range(2000)), 'clean': [str(n) for n in range(2000)] + days + hols * 6, 'gold': list(range(80)),
                'feathers': [f'mtg{n:05d}.hr' for n in range(1500)]}
        self.assertEqual(self.post('sync', {'save': save}, A)[0], 200)
        self.join('Ann', B)  # the server adds saves together, so this one needs its own player
        save.update(done=list(range(scores.LEVELS)), clean=[str(n) for n in range(scores.LEVELS)] + days[:365] + hols[:5] * 6, gold=list(range(scores.GOLDS)))
        raw = json.dumps({'save': save}, separators=(',', ':'))  # no spaces, as the game sends it
        self.assertEqual(self.post('sync', None, B, raw=raw)[0], 200)

    def test_streaks(self):
        run = lambda last, n: {'last': last, 'n': n}
        join = lambda a, b: scores.joined_streak(run(*a), run(*b), 100)
        self.assertEqual(join((90, 5), (99, 2)), run(99, 2))  # a gap
        self.assertEqual(join((95, 5), (99, 2)), run(99, 2))  # two missed days
        self.assertEqual(join((97, 5), (99, 2)), run(99, 7))  # they touch
        self.assertEqual(join((98, 5), (99, 3)), run(99, 6))  # they overlap
        self.assertEqual(join((99, 3), (99, 6)), run(99, 6))
        self.assertEqual(join((0, 0), (99, 2)), run(99, 2))

    def test_streak_saver(self):
        run = lambda last, n, *skips: {'last': last, 'n': n, **({'skips': list(skips)} if skips else {})}
        join = lambda a, b: scores.joined_streak(a, b, 100)
        for a, b, want in (
                (run(96, 5), run(99, 2), run(99, 7, 97)),  # one missed day
                (run(96, 5, 93), run(99, 2), run(99, 2)),  # the saver was used 4 days before
                (run(96, 9, 90), run(99, 2), run(99, 11, 90, 97)),  # it was used 7 days before
                (run(91, 5), run(99, 6, 98), run(99, 6, 98)),  # the later run used it, the gap is too soon
                (run(96, 5), run(98, 6, 97), run(98, 6, 97)),  # the same run, one day later
                (run(98, 6, 97), run(98, 6, 97), run(98, 6, 97)),
                (run(98, 6, 97), run(99, 7), run(99, 8)),  # an older game leaves out the missed day
                (run(98, 6, 97), run(97, 1), run(98, 7)),  # the other device played the missed day
                (run(98, 6, 97), None, run(98, 6, 97))):
            self.assertEqual(join(a, b), want)
            self.assertEqual(join(b, a), want)
        for junk in ('x', [98], [0], [97, 96], [97, 97], [50], [True], ['a'], {}):
            self.assertEqual(join({'last': 98, 'n': 6, 'skips': junk}, None), run(98, 6))

    def put(self, name, *results):
        """Stores results directly, so that any day can be tested."""
        with scores.closing(scores.connect()) as db:
            who, family = db.execute('SELECT id, family FROM player WHERE name=?', (name,)).fetchone()
            for kind, puzzle, score, ms in results:
                db.execute('INSERT INTO result VALUES(?,?,?,?,0,?,?,0,?)', (who, kind, str(puzzle), score, ms, TODAY, family))

    def board(self, code=A, day=TODAY):
        status, out = self.post('board', {'day': day}, code)
        self.assertEqual(status, 200)
        return {k: [(r['rank'], r['name'], r['score'], r['n']) for r in out[k]] for k in ('today', 'week', 'all')}

    def test_board(self):
        for name, code in (('Dave', A), ('Zoë', B), ('Ann', C), ('Lurker', '3' * 12)):
            self.join(name, code)
        self.assertEqual(self.board(), {'today': [], 'week': [], 'all': []})
        self.put('Dave', ('day', TODAY, 3000, 9000), ('level', 1, 100, 1), ('hol', 'winter2026-1', 50, 1))
        self.put('Zoë', ('day', TODAY, 3000, 8000))
        self.put('Ann', ('day', TODAY, 3000, 8000), ('level', 1, 5, 1))
        out = self.board()
        self.assertEqual(out['today'], [(1, 'Ann', 3000, 1), (1, 'Zoë', 3000, 1), (3, 'Dave', 3000, 1)])
        self.assertEqual(out['week'], out['today'])
        self.assertEqual(out['all'], [(1, 'Dave', 3150, 3), (2, 'Ann', 3005, 2), (3, 'Zoë', 3000, 1)])
        raw = self.post('board', {'day': TODAY}, A)[1]
        self.assertEqual([r['name'] for r in raw['today'] if r['me']], ['Dave'])
        self.assertEqual(set(raw['today'][0]), {'rank', 'name', 'score', 'n', 'gold', 'badges', 'me'})  # no times, ids or codes

    def test_golden_corn(self):
        self.join()
        self.join('Ann', B)
        self.put('Dave', ('level', 1, 100, 1))
        self.put('Ann', ('level', 1, 50, 1))
        count = lambda: [r['gold'] for r in self.post('board', {'day': TODAY}, A)[1]['all']]
        self.assertEqual(count(), [0, 0])
        self.post('sync', {'save': {'lv': 3, 'done': [0], 'gold': [0, 2]}}, A)
        out = self.post('sync', {'save': {'lv': 3, 'done': [0], 'gold': [1, 2]}}, A)[1]['save']
        self.assertEqual(sorted(out['gold']), [0, 1, 2])
        self.post('sync', {'save': {'lv': 3, 'done': [0]}}, A)  # a game from before Golden Corn takes nothing away
        self.assertEqual(count(), [3, 0])
        # It's never a score
        self.assertEqual(self.post('board', {'day': TODAY}, A)[1]['all'][0]['score'], 100)
        for junk, n in (('x', 0), (7, 0), ({'a': 1}, 0), ([1, 1, 1.5, -1, scores.GOLDS, 9999, True, None, 'x', [], {}, scores.GOLDS - 1], 2)):
            with scores.closing(scores.connect()) as db:
                db.execute('UPDATE player SET save=? WHERE name=?', (scores.json.dumps({'gold': junk}), 'Ann'))
            self.assertEqual(count(), [3, n])

    def test_badges(self):
        self.join()
        self.put('Dave', ('level', 1, 100, 1))
        count = lambda: self.post('board', {'day': TODAY}, A)[1]['all'][0]['badges']
        self.assertEqual(count(), 0)
        self.post('sync', {'save': {'done': list(range(49))}}, A)
        self.assertEqual(count(), 0)
        self.post('sync', {'save': {'done': [49]}}, A)  # joined with the 49 from before
        self.assertEqual(count(), 1)
        ids = [f'x{i}' for i in range(100)]
        full = {'done': list(range(2000)), 'best': 30, 'gold': list(range(10)), 'clean': ids, 'feathers': ids[:10], 'fits': ids[:12]}
        nearly = {'done': list(range(99)), 'best': 6, 'gold': list(range(9)), 'clean': ids[:99], 'feathers': ids[:9], 'fits': ids[:11]}
        for save, n in ((full, 46), (nearly, 1), ({'streak': {'n': 7}}, 1), ({'streak': {'n': 'x'}, 'best': True}, 0), ([], 0), (7, 0), (None, 0),
                        ({'done': [0] * 60 + [[], {}, None, 'x', 1.5, -1, 2000], 'clean': 5, 'feathers': {'a': 1}, 'fits': [[]], 'streak': []}, 0)):
            with scores.closing(scores.connect()) as db:
                db.execute('UPDATE player SET save=?', (scores.json.dumps(save),))
            self.assertEqual(count(), n)

    def test_feathers(self):
        self.join()
        self.post('sync', {'save': {'done': [], 'feathers': ['a1', 'b2']}}, A)
        out = self.post('sync', {'save': {'done': [], 'feathers': ['b2', 'c3']}}, A)[1]['save']
        self.assertEqual(sorted(out['feathers']), ['a1', 'b2', 'c3'])
        out = self.post('sync', {'save': {'done': []}}, A)[1]['save']  # a game from before feathers takes nothing away
        self.assertEqual(sorted(out['feathers']), ['a1', 'b2', 'c3'])

    def test_board_week(self):
        self.join()
        monday = 20444  # 2025-12-22
        self.assertEqual((scores.EPOCH + scores.timedelta(days=monday)).weekday(), 0)
        self.put('Dave', *(('day', monday + i, 10 ** (i + 1), 1) for i in range(-1, 8)))
        clock = scores.time.time
        try:
            for i in range(7):
                scores.time.time = lambda: (monday + i) * 86400
                out = self.board(day=monday + i)
                self.assertEqual(out['week'], [(1, 'Dave', 11111110, 7)])
                self.assertEqual(out['today'], [(1, 'Dave', 10 ** (i + 1), 1)])
        finally:
            scores.time.time = clock

    def at(self, day):
        """Sets the server's clock until the test ends."""
        clock = scores.time.time
        self.addCleanup(setattr, scores.time, 'time', clock)
        scores.time.time = lambda: day * 86400

    def prizes(self, code, **data):
        return [(p['week'], p['rank'], p['helps']) for p in self.post('sync', data, code)[1]['prizes']]

    def week_done(self, day):
        with scores.closing(scores.connect()) as db:
            db.execute("UPDATE setting SET value=? WHERE name='week'", (str(day),))

    def test_last_over(self):
        monday = 20444
        self.assertEqual([scores.last_over(monday + i) - monday for i in (0, 1, 6, 7, 8, 14, 15)],
                         [-14, -7, -7, -7, 0, 0, 7])

    def test_week_prizes(self):
        monday, codes = 20444, {n: str(i) * 12 for i, n in enumerate(('Ann', 'Bob', 'Cat', 'Dan'), 1)}
        for name, code in codes.items():
            self.join(name, code)
        self.week_done(monday - 7)
        self.put('Ann', ('day', monday, 100, 9), ('day', monday + 6, 100, 9), ('day', monday + 7, 1, 1))
        self.put('Bob', ('day', monday + 3, 150, 5))
        self.put('Cat', ('day', monday + 3, 150, 6), ('level', 1, 9999, 1))
        self.put('Dan', ('day', monday + 2, 10, 5), ('day', monday - 1, 9999, 5), ('day', monday + 7, 9999, 1))
        self.at(monday + 7)  # Monday: too early
        self.assertEqual(self.prizes(codes['Ann']), [])
        raw = self.post('board', {'day': monday + 7}, codes['Ann'])[1]
        self.assertEqual((raw['last'], raw['soon']), ([], True))
        self.at(monday + 8)
        for _ in range(2):  # the same answer every time
            self.assertEqual([self.prizes(c) for c in codes.values()],
                             [[(monday, 1, 3)], [(monday, 2, 2)], [(monday, 3, 1)], []])
        raw = self.post('board', {'day': monday + 8}, codes['Bob'])[1]
        self.assertEqual(raw['last'], [{'rank': 1, 'name': 'Ann', 'me': False}, {'rank': 2, 'name': 'Bob', 'me': True},
                                       {'rank': 3, 'name': 'Cat', 'me': False}])
        self.assertFalse(raw['soon'])
        # A late score counts for all time, but the winners stay.
        late = {'kind': 'day', 'puzzle': str(monday + 4), 'score': 9999, 'miss': 0, 'ms': 1, 'day': monday + 4}
        self.assertEqual(self.prizes(codes['Dan'], results=[late]), [])
        self.assertEqual(self.prizes(codes['Ann']), [(monday, 1, 3)])

    def test_week_prizes_gaps_ties_and_one_player(self):
        monday = 20444
        self.join('Ann', A), self.join('Bob', B)
        self.week_done(monday - 7)
        self.put('Ann', ('day', monday, 100, 9), ('day', monday + 7, 50, 9), ('day', monday + 21, 5, 5))
        self.put('Bob', ('day', monday + 9, 90, 9), ('day', monday + 22, 5, 5))
        self.at(monday + 60)  # nobody called for weeks
        self.assertEqual(self.prizes(A), [(monday + 7, 2, 2), (monday + 21, 1, 3)])
        self.assertEqual(self.prizes(B), [(monday + 7, 1, 3), (monday + 21, 1, 3)])

    def test_week_closes_once_when_many_call(self):
        monday = 20444
        self.join('Ann', A), self.join('Bob', B)
        self.week_done(monday - 7)
        self.put('Ann', ('day', monday, 100, 9))
        self.put('Bob', ('day', monday, 90, 9))
        self.at(monday + 8)
        out = []
        threads = [threading.Thread(target=lambda: out.append(self.prizes(A))) for _ in range(20)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(out, [[(monday, 1, 3)]] * 20)

    def test_claimed_weeks_stay_claimed(self):
        self.join()
        self.post('sync', {'save': {'lv': 3, 'done': [0], 'wins': [7]}}, A)
        self.post('sync', {'save': {'lv': 3, 'done': [0]}}, A)  # an older version of the game
        self.assertEqual(self.post('restore', {}, A)[1]['save']['wins'], [7])
        self.post('sync', {'save': {'lv': 3, 'done': [0], 'wins': [14]}}, A)
        self.assertEqual(self.post('restore', {}, A)[1]['save']['wins'], [14, 7])

    def test_board_refuses(self):
        self.join()
        for bad in (TODAY - 2, TODAY + 2, str(TODAY), None, True, 1.5):
            self.assertEqual(self.post('board', {'day': bad}, A)[0], 400, bad)
        self.assertEqual(self.post('board', {'day': TODAY}, B)[0], 401)

    def test_look_alike_letters(self):
        self.join(code=C)
        self.assertEqual(self.post('restore', {}, 'oOoO-lIi1-2222')[0], 200)

    def test_bad_requests(self):
        self.join()
        for raw in ('', '[]', '{', '[' * 60000, 'null', '\xff'):
            self.assertEqual(self.post('sync', None, A, raw=raw)[0], 400, raw[:9])
        self.assertEqual(self.post('sync', {'save': {'x': 'y' * 100000}}, A)[0], 413)
        self.assertEqual(self.post('sync', {'results': [0] * 101}, A)[0], 400)
        self.assertEqual(self.post('sync', {'save': []}, A)[0], 400)
        self.assertEqual(self.post('sync', {}, A, **{'Content-Type': 'text/plain'})[0], 400)
        self.assertEqual(self.post('nope', {}, A)[0], 404)

    def test_many_at_once(self):
        self.join()
        out = []
        work = lambda i: out.append(self.post('sync', {'results': [self.result(puzzle=str(i))], 'save': {'done': [i]}}, A)[0])
        threads = [threading.Thread(target=work, args=(i,)) for i in range(30)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(out, [200] * 30)
        self.assertEqual(len(self.rows()), 30)
        self.assertEqual(sorted(self.post('restore', {}, A)[1]['save']['done']), list(range(30)))

    def test_backup(self):
        self.join()
        for d in range(1, 21):
            scores.backup(f'2026-01-{d:02d}')
        files = sorted(scores.BACKUPS.glob('*'))
        self.assertEqual([f.name for f in files], [f'scores-2026-01-{d:02d}.db' for d in range(7, 21)])
        with scores.closing(sqlite3.connect(files[-1])) as db:
            self.assertEqual(db.execute('SELECT name FROM player').fetchall(), [('Dave',)])
        for f in files:
            f.unlink()

    # Families

    def family(self, name='The Crows', code='tree-nest-456', closed=0):
        with scores.closing(scores.connect()) as db:
            me = scores.add_family(db, name, code)
            db.execute('UPDATE family SET closed=? WHERE id=?', (closed, me))
        return {'id': me, 'name': name}

    def test_leave_and_come_back(self):
        crows = self.family()
        self.join(), self.join('Sam', B)
        self.put('Dave', ('day', TODAY, 3000, 9), ('level', 1, 100, 1))
        self.put('Sam', ('day', TODAY, 2000, 9))
        for _ in range(2):  # sent twice
            self.assertEqual(self.post('leave', {}, A), (200, {'name': 'Dave', 'family': None, 'families': []}))
        self.assertEqual(self.board(B)['all'], [(1, 'Sam', 2000, 1)])
        self.assertEqual(self.post('board', {'day': TODAY}, A)[0], 409)
        self.assertEqual(self.post('restore', {}, A)[1]['family'], None)
        status, out = self.post('sync', {'save': {'lv': 5}, 'results': [self.result(puzzle='9')]}, A)
        self.assertEqual((status, out['family'], len(self.rows())), (200, None, 3))  # the save is kept, the result isn't
        self.assertEqual(self.post('restore', {}, A)[1]['save']['lv'], 5)
        # The new family starts at zero
        self.assertEqual(self.join(family='Tree-Nest-456')[1], {'name': 'Dave', 'family': crows, 'families': [{**crows, 'me': 'Dave', 'rank': None, 'score': 0}]})
        self.assertEqual(self.board()['all'], [])
        self.post('sync', {'results': [self.result(puzzle='1', score=7)]}, A)
        self.assertEqual(self.board()['all'], [(1, 'Dave', 7, 1)])
        # Back home: the old scores are there again, and the new ones wait in the other family
        self.post('leave', {}, A)
        self.assertEqual(self.join()[1]['family'], self.home)
        self.assertEqual(self.board()['all'], [(1, 'Dave', 3100, 2), (2, 'Sam', 2000, 1)])
        self.assertEqual(self.post('leave', {}, C)[0], 401)

    def test_result_belongs_to_the_family_it_was_made_in(self):
        crows, other = self.family(), self.family('Others', 'other-code-1')
        self.join()
        self.post('leave', {}, A)
        self.join(family='tree-nest-456')
        send = lambda *r: self.assertEqual(self.post('sync', {'results': list(r)}, A)[0], 200)
        day = self.result(kind='day', puzzle=str(TODAY))
        send({**day, 'fam': self.home['id']}, self.result(fam=self.home['id']), self.result(puzzle='5', fam=crows['id']),
             *(self.result(puzzle='6', fam=bad) for bad in (other['id'], 0, 'x', True, [], 10 ** 30)))
        what = 'kind, puzzle, family'
        home = [('day', str(TODAY), self.home['id']), ('level', '4', self.home['id'])]
        self.assertEqual(self.rows(what), [*home, ('level', '5', crows['id'])])
        send(day)  # a daily counts in one family only
        self.assertEqual(len(self.rows()), 3)
        send(self.result())  # a level can count in both
        self.assertEqual(len(self.rows()), 4)

    def test_two_families_at_once(self):
        crows, others = self.family(), self.family('Others', 'other-code-1')
        self.join(), self.join('Sam', B)
        self.put('Dave', ('level', 1, 100, 1))
        self.put('Sam', ('level', 1, 200, 1))
        self.assertEqual(self.join(family='tree-nest-456')[1]['family'], crows)  # without leaving
        self.post('sync', {'results': [self.result(puzzle='1', score=7)]}, A)
        name = crows['name']
        self.assertEqual(self.families(), (name, sorted([(name, 1, 7), ('Our family', 2, 100)])))
        # Both score lists count the player, wherever the player plays now
        self.assertEqual([r[1] for r in self.board(B)['all']], ['Sam', 'Dave'])
        self.assertEqual(self.board()['all'], [(1, 'Dave', 7, 1)])
        # Switching needs no family code
        status, out = self.post('switch', {'family': self.home['id']}, A)
        self.assertEqual((status, out['family'], len(out['families'])), (200, self.home, 2))
        self.assertEqual(len(self.board()['all']), 2)
        for bad in (others['id'], 0, None, 'x', True, 10 ** 30):
            self.assertEqual(self.post('switch', {'family': bad}, A)[0], 409)
        self.assertEqual(self.post('switch', {'family': crows['id']}, B)[0], 409)
        self.assertEqual(self.post('switch', {'family': crows['id']}, C)[0], 401)
        # Leaving one goes on with the other, and the way back needs the code
        self.assertEqual(self.post('leave', {'family': self.home['id']}, A)[1]['family'], crows)
        self.assertEqual(self.families(), (name, [(name, 1, 7)]))
        self.assertEqual(self.post('switch', {'family': self.home['id']}, A)[0], 409)
        self.assertEqual([r[1] for r in self.board(B)['all']], ['Sam'])
        self.join()
        self.assertEqual(self.families()[0], 'Our family')
        self.assertEqual(len(self.families()[1]), 2)

    def test_manager_adds_a_player_to_a_second_family(self):
        crows, do = self.family(), self.manager()
        self.join(), self.join('Sam', B)
        self.put('Dave', ('level', 1, 100, 1))
        with scores.closing(scores.connect()) as db:
            dave, sam = (r[0] for r in db.execute('SELECT id FROM player ORDER BY name_key'))
        names = lambda out: {f['name']: [p['name'] for p in f['players']] for f in out['families']}
        for _ in range(2):  # sent twice
            status, out = do(do='put', family=crows['id'], player=dave)
            self.assertEqual((status, names(out)), (200, {crows['name']: ['Dave'], 'Our family': ['Dave', 'Sam']}))
        self.assertEqual(self.families()[0], 'Our family')  # the game goes on where it was
        self.assertEqual(self.post('switch', {'family': crows['id']}, A)[0], 200)
        # Out of the one played now: the other one goes on, and only the manager or the code leads back
        self.assertEqual(names(do(do='remove', family=crows['id'], player=dave)[1])[crows['name']], [])
        self.assertEqual(self.families(), ('Our family', [('Our family', 1, 100)]))
        self.assertEqual(self.post('switch', {'family': crows['id']}, A)[0], 409)
        # A player without a family can be added too
        do(do='remove', family=self.home['id'], player=sam)
        self.assertEqual(self.families(B), (None, []))
        self.assertEqual(do(do='put', family=crows['id'], player=sam)[1]['others'], [])
        self.assertEqual(self.families(B)[0], crows['name'])
        for bad in ({'family': 99999, 'player': sam}, {'family': crows['id'], 'player': 99999}):
            self.assertEqual(do(do='put', **bad)[0], 404)
        do(do='close', family=crows['id'])
        self.assertEqual(do(do='put', family=crows['id'], player=dave)[0], 409)
        self.assertEqual(self.families(B), (None, []))
        do(do='open', family=crows['id'])
        self.assertEqual(self.families(B)[0], crows['name'])
        self.addCleanup(setattr, scores, 'MAX_PLAYERS', scores.MAX_PLAYERS)
        scores.MAX_PLAYERS = 1
        self.assertEqual(do(do='put', family=crows['id'], player=dave)[0], 403)

    def test_another_name_in_each_family(self):
        crows = self.family()
        self.join('David'), self.join('Sam', B)
        called = lambda out: (out['name'], {f['name']: f['me'] for f in out['families']})
        home, name = 'Our family', crows['name']
        self.join('Mom', C, 'tree-nest-456')
        self.assertEqual(self.join('mom', family='tree-nest-456')[0], 409)  # taken there
        self.assertEqual(self.families()[1], [(home, None, 0)])  # and so not in
        self.assertEqual(called(self.join('Dad', family='tree-nest-456')[1]), ('Dad', {name: 'Dad', home: 'David'}))
        self.post('sync', {'results': [self.result(puzzle='1', score=7)]}, A)
        self.assertEqual(self.board()['all'], [(1, 'Dad', 7, 1)])
        self.assertEqual(self.post('sync', {}, A)[1]['name'], 'Dad')
        # Each name goes with its family
        self.assertEqual(self.post('switch', {'family': self.home['id']}, A)[1]['name'], 'David')
        self.assertEqual(self.board()['all'], [])
        self.assertEqual([r[1] for r in self.board(C)['all']], ['Dad'])
        # A new name counts only in the family played now
        self.assertEqual(self.post('rename', {'name': 'Sam'}, A)[0], 409)
        self.assertEqual(self.post('rename', {'name': 'Dave'}, A), (200, {'name': 'Dave'}))
        self.assertEqual(called(self.post('restore', {}, A)[1]), ('Dave', {name: 'Dad', home: 'Dave'}))
        self.assertEqual(self.post('rename', {'name': 'Dad'}, B)[0], 200)  # no one is Dad in this family
        # The name stays after leaving, and a new one can be picked on the way back
        self.assertEqual(called(self.post('leave', {'family': self.home['id']}, A)[1]), ('Dad', {name: 'Dad'}))
        self.assertEqual(self.join('Dad')[0], 409)
        self.assertEqual(called(self.join('Grandpa')[1]), ('Grandpa', {name: 'Dad', home: 'Grandpa'}))

    def test_manager_picks_the_name_in_a_family(self):
        crows, do = self.family(), self.manager()
        self.join('David'), self.join('Mom', B, 'tree-nest-456')
        me = do(do='list')[1]['families']
        me = next(p['id'] for f in me for p in f['players'] if p['name'] == 'David')
        put = lambda name: do(do='put', family=crows['id'], player=me, name=name)
        self.assertEqual((put('MOM')[0], put('<b>')[0]), (409, 400))
        self.assertEqual(self.families()[1], [('Our family', None, 0)])
        out = put('Dad')[1]
        self.assertEqual([[(p['name'], p['own']) for p in f['players']] for f in out['families']],
                         [[('Dad', 'David'), ('Mom', 'Mom')] if f['name'] == crows['name'] else [('David', 'David')] for f in out['families']])
        self.assertEqual(self.post('sync', {}, A)[1]['name'], 'David')
        self.assertEqual(self.post('switch', {'family': crows['id']}, A)[1]['name'], 'Dad')

    def test_prizes_from_two_families_in_one_week(self):
        monday = 20444
        crows = self.family()
        self.join('Ann', A), self.join('Bob', B), self.join('Cat', C, 'tree-nest-456')
        self.week_done(monday - 7)
        self.put('Ann', ('day', monday, 50, 9))
        self.put('Bob', ('day', monday, 100, 9))
        self.put('Cat', ('day', monday, 10, 9))
        self.join('Ann', A, 'tree-nest-456')
        self.put('Ann', ('day', monday + 1, 100, 9))
        self.at(monday + 8)
        self.assertEqual([self.prizes(c) for c in (A, B, C)], [[(monday, 1, 3)], [(monday, 1, 3)], [(monday, 2, 2)]])
        last = lambda c: [r['name'] for r in self.post('board', {'day': monday + 8}, c)[1]['last']]
        self.assertEqual((last(B), last(C)), (['Bob', 'Ann'], ['Ann', 'Cat']))

    def test_wrong_and_closed_codes_look_the_same(self):
        self.family(closed=1)
        self.assertEqual(self.join(family='tree-nest-456'), self.join(family='nope'))
        self.assertEqual(self.join(family='')[0], 403)

    def test_prizes_for_each_family(self):
        monday = 20444
        self.family()
        self.join('Ann', A), self.join('Bob', B)
        self.join('Cat', C, 'tree-nest-456'), self.join('Dan', '3' * 12, 'tree-nest-456')
        self.week_done(monday - 7)
        for i, name in enumerate(('Ann', 'Bob', 'Cat', 'Dan')):
            self.put(name, ('day', monday, 100 + i, 9))
        self.at(monday + 8)
        self.assertEqual([self.prizes(c) for c in (A, B, C, '3' * 12)],
                         [[(monday, 2, 2)], [(monday, 1, 3)], [(monday, 2, 2)], [(monday, 1, 3)]])
        last = lambda c: [r['name'] for r in self.post('board', {'day': monday + 8}, c)[1]['last']]
        self.assertEqual((last(A), last(C)), (['Bob', 'Ann'], ['Dan', 'Cat']))
        self.post('leave', {}, B)
        self.assertEqual(last(A), ['Ann'])
        self.assertEqual(self.prizes(B), [(monday, 1, 3)])  # still arrives

    # The manage page

    def password(self, text='correct horse'):
        with scores.closing(scores.connect()) as db:
            db.execute("INSERT OR REPLACE INTO setting VALUES('manage', ?)", (scores.password_hash(text, 'ab' * 16),))

    def login(self, text='correct horse', **k):
        return self.post('manage/login', {'password': text}, **k)

    def manager(self):
        self.password()
        token = self.login()[1]['token']
        return lambda do, **data: self.post('manage', {'do': do, **data}, token)

    def test_login(self):
        self.assertEqual(self.login()[0], 503)
        self.password()
        for bad in ('', 'Correct horse', 'correct horse '):
            self.assertEqual(self.login(bad)[0], 403)
        self.assertEqual(self.login(None)[0], 400)
        status, out = self.login()
        self.assertEqual(status, 200)
        self.assertEqual(self.post('manage', {'do': 'list'}, out['token'])[0], 200)
        for bad in ('', 'x', A):
            self.assertEqual(self.post('manage', {'do': 'list'}, bad)[0], 401)
        self.password('another one')  # a new password ends every login
        self.assertEqual(self.post('manage', {'do': 'list'}, out['token'])[0], 401)

    def test_login_ends(self):
        do = self.manager()
        clock = scores.time.monotonic
        self.addCleanup(setattr, scores.time, 'monotonic', clock)
        scores.time.monotonic = lambda: clock() + 3000
        self.assertEqual(do('list')[0], 200)
        scores.time.monotonic = lambda: clock() + 6000  # an hour after the last use, not after the login
        self.assertEqual(do('list')[0], 200)
        scores.time.monotonic = lambda: clock() + 9700
        self.assertEqual(do('list')[0], 401)

    def cookie(self, path, data, cookie='', code=''):
        """Like post(), and also gives the cookie of the answer."""
        link = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        link.request('POST', '/api/' + path, json.dumps(data), {
            'Content-Type': 'application/json', 'X-Real-IP': '1.1.1.1', 'Cookie': cookie, 'Authorization': 'Bearer ' + code})
        r = link.getresponse()
        out = r.status, json.loads(r.read()), r.getheader('Set-Cookie')
        link.close()
        return out

    def test_keep_logged_in(self):
        self.password()
        self.assertIsNone(self.cookie('manage/login', {'password': 'correct horse'})[2])
        self.assertEqual(self.cookie('manage/login', {'password': 'no', 'keep': True})[::2], (403, None))
        status, out, sent = self.cookie('manage/login', {'password': 'correct horse', 'keep': True})
        self.assertEqual((status, out), (200, {}))  # no token for scripts
        for part in ('Path=/api/manage', 'Max-Age=10368000', 'Secure', 'HttpOnly', 'SameSite=Strict'):
            self.assertIn(part, sent.split('; '))
        mine = 'other=1; ' + sent.split(';')[0]
        listed = lambda c=mine: self.cookie('manage', {'do': 'list'}, c)
        self.assertEqual((listed()[0], listed()[2]), (200, sent))
        for bad in ('', 'crow-manage=', 'crow-manage=' + 'x' * 43, mine + 'x'):
            self.assertEqual(listed(bad)[::2], (401, None))
        with scores.closing(scores.connect()) as db:
            self.assertNotIn(sent.split(';')[0].split('=')[1], str([tuple(r) for r in db.execute('SELECT * FROM login')]))
        scores.sessions.clear()  # a restart
        self.assertEqual(listed()[0], 200)
        clock = scores.time.time
        self.addCleanup(setattr, scores.time, 'time', clock)
        for days, status in ((119, 200), (238, 200), (359, 401)):  # 120 days after the last use
            scores.time.time = lambda: clock() + days * 86400
            self.assertEqual(listed()[0], status, days)
        scores.time.time = clock

    def test_keep_logged_in_ends(self):
        self.password()
        new = lambda: self.cookie('manage/login', {'password': 'correct horse', 'keep': True})[2].split(';')[0]
        listed = lambda c: self.cookie('manage', {'do': 'list'}, c)[0]
        one, two = new(), new()
        status, _, sent = self.cookie('manage/logout', {}, one)
        self.assertEqual(status, 200)
        self.assertIn('Max-Age=0', sent)
        self.assertEqual((listed(one), listed(two)), (401, 200))  # other devices stay
        self.password('another one')
        self.assertEqual(listed(two), 401)
        with scores.closing(scores.connect()) as db:
            db.execute("DELETE FROM setting WHERE name='manage'")
        self.assertEqual(listed(two), 401)
        self.password()
        token = self.login()[1]['token']
        self.assertEqual(self.cookie('manage/logout', {}, code=token)[0], 200)
        self.assertEqual(self.post('manage', {'do': 'list'}, token)[0], 401)
        self.assertEqual(self.post('manage/logout', {})[0], 200)

    def test_login_limit(self):
        self.password()
        out = []
        threads = [threading.Thread(target=lambda: out.append(self.login('no')[0])) for _ in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(out), [403] * 5 + [429] * 7)
        self.assertEqual(self.login()[0], 429)  # the right password has to wait too
        self.assertEqual(self.login(ip='2.2.2.2')[0], 200)
        for i in range(30):
            self.login('no', ip=f'3.3.3.{i}')
        self.assertEqual(self.login(ip='4.4.4.4')[0], 429)
        self.assertEqual(self.join()[0], 200)  # joining still works

    def test_manage_families(self):
        do = self.manager()
        names = lambda out: [(f['name'], f['code'], f['closed']) for f in out[1]['families']]
        self.assertEqual(names(do('list')), [('Our family', 'Barn-fox-123', False)])
        self.assertEqual(names(do('add', name='The Crows', code='Tree nest 456'))[1], ('The Crows', 'Tree nest 456', False))
        self.assertEqual(do('add', name='the crows')[0], 409)
        self.assertEqual(do('add', name='Others', code='TREE-NEST-456')[0], 409)
        for bad in ('short', 'x' * 31, 'nést-tree-99', '<b>12345678', '--------'):
            self.assertEqual(do('add', name='Others', code=bad)[0], 400, bad)
        for bad in ('', 'x' * 21, '<b>', None):
            self.assertEqual(do('add', name=bad)[0], 400, bad)
        code = names(do('add', name='Others'))[1][1]
        self.assertGreaterEqual(len(scores.plain(code)), 8)
        me = self.home['id']
        self.assertEqual(do('rename', family=me, name='Others')[0], 409)
        self.assertIn(('OUR FAMILY', 'Barn-fox-123', False), names(do('rename', family=me, name='OUR FAMILY')))
        self.assertEqual(do('code', family=me, code='tree nest 456')[0], 409)
        self.join()
        self.assertEqual(do('code', family=me, code='new-code-789')[0], 200)
        self.assertEqual(self.join('Sam', B)[0], 403)
        self.assertEqual(self.join('Sam', B, 'new code 789')[0], 200)
        self.assertEqual(self.post('sync', {}, A)[1]['family'], {'id': me, 'name': 'OUR FAMILY'})  # still in
        for bad in (99999, None, 'x', True, 10 ** 30):
            self.assertEqual(do('rename', family=bad, name='Zed')[0], 404, bad)
        self.assertEqual(do('nope')[0], 400)

    def test_manage_close_and_open(self):
        do = self.manager()
        self.join()
        self.put('Dave', ('level', 1, 100, 1))
        crows = self.family()
        out = do('close', family=crows['id'])[1]  # nobody was in it
        self.assertEqual(len(out['families']), 1)
        out = do('close', family=self.home['id'])[1]
        self.assertEqual((out['families'][0]['closed'], [p['name'] for p in out['others']]), (True, ['Dave']))
        self.assertEqual(self.post('sync', {}, A)[1]['family'], None)
        self.assertEqual(self.join()[0], 403)
        do('open', family=self.home['id'])
        self.assertEqual(self.join()[0], 200)
        self.assertEqual(self.board()['all'], [(1, 'Dave', 100, 1)])

    def test_manage_players(self):
        do = self.manager()
        self.join(), self.join('Sam', B)
        self.put('Dave', ('level', 1, 100, 1), ('level', 2, 50, 1))
        family = do('list')[1]['families'][0]
        self.assertEqual([(p['name'], p['score'], p['n']) for p in family['players']], [('Dave', 150, 2), ('Sam', 0, 0)])
        dave = family['players'][0]['id']
        self.assertEqual(do('delete', player=dave)[0], 409)
        out = do('remove', player=dave, family=self.home['id'])[1]
        self.assertEqual(([p['name'] for p in out['families'][0]['players']], [p['name'] for p in out['others']]), (['Sam'], ['Dave']))
        self.assertEqual(self.post('sync', {}, A)[1]['family'], None)
        self.assertEqual(do('delete', player=dave)[1]['others'], [])
        self.assertEqual(self.post('sync', {}, A)[0], 401)
        self.assertEqual(self.rows(), [])
        [f.unlink() for f in scores.BACKUPS.glob('undo-*')]

    def test_manage_shows_the_latest_day(self):
        crows, do = self.family(), self.manager()
        self.join(), self.join('Sam', B), self.join('Ann', C)
        self.put('Dave', ('level', 1, 100, 1), ('level', 2, 50, 1), ('day', TODAY, 50, 1))
        self.put('Sam', ('level', 1, 100, 1), ('level', 2, 100, 1))
        ids = {p['name']: p['id'] for p in do('list')[1]['families'][0]['players']}
        with scores.closing(scores.connect()) as db:
            db.execute('UPDATE result SET day=day-1 WHERE player=? AND puzzle=?', (ids['Dave'], '1'))
            db.execute('UPDATE result SET day=day-3 WHERE player=?', (ids['Sam'],))
            # The same level in a second family is still one puzzle
            db.execute("INSERT INTO result VALUES(?,'level','2',50,0,1,?,0,?)", (ids['Dave'], TODAY, crows['id']))
        latest = lambda players: {p['name']: (p['day'], p['solved']) for p in players}
        self.assertEqual(latest(do('list')[1]['families'][0]['players']), {'Ann': (0, 0), 'Dave': (TODAY, 2), 'Sam': (TODAY - 3, 2)})
        self.assertEqual(latest(do('remove', player=ids['Sam'], family=self.home['id'])[1]['others']), {'Sam': (TODAY - 3, 2)})

    def test_manage_reset(self):
        do, monday = self.manager(), 20444
        self.family()
        self.join('Ann', A), self.join('Bob', B), self.join('Cat', C, 'tree-nest-456')
        self.week_done(monday - 7)
        for name in ('Ann', 'Bob', 'Cat'):
            self.put(name, ('day', monday, 100, 9))
        self.at(monday + 8)
        self.prizes(A)
        self.assertEqual(do('reset', family=self.home['id'])[0], 200)
        self.assertEqual(self.board(day=monday + 8)['all'], [])
        self.assertEqual(self.board(C, monday + 8)['all'], [(1, 'Cat', 100, 1)])
        self.assertEqual(self.post('board', {'day': monday + 8}, A)[1]['last'], [])
        self.assertEqual(self.prizes(A), [(monday, 1, 3)])
        copies = list(scores.BACKUPS.glob('undo-*'))
        self.assertEqual(len(copies), 1)
        with scores.closing(sqlite3.connect(copies[0])) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM result').fetchone()[0], 3)
        copies[0].unlink()

    # Cheers

    def folk(self):
        """Dave, Zoe and Ann in one family, each with a score. The answer has their ids."""
        for name, code in (('Dave', A), ('Zoe', B), ('Ann', C)):
            self.join(name, code)
            self.post('sync', {'results': [self.result()]}, code)
        with scores.closing(scores.connect()) as db:
            return {r['name']: r['id'] for r in db.execute('SELECT id, name FROM player')}

    def cheer(self, to, code=A, kind='caw', day=TODAY):
        status, out = self.post('cheer', {'to': to, 'kind': kind, 'day': day}, code)
        return status, out.get('left')

    def cheered(self, code=B):
        return [(c['kind'], c['name'], c['family']) for c in self.post('sync', {}, code)[1]['cheered']]

    def test_cheer(self):
        ids = self.folk()
        self.assertEqual(sorted(self.post('board', {'day': TODAY}, A)[1]['friends']), ['Ann', 'Zoe'])
        before = self.board()
        self.assertEqual(self.cheer('Zoe'), (200, 4))
        self.assertEqual(self.cheer('Zoe', kind='corn'), (200, 3))
        self.assertEqual(self.cheer('Zoe', C, 'feather'), (200, 4))
        self.assertEqual(self.cheered(), [('caw', 'Dave', 'Our family'), ('corn', 'Dave', 'Our family'), ('feather', 'Ann', 'Our family')])
        self.assertEqual((self.cheered(A), self.cheered(C)), ([], []))
        self.assertEqual(self.board(), before)  # no points
        self.assertNotIn('feathers', self.post('sync', {}, B)[1]['save'])

    def test_cheers_show_once(self):
        ids = self.folk()
        for kind in scores.CHEERS:
            self.cheer('Zoe', kind=kind)
        new = [c['id'] for c in self.post('board', {'day': TODAY}, B)[1]['cheered']]
        self.assertEqual(self.post('cheers', {'ids': new}, C)[1], {'ids': []})  # somebody else's
        self.assertEqual(self.post('cheers', {'ids': new[:2] * 2}, B)[1], {'ids': new[:2]})
        self.assertEqual(self.post('cheers', {'ids': new}, B)[1], {'ids': new[2:]})  # a second device
        self.assertEqual(self.cheered(), [])
        for bad in (None, 'x', ['1'], [True], [0], [1.5], [1] * 201):
            self.assertEqual(self.post('cheers', {'ids': bad}, B)[0], 400)

    def test_five_cheers_a_day(self):
        ids = self.folk()
        self.assertEqual([self.cheer(n)[1] for n in ('Zoe', 'Ann', 'Zoe', 'Ann', 'Zoe')], [4, 3, 2, 1, 0])
        self.assertEqual(self.cheer('Ann')[0], 429)
        self.assertEqual(self.cheer('Ann', day=TODAY - 1)[0], 429)  # another date on the phone
        self.assertEqual(self.post('board', {'day': TODAY}, A)[1]['cheers'], 0)
        self.assertEqual(self.cheer('Ann', B), (200, 4))  # each player has five
        self.assertEqual(self.cheer('Ann', day=TODAY + 1), (200, 4))
        for day in (TODAY + 2, TODAY - 2, None, 'x'):
            self.assertEqual(self.cheer('Ann', B, day=day)[0], 400)

    def test_cheers_at_the_same_moment(self):
        ids, out = self.folk(), []
        all_at_once = [threading.Thread(target=lambda: out.append(self.cheer('Zoe')[0])) for _ in range(12)]
        [t.start() for t in all_at_once], [t.join() for t in all_at_once]
        self.assertEqual((out.count(200), out.count(429)), (5, 7))

    def test_cheers_stay_in_the_family(self):
        ids = self.folk()
        self.assertEqual(self.cheer('Dave')[0], 404)  # not to yourself
        self.assertEqual(self.cheer('Nobody')[0], 404)
        for bad in (None, 1, True, ['Zoe'], 1.5):
            self.assertEqual(self.cheer(bad)[0], 400)
        for bad in (None, 'hello', 'gold', ['caw'], {}):
            self.assertEqual(self.cheer('Zoe', kind=bad)[0], 400)
        self.assertEqual(self.cheer('Zoe', '')[0], 401)
        with scores.closing(scores.connect()) as db:
            scores.add_family(db, 'Work', 'corn-gate-456')
        self.join('Pat', '4' * 12, 'corn gate 456')
        self.assertEqual(self.cheer('Zoe', '4' * 12)[0], 404)  # different families
        self.cheer('Zoe')
        self.cheer('Zoe', C)
        with scores.closing(scores.connect()) as db:  # the sender left
            db.execute('UPDATE member SET gone=1 WHERE player=? AND family=?', (ids['Dave'], self.home['id']))
        self.assertEqual([c[1] for c in self.cheered()], ['Ann'])
        with scores.closing(scores.connect()) as db:
            db.execute('UPDATE member SET gone=1 WHERE player=?', (ids['Zoe'],))
        self.assertEqual(self.cheered(), [])
        self.assertEqual(self.cheer('Zoe', C)[0], 404)

    def test_cheers_use_the_family_name(self):
        ids = self.folk()
        with scores.closing(scores.connect()) as db:
            db.execute("UPDATE member SET name='Dad' WHERE player=?", (ids['Dave'],))
        self.cheer('Zoe')
        self.assertEqual(self.cheered(), [('caw', 'Dad', 'Our family')])
        self.assertEqual(self.cheer('Dave', B)[0], 404)
        self.assertEqual(self.cheer('Dad', B), (200, 4))

    def test_cheers_off(self):
        ids = self.folk()
        self.assertIs(self.post('sync', {}, B)[1]['cheers'], True)
        self.cheer('Zoe')
        out = self.post('sync', {'cheers': False}, B)[1]
        self.assertEqual((out['cheers'], out['cheered']), (False, []))
        self.assertIs(self.post('sync', {}, B)[1]['cheers'], False)  # it stays off
        self.assertEqual(self.cheer('Zoe')[0], 409)
        self.assertEqual(self.post('board', {'day': TODAY}, A)[1]['friends'], ['Ann'])
        self.assertEqual(self.post('sync', {'cheers': 'no'}, B)[0], 400)
        out = self.post('sync', {'cheers': True}, B)[1]
        self.assertEqual((out['cheers'], out['cheered']), (True, []))
        self.assertEqual(self.cheer('Zoe')[0], 200)

    def test_old_cheers_go(self):
        ids = self.folk()
        for _ in range(4):
            self.cheer('Zoe')
        new = [c['id'] for c in self.post('sync', {}, B)[1]['cheered']]
        now = int(scores.time.time())
        with scores.closing(scores.connect()) as db:
            for i, age, seen in zip(new, (8, 8, 61, 1), (1, 0, 0, 1)):
                db.execute('UPDATE cheer SET sent=?, seen=? WHERE id=?', (now - age * 86400, seen, i))
        scores.old_cheers()
        with scores.closing(scores.connect()) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM cheer ORDER BY id')], [new[1], new[3]])
            db.execute('DELETE FROM player WHERE id=?', (ids['Zoe'],))
            self.assertEqual(db.execute('SELECT count(*) FROM cheer').fetchone()[0], 0)

    # Fill the barn. Monday is the first week with a prize.
    def corn(self, name, n, day, family=None, kind='level', first=0, received=0):
        """Stores new puzzles on any day, without the server noticing."""
        with scores.closing(scores.connect()) as db:
            who, own = db.execute('SELECT id, family FROM player WHERE name=?', (name,)).fetchone()
            for i in range(n):
                db.execute('INSERT INTO result VALUES(?,?,?,100,0,9,?,?,?)', (who, kind, str(first + i), day, received, family or own))

    def barn(self, code=A, day=scores.BARN_START):
        self.at(day)
        status, out = self.post('board', {'day': day}, code)
        self.assertEqual(status, 200)
        return out['barn']

    def solve(self, code, day, *puzzles, now=None, **k):
        """One phone sends new levels. The answer has the weeks with a full barn."""
        self.at(now or day)
        return self.post('sync', {'results': [self.result(puzzle=str(p), day=day, **k) for p in puzzles]}, code)[1]['filled']

    def test_barn_counts_corn(self):
        monday = scores.BARN_START
        self.join('Dave', A)
        self.assertIsNone(self.barn())  # not for a family of one
        self.join('Zoe', B)
        self.assertEqual(self.barn(), {'corn': 0, 'goal': 40, 'mine': 0, 'full': False, 'practice': False})
        self.corn('Dave', 3, monday - 1, first=900)  # the week before
        self.corn('Dave', 13, monday)  # 10 a day
        self.corn('Dave', 2, monday + 6, first=50)
        self.corn('Zoe', 4, monday + 2)
        self.corn('Zoe', 1, monday + 7, first=80)
        self.assertEqual(self.barn(), {'corn': 16, 'goal': 40, 'mine': 12, 'full': False, 'practice': False})
        self.assertEqual(self.barn(B, monday + 7)['corn'], 1)  # starts again on Monday
        self.assertEqual(self.solve(A, monday + 3, 0, 1, 2), [])  # solved before: no corn
        self.assertEqual(self.barn()['corn'], 16)

    def test_barn_goal(self):
        monday = scores.BARN_START
        for name, code in (('Dave', A), ('Zoe', B), ('Ann', C), ('Lurker', '3' * 12)):
            self.join(name, code)
        for name, day in (('Dave', monday - 14), ('Zoe', monday - 1), ('Ann', monday - 2), ('Lurker', monday - 15)):
            self.corn(name, 2, day)
        self.assertEqual(self.barn()['goal'], 60)
        self.corn('Lurker', 2, monday - 3, first=70)  # late scores don't move the goal
        self.assertEqual(self.barn()['goal'], 60)
        self.corn('Dave', 1, monday + 2, first=90)
        self.assertEqual(self.barn(day=monday + 7)['goal'], 80)

    def test_barn_full(self):
        monday = scores.BARN_START
        for name, code in (('Dave', A), ('Zoe', B), ('Ann', C)):
            self.join(name, code)
        for day in range(3):
            self.corn('Dave', 10, monday + day, first=100 * day)
        self.corn('Zoe', 9, monday + 2)
        self.assertEqual(self.solve(B, monday + 3), [])
        self.assertFalse(self.barn()['full'])
        self.assertEqual(self.solve(B, monday + 3, 700), [monday])
        self.assertTrue(self.barn()['full'])
        self.assertEqual(self.solve(A, monday + 3), [monday])  # everyone who helped
        self.assertEqual(self.solve(C, monday + 3), [])
        self.assertEqual(self.solve(C, monday + 4, 5), [monday])  # later in the week is fine too
        self.assertEqual(self.solve(C, monday + 5, 6), [monday])  # once
        self.assertEqual(self.solve(C, monday + 7, 7), [monday])

    def test_barn_late_scores(self):
        monday = scores.BARN_START
        self.join('Dave', A)
        self.join('Zoe', B)
        for day in range(4):
            self.corn('Dave', 10, monday + day, first=100 * day)
        with scores.closing(scores.connect()) as db:
            db.execute('DELETE FROM result WHERE puzzle=?', ('0',))
        self.assertEqual(self.solve(B, monday + 6, 1, now=monday + 14), [])  # two weeks later is too late
        with scores.closing(scores.connect()) as db:
            db.execute("DELETE FROM result WHERE puzzle='1' AND player=(SELECT id FROM player WHERE name='Zoe')")
        self.assertEqual(self.solve(B, monday + 6, 1, now=monday + 9), [monday])

    def test_barn_practice_week(self):
        monday = scores.BARN_START - 7
        self.join('Dave', A)
        self.join('Zoe', B)
        for day in range(4):
            self.corn('Dave', 10, monday + day, first=100 * day)
        self.assertEqual(self.solve(A, monday + 4, 999), [])
        self.assertEqual(self.barn(day=monday + 4), {'corn': 41, 'goal': 40, 'mine': 41, 'full': True, 'practice': True})

    def test_barn_with_two_families(self):
        monday = scores.BARN_START
        self.join('Dave', A)
        self.join('Zoe', B)
        other = self.family('Cousins', 'hay-hay-999')
        self.join('Ann', C, 'hay-hay-999')
        self.assertEqual(self.join('Dave', A, 'hay-hay-999')[0], 200)
        with scores.closing(scores.connect()) as db:
            other = db.execute("SELECT id FROM family WHERE name='Cousins'").fetchone()[0]
        home = self.home['id']
        self.corn('Dave', 8, monday, home, received=5)
        self.corn('Dave', 8, monday + 1, other, received=6)  # the same levels again, for the other family
        self.corn('Dave', 2, monday + 1, other, first=50, received=6)
        with scores.closing(scores.connect()) as db:
            dave = db.execute("SELECT id FROM player WHERE name='Dave'").fetchone()[0]
            self.assertEqual(scores.corn_of(db, home, monday), {dave: 8})
            self.assertEqual(scores.corn_of(db, other, monday), {dave: 2})
            for family in (home, other):
                db.execute('INSERT INTO barn VALUES(?,?,1,0)', (family, monday))
        self.assertEqual(self.solve(A, monday + 2, 60, fam=home), [monday])
        self.assertEqual(self.solve(A, monday + 2, 61, fam=other), [monday])  # one Hint a week

    def test_barn_reset_and_delete(self):
        monday = scores.BARN_START
        self.join('Dave', A)
        self.join('Zoe', B)
        self.barn()
        with scores.closing(scores.connect()) as db:
            db.execute('UPDATE barn SET goal=1')
        self.assertEqual(self.solve(A, monday, 1), [monday])
        do = self.manager()
        do('reset', family=self.home['id'])
        self.assertEqual(self.barn(), {'corn': 0, 'goal': 40, 'mine': 0, 'full': False, 'practice': False})
        self.assertEqual(self.solve(A, monday), [monday])  # a Hint that was won still arrives
        with scores.closing(scores.connect()) as db:
            db.execute('DELETE FROM player')
            self.assertEqual(db.execute('SELECT count(*) FROM filled').fetchone()[0], 0)

    def test_barns_in_the_save(self):
        self.join()
        self.post('sync', {'save': {'done': [1], 'barns': [20822]}}, A)
        out = self.post('sync', {'save': {'done': [1]}}, A)[1]  # an older game
        self.assertEqual(out['save']['barns'], [20822])

    # The Monday recap. It shows the week before.
    def recap(self, code=A, day=scores.RECAP_START):
        self.at(day)
        status, out = self.post('board', {'day': day}, code)
        self.assertEqual(status, 200)
        return out['recap']

    def titles(self, *args, **k):
        return {r['name']: r['title'] for r in self.recap(*args, **k)['list']}

    def crew(self, *names):
        """Players who joined weeks ago, with codes that count up from 1."""
        codes = [f'{i:012}' for i in range(1, len(names) + 1)]
        self.at(scores.RECAP_START - 30)
        for name, code in zip(names, codes):
            self.assertEqual(self.join(name, code, ip=code)[0], 200)
        return codes

    def test_awards_are_sound(self):
        page = (Path(__file__).parents[2] / 'site' / 'index.html').read_text()
        self.assertFalse(set(scores.SPECIALS) & set(scores.GENERICS))
        self.assertEqual(len({a[1] for a in scores.AWARDS.values()}), len(scores.AWARDS))
        for a in scores.AWARDS.values():
            self.assertIn(f'<symbol id="{a[0]}"', page)
            self.assertLessEqual(len(a[2]), 70)
            self.assertNotRegex((a[1] + a[2]).lower(), r'\b(most|least|fastest|slowest|best player|worst|winner|loser|only)\b')

    def test_recap(self):
        monday = scores.RECAP_START
        one, two, three = self.crew('Zoe', 'Dave', 'Abe')
        self.assertIsNone(self.recap(one))  # nobody played
        self.corn('Zoe', 31, monday - 7)
        self.corn('Abe', 1, monday - 8)
        self.corn('Abe', 1, monday, first=9)
        self.assertIsNone(self.recap(one))  # only one player that week
        self.corn('Dave', 2, monday - 1)
        out = self.recap(one)
        self.assertEqual((out['week'], out['new']), (monday - 7, True))
        self.assertEqual([(r['name'], r['me']) for r in out['list']], [('Dave', False), ('Zoe', True)])
        self.assertEqual(set(out['list'][0]), {'name', 'icon', 'title', 'line', 'me'})
        for code in two, three:  # the same for everybody, also for somebody who didn't play
            self.assertEqual([{**r, 'me': 0} for r in self.recap(code)['list']], [{**r, 'me': 0} for r in out['list']])
        self.assertEqual(self.recap(one, monday + 6), out)  # all week
        self.assertIsNone(self.recap(one, monday + 7))  # the next week has one player

    def test_recap_first_monday(self):
        monday = scores.RECAP_START
        one, two = self.crew('Zoe', 'Dave')
        for name in 'Zoe', 'Dave':
            self.corn(name, 1, monday - 10)
            self.corn(name, 1, monday - 1, first=5)
        self.assertIsNone(self.recap(one, monday - 1))
        self.at(monday - 1)  # a phone that is a day ahead: that Sunday isn't over yet
        self.assertIsNone(self.post('board', {'day': monday}, one)[1]['recap'])
        self.assertTrue(self.recap(one))

    def test_recap_stays_the_same(self):
        monday = scores.RECAP_START
        one, two, three = self.crew('Zoe', 'Dave', 'Abe')
        self.corn('Zoe', 3, monday - 3)
        self.corn('Dave', 2, monday - 3)
        before = self.titles(one)
        self.corn('Dave', 40, monday - 4, first=50)  # late scores
        self.corn('Abe', 1, monday - 2)
        after = self.titles(one)
        self.assertEqual(after, {**before, 'Abe': after['Abe']})
        self.assertEqual(len(set(after.values())), 3)

    def test_recap_awards_fit(self):
        """Every special award goes to somebody who did it."""
        monday = scores.RECAP_START - 7
        one, two = self.crew('Zoe', 'Dave')
        with scores.closing(scores.connect()) as db:
            who = [r[0] for r in db.execute('SELECT id FROM player ORDER BY id')]

            def did(*rows):
                db.execute('DELETE FROM result')
                for player, kind, puzzle, miss, ms, day in rows:
                    db.execute('INSERT INTO result VALUES(?,?,?,100,?,?,?,0,?)', (player, kind, puzzle, miss, ms, day, self.home['id']))
                return {k: (r[k]) for r in scores.week_of(db, self.home['id'], monday) if r['player'] == who[0]
                        for k in r.keys() if k != 'player'}

            zoe = who[0]
            self.assertEqual(did((zoe, 'level', '1', 1, 100000, monday + 2)),
                             dict(puzzles=1, clean=0, dailies=0, quick=0, slow=0, busy=1, weekend=0, monday=0, days=1, party=0))
            self.assertEqual(did((zoe, 'level', '1', 0, 59999, monday), (zoe, 'level', '2', 0, 300000, monday),
                                 (zoe, 'hol', 'winter2026-1', 2, 10 ** 9, monday + 5), (zoe, 'day', str(monday + 6), 0, 90000, monday + 6),
                                 (zoe, 'day', str(monday + 1), 0, 90000, monday + 2), (zoe, 'level', '3', 0, 1, monday + 7)),
                             dict(puzzles=5, clean=4, dailies=1, quick=1, slow=1, busy=2, weekend=2, monday=1, days=4, party=1))
            self.assertEqual(did(*[(zoe, 'day', str(monday + i), 1, 90000, monday + i) for i in range(7)])['dailies'], 7)

    def test_recap_big_family(self):
        """Everybody gets one award, with numbers that fit. Names repeat only when all are used up."""
        monday, n = scores.RECAP_START, scores.MAX_PLAYERS
        codes = self.crew(*[f'Player{i}' for i in range(n)])
        for i in range(n):
            self.corn(f'Player{i}', 1, monday - 4)
        with scores.closing(scores.connect()) as db:
            db.execute("UPDATE result SET miss=1, ms=100000")
        many = self.titles(codes[0])
        self.assertEqual(len(many), n)
        self.assertEqual(set(many.values()), {a[1] for a in scores.GENERICS.values()})
        self.corn('Player3', 1234, monday + 1, first=100)
        self.corn('Player4', 1, monday + 1, first=100)
        for week in range(1, 12):  # every week another mix
            with scores.closing(scores.connect()) as db:
                db.execute('UPDATE result SET day=?, miss=1, ms=100000 WHERE puzzle>=100', (monday + 7 * week - 4,))
            out = {r['name']: r for r in self.recap(codes[0], monday + 7 * week)['list']}
            self.assertEqual(set(out), {'Player3', 'Player4'})
            self.assertIn('1,234', out['Player3']['line'])
            self.assertNotIn('{', out['Player4']['line'])

    def test_recap_seen_once(self):
        monday = scores.RECAP_START
        one, two = self.crew('Zoe', 'Dave')
        for name in 'Zoe', 'Dave':
            self.corn(name, 1, monday - 3)
        seen = {'family': self.home['id'], 'week': monday - 7}
        self.at(monday)
        self.assertEqual(self.post('recap', seen, one)[0], 409)  # no awards yet
        self.assertTrue(self.recap(one)['new'])
        self.assertEqual(self.post('recap', seen, one), (200, {'new': True}))
        self.assertEqual(self.post('recap', seen, one), (200, {'new': False}))  # the other device
        self.assertFalse(self.recap(one)['new'])
        self.assertTrue(self.recap(two)['new'])
        other = self.family()['id']
        for bad in {**seen, 'week': monday}, {**seen, 'family': other}:
            self.assertEqual(self.post('recap', bad, one)[0], 409)
        for bad in {}, {**seen, 'week': '1'}, {**seen, 'family': True}, {**seen, 'family': 10 ** 30}:
            self.assertEqual(self.post('recap', bad, one)[0], 400)
        self.assertEqual(self.post('recap', seen, C)[0], 401)
        self.at(monday + 2)
        self.join('Newbie', C)
        self.assertEqual([self.recap(C, monday + 2)[k] for k in ('week', 'new')], [monday - 7, False])  # joined later

    def test_recap_keeps_families_apart(self):
        monday = scores.RECAP_START
        one, two = self.crew('Zoe', 'Dave')
        other = self.family()['id']
        self.corn('Zoe', 1, monday - 3)
        self.corn('Dave', 1, monday - 3)
        self.corn('Dave', 1, monday - 3, family=other, first=9)
        self.at(monday - 20)
        self.assertEqual(self.join('Dad', two, 'tree-nest-456')[0], 200)
        self.assertIsNone(self.recap(two))
        self.assertEqual(set(self.titles(one)), {'Dave', 'Zoe'})
        with scores.closing(scores.connect()) as db:
            dave = db.execute("SELECT id FROM player WHERE name='Dave'").fetchone()[0]
        self.manager()('remove', player=dave, family=self.home['id'])
        self.assertIsNone(self.recap(one))

    def test_recap_reset_and_delete(self):
        monday = scores.RECAP_START
        one, two = self.crew('Zoe', 'Dave')
        for name in 'Zoe', 'Dave':
            self.corn(name, 1, monday - 3)
        self.recap(one)
        self.post('recap', {'family': self.home['id'], 'week': monday - 7}, one)
        self.manager()('reset', family=self.home['id'])
        self.assertIsNone(self.recap(one))
        for name in 'Zoe', 'Dave':
            self.corn(name, 1, monday - 3)
        self.assertTrue(self.recap(one)['new'])
        self.post('recap', {'family': self.home['id'], 'week': monday - 7}, one)
        with scores.closing(scores.connect()) as db:
            db.execute('DELETE FROM player')
            for table in 'award', 'recap':
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)


V17 = """
CREATE TABLE setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE player(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code_hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL, seen INTEGER NOT NULL, save TEXT);
CREATE TABLE result(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, puzzle TEXT NOT NULL,
  score INTEGER NOT NULL, miss INTEGER NOT NULL, ms INTEGER NOT NULL,
  day INTEGER NOT NULL, received INTEGER NOT NULL,
  PRIMARY KEY(player, kind, puzzle)) WITHOUT ROWID;
CREATE TABLE prize(
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  week INTEGER NOT NULL, rank INTEGER NOT NULL, helps INTEGER NOT NULL,
  PRIMARY KEY(player, week)) WITHOUT ROWID;
INSERT INTO setting VALUES('family', 'Hay-lake-321'), ('week', '20444');
INSERT INTO player VALUES(3, 'Ann', 'ann', 'aa', 5, 6, '{"lv":2}'), (7, 'Bob', 'bob', 'bb', 5, 6, NULL);
INSERT INTO result VALUES(3, 'day', '20444', 100, 1, 2, 20444, 9), (7, 'day', '20444', 90, 0, 3, 20444, 9), (7, 'level', '4', 80, 0, 3, 20444, 9);
INSERT INTO prize VALUES(3, 20444, 1, 3), (7, 20444, 2, 2);
"""


V28 = """
CREATE TABLE IF NOT EXISTS setting(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code TEXT NOT NULL,         -- as the manager typed it
  plain TEXT NOT NULL UNIQUE, -- the same without case, spaces or dashes
  closed INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS player(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  code_hash TEXT NOT NULL UNIQUE, created INTEGER NOT NULL, seen INTEGER NOT NULL, save TEXT,
  family INTEGER REFERENCES family(id) ON DELETE SET NULL);  -- the one the player is in now
CREATE TABLE IF NOT EXISTS member(  -- every family a player was ever in
  player INTEGER NOT NULL REFERENCES player(id) ON DELETE CASCADE,
  family INTEGER NOT NULL REFERENCES family(id) ON DELETE CASCADE,
  since INTEGER NOT NULL,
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
  PRIMARY KEY(player, week)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS login(  -- devices that stay logged in to the manage page
  token TEXT PRIMARY KEY,     -- a hash
  password TEXT NOT NULL,     -- the password hash it was made for
  used INTEGER NOT NULL) WITHOUT ROWID;
INSERT INTO setting VALUES('week', '20444');
INSERT INTO family VALUES(1, 'Our family', 'our family', 'Hay-lake-321', 'haylake321', 0, 5), (2, 'Two', 'two', 'two-two-222', 'twotwo222', 0, 5);
INSERT INTO player VALUES(3, 'Ann', 'ann', 'aa', 5, 6, '{"lv":2}', 2), (7, 'Bob', 'bob', 'bb', 5, 6, NULL, NULL);
INSERT INTO member VALUES(3, 1, 5), (3, 2, 6), (7, 2, 5);
INSERT INTO result VALUES(3, 'day', '20444', 100, 1, 2, 20444, 9, 1);
INSERT INTO prize VALUES(3, 20444, 1, 3, 1), (7, 20444, 2, 2, NULL);
"""


class Upgrade(unittest.TestCase):
    """From one family to many."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name in ('DB', 'BACKUPS'):
            self.addCleanup(setattr, scores, name, getattr(scores, name))
        scores.DB, scores.BACKUPS = Path(folder.name) / 'scores.db', Path(folder.name) / 'backups'

    def all(self, sql):
        with scores.closing(scores.connect()) as db:
            return [tuple(r) for r in db.execute(sql)]

    def test_upgrade(self):
        with scores.closing(sqlite3.connect(scores.DB)) as db:
            db.executescript(V17)
        for _ in range(2):  # the second start changes nothing
            scores.setup()
            family = self.all('SELECT id, name, code, plain, closed FROM family')
            self.assertEqual(family, [(1, 'Our family', 'Hay-lake-321', 'haylake321', 0)])
            self.assertEqual(self.all('SELECT * FROM player'), [(3, 'Ann', 'ann', 'aa', 5, 6, '{"lv":2}', 1), (7, 'Bob', 'bob', 'bb', 5, 6, None, 1)])
            self.assertEqual(self.all('SELECT * FROM member'), [(3, 1, 5, 0, None), (7, 1, 5, 0, None)])
            self.assertEqual(self.all('SELECT * FROM result'), [(3, 'day', '20444', 100, 1, 2, 20444, 9, 1),
                             (7, 'day', '20444', 90, 0, 3, 20444, 9, 1), (7, 'level', '4', 80, 0, 3, 20444, 9, 1)])
            self.assertEqual(self.all('SELECT * FROM prize'), [(3, 20444, 1, 3, 1), (7, 20444, 2, 2, 1)])
            self.assertEqual(self.all('SELECT * FROM setting'), [('week', '20444')])
            self.assertEqual(self.all("SELECT name FROM sqlite_master WHERE name LIKE 'old%'"), [])
            self.assertEqual(self.all('PRAGMA foreign_key_check'), [])
        copy, = scores.BACKUPS.glob('before-families-*.db')
        with scores.closing(sqlite3.connect(copy)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM result').fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT value FROM setting WHERE name='family'").fetchone()[0], 'Hay-lake-321')
        # The new tables have the same shape as those of a new server
        shape = lambda: (sorted(self.all("SELECT name FROM sqlite_master WHERE type='table'")), {
            t: self.all(f'PRAGMA table_info({t})') + self.all(f'PRAGMA foreign_key_list({t})') for t in ('player', 'member', 'result', 'prize')})
        old = shape()
        scores.DB = scores.DB.with_name('new.db')
        scores.setup()
        self.assertEqual(old, shape())

    def test_upgrade_from_one_family_at_a_time(self):
        with scores.closing(sqlite3.connect(scores.DB)) as db:
            db.executescript(V28)
        for _ in range(2):
            scores.setup()
            # Ann plays in 2 and left 1. Bob is in none. Nobody comes back to a family by the upgrade.
            self.assertEqual(self.all('SELECT * FROM member'), [(3, 1, 5, 1, None), (3, 2, 6, 0, None), (7, 2, 5, 1, None)])
            self.assertEqual(self.all('SELECT * FROM prize'), [(3, 20444, 1, 3, 1), (7, 20444, 2, 2, None)])
            self.assertEqual(self.all('SELECT id, family FROM player'), [(3, 2), (7, None)])
            self.assertEqual(self.all('SELECT count(*) FROM result'), [(1,)])
            self.assertEqual(self.all("SELECT name FROM sqlite_master WHERE name LIKE 'old%'"), [])
            self.assertEqual(self.all('PRAGMA foreign_key_check'), [])
        self.assertEqual(len(list(scores.BACKUPS.glob('before-families-*.db'))), 1)
        shape = lambda: {t: self.all(f'PRAGMA table_info({t})') + self.all(f'PRAGMA foreign_key_list({t})') for t in ('member', 'prize')}
        old = shape()
        scores.DB = scores.DB.with_name('new.db')
        scores.setup()
        self.assertEqual(old, shape())

    def test_failed_upgrade_changes_nothing(self):
        with scores.closing(sqlite3.connect(scores.DB)) as db:
            db.executescript(V17 + "DELETE FROM setting WHERE name='family';")
        with self.assertRaises(TypeError):
            scores.setup()
        self.assertEqual(len(self.all('SELECT * FROM result')[0]), 8)
        self.assertEqual(self.all("SELECT name FROM sqlite_master WHERE name IN ('family', 'old_result')"), [])

    def test_new_server(self):
        scores.setup()
        scores.setup()
        (name, code), = self.all('SELECT name, code FROM family')
        self.assertEqual((name, len(scores.plain(code)) >= 8), ('Our family', True))


if __name__ == '__main__':
    unittest.main()
