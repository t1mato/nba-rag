"""Fetch and disk-cache raw nba_api responses for Phase 0 ingestion.

Safe to interrupt and re-run at any point: every already-cached file
short-circuits before any HTTP call, so a killed run just resumes.
"""
import argparse
import json
import random
import time
from pathlib import Path

import requests
from nba_api.stats.endpoints import (
    boxscoretraditionalv3,
    commonallplayers,
    leaguedashplayerclutch,
    leaguegamelog,
)
from nba_api.stats.static import teams as static_teams
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential
from tqdm import tqdm

RETRYABLE_EXCEPTIONS = (requests.exceptions.RequestException, json.JSONDecodeError)

RAW_DIR = Path(__file__).resolve().parent.parent / "data" / "raw"
FAILED_LOG = RAW_DIR / "_failed.txt"
SEASON_TYPES = ["Regular Season", "Playoffs", "PlayIn"]

BASE_DELAY = 0.6
JITTER = 0.4


def _sleep():
    time.sleep(BASE_DELAY + random.uniform(0, JITTER))


def _slug(season_type: str) -> str:
    return season_type.lower().replace(" ", "")


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=2, min=2, max=32),
    retry=retry_if_exception_type(RETRYABLE_EXCEPTIONS),
    reraise=True,
)
def _call(endpoint_cls, **kwargs):
    return endpoint_cls(timeout=30, **kwargs)


def _log_failure(key: str, error: Exception):
    FAILED_LOG.parent.mkdir(parents=True, exist_ok=True)
    with FAILED_LOG.open("a") as f:
        f.write(f"{key}\t{error}\n")


def cached_json(path: Path, fetch_fn, failure_key: str):
    """Return cached JSON at path, or fetch via fetch_fn, cache it, and return it.

    Returns None (and logs to FAILED_LOG) if the fetch ultimately fails,
    rather than aborting the whole run.
    """
    if path.exists():
        return json.loads(path.read_text())
    try:
        data = fetch_fn()
    except Exception as e:
        _log_failure(failure_key, e)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    _sleep()
    return data


def fetch_teams():
    path = RAW_DIR / "static" / "teams.json"
    if path.exists():
        return
    data = static_teams.get_teams()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def fetch_players():
    """Full historical player_id -> name lookup, fetched once regardless of season.

    is_only_current_season=1 does NOT mean "on this season's roster" -- verified
    empirically it returns a much smaller, inconsistent subset unrelated to the
    season param. Use is_only_current_season=0 (full history, one call) purely as
    a name/ID lookup; team_id/is_active/position are derived from ingested
    box_scores instead, which is trade-safe and already authoritative.
    """
    path = RAW_DIR / "players" / "commonallplayers_all.json"

    def _fetch():
        # season param is required by the endpoint but doesn't affect results when
        # is_only_current_season=0 (verified empirically) -- any value works.
        ep = _call(commonallplayers.CommonAllPlayers, season="2025-26", is_only_current_season=0)
        return ep.get_normalized_dict()["CommonAllPlayers"]

    return cached_json(path, _fetch, "players:all")


def fetch_games(season: str, season_type: str):
    path = RAW_DIR / "games" / f"leaguegamelog_{season}_{_slug(season_type)}.json"

    def _fetch():
        ep = _call(leaguegamelog.LeagueGameLog, season=season, season_type_all_star=season_type)
        return ep.get_normalized_dict()["LeagueGameLog"]

    return cached_json(path, _fetch, f"games:{season}:{season_type}")


def fetch_boxscore(season: str, game_id: str):
    """Cache the raw nested response (get_dict()), not get_normalized_dict() --
    BoxScoreTraditionalV3 uses the newer nba.cloud response shape
    (boxScoreTraditional.homeTeam/awayTeam.players[].statistics), and
    get_normalized_dict() returns {} for it (verified against v1.11.4).
    """
    path = RAW_DIR / "boxscores" / season / f"boxscoretraditionalv3_{game_id}.json"

    def _fetch():
        ep = _call(boxscoretraditionalv3.BoxScoreTraditionalV3, game_id=game_id)
        return ep.get_dict()

    return cached_json(path, _fetch, f"boxscore:{season}:{game_id}")


def fetch_clutch(season: str, season_type: str):
    path = RAW_DIR / "clutch" / f"leaguedashplayerclutch_{season}_{_slug(season_type)}.json"

    def _fetch():
        ep = _call(
            leaguedashplayerclutch.LeagueDashPlayerClutch,
            season=season,
            season_type_all_star=season_type,
        )
        return ep.get_normalized_dict()["LeagueDashPlayerClutch"]

    return cached_json(path, _fetch, f"clutch:{season}:{season_type}")


def run_season(season: str):
    fetch_teams()
    fetch_players()

    game_ids = set()
    for season_type in SEASON_TYPES:
        rows = fetch_games(season, season_type) or []
        game_ids.update(row["GAME_ID"] for row in rows)

    for game_id in tqdm(sorted(game_ids), desc=f"box scores {season}"):
        fetch_boxscore(season, game_id)

    for season_type in SEASON_TYPES:
        fetch_clutch(season, season_type)


def retry_failed():
    """Re-attempt whatever is logged in _failed.txt, then clear entries that succeed."""
    if not FAILED_LOG.exists():
        print("No failures logged.")
        return

    lines = [l.strip() for l in FAILED_LOG.read_text().splitlines() if l.strip()]
    keys = {line.split("\t", 1)[0] for line in lines}
    FAILED_LOG.unlink()

    for key in tqdm(sorted(keys), desc="retrying failures"):
        parts = key.split(":")
        kind = parts[0]
        if kind == "players":
            fetch_players()
        elif kind == "games":
            fetch_games(parts[1], parts[2])
        elif kind == "boxscore":
            fetch_boxscore(parts[1], parts[2])
        elif kind == "clutch":
            fetch_clutch(parts[1], parts[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", help="e.g. 2023-24")
    parser.add_argument("--retry-failed", action="store_true", help="Re-attempt logged failures")
    args = parser.parse_args()

    if args.retry_failed:
        retry_failed()
        return

    if not args.season:
        parser.error("--season is required unless --retry-failed is passed")

    run_season(args.season)


if __name__ == "__main__":
    main()
