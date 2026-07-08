"""Routes a resolved Understanding to the matching structured_retrieval call
and formats a plain-text answer.

In later phases this is where the vector store and tool-use paths get added
as extra options (DESIGN.md 5.2). For Phase 1 there's only one path -- the
structured DB -- so "routing" is really just picking which query template
matches the detected intent.
"""
from . import query_understanding as qu
from . import structured_retrieval as sr


def _team_name(con, team_id: int) -> str:
    row = con.execute("SELECT full_name FROM teams WHERE team_id = ?", [team_id]).fetchone()
    return row[0] if row else f"Team {team_id}"


def answer_question(con, gaz: qu.Gazetteer, question: str) -> str:
    understanding = qu.understand(question, gaz)
    season_suffix = f" in {understanding.season}" if understanding.season else ""

    if understanding.intent == "unresolved":
        return "I couldn't find a player or team matching that question -- try being more specific with a name."

    if understanding.intent == "stat_lookup":
        player_id, name, _ = understanding.players[0]
        rows = sr.player_season_stats(con, player_id, understanding.season)
        if not rows:
            return f"No stats found for {name}{season_suffix}."
        lines = [f"{name}:"]
        for season, gp, ppg, rpg, apg, ts in rows:
            lines.append(f"  {season}: {gp} GP, {ppg:.1f} PPG, {rpg:.1f} RPG, {apg:.1f} APG, {ts:.3f} TS%")
        return "\n".join(lines)

    if understanding.intent == "comparison":
        (id_a, name_a, _), (id_b, name_b, _) = understanding.players
        rows = sr.compare_players(con, id_a, id_b, understanding.season)
        if not rows:
            return f"No overlapping stats found for {name_a} and {name_b}{season_suffix}."
        names = {id_a: name_a, id_b: name_b}
        lines = [f"Comparing {name_a} vs {name_b}:"]
        for player_id, season, gp, ppg, rpg, apg, ts in rows:
            lines.append(f"  {names[player_id]} ({season}): {gp} GP, {ppg:.1f} PPG, {rpg:.1f} RPG, {apg:.1f} APG, {ts:.3f} TS%")
        return "\n".join(lines)

    if understanding.intent == "team_game_log":
        team_id, name, _ = understanding.team
        games = sr.team_game_log(con, team_id, understanding.season)
        if not games:
            return f"No games found for {name}{season_suffix}."
        lines = [f"{name} recent games:"]
        for g in games:
            opp_name = _team_name(con, g["opponent_id"])
            lines.append(f"  {g['game_date']} ({g['season_type']}): {g['result']} {g['team_score']}-{g['opp_score']} vs {opp_name}")
        return "\n".join(lines)

    return "Unhandled intent."
