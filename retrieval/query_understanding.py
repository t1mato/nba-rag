"""Turn a natural-language question into resolved entities + an intent label.

Deliberately has no LLM in it. Entity resolution uses fuzzy string matching
against the closed, enumerable set of player/team names already in the DB --
more reliable than a trained NER model for a fixed vocabulary like this one
(see DESIGN.md 5.1). Season/stat/intent extraction is plain keyword and regex
matching: there are only a handful of question shapes in Phase 1, so pattern
matching is simpler and more debuggable than reaching for a model.
"""
import re
import unicodedata
from dataclasses import dataclass, field

from rapidfuzz import fuzz, process

MATCH_THRESHOLD = 65     # below this score, refuse to guess -- return "not found" instead
AMBIGUITY_MARGIN = 0.5   # only true ties (e.g. three different "Luka"s all scoring exactly
                         # the same) fall back to the points tiebreak -- a clear string-match
                         # winner (e.g. "Anthony Davis" at 90 vs "Anthony Edwards" at 85.5)
                         # must never be overridden just because a wider margin still had
                         # "Edwards" tied with the DB names of many other unrelated players

SEASONS = ["2023-24", "2024-25", "2025-26"]

STAT_KEYWORDS = {
    "points": "ppg", "ppg": "ppg", "scoring": "ppg",
    "rebounds": "rpg", "rpg": "rpg", "boards": "rpg",
    "assists": "apg", "apg": "apg", "dimes": "apg",
    "true shooting": "ts_pct", "ts%": "ts_pct", "ts_pct": "ts_pct", "efficiency": "ts_pct",
}

COMPARISON_WORDS = re.compile(r"\bcompare\b|\bvs\.?\b|\bversus\b", re.IGNORECASE)
SEASON_PATTERN = re.compile(r"(20\d{2}-\d{2})")


def _norm(s: str) -> str:
    """Lowercase + strip accents, e.g. 'Jokić' -> 'jokic', so typed queries
    without special characters still match."""
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()


@dataclass
class Gazetteer:
    """The closed vocabulary we fuzzy-match against, loaded once from the DB."""
    player_names: list
    player_ids: list
    player_points: dict   # player_id -> total career points, used only as a tiebreaker
    team_names: list
    team_ids: list

    @classmethod
    def load(cls, con):
        players = con.execute("SELECT player_id, full_name FROM players").fetchall()
        points = dict(con.execute("SELECT player_id, SUM(points) FROM box_scores GROUP BY player_id").fetchall())
        teams = con.execute("SELECT team_id, full_name FROM teams").fetchall()
        return cls(
            player_names=[p[1] for p in players],
            player_ids=[p[0] for p in players],
            player_points=points,
            team_names=[t[1] for t in teams],
            team_ids=[t[0] for t in teams],
        )


def _best_candidates(text: str, names: list, ids: list) -> list:
    """Fuzzy-match text against names, returning all candidates tied for best
    (within AMBIGUITY_MARGIN of the top score), best first. Empty if nothing
    clears MATCH_THRESHOLD -- an unresolved entity should never be guessed at.
    """
    norm_text = _norm(text)
    norm_names = [_norm(n) for n in names]
    matches = process.extract(norm_text, norm_names, scorer=fuzz.WRatio, limit=10)
    if not matches or matches[0][1] < MATCH_THRESHOLD:
        return []
    top_score = matches[0][1]
    tied = [m for m in matches if top_score - m[1] <= AMBIGUITY_MARGIN]
    seen, candidates = set(), []
    for norm_name, score, _ in tied:
        idx = norm_names.index(norm_name)
        if ids[idx] in seen:
            continue
        seen.add(ids[idx])
        candidates.append((ids[idx], names[idx], score))
    return candidates


def resolve_player(text: str, gaz: Gazetteer):
    """Returns (player_id, full_name, score) or None. Ties broken by total
    career points in our dataset -- e.g. 'luka' fuzzy-matches both Luka
    Dončić and bench player Luka Garza at a similar string-similarity score,
    but Dončić has scored ~8x more points, which is a much better signal for
    who a question is actually about than the raw string match alone.
    """
    candidates = _best_candidates(text, gaz.player_names, gaz.player_ids)
    if not candidates:
        return None
    if len(candidates) > 1:
        candidates.sort(key=lambda c: gaz.player_points.get(c[0], 0), reverse=True)
    return candidates[0]


def resolve_team(text: str, gaz: Gazetteer):
    """Returns (team_id, full_name, score) or None."""
    candidates = _best_candidates(text, gaz.team_names, gaz.team_ids)
    return candidates[0] if candidates else None


def resolve_players_for_comparison(text: str, gaz: Gazetteer) -> list:
    """Split on comparison connectors ('vs', 'versus', 'and') and resolve each
    side separately -- a single fuzzy-match call against the whole sentence
    only ever returns ONE best match, so finding two named players requires
    looking at sub-spans of the text instead of the text as a whole.
    """
    parts = re.split(r"\bvs\.?\b|\bversus\b", text, flags=re.IGNORECASE)
    if len(parts) < 2:
        # fall back to splitting on "and", dropping the leading "compare" keyword
        stripped = re.sub(r"\bcompare\b", "", text, flags=re.IGNORECASE)
        parts = re.split(r"\band\b", stripped, flags=re.IGNORECASE)

    resolved = []
    seen_ids = set()
    for part in parts:
        match = resolve_player(part, gaz)
        if match and match[0] not in seen_ids:
            resolved.append(match)
            seen_ids.add(match[0])
    return resolved


def extract_season(text: str):
    """Explicit '2023-24'-style strings win; otherwise a few relative phrases
    map onto our 3 ingested seasons. Returns None if nothing matches, and the
    caller decides what "no season specified" should mean.
    """
    match = SEASON_PATTERN.search(text)
    if match:
        return match.group(1)
    lowered = text.lower()
    if "this season" in lowered or "current season" in lowered:
        return SEASONS[-1]
    if "last season" in lowered or "previous season" in lowered:
        return SEASONS[-2]
    return None


def extract_stat(text: str):
    """Returns a season_stats column name (ppg/rpg/apg/ts_pct) or None if no
    stat keyword is present -- callers should show all stats in that case
    rather than guessing which one was meant.
    """
    lowered = text.lower()
    for keyword, column in STAT_KEYWORDS.items():
        if keyword in lowered:
            return column
    return None


@dataclass
class Understanding:
    intent: str                 # "comparison" | "stat_lookup" | "team_game_log" | "unresolved"
    players: list = field(default_factory=list)   # list of (player_id, full_name, score)
    team: tuple = None                             # (team_id, full_name, score) or None
    season: str = None
    stat: str = None


def understand(question: str, gaz: Gazetteer) -> Understanding:
    season = extract_season(question)
    stat = extract_stat(question)

    if COMPARISON_WORDS.search(question):
        players = resolve_players_for_comparison(question, gaz)
        if len(players) >= 2:
            return Understanding(intent="comparison", players=players[:2], season=season, stat=stat)

    player = resolve_player(question, gaz)
    team = resolve_team(question, gaz)

    # A question can coincidentally string-match some unrelated player name
    # (e.g. "warriors" partially resembles "Tari Eason" letter-for-letter
    # enough to clear MATCH_THRESHOLD). Whichever entity matched more
    # strongly is the one the question is actually about -- a player match
    # should never win by default just for being checked first.
    if player and team:
        if team[2] > player[2]:
            return Understanding(intent="team_game_log", team=team, season=season, stat=stat)
        return Understanding(intent="stat_lookup", players=[player], season=season, stat=stat)
    if player:
        return Understanding(intent="stat_lookup", players=[player], season=season, stat=stat)
    if team:
        return Understanding(intent="team_game_log", team=team, season=season, stat=stat)
    return Understanding(intent="unresolved", season=season, stat=stat)
