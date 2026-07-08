"""Parameterized SQL query templates -- the actual "structured retrieval" path.

Every value returned here comes straight out of a database row via a
parameterized query (values are passed separately from the SQL string, never
string-concatenated -- that's what prevents SQL injection, and it's also
exactly what makes every number traceable back to a real row). Nothing in
this file is generated or paraphrased by a model: for questions with one
exact numeric answer, this is the whole point of Phase 1.
"""


def player_season_stats(con, player_id: int, season: str = None):
    """All season_stats rows for a player, optionally filtered to one season."""
    if season:
        return con.execute(
            """SELECT season, games_played, ppg, rpg, apg, ts_pct
               FROM season_stats WHERE player_id = ? AND season = ? ORDER BY season""",
            [player_id, season],
        ).fetchall()
    return con.execute(
        """SELECT season, games_played, ppg, rpg, apg, ts_pct
           FROM season_stats WHERE player_id = ? ORDER BY season""",
        [player_id],
    ).fetchall()


def compare_players(con, player_id_a: int, player_id_b: int, season: str = None):
    """season_stats rows for two players side by side, optionally one season."""
    if season:
        return con.execute(
            """SELECT player_id, season, games_played, ppg, rpg, apg, ts_pct
               FROM season_stats WHERE player_id IN (?, ?) AND season = ? ORDER BY player_id""",
            [player_id_a, player_id_b, season],
        ).fetchall()
    return con.execute(
        """SELECT player_id, season, games_played, ppg, rpg, apg, ts_pct
           FROM season_stats WHERE player_id IN (?, ?) ORDER BY player_id, season""",
        [player_id_a, player_id_b],
    ).fetchall()


def team_game_log(con, team_id: int, season: str = None, limit: int = 10):
    """A team's games, most recent first. The W/L + opponent split is computed
    in Python from home/away scores already in the row -- still just reading
    real values, not generating anything.
    """
    query = """
        SELECT game_id, game_date, season, season_type, home_team_id, away_team_id, home_score, away_score
        FROM games
        WHERE (home_team_id = ? OR away_team_id = ?)
    """
    params = [team_id, team_id]
    if season:
        query += " AND season = ?"
        params.append(season)
    query += " ORDER BY game_date DESC LIMIT ?"
    params.append(limit)
    rows = con.execute(query, params).fetchall()

    log = []
    for game_id, game_date, season_, season_type, home_id, away_id, home_score, away_score in rows:
        is_home = home_id == team_id
        team_score = home_score if is_home else away_score
        opp_score = away_score if is_home else home_score
        log.append({
            "game_id": game_id,
            "game_date": game_date,
            "season": season_,
            "season_type": season_type,
            "opponent_id": away_id if is_home else home_id,
            "team_score": team_score,
            "opp_score": opp_score,
            "result": "W" if team_score > opp_score else "L",
        })
    return log
