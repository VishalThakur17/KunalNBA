"""Yesterday's NBA milestones, season totals, and highest-scoring games."""
import argparse
import calendar
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
import html
import json
import logging
import re
import os
from pathlib import Path
import smtplib
import sqlite3
import ssl
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
BASE = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
METRICS = {'PTS': ('points', 25), 'AST': ('assists', 8),
           'REB': ('rebounds', 10), 'STL': ('steals', 3)}
BOX_STATS = {label: name for label, (name, _) in METRICS.items()} | {'BLK': 'blocks'}


def eastern_day(moment):
    """US Eastern calendar date, including DST (modern seasons, 2007 onward)."""
    moment = moment.astimezone(timezone.utc)
    year = moment.year
    march_sunday = 1 + (6 - date(year, 3, 1).weekday()) % 7 + 7
    november_sunday = 1 + (6 - date(year, 11, 1).weekday()) % 7
    start = datetime(year, 3, march_sunday, 7, tzinfo=timezone.utc)
    end = datetime(year, 11, november_sunday, 6, tzinfo=timezone.utc)
    return (moment + timedelta(hours=-4 if start <= moment < end else -5)).date()


def get_json(path):
    request = Request(BASE + path, headers={'User-Agent': 'NBA-Daily-Report/1.0'})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=60) as response:
                return json.load(response)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def normalize_event(event, season, include_postseason):
    competition = event['competitions'][0]
    kind = int(event.get('seasonType', {}).get('type') or event.get('season', {}).get('type') or 0)
    event_year = int(event.get('season', {}).get('year', 0))
    # NBA Cup final, All-Star exhibitions, and play-in games do not count in season totals.
    if event_year != season or kind not in ({2, 3} if include_postseason else {2}):
        return None
    if competition.get('type', {}).get('abbreviation') in {'CC', 'ALLSTAR', 'PI'}:
        return None
    notes = ' '.join(n.get('headline', '') for n in competition.get('notes', [])).lower()
    if 'play-in' in notes or 'all-star' in notes or 'cup championship' in notes:
        return None
    status = competition.get('status', event.get('status', {})).get('type', {})
    if not status.get('completed'):
        return None
    teams = {c['homeAway']: c for c in competition['competitors']}
    day = eastern_day(datetime.fromisoformat(event['date'].replace('Z', '+00:00')))
    return dict(id=str(event['id']), day=day.isoformat(),
                home=teams['home']['team']['abbreviation'], away=teams['away']['team']['abbreviation'],
                home_score=int(teams['home']['score']['value'] if isinstance(teams['home']['score'], dict) else teams['home']['score']),
                away_score=int(teams['away']['score']['value'] if isinstance(teams['away']['score'], dict) else teams['away']['score']))


def season_games(season, cutoff, postseason):
    teams = get_json('teams')['sports'][0]['leagues'][0]['teams']
    if len(teams) != 30:
        raise ValueError('Expected all 30 NBA teams; refusing incomplete season totals.')
    games = {}
    for index, entry in enumerate(teams, 1):
        team_id = entry['team']['id']
        for kind in ([2, 3] if postseason else [2]):
            schedule = get_json(f'teams/{team_id}/schedule?season={season}&seasontype={kind}')
            if 'events' not in schedule:
                raise ValueError(f'Missing schedule for team {team_id}')
            for event in schedule['events']:
                game = normalize_event(event, season, postseason)
                if game and game['day'] <= cutoff.isoformat():
                    games[game['id']] = game
        if index % 10 == 0:
            logging.info('Checked %s/30 team schedules.', index)
    return games


def parse_boxscore(payload, game):
    groups = payload.get('boxscore', {}).get('players', [])
    if len(groups) != 2:
        raise ValueError(f"Game {game['id']}: box score not available for both teams; retry later.")
    rows = []
    seen = set()
    for group in groups:
        team = group['team']['abbreviation']
        team_rows = []
        for stats in group.get('statistics', []):
            labels = stats.get('labels', [])
            if not BOX_STATS.keys() <= set(labels):
                continue
            for athlete in stats['athletes']:
                if athlete.get('didNotPlay'):
                    continue
                values = dict(zip(labels, athlete.get('stats', [])))
                if not BOX_STATS.keys() <= values.keys():
                    raise ValueError(f"Game {game['id']}: missing player statistics.")
                pid = str(athlete['athlete']['id'])
                if pid in seen:
                    raise ValueError(f"Game {game['id']}: duplicate player statistics.")
                seen.add(pid)
                row = dict(player_id=pid, name=athlete['athlete']['displayName'], team=team,
                           game_id=game['id'], day=game['day'])
                row.update({name: int(values[label]) for label, name in BOX_STATS.items()})
                team_rows.append(row)
        expected = game['home_score'] if team == game['home'] else game['away_score'] if team == game['away'] else None
        if len(team_rows) < 5 or sum(r['points'] for r in team_rows) != expected:
            raise ValueError(f"Game {game['id']}: incomplete box score for {team}; retry later.")
        rows.extend(team_rows)
    if {r['team'] for r in rows} != {game['home'], game['away']}:
        raise ValueError('Box-score teams do not match the schedule.')
    return rows


def report(rows, daily_ids, games, season, cutoff):
    lines = [f'NBA report — {season - 1}-{str(season)[-2:]} season through {cutoff}',
             '', 'GAME MILESTONES']
    daily_rows = [r for r in rows if r['game_id'] in daily_ids]
    def opponent_for(row):
        game = games[row['game_id']]
        return game['away'] if row['team'] == game['home'] else game['home']
    for name, threshold in METRICS.values():
        ranked = sorted((r for r in daily_rows if r[name] >= threshold),
                        key=lambda r: (-r[name], r['name'].casefold(), r['team']))
        if ranked:
            lines.extend(['', name.title()])
            lines.extend(f"  {r['name']} ({r['team']}) vs {opponent_for(r)}: {r[name]} {name}" for r in ranked)
    doubles = {2: [], 3: []}
    # Multi-stat performances are ranked by points, then rebounds, assists, steals, and blocks.
    ranked = sorted(daily_rows, key=lambda r: tuple(-r[k] for k in
                    ['points', 'rebounds', 'assists', 'steals', 'blocks']) + (r['name'].casefold(),))
    for row in ranked:
        categories = [f'{row[name]} {name}' for name in BOX_STATS.values() if row[name] >= 10]
        if len(categories) >= 2:
            opponent = opponent_for(row)
            higher = {4: ' (quadruple-double)', 5: ' (quintuple-double)'}.get(len(categories), '')
            doubles[min(len(categories), 3)].append(
                f"  {row['name']} ({row['team']}) vs {opponent}: " + '; '.join(categories) + higher)
    for count, heading in [(2, 'DOUBLE-DOUBLES'), (3, 'TRIPLE-DOUBLES')]:
        if doubles[count]:
            lines.extend(['', heading, *doubles[count]])
    totals = {}
    for row in rows:
        player = totals.setdefault(row['player_id'], dict(name=row['name'], teams=set(), games=set(), values=defaultdict(int)))
        player['teams'].add(row['team'])
        player['games'].add(row['game_id'])
        for name, _ in METRICS.values():
            player['values'][name] += row[name]
    lines.extend(['', 'SEASON LEADERS'])
    for name, _ in METRICS.values():
        players = sorted((p for p in totals.values() if p['values'][name] > 0),
                         key=lambda p: (-p['values'][name] / len(p['games']), p['name']))[:5]
        if not players:
            continue
        lines.append('\n' + name.title() + ' per game')
        for rank, player in enumerate(players, 1):
            lines.append(f"  {rank}. {player['name']} ({'/'.join(sorted(player['teams']))}): {player['values'][name] / len(player['games']):.2f} per game")
    lines.extend(['', 'TOP 5 HIGHEST-SCORING GAMES THIS SEASON'])
    for rank, row in enumerate(sorted(rows, key=lambda r: (-r['points'], r['name'], r['day'], r['game_id']))[:5], 1):
        game = games[row['game_id']]
        opponent = game['away'] if row['team'] == game['home'] else game['home']
        lines.append(f"  {rank}. {row['name']} ({row['team']}): {row['points']} points vs {opponent} on {row['day']}")
    return '\n'.join(lines)



def report_html(body):
    """Escape report text and emphasize only team-and-score game headings."""
    heading = re.compile(r'^[A-Z0-9]+ \d+ at [A-Z0-9]+ \d+$')
    return '\n'.join('<strong>' + html.escape(line) + '</strong>'
                     if heading.fullmatch(line) else html.escape(line)
                     for line in body.split('\n'))


def send_report(body, config, subject):
    sender, recipients = config.get('gmail_sender'), config.get('recipients')
    password = (config.get('gmail_app_password') or os.environ.get('NBA_GMAIL_APP_PASSWORD', '')).replace(' ', '')
    if not sender or not isinstance(recipients, list) or not recipients or not password:
        raise ValueError('Set gmail_sender, recipients, and gmail_app_password in NBA/config.json.')
    message = EmailMessage()
    message['From'], message['To'], message['Subject'] = sender, ', '.join(recipients), subject
    message.set_content(body)
    message.add_alternative('<html><body><div style="white-space:pre-wrap;font-family:Arial,Helvetica,sans-serif;font-size:12pt;line-height:1.5">'
                            + report_html(body) + '</div></body></html>', subtype='html')
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, context=ssl.create_default_context(), timeout=60) as smtp:
        smtp.login(sender, password)
        smtp.send_message(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config.json')
    parser.add_argument('--date', type=date.fromisoformat, help='Game date (default: yesterday, Eastern time)')
    parser.add_argument('--season', type=int, help='Season ending year; 2027 means 2026-27')
    parser.add_argument('--send', action='store_true')
    parser.add_argument('--resend', action='store_true')
    parser.add_argument('--refresh', action='store_true', help='Refetch every season box score for corrections')
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    cutoff = args.date or eastern_day(datetime.now(timezone.utc)) - timedelta(days=1)
    season = args.season or (cutoff.year + 1 if cutoff.month >= 10 else cutoff.year)
    postseason = bool(config.get('include_postseason', False))
    # Check yesterday first, before loading a whole season.
    daily = get_json(f'scoreboard?dates={cutoff:%Y%m%d}&limit=1000')
    if 'events' not in daily:
        raise ValueError('Scoreboard response is missing events.')
    daily_games = {}
    for event in daily['events']:
        game = normalize_event(event, season, postseason)
        if game and game['day'] == cutoff.isoformat():
            daily_games[game['id']] = game
    if not daily_games:
        logging.info('No completed eligible NBA games on %s; no email.', cutoff)
        return
    data_dir = ROOT / 'data'
    data_dir.mkdir(exist_ok=True)
    with closing(sqlite3.connect(data_dir / 'nba.sqlite3', timeout=60)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS games (id TEXT PRIMARY KEY, season INTEGER, game TEXT, rows TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS deliveries (game_id TEXT, postseason INTEGER, PRIMARY KEY(game_id, postseason))')
        sent = {r[0] for r in db.execute('SELECT game_id FROM deliveries WHERE postseason=?', (int(postseason),))}
        daily_ids = set(daily_games) if args.resend or not args.send else set(daily_games) - sent
        if not daily_ids:
            logging.info('Games on %s were already emailed. Use --send --resend to send again.', cutoff)
            return
        logging.info('Loading full %s-%s season schedules.', season - 1, season)
        games = season_games(season, cutoff, postseason)
        games.update(daily_games)
        cached = {r[0]: json.loads(r[1]) for r in db.execute('SELECT id, rows FROM games WHERE season=?', (season,))}
        rows = []
        missing = [gid for gid in games if gid not in cached or gid in daily_games or args.refresh]
        logging.info('Fetching %s box scores; %s season games total.', len(missing), len(games))
        for index, (gid, game) in enumerate(sorted(games.items()), 1):
            if gid in missing:
                player_rows = parse_boxscore(get_json(f'summary?event={gid}'), game)
                db.execute('INSERT INTO games VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET season=excluded.season, game=excluded.game, rows=excluded.rows',
                           (gid, season, json.dumps(game), json.dumps(player_rows)))
                db.commit()
            else:
                player_rows = cached[gid]
            rows.extend(player_rows)
            if index % 25 == 0:
                logging.info('Loaded %s/%s game box scores.', index, len(games))
        db.execute('BEGIN IMMEDIATE')
        # Recheck delivery state under lock in case two scheduled runs overlap.
        if args.send and not args.resend:
            sent = {r[0] for r in db.execute('SELECT game_id FROM deliveries WHERE postseason=?', (int(postseason),))}
            daily_ids -= sent
            if not daily_ids:
                logging.info('Another run already sent these games; no duplicate sent.')
                return
        body = report(rows, daily_ids, games, season, cutoff)
        (data_dir / 'latest-report.txt').write_text(body, encoding='utf-8')
        (data_dir / 'latest-report.html').write_text('<meta charset="utf-8"><div style="white-space:pre-wrap;font-family:Arial,Helvetica,sans-serif;font-size:12pt;line-height:1.5">' + report_html(body) + '</div>', encoding='utf-8')
        if args.send:
            send_report(body, config, f'NBA stats: {season - 1}-{str(season)[-2:]} season through {cutoff}')
            db.executemany('INSERT OR IGNORE INTO deliveries VALUES (?, ?)', [(gid, int(postseason)) for gid in daily_ids])
            db.commit()
            logging.info('NBA report sent for %s games.', len(daily_ids))
        else:
            logging.info('Preview saved to %s; no email sent.', data_dir / 'latest-report.html')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        main()
    except Exception as exc:
        logging.error('%s: %s', type(exc).__name__, exc)
        raise SystemExit(1)
