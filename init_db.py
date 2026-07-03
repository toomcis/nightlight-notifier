#!/usr/bin/env python3
"""
init_db.py — build (or rebuild) ratings.db from a CSV file.

Usage:
    python3 init_db.py ratings.csv ratings.db

CSV format (header required), minimal:
    perk_name,rating
    Windows of Opportunity,S
    Tinkerer,C
    Call of Brine,B
    ...

You can add extra columns (perk_id, notes, killer/survivor, patch, whatever) -
they'll all be stored; the app only reads the columns you point it at via
RATING_TABLE / RATING_MATCH_COLUMN / RATING_VALUE_COLUMN.

Re-running this script replaces the table entirely with the CSV's contents,
so the CSV is your source of truth - edit it and re-run to update ratings.
"""

import csv
import sqlite3
import sys


def main():
    if len(sys.argv) != 3:
        print("Usage: python3 init_db.py <ratings.csv> <ratings.db>")
        sys.exit(1)

    csv_path, db_path = sys.argv[1], sys.argv[2]

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        if not fieldnames:
            print("CSV has no header row.")
            sys.exit(1)
        rows = list(reader)

    if not rows:
        print("CSV has no data rows.")
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE IF EXISTS ratings")
    cols_sql = ", ".join(f'"{c}" TEXT' for c in fieldnames)
    conn.execute(f"CREATE TABLE ratings ({cols_sql})")

    placeholders = ", ".join("?" for _ in fieldnames)
    conn.executemany(
        f"INSERT INTO ratings ({', '.join(fieldnames)}) VALUES ({placeholders})",
        [[row[c] for c in fieldnames] for row in rows],
    )
    conn.commit()
    conn.close()

    print(f"Wrote {len(rows)} rows into {db_path} (table 'ratings', columns: {fieldnames})")


if __name__ == "__main__":
    main()
