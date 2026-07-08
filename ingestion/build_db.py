"""Parse cached nba_api raw JSON (data/raw/) into db/nba_stats.duckdb.

Load order: teams -> players -> games -> box_scores -> season_stats.
Run with --verify to run the Phase 0 sanity checks instead of rebuilding.
"""
import argparse
import json
from collections import Counter
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
DB_PATH = ROOT / "db" / "nba_stats.duckdb"
SCHEMA_PATH = ROOT / "db" / "schema.sql"

SEASONS = ["2023-24", "2024-25", "2025-26"]
SEASON_TYPES = ["Regular Season", "Playoffs", "PlayIn"]


def _slug(season_type: str) -> str:
    return season_type.lower().replace(" ", "")


def _load_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _parse_minutes(min_str: str) -> float:
    """'34:58' -> 34.97 minutes. Empty string (DNP) -> 0.0."""
    if not min_str:
        return 0.0
    m, s = min_str.split(":")
    return int(m) + int(s) / 60


def build_schema(con):
    con.execute(SCHEMA_PATH.read_text())


def load_teams(con):
    data = _load_json(RAW_DIR / "static" / "teams.json") or []
    rows = [(t["id"], t["full_name"], t["abbreviation"], None) for t in data]
    con.executemany("INSERT INTO teams VALUES (?, ?, ?, ?)", rows)
    print(f"  teams: {len(rows)}")


def load_players(con, position_by_player: dict):
    """players table is scoped to whoever actually appears in ingested box_scores.

    Full names come from a one-time, season-independent CommonAllPlayers lookup
    (is_only_current_season=0); team_id/is_active are derived from box_scores
    itself (each player's most recent game), since CommonAllPlayers' per-season
    TEAM_ID/ROSTERSTATUS fields turned out not to reflect season rosters at all
    (verified empirically -- is_only_current_season=1 returns an unrelated subset).
    """
    lookup = _load_json(RAW_DIR / "players" / "commonallplayers_all.json") or []
    name_by_id = {row["PERSON_ID"]: row["DISPLAY_FIRST_LAST"] for row in lookup}

    player_ids = [r[0] for r in con.execute("SELECT DISTINCT player_id FROM box_scores").fetchall()]

    latest_team = dict(con.execute("""
        SELECT b.player_id, b.team_id
        FROM box_scores b
        JOIN games g ON b.game_id = g.game_id
        QUALIFY ROW_NUMBER() OVER (PARTITION BY b.player_id ORDER BY g.game_date DESC) = 1
    """).fetchall())

    active_ids = {r[0] for r in con.execute("""
        SELECT DISTINCT b.player_id
        FROM box_scores b JOIN games g ON b.game_id = g.game_id
        WHERE g.season = ?
    """, [SEASONS[-1]]).fetchall()}

    rows = []
    for player_id in player_ids:
        full_name = name_by_id.get(player_id, f"Unknown Player {player_id}")
        team_id = latest_team.get(player_id)
        position = position_by_player.get(player_id)
        is_active = player_id in active_ids
        rows.append((player_id, full_name, None, team_id, position, is_active))
    con.executemany("INSERT INTO players VALUES (?, ?, ?, ?, ?, ?)", rows)
    print(f"  players: {len(rows)}")


def load_games(con):
    """Home/away team_id and scores come from the box score response's own
    homeTeamId/awayTeamId fields, not from parsing leaguegamelog's MATCHUP
    string -- neutral-site games (NBA Cup finals, international games) have
    BOTH team rows formatted as "AAA @ BBB", so a "vs." based home/away split
    silently drops those games. leaguegamelog is used only to enumerate
    game_id/game_date/season/season_type; box scores are the source of truth
    for which team was home.
    """
    total = 0
    skipped = 0
    for season in SEASONS:
        for season_type in SEASON_TYPES:
            data = _load_json(RAW_DIR / "games" / f"leaguegamelog_{season}_{_slug(season_type)}.json")
            if not data:
                continue
            game_dates = {row["GAME_ID"]: row["GAME_DATE"] for row in data}

            rows = []
            for game_id, game_date in game_dates.items():
                box_data = _load_json(RAW_DIR / "boxscores" / season / f"boxscoretraditionalv3_{game_id}.json")
                box = box_data.get("boxScoreTraditional") if box_data else None
                if not box:
                    skipped += 1
                    continue
                rows.append((
                    game_id, game_date, season, season_type,
                    box["homeTeamId"], box["awayTeamId"],
                    box["homeTeam"]["statistics"]["points"],
                    box["awayTeam"]["statistics"]["points"],
                    "Final",
                ))
            con.executemany("INSERT INTO games VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            total += len(rows)
    print(f"  games: {total} (skipped {skipped} with no cached box score)")


def load_box_scores(con) -> dict:
    """Returns position_by_player: player_id -> most-common non-empty position seen."""
    position_counts: dict[int, Counter] = {}
    total = 0
    for season in SEASONS:
        season_dir = RAW_DIR / "boxscores" / season
        if not season_dir.exists():
            continue
        for path in sorted(season_dir.glob("boxscoretraditionalv3_*.json")):
            data = _load_json(path)
            if not data:
                continue
            box = data.get("boxScoreTraditional")
            if not box:
                continue
            game_id = box["gameId"]

            rows = []
            for team_key in ("homeTeam", "awayTeam"):
                team = box[team_key]
                team_id = team["teamId"]
                for p in team["players"]:
                    stats = p["statistics"]
                    player_id = p["personId"]
                    position = p.get("position") or None
                    if position:
                        position_counts.setdefault(player_id, Counter())[position] += 1
                    rows.append((
                        game_id, player_id, team_id,
                        _parse_minutes(stats.get("minutes", "")),
                        stats["points"], stats["reboundsTotal"], stats["assists"],
                        stats["steals"], stats["blocks"], stats["turnovers"],
                        stats["fieldGoalsMade"], stats["fieldGoalsAttempted"],
                        stats["threePointersMade"], stats["threePointersAttempted"],
                        stats["freeThrowsMade"], stats["freeThrowsAttempted"],
                        None,  # is_clutch_time backfilled below
                    ))
            con.executemany(
                "INSERT INTO box_scores VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            total += len(rows)
    print(f"  box_scores: {total}")
    return {pid: counter.most_common(1)[0][0] for pid, counter in position_counts.items()}


def backfill_positions(con, position_by_player: dict):
    rows = [(pos, pid) for pid, pos in position_by_player.items()]
    con.executemany("UPDATE players SET position = ? WHERE player_id = ?", rows)


def compute_clutch_proxy(con):
    """is_clutch_time proxy: final margin <=5 pts and player logged minutes.
    Documented approximation -- see DESIGN.md Section 4/5.5 notes.
    """
    con.execute("""
        UPDATE box_scores
        SET is_clutch_time = (
            (game_id, player_id) IN (
                SELECT b.game_id, b.player_id
                FROM box_scores b
                JOIN games g ON b.game_id = g.game_id
                WHERE ABS(g.home_score - g.away_score) <= 5 AND b.minutes >= 1
            )
        )
    """)


def compute_season_stats(con):
    con.execute("""
        INSERT INTO season_stats
        SELECT
            b.player_id,
            g.season,
            COUNT(*) AS games_played,
            AVG(b.points) AS ppg,
            AVG(b.rebounds) AS rpg,
            AVG(b.assists) AS apg,
            SUM(b.points) / NULLIF(2 * (SUM(b.fg_attempted) + 0.44 * SUM(b.ft_attempted)), 0) AS ts_pct
        FROM box_scores b
        JOIN games g ON b.game_id = g.game_id
        GROUP BY b.player_id, g.season
    """)
    n = con.execute("SELECT COUNT(*) FROM season_stats").fetchone()[0]
    print(f"  season_stats: {n}")


def build():
    if DB_PATH.exists():
        DB_PATH.unlink()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect(str(DB_PATH))
    print("Building schema...")
    build_schema(con)

    print("Loading teams...")
    load_teams(con)

    print("Loading games...")
    load_games(con)

    print("Loading box scores...")
    position_by_player = load_box_scores(con)

    print("Loading players...")
    load_players(con, position_by_player)

    print("Backfilling positions...")
    backfill_positions(con, position_by_player)

    print("Computing is_clutch_time proxy...")
    compute_clutch_proxy(con)

    print("Computing season_stats...")
    compute_season_stats(con)

    con.close()
    print(f"Done -> {DB_PATH}")


def verify():
    con = duckdb.connect(str(DB_PATH), read_only=True)

    def q(sql):
        return con.execute(sql).fetchall()

    print("--- Row counts ---")
    for table in ["teams", "players", "games", "box_scores", "season_stats"]:
        print(f"  {table}: {q(f'SELECT COUNT(*) FROM {table}')[0][0]}")

    print("--- Games per season ---")
    for row in q("SELECT season, season_type, COUNT(*) FROM games GROUP BY season, season_type ORDER BY season, season_type"):
        print(f"  {row}")

    print("--- Referential sanity (expect 0, 0) ---")
    orphan_games = q("""
        SELECT COUNT(*) FROM box_scores b
        LEFT JOIN games g ON b.game_id = g.game_id WHERE g.game_id IS NULL
    """)[0][0]
    orphan_players = q("""
        SELECT COUNT(*) FROM box_scores b
        LEFT JOIN players p ON b.player_id = p.player_id WHERE p.player_id IS NULL
    """)[0][0]
    print(f"  orphaned box_scores (missing game): {orphan_games}")
    print(f"  orphaned box_scores (missing player): {orphan_players}")

    print("--- Traded-player spot check (players with >1 team_id in a season) ---")
    traded = q("""
        SELECT b.player_id, g.season, COUNT(DISTINCT b.team_id) AS n_teams
        FROM box_scores b JOIN games g ON b.game_id = g.game_id
        GROUP BY b.player_id, g.season
        HAVING COUNT(DISTINCT b.team_id) > 1
        ORDER BY n_teams DESC
        LIMIT 5
    """)
    for row in traded:
        print(f"  {row}")
    if not traded:
        print("  WARNING: no multi-team players found -- verify against a known trade manually")

    print("--- ts_pct sanity (expect ~0.50-0.65) ---")
    print(f"  {q('SELECT MIN(ts_pct), MAX(ts_pct), AVG(ts_pct) FROM season_stats WHERE games_played >= 20')[0]}")

    print("--- season_stats reconciliation (expect 0 mismatches) ---")
    mismatches = q("""
        SELECT COUNT(*) FROM (
            SELECT s.player_id, s.season, s.ppg, agg.avg_pts
            FROM season_stats s
            JOIN (
                SELECT b.player_id, g.season, AVG(b.points) AS avg_pts
                FROM box_scores b JOIN games g ON b.game_id = g.game_id
                GROUP BY b.player_id, g.season
            ) agg ON s.player_id = agg.player_id AND s.season = agg.season
            WHERE ABS(s.ppg - agg.avg_pts) > 0.01
        )
    """)[0][0]
    print(f"  mismatches: {mismatches}")

    con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="Run sanity checks instead of building")
    args = parser.parse_args()

    if args.verify:
        verify()
    else:
        build()


if __name__ == "__main__":
    main()
