---
name: scientific-table-cleaner
description: Clean a messy scientific aggregate table into an auditable result set. Use when a case ships tabular data plus a data dictionary and asks for missing/outlier/duplicate/unit-format handling and a quality report whose numbers match the cleaned table. Flags invalid cells instead of imputing them, groups duplicates instead of deleting rows, and converts units reversibly with recorded factors.
---

# Scientific table cleaner

Deterministic, standard-library-only pipeline for cleaning transcribed
scientific aggregate tables. One command produces every artifact the case
contract asks for; no network, no third-party packages, no randomness.

## When to use / when not

Use it when the case contains a table (list of records) plus, optionally, a data
dictionary, QC rules and an `output_contract`.

Do **not** use it for: statistical modelling and hypothesis tests, publication
figure styling, database administration, or PDF text extraction. Those are
different tasks; running this pipeline there wastes the budget.

## Resources

| Path | Purpose |
|---|---|
| `scripts/clean_pipeline.py` | the whole pipeline, Python 3.8+, standard library only |
| `example/case_sample.json` | synthetic input showing the expected shape (illustrative, not a test case) |

## Invocation

```bash
python3 /skills/weekly-skill/scripts/clean_pipeline.py \
  --input /input/case.json \
  --out /app/output
```

Optional flags: `--table <name>` to restrict to one table, `--task /input/task.md`
to record provenance. Exit codes: `0` success, `2` no input found, `3` no table
detected or the requested table is absent (a `result.json` is still written with
`status: partial` and the reason).

The pipeline finishes in well under a second on tables of a few thousand rows.

## Input contract

`/input/case.json` is read as a whole; the schema is discovered, not assumed.

| What | How it is located |
|---|---|
| tables | any list of records whose key path suggests `table/tables/rows/data/records/values/grid/sheet/measurements/observations/samples`, scored by record count and depth; lists under `rules/qc/checks/dictionary/schema/field/contract/instruction/workorder` are excluded |
| data dictionary | a mapping of field name to spec whose values carry `unit/type/description/range/min/max/allowed`, or any mapping under `dictionary/fields/schema/columns/specs/variables/codebook` |
| rules | a list of objects under `rules/qc/checks/workorder/constraints`, echoed into `qc.json` for provenance |
| output contract | a mapping under `output_contract/contract/output_schema/required_fields` |

Every column present in the data gets a spec even when the dictionary omits it,
so an undocumented column is profiled rather than skipped. The discovered paths
are recorded in `run_log.json` under `discover`.

## Output contract

All paths are relative to `/app/output`.

| File | Contents |
|---|---|
| `cleaned_<table>.csv` | one row per input row, same row order. Original columns keep their values; then for every column `<c>__status` (cell verdict) and `<c>__unit` (unit seen, `old->new` when converted); then `__dup_of_row` (1-based row that this row duplicates, empty when unique) and `__row_flags` (`field:status` list) |
| `qc.json` | `tables.<name>.{n_rows, columns, key_fields, qc_fields, dup_groups}`, plus `rule_actions[]`, `policy`, and the echoed `rules` |
| `report.md` | human-readable quality report; every count is injected from `qc.json` and re-read afterwards |
| `result.json` | `case_id`, `status`, `contract_source`, `contract_fields`, `outputs` (the contract fields filled), `artifacts`, `summary`, `sources`, `uncertainty`, `change_log`, `reconciliation` |
| `run_log.json` | step log with input fingerprint (`sha256` first 16 hex) |

`result.json.outputs` carries one entry per field found in the case's
`output_contract`, matched by name. When the case declares no contract, the
fallback names are `cleaned_table / quality_report / field_issues /
cleaning_rules / status`, and `contract_source` reads `fallback` with an entry
in `uncertainty`.

### Cell verdicts (`<c>__status`)

| Verdict | Meaning |
|---|---|
| `valid` | parsed and within the declared type, range and vocabulary |
| `missing` | empty or an explicit missing token (`NA`, `n.d.`, `-`, `未检测`, `未检出`, ...) |
| `sentinel` | a storage sentinel such as `-999`, not a measurement |
| `below_lod` | written as `<x`; the value column holds the limit `x`, not a measurement |
| `out_of_range` | outside the dictionary `min`/`max`; kept in place |
| `unparseable` | not a number and not a recognised token; original text preserved |
| `unit_incompatible` | carried a unit that cannot be converted to the declared base unit |
| `not_in_vocabulary` | a text field value outside the declared `allowed` list |

Additional evidence never changes the value column: a robust z-score above 3.5
(needs at least 8 numeric values) is appended to the cell note and counted as
`n_outlier_flag`.

## Procedure (what you do, not what the script does)

1. Run the command above. Do not modify the script before the first run; it is
   the deliverable, not a scratch pad.
2. Read `result.json`. If `status` is `partial`, read its `error`/`next` field
   and act on that specific cause only.
3. If `run_log.json` `discover.tables` is empty but the case clearly contains a
   table, inspect the raw JSON keys and re-run with `--table <name>`.
4. Report the summary line and the artifact paths. Do not restate the whole
   table.

## Failure handling

| Symptom | Action |
|---|---|
| exit `2`, no case.json | look for the real input under `/input` and pass it with `--input` |
| exit `3`, no table detected | open the JSON, find the record list key, re-run with `--table <key>` |
| a column lands entirely in `unparseable` | the dictionary type is probably `string`/`date` and is missing; add it and re-run, do not hand-edit the CSV |
| `unit_incompatible` for many cells | the base unit cannot be derived; record the original unit in the report and state the limit instead of converting |
| `reconciliation.ok` is false | do not paste the report anywhere; the mismatch list names the fields whose printed counts disagree with `qc.json` |

A partial result must keep the flags it did manage to compute and say what is
missing. Never fabricate a cleaned value to fill a gap.

## Guarantees worth checking

- **No imputation.** `summary.imputed_cells` is always `0`; missing, sentinel,
  below-LOD, unparseable and out-of-range cells keep their original text and are
  flagged. This follows the case statement's instruction not to infer or impute
  source values.
- **No row deletion.** Every input row appears in the output; duplicates point at
  the kept row through `__dup_of_row`.
- **Reversible units.** The factor is recorded and `<c>__unit` shows
  `source->base`, so any conversion can be undone.
- **Numbers reconciled.** `report.md` is generated from `qc.json` and then read
  back; `result.json.reconciliation` reports how many field rows were checked and
  whether any printed count disagreed.
- **Idempotent.** Same input gives byte-identical outputs; there is no clock, no
  random seed and no network access, so repeated runs are comparable.

## Minimal example

```bash
python3 scripts/clean_pipeline.py --input example/case_sample.json --out /tmp/demo
# tables=1 rows=11 fields=7 flagged=8 reconcile=ok status=ok
```

In that sample `S-001` and `s-001 ` collapse into one duplicate group (the second
row gets `__dup_of_row=1`), `0.3 μg/mL` becomes `0.3` in `mg/L` with
`μg/mL->mg/L`, `1.5e-2` stays `0.015`, `-999` becomes `sentinel`, `<0.05`
becomes `below_lod`, and `1234.5` is `out_of_range` against `max: 500`. Output
above is illustrative only and is not a formal case result.

## Limits

- Numeric conversions need a unit that resolves to a known dimension; molar to
  mass conversion needs a molar mass the dictionary must supply, otherwise those
  cells are flagged rather than guessed.
- Date parsing prefers ISO, then year-first, then day-first; a `03/04/2026` style
  value with both parts under 13 is recorded as `dmy:ambiguous_assumed` so the
  assumption is visible.
- Duplicate detection uses the declared primary key; without one it falls back to
  the two fully-populated non-numeric columns and states which fields were used.
- Text that mixes several values in one cell is flagged, not split.
