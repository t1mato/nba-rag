"""CLI entrypoint -- type an NBA stats question, get a grounded answer.

Phase 1: structured-only retrieval. Every number comes directly from
db/nba_stats.duckdb; there's no LLM and no vector store yet.
"""
import sys
from pathlib import Path

import duckdb

from retrieval import query_understanding as qu
from retrieval import router

DB_PATH = Path(__file__).resolve().parent / "db" / "nba_stats.duckdb"


def main():
    if not DB_PATH.exists():
        print(f"Database not found at {DB_PATH}. Run ingestion/fetch_nba_api.py and ingestion/build_db.py first.")
        sys.exit(1)

    con = duckdb.connect(str(DB_PATH), read_only=True)
    gaz = qu.Gazetteer.load(con)

    print("NBA RAG -- Phase 1 (structured retrieval only). Type a question, or 'quit' to exit.")
    while True:
        try:
            question = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not question:
            continue
        if question.lower() in ("quit", "exit"):
            break
        print(router.answer_question(con, gaz, question))


if __name__ == "__main__":
    main()
