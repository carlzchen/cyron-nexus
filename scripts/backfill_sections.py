"""Append 一、 / （一） sub-sections to documents parsed before sub-heading detection.

Documents without PDF bookmarks used to get chapter rows (第X节) only, so shareholder / officer /
customer pages were all routed as ``other`` and never extracted. Re-parsing a 500-page PDF takes
~30 minutes, so this rebuilds the tree from the page text already stored and *appends* the
missing sub-section rows. Existing rows keep their ids (chunks and doc_tables reference them).

    uv run --all-packages python scripts/backfill_sections.py            # dry run
    uv run --all-packages python scripts/backfill_sections.py --apply

Afterwards start a new project run; extraction (TASK_VERSION 3) picks the new sections up.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

from nexus_parse_worker.service.parsers import ParsedDoc, ParsedPage
from nexus_parse_worker.service.sections import (
    _fill_end_pages,
    _sections_from_titles,
)

PSQL = [
    "docker",
    "exec",
    "-i",
    "nexus-postgres-1",
    "psql",
    "-U",
    "postgres",
    "-d",
    "nexus",
    "-At",
    "-v",
    "ON_ERROR_STOP=1",
]

# Documents whose tree is chapters only: no row deeper than level 1.
CANDIDATES_SQL = """
SELECT document_id FROM sections WHERE is_deleted = 0
GROUP BY document_id HAVING max(level) = 1
"""


def psql(sql: str) -> str:
    return subprocess.run(PSQL, input=sql, capture_output=True, text=True, check=True).stdout  # noqa: S603


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def backfill(document_id: str) -> tuple[int, str]:
    pages_json = psql(
        "SELECT coalesce(json_agg(json_build_object('n', page_no, 't', coalesce(text, '')) ORDER BY page_no), '[]')"
        f" FROM pages WHERE document_id = '{document_id}' AND is_deleted = 0"
    )
    pages = [ParsedPage(page_no=row["n"], text=row["t"]) for row in json.loads(pages_json)]
    nodes = _sections_from_titles(ParsedDoc(pages=pages))
    if not any(node.level > 1 for node in nodes):
        return 0, ""
    _fill_end_pages(nodes, max(page.page_no for page in pages))

    existing = json.loads(
        psql(
            "SELECT coalesce(json_agg(json_build_object('id', id, 'title', title, 'start', start_page,"
            " 'ordinal', ordinal, 'org', org_id)), '[]')"
            f" FROM sections WHERE document_id = '{document_id}' AND is_deleted = 0"
        )
    )
    chapters = {(row["title"], row["start"]): row["id"] for row in existing}
    org = existing[0]["org"] if existing else None
    next_ordinal = max((row["ordinal"] for row in existing), default=-1) + 1

    ids: dict[int, str] = {}  # new-tree ordinal -> sections.id (existing chapter or new row)
    statements: list[str] = []
    for node in nodes:
        if node.level == 1:
            chapter_id = chapters.get((node.title, node.start_page))
            if chapter_id is not None:
                ids[node.ordinal] = chapter_id
            continue
        parent_id = ids.get(node.parent_ordinal) if node.parent_ordinal is not None else None
        if parent_id is None:
            continue  # chapter row not found (title differs from the stored tree): leave it alone
        new_id = psql("SELECT gen_random_uuid()").strip()
        ids[node.ordinal] = new_id
        statements.append(
            "INSERT INTO sections (id, org_id, document_id, parent_id, ordinal, level, start_page, end_page,"
            " title, path, kind, is_deleted, created_by, updated_by, created_at, updated_at) VALUES ("
            f"'{new_id}', {literal(org) if org else 'NULL'}, '{document_id}', '{parent_id}', {next_ordinal},"
            f" {node.level}, {node.start_page}, {node.end_page}, {literal(node.title[:500])},"
            f" {literal(node.path[:2000])}, '{node.kind}', 0, 'svc:backfill-sections', 'svc:backfill-sections',"
            " now(), now());"
        )
        next_ordinal += 1
    return len(statements), "\n".join(statements)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the rows (default: dry run)")
    parser.add_argument("--document", action="append", default=None, help="limit to these document ids")
    args = parser.parse_args()

    documents = args.document or [line for line in psql(CANDIDATES_SQL).splitlines() if line]
    total = 0
    for document_id in documents:
        count, sql = backfill(document_id)
        if not count:
            continue
        total += count
        print(f"{document_id}: +{count} sub-sections")
        if args.apply:
            psql("BEGIN;\n" + sql + "\nCOMMIT;")
    print(
        f"{'applied' if args.apply else 'dry run'}: {total} rows across {len(documents)} candidate documents"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
