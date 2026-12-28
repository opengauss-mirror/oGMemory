"""Lexical ordering of an authorized, current-content candidate pool."""

import sqlite3
from contextlib import closing
from itertools import islice

from core.default_lexical_analyzer import DefaultLexicalAnalyzer
from core.lexical import DEFAULT_MAX_QUERY_TERMS


def lexical_ranking(query, hits, bodies):
    analyzer = DefaultLexicalAnalyzer()
    terms = islice(dict.fromkeys(analyzer.analyze_query(query)), DEFAULT_MAX_QUERY_TERMS)
    expression = " OR ".join(f'"{term}"' for term in terms)
    if not expression:
        return []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE candidates USING fts5(terms)")
        db.executemany("INSERT INTO candidates(rowid,terms) VALUES (?,?)", [
            (index + 1, " ".join(analyzer.analyze_document(bodies[id(hit)].content_excerpt)))
            for index, hit in enumerate(hits)
        ])
        return [hits[row[0] - 1] for row in db.execute(
            "SELECT rowid FROM candidates WHERE candidates MATCH ? ORDER BY rank,rowid", (expression,)
        )]
