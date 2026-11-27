#!/usr/bin/env python3
"""Compare every public Chatwoot table's column and row counts across two containers."""

import argparse
import subprocess
import sys


def query(container, sql):
    return subprocess.check_output(
        ["docker", "exec", container, "psql", "-U", "postgres", "-d", "chatwoot_production", "-At", "-c", sql],
        text=True,
    ).strip()


def snapshot(container):
    names = query(container, """SELECT table_name FROM information_schema.tables
        WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name""").splitlines()
    result = {}
    for name in names:
        literal = name.replace("'", "''")
        identifier = name.replace('"', '""')
        columns = int(query(container, f"SELECT count(*) FROM information_schema.columns "
                                       f"WHERE table_schema='public' AND table_name='{literal}'"))
        rows = int(query(container, f'SELECT count(*) FROM public."{identifier}"'))
        result[name] = (columns, rows)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_container")
    parser.add_argument("restored_container")
    args = parser.parse_args()
    source = snapshot(args.source_container)
    restored = snapshot(args.restored_container)
    print(f"source: {len(source)} tables / {sum(columns for columns, _ in source.values())} columns")
    print(f"restore: {len(restored)} tables / {sum(columns for columns, _ in restored.values())} columns")
    differences = 0
    for name in sorted(source.keys() | restored.keys()):
        if source.get(name) != restored.get(name):
            print(f"DIFF {name}: source={source.get(name)} restore={restored.get(name)}")
            differences += 1
    if differences:
        print(f"{differences} table differences", file=sys.stderr)
        sys.exit(1)
    print("all table column and row counts match")


if __name__ == "__main__":
    main()
