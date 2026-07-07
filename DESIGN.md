# NBA RAG System — Design Doc

## 1. Project intent

A domain-specific RAG system for NBA stats, match analysis, and player comparisons — built solo, at zero cost, with the explicit goal of learning advanced RAG architecture rather than shipping the fastest possible MVP.

**Guiding principle:** don't let the LLM guess at anything it could instead look up or compute. NBA stats are precise, verifiable numbers — the main failure mode to design against is a confident, plausible, wrong number. Every architectural choice below routes a query to the cheapest, most reliable path that can actually answer it, and treats "LLM reasons freely over retrieved text" as a last resort, not the default.

**What this project is meant to teach:**
- Why naive "embed everything, retrieve top-k" RAG breaks down for structured/numeric domains
- Query routing and intent classification (agentic RAG)
- Hybrid retrieval: structured (SQL) + unstructured (vector) + computational (tool use)
- Grounding/verification as a first-class pipeline stage, not an afterthought
- Building a small evaluation harness for a domain where "correct" is checkable

**Constraints:** solo developer, $0 budget, optimizing for depth of understanding over speed of delivery.

---

## 2. Architecture overview

```
User query
    │
    ▼
Query understanding  (entity resolution + intent classification)
    │
    ▼
Router  (decides which path(s) below handle this query)
    │
    ├──────────────┬───────────────────┐
    ▼              ▼                   ▼
Structured DB   Vector store       Tool use
(SQL lookup)   (semantic search   (code execution
                on generated       for stat math)
                narrative text)
    │              │                   │
    └──────────────┴───────────────────┘
                   ▼
          Grounding check
   (verify every number in the draft
    response traces to a source value)
                   │
                   ▼
               Response
```

Data ingestion (pulling from free NBA APIs) feeds both the structured DB and the corpus used to build the vector store. It is a background/offline process, not part of the live query path.

---

## 3. Data sources

| Source | Role | Notes |
|---|---|---|
| [`nba_api`](https://github.com/swar/nba_api) | Primary structured source | Open-source (MIT) Python client wrapping stats.nba.com. Career stats, box scores, play-by-play, shot charts, and a live scoreboard endpoint. No API key required. `stats.nba.com` rate-limits aggressively — cache raw responses to disk during ingestion and expect Phase 0 to take real wall-clock time even for a static pull. |
| [balldontlie.io](https://www.balldontlie.io/) | Secondary/lightweight source | Free tier REST API. Simpler schema, useful for quick game/player/team lookups or as a fallback if `nba_api` scraping breaks. |
| Self-generated corpus | Vector store content | There is no good free source of licensable NBA commentary at scale. Instead, generate natural-language text (recaps, trend blurbs, player-of-the-week summaries) from your own structured data and embed that. Avoids scraping/ToS risk and is itself a useful RAG exercise. |

**Data scope decision:** ingest a **static historical snapshot of the 2 most recently completed full seasons** (not the current in-progress season). Rationale:
- A finished season is fixed ground truth — golden Q&A answers in the eval set (Section 8) never drift, which matters more here than realism from live data.
- Two seasons (vs. one) unlocks season-over-season comparison and trend queries ("has X improved since last year") at negligible added complexity — it's the same ingestion code path run twice.
- Recent-but-finished seasons keep player/team names aligned with current rosters for the generated narrative corpus, and avoid franchise relocation/rename edge cases.
- `live_state` intent routing can still be exercised without real live data: treat the most recent game in the snapshot as if in progress, or stub the path and note it's simulated. This preserves the architecture/routing lesson without requiring a live refresh pipeline (which is infra work, not a RAG lesson).

---

## 4. Data layer schema (SQLite or DuckDB)

Minimum viable schema to start ingestion against:

```sql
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
    team_id INTEGER,             -- team the player suited up for IN THIS GAME (handles mid-season trades)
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
    is_clutch_time BOOLEAN,      -- derived flag; requires play-by-play or nba_api's clutch-specific endpoints, not derivable from this row alone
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
```

Add indices on `box_scores(player_id)`, `box_scores(game_id)`, and `games(game_date)` once ingestion volume grows.

**Schema notes:**
- `box_scores.team_id` is required, not optional — `players.team_id` alone only reflects a player's latest team, so any player traded within the 2 ingested seasons would otherwise have no correct per-game team affiliation. Populate this at ingestion time from the box score response itself.
- `is_clutch_time` cannot be derived from box score totals alone (points/rebounds/etc. for the full game). Computing it correctly requires play-by-play data or `nba_api`'s dedicated clutch endpoints (e.g. `leaguedashplayerclutch`) — plan for this as a separate ingestion step in Phase 0, not a post-hoc flag on the box score row.

---

## 5. Component specs

### 5.1 Query understanding
- **Entity resolution:** build a gazetteer from `players.aliases` and `teams.aliases` (nicknames, common misspellings, "The Beard" → Harden). Fuzzy-match against it before anything reaches the LLM. This is more reliable than a trained NER model for a closed, enumerable entity set.
- **Temporal resolution:** parse relative time expressions ("this season," "last 10 games," "since the All-Star break") into concrete date ranges against `games.game_date`. Since data scope is now 2 fixed completed seasons, "this season" should resolve to the more recent of the two ingested seasons rather than a rolling current season.
- **Intent classification:** categorize each query into one of:
  - `stat_lookup` — a single fact ("how many points did X score last night")
  - `comparison` — two or more entities/spans ("X vs Y this season")
  - `computed_stat` — requires derived math ("true shooting %," "clutch differential")
  - `narrative` — needs explanation beyond raw numbers ("why has the team improved")
  - `live_state` — asking about a game in progress
  - `prediction` — asking about a future outcome

  Start with a small few-shot prompt for this; it doesn't need to be a trained classifier for v1.

### 5.2 Router
- v1: a simple rule table keyed on intent category (e.g. `stat_lookup`/`comparison`/`computed_stat` → structured DB (+ tool use if computed); `narrative` → structured DB + vector store; `live_state` → simulated live path, bypass everything else since there's no real live feed under the static data scope).
- v2 (stretch): let an LLM call make the routing decision directly, treating structured DB, vector store, and tool use as three callable tools it can invoke in combination.

### 5.3 Structured retrieval (text-to-SQL)
- Give the model the schema above and have it draft a SQL query, or start with hand-written parameterized query templates for the most common query shapes (single-player-season lookup, two-player comparison, team game log) before generalizing to free-form text-to-SQL.
- Every number returned downstream should be traceable to a specific row/query result — this is what makes the grounding check possible.

### 5.4 Vector store
- Embedding model: a local, free sentence-transformers model (no API cost).
- Store: Chroma or FAISS, both free and local.
- Corpus: generated recap/trend text (see Section 3), chunked per game or per week.

### 5.5 Tool use / computation
- For anything requiring arithmetic (percentages, differentials, rate stats), retrieve the raw numbers and execute a short Python/pandas snippet to compute the result rather than asking the LLM to do the math in text. This is the single highest-leverage technique for avoiding numeric hallucination in a stats domain.

### 5.6 Grounding check
- After a draft response is generated, extract any numeric claims from it and diff them against the structured source data/tool-use output before returning the response. Flag or regenerate on mismatch.

---

## 6. Tech stack (all free)

| Layer | Choice | Why |
|---|---|---|
| Language | Python | Best support for `nba_api`, pandas, embeddings |
| Structured store | SQLite or DuckDB | Zero-config, local, free |
| Vector store | Chroma (or FAISS) | Local, free, simple API |
| Embeddings | `sentence-transformers` | Local, no API cost |
| LLM | Claude API (free-tier credits) or a local model via Ollama | Decide early — affects latency/cost tradeoffs throughout |
| Orchestration | Plain Python, no framework initially | Avoid LangChain/etc. at first so you build and understand each piece yourself — that's the point of the project |

---

## 7. Phased roadmap

- **Phase 0 — Ingestion:** Pull the 2 most recently completed seasons via `nba_api`, populate the schema in Section 4 (including per-game `team_id` on `box_scores` and clutch-time data from play-by-play/clutch endpoints). Cache raw API responses to disk so you're not re-fetching during development.
- **Phase 1 — Structured-only retrieval:** Build text-to-SQL (or templated queries) against the DB. Get single-lookup and comparison queries working with no vector store at all. This phase alone teaches where standard RAG tutorials mislead you for tabular domains.
- **Phase 2 — Vector store + router:** Generate the narrative corpus, stand up Chroma, and build the router to decide between structured/vector paths.
- **Phase 3 — Tool use:** Add computed-stat handling via code execution.
- **Phase 4 — Grounding check:** Add the post-generation numeric verification step.
- **Phase 5 — Prediction module:** A classical ML model (logistic regression / gradient boosting) predicting **game winner / win probability** from team-level features already present in `season_stats` and `games` — no new ingestion required. Treated as a separate concern from the RAG loop, with retrieval used to explain predictions via similar historical matchups. Scoped to game-winner prediction specifically (not player-level stat-line prediction) since it fits the existing schema and the "explain via similar past games" retrieval pattern cleanly.
- **Phase 6 (stretch) — Live data + eval harness:** Optionally wire in the live scoreboard endpoint for `live_state` queries if extending beyond the static snapshot; build a golden Q&A eval set (see Section 8).

---

## 8. Evaluation plan

Since this domain has checkable ground truth, build a small eval set early rather than relying on vibes:
- A `golden_qa.jsonl` file of query → expected answer (or expected numeric value) pairs, covering each intent category.
- A numeric-accuracy metric: does the final response's claimed number match the DB/tool-use ground truth exactly?
- A routing-accuracy metric: did the router send each golden query down the intended path?
- Re-run this set after every phase to catch regressions.
- Because the data scope is a static 2-season snapshot, golden answers never go stale — the eval set can be written once against the ingested data and trusted indefinitely.

---

## 9. Suggested repo structure

```
nba-rag/
├── data/
│   ├── raw/                  # cached API responses (gitignored)
│   └── processed/
├── ingestion/
│   ├── fetch_nba_api.py
│   ├── build_db.py
│   └── generate_corpus.py    # produces narrative text for embedding
├── db/
│   ├── schema.sql
│   └── nba_stats.db          # gitignored
├── retrieval/
│   ├── query_understanding.py
│   ├── router.py
│   ├── structured_retrieval.py
│   ├── vector_retrieval.py
│   └── tool_use.py
├── grounding/
│   └── verify.py
├── eval/
│   ├── golden_qa.jsonl
│   └── run_eval.py
├── app.py                    # CLI entrypoint
├── requirements.txt
└── README.md
```

---

## 10. Open decisions to make before starting Phase 0

- Claude API vs. local model via Ollama for generation (affects cost, latency, and what you learn).
- SQLite vs. DuckDB for the structured store (DuckDB is friendlier for analytical/aggregate queries).
- How far to take the alias/gazetteer table before falling back to fuzzy string matching.
- Which 2 specific completed seasons to ingest (recommend the most recent 2 full seasons available at time of ingestion).
