"""E02: fill the use table of a split-off district from its parent district.

Alyssa split WCTAP_048 Incline Village Tourist into WCTAP_048 and WCTAP_048_TC (the Town
Center part) and added the four residential rows that differ. The rest of the
WCTAP_048_TC table should be every WCTAP_048 use she did not already add. This script:

1. Checks the connection is the QA edit version (writes only).
2. Confirms both districts exist and reports their acres and any overlap between them.
3. Reads both use tables. A source use whose name already appears in the target is
   skipped, so her rows stay as she entered them. Stops if a use name repeats in the
   source, or if the target row count is not `e02.expected_target_rows`.
4. Lists the source and target special designations. Copies the source ones only when
   `e02.copy_special_designation` is true.
5. Writes to_copy.csv, skipped.csv, target_before.csv, and special_designation.csv.
6. With run.write_to_db true: inserts the rows in one edit session and verifies the
   counts and that no use name repeats in the target. Any failed check aborts the edit
   session and saves nothing.

Rerunning after a write finds nothing to copy and changes nothing.

Dry run by default. Run from any folder:
    python Zoning/scripts/e02_copy_use_table.py [--config config.yaml]
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import arcpy  # noqa: E402

from src import io, sde  # noqa: E402
from src.values import use_key  # noqa: E402

SD_FIELDS = ["SPECIAL_DESIGNATION", "PLAN_TYPE", "NOTES"]


def district_shapes(config: dict, zoning_ids: list[str], log) -> dict:
    """Return {zoning_id: (description, merged shape)}; stop if either is missing."""
    path = sde.dataset_path(config, "district")
    key = config["keys"]["district"]
    found: dict[str, list] = {z: [] for z in zoning_ids}
    sr = arcpy.SpatialReference(26910)
    where = sde.sql_in(key, zoning_ids)
    has_acres = any(f.name.upper() == "ACRES" for f in arcpy.ListFields(path))
    cols = [key, "ZONING_DESCRIPTION", "ACRES" if has_acres else "OID@", "SHAPE@"]
    with arcpy.da.SearchCursor(path, cols, where, spatial_reference=sr) as cursor:
        for zid, desc, stored, shape in cursor:
            found[zid].append((desc, stored if has_acres else 0, shape))
    out = {}
    for zid, feats in found.items():
        if not feats:
            raise sde.GuardError(f"No District feature carries ZONING_ID {zid}.")
        if any(f[2] is None for f in feats):
            raise sde.GuardError(f"District {zid} has a feature with no shape.")
        shape = feats[0][2]
        for _, _, other in feats[1:]:
            shape = shape.union(other)
        stored = sum(f[1] or 0 for f in feats)
        log.info("District %s: %s feature(s), %s; ACRES %.3f stored, %.3f measured",
                 zid, len(feats), feats[0][0], stored, sde.acres(shape))
        out[zid] = (feats[0][0], shape)
    return out


def plan(config: dict, log) -> dict:
    e02 = config["e02"]
    source, target = e02["source"], e02["target"]
    fields = list(e02["fields"])

    districts = district_shapes(config, [source, target], log)
    overlap = districts[source][1].intersect(districts[target][1], 4)
    overlap_sq_m = overlap.area if overlap else 0.0
    if overlap_sq_m >= 1.0:
        log.warning("%s and %s overlap by %.1f square meters (%.4f acres). Check the split.",
                    source, target, overlap_sq_m, overlap_sq_m / sde.SQ_METERS_PER_ACRE)
    else:
        log.info("%s and %s do not overlap.", source, target)

    table = sde.dataset_path(config, "permissible_uses")
    key = config["keys"]["permissible_uses"]
    cols = ["OID@", "GlobalID"] + fields
    src_rows = sde.rows(table, cols, f"{key} = {sde.sql_text(source)}")
    tgt_rows = sde.rows(table, cols, f"{key} = {sde.sql_text(target)}")
    log.info("Use rows: %s has %s, %s has %s", source, len(src_rows), target, len(tgt_rows))

    repeats = [u for u, n in Counter(use_key(r["Use_Type"]) for r in src_rows).items() if n > 1]
    if repeats:
        raise sde.GuardError(f"{source} lists these uses more than once: {repeats}")
    if not src_rows:
        raise sde.GuardError(f"{source} has no use rows to copy.")

    tgt_keys = {use_key(r["Use_Type"]) for r in tgt_rows}
    src_keys = {use_key(r["Use_Type"]) for r in src_rows}
    to_copy = [r for r in src_rows if use_key(r["Use_Type"]) not in tgt_keys]
    skipped = [r for r in src_rows if use_key(r["Use_Type"]) in tgt_keys]
    extra = [r for r in tgt_rows if use_key(r["Use_Type"]) not in src_keys]

    for r in tgt_rows if len(tgt_rows) <= 10 else []:
        parent = next((s for s in src_rows if use_key(s["Use_Type"]) == use_key(r["Use_Type"])), None)
        log.info("Already in %s: %s | %s | %s %s (in %s: %s | %s %s)", target, r["Use_Type"], r["Use_Status"],
                 r["Density"], r["Unit"], source,
                 parent["Use_Status"] if parent else "not listed",
                 parent["Density"] if parent else "", parent["Unit"] if parent else "")
    for r in extra:
        log.warning("%s has %s, which %s does not list. Left as is.", target, r["Use_Type"], source)

    expected = e02.get("expected_target_rows")
    if to_copy and expected is not None and len(tgt_rows) != expected:
        raise sde.GuardError(f"{target} has {len(tgt_rows)} use rows, expected {expected}. Check the table, then update e02.expected_target_rows.")

    sd_path = sde.dataset_path(config, "special_designation")
    sd_key = config["keys"]["special_designation"]
    sd_cols = ["OID@", sd_key] + SD_FIELDS
    sd_src = sde.rows(sd_path, sd_cols, f"{sd_key} = {sde.sql_text(source)}")
    sd_tgt = sde.rows(sd_path, sd_cols, f"{sd_key} = {sde.sql_text(target)}")
    def sd_key_of(r):
        return (use_key(r["SPECIAL_DESIGNATION"]), use_key(r["NOTES"]))

    # Skip designations the target has, and copy an exact repeat in the source only once.
    have = {sd_key_of(r) for r in sd_tgt}
    sd_copy = []
    for r in sd_src:
        if sd_key_of(r) not in have:
            sd_copy.append(r)
            have.add(sd_key_of(r))
    for r in sd_src:
        log.info("Special designation on %s: %s", source, r["SPECIAL_DESIGNATION"])
    for r in sd_tgt:
        log.info("Special designation on %s: %s", target, r["SPECIAL_DESIGNATION"])
    if not e02.get("copy_special_designation"):
        if sd_copy:
            log.info("%s special designation(s) not copied; set e02.copy_special_designation to true to copy them.", len(sd_copy))
        sd_copy = []

    return {
        "source": source, "target": target, "fields": fields,
        "target_description": districts[target][0],
        "to_copy": to_copy, "skipped": skipped, "target_rows": tgt_rows,
        "sd_src": sd_src, "sd_copy": sd_copy,
    }


def apply(config: dict, p: dict, log) -> None:
    table = sde.dataset_path(config, "permissible_uses")
    key = config["keys"]["permissible_uses"]
    sd_path = sde.dataset_path(config, "special_designation")
    sd_key = config["keys"]["special_designation"]
    source, target, fields = p["source"], p["target"], p["fields"]

    total_before = sde.count(table)
    sd_total_before = sde.count(sd_path)
    src_before = sde.count(table, f"{key} = {sde.sql_text(source)}")
    tgt_before = len(p["target_rows"])
    versioned = sde.is_versioned(table)
    log.info("Starting edit session (multiuser_mode=%s)", versioned)

    with arcpy.da.Editor(sde.workspace(config), multiuser_mode=versioned):
        with arcpy.da.InsertCursor(table, [key] + fields) as cursor:
            for r in p["to_copy"]:
                cursor.insertRow([target] + [r[f] for f in fields])
        if p["sd_copy"]:
            with arcpy.da.InsertCursor(sd_path, [sd_key, "ZONING_DESCRIPTION"] + SD_FIELDS) as cursor:
                for r in p["sd_copy"]:
                    cursor.insertRow([target, p["target_description"]] + [r[f] for f in SD_FIELDS])

        tgt_rows = sde.rows(table, ["Use_Type"], f"{key} = {sde.sql_text(target)}")
        problems = []
        if len(tgt_rows) != tgt_before + len(p["to_copy"]):
            problems.append(f"{target} has {len(tgt_rows)} rows, expected {tgt_before + len(p['to_copy'])}")
        repeats = [u for u, n in Counter(use_key(r["Use_Type"]) for r in tgt_rows).items() if n > 1]
        if repeats:
            problems.append(f"{target} lists these uses more than once: {repeats}")
        if sde.count(table, f"{key} = {sde.sql_text(source)}") != src_before:
            problems.append(f"{source} row count changed")
        if sde.count(table) != total_before + len(p["to_copy"]):
            problems.append("total use rows off")
        if sde.count(sd_path) != sd_total_before + len(p["sd_copy"]):
            problems.append("total special designation rows off")
        if problems:
            raise sde.GuardError("Verification failed: " + "; ".join(problems))
        log.info("Inserted %s use rows (%s total: %s to %s) and %s special designation rows. Verified; saving.",
                 len(p["to_copy"]), table.rsplit("\\", 1)[-1], total_before, total_before + len(p["to_copy"]),
                 len(p["sd_copy"]))


def main() -> int:
    args = io.parse_args(__doc__.splitlines()[0])
    config = io.load_config(args.config)
    stamp = io.timestamp()
    log = io.get_logger("e02_copy_use_table", config, stamp)
    write = bool(config["run"]["write_to_db"])
    log.info("Config: %s", config["_path"])
    log.info("Mode: %s", "WRITE" if write else "dry run")

    try:
        sde.check_version(config, log, for_write=write)
        p = plan(config, log)
        out = io.run_folder(config, "e02", stamp)
        cols = ["OID@", "GlobalID"] + p["fields"]
        sde.write_csv(out / "to_copy.csv", p["to_copy"], cols)
        sde.write_csv(out / "skipped.csv", p["skipped"], cols)
        sde.write_csv(out / "target_before.csv", p["target_rows"], cols)
        sde.write_csv(out / "special_designation.csv", p["sd_src"], ["OID@", config["keys"]["special_designation"]] + SD_FIELDS)
        log.info("To copy: %s use rows from %s to %s; skipped %s already there. Review CSVs: %s",
                 len(p["to_copy"]), p["source"], p["target"], len(p["skipped"]), out)
        if not p["to_copy"] and not p["sd_copy"]:
            log.info("Nothing to copy: every %s use is already in %s.", p["source"], p["target"])
            return 0
        if not write:
            log.info("Dry run complete. Review to_copy.csv, then set run.write_to_db to true to write.")
            return 0
        apply(config, p, log)
    except sde.GuardError as err:
        log.error("Stopped: %s", err)
        return 1

    log.info("E02 complete. Rerun the snapshot to confirm.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
