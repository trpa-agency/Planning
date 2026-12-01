"""F37: delete a special designation row that duplicates another row in the same district.

WCTAP_034 Crystal Bay has two identical rows, 441 and 517. Row 517 was created on
2026-11-20 at 23:51:47, the same second as the accidental duplicate 035 shape and its 28
copied use rows (E03). This script:

1. Checks the connection is the QA edit version (writes only).
2. Finds both rows by GlobalID and confirms their OBJECTIDs, that they share a district,
   and that every compared field matches.
3. Saves both rows to rows_before.csv.
4. With run.write_to_db true: deletes the duplicate by GlobalID and verifies inside the
   edit session that the kept row remains and the table lost exactly one row. Any failed
   check aborts the edit session and saves nothing.

Rerunning after the delete stops at step 2 because the duplicate is gone.

Dry run by default. Run from any folder:
    python Zoning/scripts/f37_delete_duplicate_designation.py [--config config.yaml]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import arcpy  # noqa: E402

from src import io, sde  # noqa: E402
from src.values import same  # noqa: E402


def check(config: dict, log) -> dict:
    f37 = config["f37"]
    table = sde.dataset_path(config, f37["table"])
    key = config["keys"][f37["table"]]
    fields = list(f37["compare_fields"])
    wanted = {"delete": f37["delete"], "keep": f37["keep"]}
    guids = [sde.norm_guid(w["globalid"]) for w in wanted.values()]
    found = {sde.norm_guid(r["GlobalID"]): r for r in sde.rows(table, ["OID@", "GlobalID", key] + fields, sde.sql_in("GlobalID", guids))}

    rows = {}
    for role, w in wanted.items():
        row = found.get(sde.norm_guid(w["globalid"]))
        if row is None:
            raise sde.GuardError(f"{role} row {w['globalid']} not found (already deleted?).")
        if row["OID@"] != int(w["objectid"]):
            raise sde.GuardError(f"{role} row has OBJECTID {row['OID@']}, expected {w['objectid']}.")
        rows[role] = row
    if rows["delete"][key] != rows["keep"][key]:
        raise sde.GuardError(f"Rows are in different districts: {rows['delete'][key]} and {rows['keep'][key]}.")
    differ = [f for f in fields if not same(rows["delete"][f], rows["keep"][f], f)]
    if differ:
        raise sde.GuardError(f"Rows differ in {differ}; not a duplicate.")
    log.info("Duplicate confirmed in %s: delete OBJECTID %s, keep OBJECTID %s (%s)",
             rows["keep"][key], rows["delete"]["OID@"], rows["keep"]["OID@"],
             ", ".join(f"{f}={rows['keep'][f]!r}" for f in fields))
    return {"table": table, "key": key, "fields": fields, "rows": rows}


def apply(config: dict, p: dict, log) -> None:
    table = p["table"]
    drop = sde.norm_guid(p["rows"]["delete"]["GlobalID"])
    keep = sde.norm_guid(p["rows"]["keep"]["GlobalID"])
    before = sde.count(table)
    versioned = sde.is_versioned(table)
    log.info("Starting edit session (multiuser_mode=%s)", versioned)
    with arcpy.da.Editor(sde.workspace(config), multiuser_mode=versioned):
        deleted = 0
        with arcpy.da.UpdateCursor(table, ["GlobalID"], sde.sql_in("GlobalID", [drop])) as cursor:
            for _ in cursor:
                cursor.deleteRow()
                deleted += 1
        if deleted != 1:
            raise sde.GuardError(f"Deleted {deleted} rows, expected 1.")
        if sde.count(table, sde.sql_in("GlobalID", [keep])) != 1:
            raise sde.GuardError("The kept row is missing after the delete.")
        after = sde.count(table)
        if after != before - 1:
            raise sde.GuardError(f"Row count went from {before} to {after}, expected {before - 1}.")
        log.info("Deleted 1 row; %s rows to %s. Verified; saving.", before, after)


def main() -> int:
    args = io.parse_args(__doc__.splitlines()[0])
    config = io.load_config(args.config)
    stamp = io.timestamp()
    log = io.get_logger("f37_delete_duplicate_designation", config, stamp)
    write = bool(config["run"]["write_to_db"])
    log.info("Config: %s", config["_path"])
    log.info("Mode: %s", "WRITE" if write else "dry run")
    try:
        sde.check_version(config, log, for_write=write)
        p = check(config, log)
        out = io.run_folder(config, "f37", stamp)
        cols = ["OID@", "GlobalID", p["key"]] + p["fields"]
        sde.write_csv(out / "rows_before.csv", list(p["rows"].values()), cols)
        log.info("Saved rows: %s", out / "rows_before.csv")
        if not write:
            log.info("Dry run complete. Set run.write_to_db to true to delete.")
            return 0
        apply(config, p, log)
    except sde.GuardError as err:
        log.error("Stopped: %s", err)
        return 1
    log.info("F37 complete. Rerun the snapshot to confirm.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
