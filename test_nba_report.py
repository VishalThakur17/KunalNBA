import importlib.util
from contextlib import closing
import json
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('nba_report', Path(__file__).with_name('nba_report.py'))
nba = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nba)


def event(gid='g1', day='2025-10-21T23:30Z', kind=2, abbreviation='STD', complete=True):
    return dict(id=gid, date=day, season={'year': 2026, 'type': kind},
                competitions=[dict(type={'abbreviation': abbreviation},
                    status={'type': {'completed': complete}}, competitors=[
                        dict(homeAway='home', team={'abbreviation': 'AAA'}, score='100'),
                        dict(homeAway='away', team={'abbreviation': 'BBB'}, score='100')])])


def row(pid='1', name='Player', gid='g1', team='AAA', points=25, assists=7, rebounds=7, steals=2, blocks=0):
    return dict(player_id=pid, name=name, game_id=gid, team=team, points=points,
                assists=assists, rebounds=rebounds, steals=steals, blocks=blocks, day='2025-10-21')


def boxscore():
    return {'boxscore': {'players': [dict(team={'abbreviation': team}, statistics=[
        dict(labels=['PTS', 'REB', 'AST', 'STL', 'BLK'], athletes=[
            dict(athlete={'id': team + str(i), 'displayName': team + str(i)},
                 stats=['20', '7', '7', '2', '0'], didNotPlay=False) for i in range(5)])])
        for team in ['AAA', 'BBB']]}}


class NBATests(unittest.TestCase):
    def test_daily_steals_threshold_is_three(self):
        game = nba.normalize_event(event(), 2026, True)
        rows = [row(name='Below', steals=2), row(pid='2', name='At threshold', steals=3)]
        daily = nba.report(rows, {'g1'}, {'g1': game}, 2026, date(2025, 10, 21)).split('SEASON LEADERS')[0]
        steals = daily.split('Steals\n')[1]
        self.assertIn('At threshold (AAA) vs BBB: 3 steals', steals)
        self.assertNotIn('Below', steals)

    def test_season_ranks_averages_and_includes_zero_stat_games(self):
        game = nba.normalize_event(event(), 2026, True)
        games = {'g1': game, 'g2': dict(game, id='g2')}
        rows = [row(name='Total leader', points=40),
                row(name='Total leader', gid='g2', points=0),
                row(pid='2', name='Average leader', points=30)]
        text = nba.report(rows, set(), games, 2026, date(2025, 10, 21))
        leaders = text.split('SEASON LEADERS')[1]
        self.assertLess(leaders.index('Average leader (AAA): 30.00 per game'),
                        leaders.index('Total leader (AAA): 20.00 per game'))


    def test_game_headings_are_bold_and_other_text_is_escaped(self):
        result = nba.report_html('AAA 100 at BBB 90\nPoints\n  Player: 30 points\n<script>')
        self.assertIn('<strong>AAA 100 at BBB 90</strong>', result)
        self.assertIn('\nPoints\n', result)
        self.assertNotIn('<strong>Points', result)
        self.assertIn('&lt;script&gt;', result)


    def test_daily_games_and_categories_rank_highest_first(self):
        game = nba.normalize_event(event(), 2026, True)
        games = {'g1': game, 'g2': dict(game, id='g2', away='CCC')}
        rows = [row(name='Alpha', points=25, assists=12),
                row(pid='2', name='Zulu', points=40, assists=8),
                row(pid='3', name='Other game', gid='g2', points=50)]
        daily = nba.report(rows, {'g1', 'g2'}, games, 2026, date(2025, 10, 21)).split('SEASON LEADERS')[0]
        points = daily.split('Points')[1].split('Assists')[0]
        assists = daily.split('Assists')[1].split('Steals')[0]
        self.assertLess(points.index('Other game'), points.index('Zulu'))
        self.assertLess(points.index('Zulu'), points.index('Alpha'))
        self.assertLess(assists.index('Alpha'), assists.index('Zulu'))
        self.assertIn('Other game (AAA) vs CCC: 50 points', points)
        self.assertNotIn(' at ', daily)
        self.assertNotIn('Rebounds', daily)

    def test_doubles_use_all_five_categories_and_only_the_selected_date(self):
        game = nba.normalize_event(event(), 2026, True)
        games = {'g1': game, 'g2': dict(game, id='g2')}
        rows = [row(name='Double', points=10, blocks=10),
                row(pid='2', name='Triple', points=10, assists=10, steals=10),
                row(pid='3', name='Near miss', points=10, rebounds=9),
                row(pid='4', name='Old game', gid='g2', assists=10, rebounds=10)]
        del rows[-1]['blocks']  # Older cached rows do not contain blocks.
        text = nba.report(rows, {'g1'}, games, 2026, date(2025, 10, 21))
        doubles = text.split('DOUBLE-DOUBLES\n')[1].split('TRIPLE-DOUBLES')[0]
        triples = text.split('TRIPLE-DOUBLES\n')[1].split('SEASON LEADERS')[0]
        self.assertIn('Double (AAA) vs BBB: 10 points; 10 blocks', doubles)
        self.assertIn('Triple (AAA) vs BBB: 10 points; 10 assists; 10 steals', triples)
        self.assertNotIn('Triple', doubles)
        self.assertNotIn('Near miss', doubles + triples)
        self.assertNotIn('Old game', doubles + triples)

    def test_eastern_yesterday_across_midnight_dst_and_new_year(self):
        for stamp, expected in [('2025-10-22T02:30:00+00:00', '2025-10-21'),
                                ('2026-01-01T04:30:00+00:00', '2025-12-31'),
                                ('2026-03-08T06:59:00+00:00', '2026-03-08'),
                                ('2026-07-01T04:30:00+00:00', '2026-07-01')]:
            self.assertEqual(nba.eastern_day(datetime.fromisoformat(stamp)), date.fromisoformat(expected))

    def test_exclude_exhibitions_cup_final_play_in_and_future(self):
        for e in [event(kind=1), event(kind=3), event(abbreviation='CC'),
                  event(abbreviation='ALLSTAR'), event(abbreviation='PI'), event(complete=False)]:
            self.assertIsNone(nba.normalize_event(e, 2026, False))
        self.assertIsNotNone(nba.normalize_event(event(kind=3), 2026, True))
        self.assertIsNone(nba.normalize_event(event(), 2027, True))

    def test_boxscore_validation_and_dnp(self):
        game = nba.normalize_event(event(), 2026, True)
        payload = boxscore()
        payload['boxscore']['players'][0]['statistics'][0]['athletes'].append(
            dict(athlete={'id': 'DNP'}, didNotPlay=True, stats=[]))
        self.assertEqual(len(nba.parse_boxscore(payload, game)), 10)
        payload['boxscore']['players'][0]['statistics'][0]['athletes'][0]['stats'][0] = '19'
        with self.assertRaisesRegex(ValueError, 'incomplete box score'):
            nba.parse_boxscore(payload, game)

    def test_milestones_season_totals_and_scoring_performances(self):
        game = nba.normalize_event(event(), 2026, True)
        games = {'g1': game, 'g2': dict(game, id='g2', day='2025-10-22')}
        rows = [row(points=50), row(gid='g2', team='BBB', points=49, assists=8, rebounds=10, steals=3),
                row(pid='2', name='Other', points=24, assists=6, rebounds=6, steals=1)]
        text = nba.report(rows, {'g2'}, games, 2026, date(2025, 10, 22))
        self.assertIn('Player (AAA/BBB): 49.50 per game', text)
        daily = text.split('GAME MILESTONES')[1].split('DOUBLE-DOUBLES')[0]
        self.assertIn('Points\n  Player (BBB) vs AAA: 49 points\n\n'
                      'Assists\n  Player (BBB) vs AAA: 8 assists\n\n'
                      'Rebounds\n  Player (BBB) vs AAA: 10 rebounds\n\n'
                      'Steals\n  Player (BBB) vs AAA: 3 steals', daily)
        self.assertNotIn('Player (AAA)', daily)
        self.assertNotIn('BBB 100 at AAA 100', daily)
        self.assertNotIn('2025-10-22:', daily)
        scoring = text.split('TOP 5 HIGHEST-SCORING GAMES THIS SEASON')[1]
        self.assertLess(scoring.index('50 points'), scoring.index('49 points'))
        self.assertEqual(scoring.count('Player ('), 2)

    def test_no_games_skips_season_loading_and_email(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'config.json').write_text('{}')
            with patch.object(nba, 'ROOT', root), patch.object(nba, 'get_json', return_value={'events': []}), \
                 patch.object(nba, 'season_games') as seasons, patch.object(nba, 'send_report') as send, \
                 patch('sys.argv', ['nba_report.py', '--config', str(root / 'config.json'), '--date', '2025-10-21', '--send']):
                nba.main()
                seasons.assert_not_called()
                send.assert_not_called()

    def test_delivery_preview_duplicate_prevention_resend_and_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'config.json'
            config.write_text('{}')
            game = nba.normalize_event(event(), 2026, False)
            def fetch(path):
                return {'events': [event()]} if path.startswith('scoreboard') else boxscore()
            base = ['nba_report.py', '--config', str(config), '--date', '2025-10-21']
            with patch.object(nba, 'ROOT', root), patch.object(nba, 'get_json', side_effect=fetch), \
                 patch.object(nba, 'season_games', return_value={'g1': game}), patch.object(nba, 'send_report') as send:
                with patch('sys.argv', base):
                    nba.main()
                send.assert_not_called()
                with patch('sys.argv', base + ['--send']):
                    nba.main()
                self.assertEqual(send.call_count, 1)
                with patch('sys.argv', base + ['--send']):
                    nba.main()
                self.assertEqual(send.call_count, 1)
                with patch('sys.argv', base + ['--send', '--resend']):
                    nba.main()
                self.assertEqual(send.call_count, 2)
                with closing(sqlite3.connect(root / 'data' / 'nba.sqlite3')) as db:
                    db.execute('DELETE FROM deliveries')
                    db.commit()
                send.side_effect = RuntimeError('SMTP failed')
                with patch('sys.argv', base + ['--send']), self.assertRaises(RuntimeError):
                    nba.main()
                with closing(sqlite3.connect(root / 'data' / 'nba.sqlite3')) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
