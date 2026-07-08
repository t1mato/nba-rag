-- Core entities
CREATE TABLE players (
    player_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    aliases TEXT,              -- JSON array of nicknames/misspellings
    team_id INTEGER,           -- player's most recent/current team
    position TEXT,
    is_active BOOLEAN
);

CREATE TABLE teams (
    team_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    abbreviation TEXT,
    aliases TEXT                -- JSON array, e.g. "Warriors" / "Dubs"
);

CREATE TABLE games (
    game_id TEXT PRIMARY KEY,
    game_date DATE,
    season TEXT,
    season_type TEXT,           -- Regular Season | Playoffs | PlayIn
    home_team_id INTEGER,
    away_team_id INTEGER,
    home_score INTEGER,
    away_score INTEGER,
    status TEXT                 -- scheduled | live | final
);

-- Per-player, per-game box score line
CREATE TABLE box_scores (
    game_id TEXT,
    player_id INTEGER,
    team_id INTEGER,             -- team the player suited up for IN THIS GAME (handles mid-season trades);
                                  -- populated from the box score response itself, never backfilled from players.team_id
    minutes REAL,
    points INTEGER,
    rebounds INTEGER,
    assists INTEGER,
    steals INTEGER,
    blocks INTEGER,
    turnovers INTEGER,
    fg_made INTEGER, fg_attempted INTEGER,
    three_made INTEGER, three_attempted INTEGER,
    ft_made INTEGER, ft_attempted INTEGER,
    is_clutch_time BOOLEAN,      -- proxy: TRUE if final margin <= 5 pts and player logged minutes; see build_db.py
    PRIMARY KEY (game_id, player_id)
);

-- Season-level aggregates (pre-computed for fast lookups)
CREATE TABLE season_stats (
    player_id INTEGER,
    season TEXT,
    games_played INTEGER,
    ppg REAL, rpg REAL, apg REAL,
    ts_pct REAL,                 -- true shooting %
    PRIMARY KEY (player_id, season)
);

CREATE INDEX idx_box_scores_player ON box_scores(player_id);
CREATE INDEX idx_box_scores_game ON box_scores(game_id);
CREATE INDEX idx_games_date ON games(game_date);
