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
            db.execute("UPDATE setting SET value='Barn-fox-123' WHERE name='family'")
            db.execute("UPDATE setting SET value=? WHERE name='week'", (scores.last_over(TODAY),))
        scores.tries = scores.Tries()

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

    def rows(self, what='kind, puzzle, score, miss, ms, day'):
        with scores.closing(scores.connect()) as db:
            return [tuple(r) for r in db.execute(f'SELECT {what} FROM result ORDER BY 1, 2')]

    def result(self, **k):
        return {'kind': 'level', 'puzzle': '4', 'score': 3000, 'miss': 0, 'ms': 5000, 'day': TODAY, **k}

    def test_join(self):
        self.assertEqual(self.join('  Dave   R '), (200, {'name': 'Dave R'}))
        self.assertEqual(self.join('Dave R')[0], 200)  # sent twice
        self.assertEqual(self.join('dave r', B)[0], 409)
        self.assertEqual(self.join('Zoë', B)[0], 200)
        self.assertEqual(self.join('Sam', C, 'barn-fox-124')[0], 403)
        for bad in ('', ' ', 'x' * 15, '<b>', 'a\u202eb', '😀', 5, None):
            self.assertEqual(self.join(bad, C)[0], 400, bad)
        for bad in ('', 'short', 'U' * 12, None):
            self.assertEqual(self.join('Sam', bad)[0], 400, bad)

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
               self.result(kind='hol', puzzle='winter2026-5'), self.result(puzzle='4\n')]
        self.assertEqual(self.post('sync', {'results': bad + [self.result(puzzle='7')]}, A)[0], 200)
        self.assertEqual([r[1] for r in self.rows()], ['7'])

    def test_players_are_separate(self):
        self.join()
        self.join('Sam', B)
        self.post('sync', {'results': [self.result()], 'save': {'lv': 1}}, A)
        self.post('sync', {'results': [self.result(score=10)], 'save': {'lv': 2}}, B)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.post('restore', {}, B)[1], {'name': 'Sam', 'save': {'lv': 2}})

    def test_rename(self):
        self.join()
        self.join('Sam', B)
        self.post('sync', {'results': [self.result()], 'save': {'lv': 1}}, A)
        self.assertEqual(self.post('rename', {'name': ' David  R '}, A), (200, {'name': 'David R'}))
        self.assertEqual(self.post('rename', {'name': 'david r'}, A), (200, {'name': 'david r'}))
        self.assertEqual(self.post('restore', {}, A)[1], {'name': 'david r', 'save': {'lv': 1}})
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.post('rename', {'name': 'SAM'}, A)[0], 409)
        for bad in ('', '<b>', 'x' * 15, None):
            self.assertEqual(self.post('rename', {'name': bad}, A)[0], 400, bad)
        self.assertEqual(self.post('rename', {'name': 'Eve'}, C)[0], 401)
        self.assertEqual(self.post('sync', {}, A)[1]['name'], 'david r')
        self.assertEqual(self.post('rename', {'name': 'Dave'}, B)[0], 200)  # the old name is free again

    def test_restore(self):
        self.join()
        self.assertEqual(self.post('restore', {}, A), (200, {'name': 'Dave', 'save': None}))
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
        for junk in ([], {'last': TODAY + 9, 'n': 1}, {'last': 'x', 'n': 2}, {'last': 3, 'n': 99}):
            self.assertEqual(sync(streak=junk)['streak'], out['streak'])

    def test_streaks(self):
        run = lambda last, n: {'last': last, 'n': n}
        join = lambda a, b: scores.joined_streak(run(*a), run(*b), 100)
        self.assertEqual(join((90, 5), (99, 2)), run(99, 2))  # a gap
        self.assertEqual(join((97, 5), (99, 2)), run(99, 7))  # they touch
        self.assertEqual(join((98, 5), (99, 3)), run(99, 6))  # they overlap
        self.assertEqual(join((99, 3), (99, 6)), run(99, 6))
        self.assertEqual(join((0, 0), (99, 2)), run(99, 2))

    def put(self, name, *results):
        """Stores results directly, so that any day can be tested."""
        with scores.closing(scores.connect()) as db:
            who = db.execute('SELECT id FROM player WHERE name=?', (name,)).fetchone()[0]
            for kind, puzzle, score, ms in results:
                db.execute('INSERT INTO result VALUES(?,?,?,?,0,?,?,0)', (who, kind, str(puzzle), score, ms, TODAY))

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
        self.assertEqual(set(raw['today'][0]), {'rank', 'name', 'score', 'n', 'me'})  # no times, ids or codes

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
        self.assertEqual(self.post('sync', {'save': {'x': 'y' * 70000}}, A)[0], 413)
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


if __name__ == '__main__':
    unittest.main()
