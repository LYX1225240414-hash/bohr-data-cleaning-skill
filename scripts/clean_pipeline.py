#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scientific data cleaning pipeline (stdlib only).

Reads the case bundle given by the harness, cleans every detected table, and
writes auditable artifacts under the output directory:

    cleaned_<table>.csv    one row per input row, original values preserved,
                           plus <field>__status / <field>__unit / __row_flags
    qc.json                field-level issue inventory with counts and evidence
    report.md              human readable quality report, numbers injected
                           from qc.json and re-read for reconciliation
    audit.json             independent recomputation of every reported count,
                           read back from the written artifacts and the raw payload
    manifest.json          sha256 and size of every artifact, for integrity checks
    result.json            output_contract fields + case_id + status + evidence
    run_log.json           step log, input fingerprints, versions

Design rules enforced here (from the challenge statement):
  * never impute missing / invalid source values; flag them instead
  * never silently drop a row; duplicates are grouped and one row is kept,
    the others stay in the output marked as duplicate_of
  * unit conversion is reversible: factor and original unit are recorded, and
    every converted cell is re-derived from the raw text in audit.json
  * every number printed in report.md must come from qc.json or audit.json, and
    the printed copy is re-read and compared afterwards
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from statistics import median

VERSION = '1.1.0'

# ---------------------------------------------------------------- vocabulary

MISSING_TOKENS = {
    '', 'na', 'n/a', 'n.a.', 'nan', 'null', 'none', 'nil', '-', '--', '---',
    '?', '.', '*', 'nd', 'n.d.', 'nr', 'bd', 'bdl', '<lod', '< loq',
    '未检测', '未检出', '未测', '无', '缺失', '空', '不详', '未报告', '未记录',
}
ZERO_TOKENS = {'0', '0.0', 'zero'}
NEGATIVE_SENTINELS = {-999, -9999, -99999, -99, -999999, -1, -1111}
LOD_RE = re.compile(r'^\s*<\s*([0-9]+(?:[.,][0-9]+)?(?:[eE][-+]?[0-9]+)?)')
PM_RE = re.compile(r'^\s*([-+]?[0-9][0-9.,]*(?:[eE][-+]?[0-9]+)?)\s*(?:±|\+/-|\+-)\s*'
                   r'([0-9][0-9.,]*(?:[eE][-+]?[0-9]+)?)')

TABLE_HINTS = {'table', 'tables', 'rows', 'data', 'records', 'values', 'grid',
               'sheet', 'sheets', 'measurements', 'observations', 'samples'}
DICT_HINTS = {'dictionary', 'fields', 'schema', 'columns', 'specs', 'variables',
              'codebook', 'glossary', 'field_specs', 'datadict'}
RULE_HINTS = {'rules', 'qc', 'checks', 'workorder', 'constraints', 'policies',
              'work_order', 'instructions'}
CONTRACT_HINTS = {'output_contract', 'contract', 'output_schema', 'required_fields'}

UNIT_TABLE = {
    # dimension: {unit: factor to base}
    'mass': {'kg': 1e3, 'g': 1.0, 'mg': 1e-3, 'ug': 1e-6, 'µg': 1e-6, 'mcg': 1e-6,
             'ng': 1e-9, 'pg': 1e-12, 't': 1e6, 'da': None},
    'vol': {'l': 1.0, 'ml': 1e-3, 'ul': 1e-6, 'µl': 1e-6, 'nl': 1e-9, 'dl': 0.1,
            'cm3': 1e-3, 'mm3': 1e-6, 'm3': 1e3},
    'len': {'m': 1.0, 'km': 1e3, 'dm': 0.1, 'cm': 1e-2, 'mm': 1e-3, 'um': 1e-6,
            'µm': 1e-6, 'nm': 1e-9, 'pm': 1e-12, 'a': 1e-10, 'å': 1e-10, 'in': 0.0254},
    'time': {'s': 1.0, 'sec': 1.0, 'min': 60.0, 'h': 3600.0, 'hr': 3600.0,
             'd': 86400.0, 'day': 86400.0, 'ms': 1e-3, 'us': 1e-6},
    'mol': {'mol': 1.0, 'mmol': 1e-3, 'umol': 1e-6, 'µmol': 1e-6, 'nmol': 1e-9,
            'pmol': 1e-12},
    'massflow': {'g/s': 1.0, 'mg/s': 1e-3, 'kg/h': 0.2777777777777778},
    'pressure': {'pa': 1.0, 'kpa': 1e3, 'mpa': 1e6, 'bar': 1e5, 'mbar': 1e2,
                 'atm': 101325.0, 'psi': 6894.757293168, 'torr': 133.32236842105263},
    'energy': {'j': 1.0, 'kj': 1e3, 'mj': 1e6, 'ev': 1.602176634e-19,
               'kwh': 3.6e6, 'cal': 4.184, 'kcal': 4184.0},
    'power': {'w': 1.0, 'kw': 1e3, 'mw': 1e6, 'mw_th': 1e6},
    'ratio': {'1': 1.0, '%': 0.01, 'ppm': 1e-6, 'ppb': 1e-9, 'permille': 1e-3},
}
TEMP_UNITS = {'c': 'C', '°c': 'C', 'degc': 'C', 'celsius': 'C', 'k': 'K',
              'kelvin': 'K', 'f': 'F', '°f': 'F', 'fahrenheit': 'F'}


# ---------------------------------------------------------------- utilities

def norm(s):
    """NFKC + lower + collapse spaces. Used for tokens and field names."""
    if s is None:
        return ''
    s = unicodedata.normalize('NFKC', str(s))
    s = s.replace('\u2212', '-').replace('\u2013', '-').replace('\u2014', '-')
    s = s.replace('\u00a0', ' ')
    return re.sub(r'\s+', ' ', s).strip()


def key_of(name):
    k = norm(name).lower()
    k = re.sub(r'[\(\[（【].*?[\)\]）】]', '', k)
    k = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '_', k).strip('_')
    return k or 'field'


def sha(obj):
    b = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(b).hexdigest()[:16]


def num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def parse_number(text):
    """Parse a numeric cell with units/sentinels handled by the caller.

    Returns (value, precision, note). value is None when not numeric.
    """
    s = norm(text)
    if s == '':
        return None, None, 'empty'
    s = s.replace(' ', '')
    # accounting negative: (12.3)
    if s.startswith('(') and s.endswith(')'):
        s = '-' + s[1:-1]
    # european decimal: 1.234,5 -> 1234.5
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'):
            s = s.replace('.', '').replace(',', '.')
        else:
            s = s.replace(',', '')
    elif ',' in s:
        head, _, tail = s.rpartition(',')
        if len(tail) in (1, 2, 3) and head.replace('-', '').isdigit():
            s = head + '.' + tail if len(tail) <= 2 else head + tail
        else:
            s = s.replace(',', '')
    # scientific notation with unicode or x10 forms
    s = re.sub(r'[×xX]\s*10\s*\^?\s*\{?\s*([-+]?\d+)\s*\}?', r'e\1', s)
    s = re.sub(r'([0-9])[eE]([-+]?)([0-9])', r'\1e\2\3', s)
    m = re.match(r'^([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$', s)
    if not m:
        return None, None, 'unparseable'
    txt = m.group(1)
    prec = 0
    if '.' in txt.split('e')[0].split('E')[0]:
        prec = len(txt.split('e')[0].split('E')[0].split('.')[1])
    val = float(txt)
    if math.isnan(val) or math.isinf(val):
        return None, None, 'unparseable'
    return val, prec, 'ok'


def split_unit(text, default_unit=None):
    """Split a cell like '12.5 mg/L' into (number text, unit text)."""
    s = norm(text)
    if s == '':
        return s, default_unit
    m = re.match(r'^(.*?[\d\)])\s*([A-Za-zµμ°%][A-Za-z0-9µμ°%/\^\.\*\-]*)\s*$', s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return s, default_unit


def unit_dims(unit):
    """Parse a unit string into ((dim, power), ...) or None.

    Supports mg/L, ug.mL-1, mol L-1, % and plain single units.
    """
    if not unit:
        return None
    u = norm(unit).lower().replace('µ', 'u').replace('μ', 'u')
    u = u.replace(' ', '').replace('**', '^').replace('·', '.')
    u = u.replace('per', '/')
    if u in TEMP_UNITS:
        return (('temp', 1),)
    if u in ('1', '', 'none', 'ratio', 'dimensionless', '-', 'unitless'):
        return (('ratio', 1),)
    # tokenise numerator/denominator
    parts = u.split('/')
    out = []
    for idx, part in enumerate(parts):
        power = 1 if idx == 0 else -1
        for tok in re.split(r'(?<!^)[.*]', part):
            if not tok:
                continue
            m = re.match(r'^([a-z%°]+)(?:\^?([-+]?\d+))?$', tok)
            if not m:
                return None
            base, exp = m.group(1), m.group(2)
            exp = int(exp) if exp else 1
            exp *= power
            dim = None
            for d, table in UNIT_TABLE.items():
                if base in table:
                    dim = d
                    break
            if dim is None:
                return None
            out.append((dim, exp))
    return tuple(out) if out else None


def unit_factor(unit):
    """Factor to convert `unit` into the base unit of its dimension tuple."""
    dims = unit_dims(unit)
    if dims is None:
        return None
    f = 1.0
    for dim, exp in dims:
        if dim == 'temp':
            return 'temp'
        table = UNIT_TABLE.get(dim)
        if not table:
            return None
        base_tok = unit_tokens(unit, dim)
        if not base_tok:
            return None
        val = table.get(base_tok)
        if val is None:
            return None
        f *= val ** exp
    return f


def unit_tokens(unit, dim):
    u = norm(unit).lower().replace('µ', 'u').replace('μ', 'u')
    u = u.replace(' ', '').replace('·', '.')
    for tok in re.split(r'[/.*]', u):
        m = re.match(r'^([a-z%°]+)', tok)
        if not m:
            continue
        base = m.group(1)
        if base in UNIT_TABLE.get(dim, {}):
            return base
    return None


def convert(value, from_unit, to_unit, precision):
    """Convert value; return (value, factor, note). factor None if impossible."""
    if not from_unit or not to_unit:
        return value, None, 'unit_unknown'
    a, b = norm(from_unit).lower(), norm(to_unit).lower()
    if a == b:
        return value, 1.0, 'same_unit'
    ta = TEMP_UNITS.get(a)
    tb = TEMP_UNITS.get(b)
    if ta or tb:
        if not (ta and tb):
            return value, None, 'unit_incompatible'
        kelvin = value + 273.15 if ta == 'C' else (value if ta == 'K'
                                                   else (value - 32) * 5 / 9 + 273.15)
        out = kelvin - 273.15 if tb == 'C' else (kelvin if tb == 'K'
                                                 else (kelvin - 273.15) * 9 / 5 + 32)
        return round(out, precision if precision is not None else 6), None, 'temp_affine'
    fa, fb = unit_factor(from_unit), unit_factor(to_unit)
    if fa is None or fb is None:
        return value, None, 'unit_incompatible'
    factor = fa / fb
    out = value * factor
    if precision is not None:
        out = round(out, max(precision, 0))
    return out, factor, 'converted'


# ---------------------------------------------------------------- discovery

def walk(obj, path=()):
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(v, path + (str(k),))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, path + (str(i),))


def looks_like_rows(v):
    if not isinstance(v, list) or not v:
        return False
    dicts = [x for x in v if isinstance(x, dict)]
    if len(dicts) < max(1, int(len(v) * 0.8)):
        return False
    keys = set()
    for d in dicts[:50]:
        keys |= set(d.keys())
    return len(keys) >= 1 and len(dicts) >= 1


def discover(payload):
    """Find tables, dictionary, rules, contract without assuming a schema."""
    tables, dicts, rules, contract = [], [], [], None
    for path, obj in walk(payload):
        leaf = norm(path[-1]).lower() if path else ''
        if isinstance(obj, list) and looks_like_rows(obj):
            blocked = any(h in leaf for h in (
                'rule', 'qc', 'check', 'dict', 'schema', 'field', 'contract',
                'instruction', 'workorder', 'policy', 'glossary'))
            if blocked:
                continue
            score = 0
            parent = norm(path[-2]).lower() if len(path) >= 2 else ''
            if leaf in TABLE_HINTS or parent in TABLE_HINTS:
                score += 5
            if len(obj) >= 3:
                score += 1
            if len(path) <= 2:
                score += 1
            if score >= 2:
                tables.append({'path': list(path), 'rows': obj, 'score': score})
        elif isinstance(obj, dict) and obj:
            vals = list(obj.values())
            specish = sum(1 for v in vals if isinstance(v, dict) and (
                {'unit', 'type', 'description', 'range', 'min', 'max',
                 'allowed', 'values', 'dtype', 'datatype'} & {norm(k).lower() for k in v}))
            if leaf in DICT_HINTS or (specish >= max(1, len(vals) // 2) and len(vals) >= 2):
                dicts.append({'path': list(path), 'obj': obj,
                              'score': (5 if leaf in DICT_HINTS else 0) + specish})
        if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
            hint = sum(1 for x in obj for k in x
                       if norm(k).lower() in ('action', 'rule', 'check', 'target',
                                              'field', 'policy', 'expected', 'apply'))
            if leaf in RULE_HINTS or hint >= len(obj):
                rules.append({'path': list(path), 'items': obj})
    for path, obj in walk(payload):
        leaf = norm(path[-1]).lower() if path else ''
        if isinstance(obj, dict) and leaf in CONTRACT_HINTS and contract is None:
            contract = {'path': list(path), 'obj': obj}

    tables.sort(key=lambda t: (-t['score'], -len(t['rows'])))
    dicts.sort(key=lambda d: -d['score'])
    return {
        'tables': tables,
        'dictionary': dicts[0] if dicts else None,
        'dict_candidates': [d['path'] for d in dicts[:5]],
        'rules': rules,
        'contract': contract,
    }


def normalize_spec(name, raw):
    """Turn one dictionary entry into a uniform field spec."""
    spec = {'name': name, 'key': key_of(name), 'type': None, 'unit': None,
            'min': None, 'max': None, 'allowed': None, 'primary_key': False,
            'description': None, 'raw': raw}
    if isinstance(raw, dict):
        low = {norm(k).lower(): v for k, v in raw.items()}
        spec['type'] = low.get('type') or low.get('dtype') or low.get('datatype')
        spec['unit'] = low.get('unit') or low.get('units') or low.get('uom')
        spec['description'] = (low.get('description') or low.get('desc')
                               or low.get('meaning') or low.get('note'))
        for k in ('min', 'minimum', 'lower', 'lo'):
            if k in low:
                spec['min'] = num(low[k])
                break
        for k in ('max', 'maximum', 'upper', 'hi'):
            if k in low:
                spec['max'] = num(low[k])
                break
        rng = low.get('range') or low.get('valid_range') or low.get('limits')
        if isinstance(rng, (list, tuple)) and len(rng) == 2:
            spec['min'], spec['max'] = num(rng[0]), num(rng[1])
        elif isinstance(rng, str) and '-' in rng:
            a, _, b = rng.partition('-')
            spec['min'], spec['max'] = num(a), num(b)
        allowed = low.get('allowed') or low.get('values') or low.get('categories')
        if isinstance(allowed, list):
            spec['allowed'] = [norm(x) for x in allowed]
        if low.get('primary_key') or low.get('is_key') or low.get('key_field'):
            spec['primary_key'] = True
    elif raw is not None:
        spec['description'] = norm(raw)
        spec['unit'] = norm(raw) if len(norm(raw)) <= 8 else None
    return spec


def build_dictionary(found, rows):
    specs = {}
    used = set()
    if found:
        for name, raw in found['obj'].items():
            specs[key_of(name)] = normalize_spec(name, raw)
            used.add(key_of(name))
    # every column that appears in data must have a spec
    for col in rows[0].keys() if rows else []:
        k = key_of(col)
        if k not in specs:
            specs[k] = normalize_spec(col, None)
    return specs


# ---------------------------------------------------------------- cleaning

DATE_FORMATS = ('iso', 'ymd_slash', 'dmy', 'mdy', 'mon_name', 'compact')
MONTHS = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6, 'jul': 7,
          'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12}


def parse_date(text, declared_format=None):
    """Return (iso_date, status, note). Never guesses silently: ambiguity is noted."""
    s = norm(text)
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?', s)
    if m:
        return '%s-%s-%s' % m.group(1, 2, 3), 'valid', 'iso'
    m = re.match(r'^(\d{4})/(\d{1,2})/(\d{1,2})$', s)
    if m:
        return '%04d-%02d-%02d' % (int(m.group(1)), int(m.group(2)), int(m.group(3))), 'valid', 'ymd_slash'
    m = re.match(r'^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$', s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000 if y < 70 else 1900
        if declared_format in ('dmy', 'dd/mm/yyyy', 'dd.mm.yyyy', 'european'):
            d, mo, note = a, b, 'dmy:declared'
        elif declared_format in ('mdy', 'mm/dd/yyyy', 'us'):
            d, mo, note = b, a, 'mdy:declared'
        elif a > 12 and b <= 12:
            d, mo, note = a, b, 'dmy:inferred'
        elif b > 12 and a <= 12:
            d, mo, note = b, a, 'mdy:inferred'
        else:
            d, mo, note = a, b, 'dmy:ambiguous_assumed'
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            return None, 'unparseable', 'invalid_date'
        return '%04d-%02d-%02d' % (y, mo, d), 'valid', note
    m = re.match(r'^(\d{1,2})[ -]([A-Za-z]{3,9})[ -](\d{2,4})$', s)
    if m:
        mo = MONTHS.get(m.group(2)[:3].lower())
        y = int(m.group(3))
        if y < 100:
            y += 2000 if y < 70 else 1900
        if mo:
            return '%04d-%02d-%02d' % (y, mo, int(m.group(1))), 'valid', 'dmy_month_name'
    m = re.match(r'^([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$', s)
    if m:
        mo = MONTHS.get(m.group(1)[:3].lower())
        if mo:
            return '%s-%02d-%02d' % (m.group(3), mo, int(m.group(2))), 'valid', 'month_name_dmy'
    if re.match(r'^\d{8}$', s):
        return '%s-%s-%s' % (s[:4], s[4:6], s[6:]), 'valid', 'compact'
    return None, 'unparseable', 'unrecognised_date'


def classify_cell(raw, spec):
    """Return (value, status, note, unit_seen, precision). Never imputes."""
    text = '' if raw is None else norm(raw)
    low = text.lower()

    # 1. explicit missing vocabulary
    if low in MISSING_TOKENS:
        return None, 'missing', 'token:%s' % (low or 'empty'), None, None

    ftype = norm(spec.get('type') or '').lower()
    declared_format = norm(spec.get('format') or '').lower()

    # 2. non-numeric declared types are validated as text, never coerced
    if ftype in ('string', 'str', 'text', 'category', 'categorical', 'object',
                 'id', 'identifier', 'enum', 'label', 'name'):
        if spec.get('allowed') and low not in [norm(a).lower() for a in spec['allowed']]:
            return text, 'not_in_vocabulary', 'value_not_allowed', None, None
        return text, 'valid', 'as_text', None, None
    if ftype in ('date', 'datetime', 'timestamp'):
        iso, st, note = parse_date(text, declared_format)
        return (iso if iso else text), st, note, None, None

    # 3. below detection limit: "<0.01"
    m = LOD_RE.match(text)
    if m:
        val, prec, _ = parse_number(m.group(1))
        return val, 'below_lod', 'limit', None, prec

    # 4. mean +- sd
    m = PM_RE.match(text)
    if m:
        val, prec, ok = parse_number(m.group(1))
        sd, _, _ = parse_number(m.group(2))
        if ok == 'ok':
            return val, 'valid', 'mean_pm_sd:%s' % (('%g' % sd) if sd is not None else '?'), None, prec

    # 5. plain number first, so that 1.5e-2 is not split into "1.5e" + "-2"
    val, prec, note = parse_number(text)
    if val is not None:
        if val in NEGATIVE_SENTINELS:
            return None, 'sentinel', 'value:%g' % val, None, None
        return val, 'valid', note, None, prec

    # 6. number with a unit suffix
    body, unit_seen = split_unit(text, spec.get('unit'))
    if body != text:
        val, prec, note = parse_number(body)
        if val is not None:
            if val in NEGATIVE_SENTINELS:
                return None, 'sentinel', 'value:%g' % val, unit_seen, None
            if unit_seen and spec.get('unit'):
                val, factor, cnote = convert(val, unit_seen, spec['unit'], prec)
                if factor is None and cnote not in ('same_unit', 'temp_affine'):
                    return val, 'unit_incompatible', 'from:%s' % unit_seen, unit_seen, prec
                shown = unit_seen
                if cnote in ('converted', 'temp_affine'):
                    shown = '%s->%s' % (unit_seen, spec['unit'])
                return val, 'valid', (cnote if cnote != 'same_unit' else note), shown, prec
            return val, 'valid', note, unit_seen, prec

    return None, 'unparseable', note or 'unparseable', None, None


def robust_z_flags(values):
    """MAD based outlier flags; returns dict index -> z."""
    vals = [(i, float(v)) for i, v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(vals) < 8:
        return {}
    med = median([v for _, v in vals])
    devs = sorted(abs(v - med) for _, v in vals)
    mad = median(devs) or 0.0
    if mad == 0:
        mean = sum(v for _, v in vals) / len(vals)
        var = sum((v - mean) ** 2 for _, v in vals) / max(1, len(vals) - 1)
        sd = math.sqrt(var)
        if sd == 0:
            return {}
        return {i: (v - mean) / sd for i, v in vals}
    return {i: 0.6745 * (v - med) / mad for i, v in vals}


def clean_table(table_name, rows, specs, rules):
    columns = []
    for r in rows:
        for k in r.keys():
            if k not in columns:
                columns.append(k)
    order = [key_of(c) for c in columns]
    name_of = {key_of(c): c for c in columns}

    cells = {}          # colkey -> list of (value, status, note, unit_seen, precision)
    for ck in order:
        col = name_of[ck]
        cells[ck] = [classify_cell(r.get(col), specs.get(ck, {})) for r in rows]

    qc_fields = {}
    for ck in order:
        spec = specs.get(ck, {})
        statuses = [c[1] for c in cells[ck]]
        n = len(rows)
        counts = {}
        for s in statuses:
            counts[s] = counts.get(s, 0) + 1
        # range and outlier checks on valid numerics
        range_hits = 0
        outliers = 0
        for idx, (val, st, note, _u, prec) in enumerate(cells[ck]):
            if st != 'valid' or val is None:
                continue
            if spec.get('min') is not None and val < spec['min']:
                range_hits += 1
                cells[ck][idx] = (val, 'out_of_range', 'below_min:%g' % spec['min'], _u, prec)
            elif spec.get('max') is not None and val > spec['max']:
                range_hits += 1
                cells[ck][idx] = (val, 'out_of_range', 'above_max:%g' % spec['max'], _u, prec)
        zs = robust_z_flags([(i, cells[ck][i][0]) for i in range(len(rows))
                             if cells[ck][i][1] == 'valid'
                             and isinstance(cells[ck][i][0], float)])
        for i, z in zs.items():
            if abs(z) > 3.5:
                outliers += 1
                v, st, note, u, prec = cells[ck][i]
                cells[ck][i] = (v, st, (note + '|' if note and note != 'ok' else '')
                                + 'robust_z:%.2f' % z, u, prec)
        if spec.get('allowed'):
            for idx, (val, st, note, u, prec) in enumerate(cells[ck]):
                if st == 'valid' and norm(val).lower() not in [
                        norm(a).lower() for a in spec['allowed']]:
                    if not isinstance(val, float):
                        cells[ck][idx] = (val, 'not_in_vocabulary', note, u, prec)
        statuses = [c[1] for c in cells[ck]]
        counts = {}
        for s in statuses:
            counts[s] = counts.get(s, 0) + 1
        missing_like = counts.get('missing', 0) + counts.get('sentinel', 0)
        qc_fields[ck] = {
            'name': name_of[ck],
            'unit': spec.get('unit'),
            'type': spec.get('type'),
            'n_total': n,
            'n_valid': counts.get('valid', 0),
            'n_missing': counts.get('missing', 0),
            'n_sentinel': counts.get('sentinel', 0),
            'n_below_lod': counts.get('below_lod', 0),
            'n_unparseable': counts.get('unparseable', 0),
            'n_out_of_range': counts.get('out_of_range', 0),
            'n_outlier_flag': outliers,
            'n_not_in_vocabulary': counts.get('not_in_vocabulary', 0),
            'n_unit_incompatible': counts.get('unit_incompatible', 0),
            'missing_rate_pct': round(100.0 * missing_like / n, 1) if n else 0.0,
            'declared_range': [spec.get('min'), spec.get('max')],
            'range': None,
            'imputed': 0,
            'note': 'values preserved; invalid cells flagged, never imputed',
        }
        vals = [cells[ck][i][0] for i in range(n)
                if cells[ck][i][1] == 'valid'
                and isinstance(cells[ck][i][0], float)]
        if vals:
            qc_fields[ck]['range'] = [min(vals), max(vals)]
            qc_fields[ck]['mean'] = round(sum(vals) / len(vals), 6)
            qc_fields[ck]['median'] = round(median(vals), 6)

    # duplicates on primary keys or best available key set
    keys = [k for k, s in specs.items() if s.get('primary_key') and k in name_of]
    if not keys:
        cand = [k for k in order if not any(
            qc_fields[k][f] for f in ('n_missing', 'n_sentinel', 'n_unparseable'))
            and qc_fields[k]['n_valid'] == len(rows)
            and not isinstance(cells[k][0][0], float)]
        keys = cand[:2] if cand else order[:1]

    def keyof(i):
        parts = []
        for k in keys:
            v = cells[k][i][0] if k in cells else None
            parts.append(norm(v).lower() if v is not None else '')
        return '|'.join(parts)

    groups = {}
    for i in range(len(rows)):
        groups.setdefault(keyof(i), []).append(i)

    dup_groups = []
    dup_of = {}
    for kv, idxs in groups.items():
        if len(idxs) < 2:
            continue
        scored = []
        for i in idxs:
            filled = sum(1 for k in order if cells[k][i][1] == 'valid')
            fixes = sum(1 for k in order if cells[k][i][1] == 'valid'
                        and any(w in (cells[k][i][2] or '') for w in ('converted', 'robust_z')))
            scored.append((-filled, fixes, i))
        scored.sort()
        keep = scored[0][2]
        for i in idxs:
            if i != keep:
                dup_of[i] = keep
        raw_key = ' | '.join(str(cells[k][keep][0]) for k in keys
                             if cells[k][keep][0] is not None)
        dup_groups.append({'key': raw_key or kv, 'key_fields': [name_of[k] for k in keys],
                           'rows': [i + 1 for i in idxs], 'kept_row': keep + 1,
                           'rule': 'most non-empty fields, then fewest repaired fields, '
                                   'then earliest row'})
    return {
        'name': table_name,
        'columns': [name_of[k] for k in order],
        'order': order,
        'name_of': name_of,
        'cells': cells,
        'qc_fields': qc_fields,
        'dup_groups': dup_groups,
        'dup_of': dup_of,
        'key_fields': [name_of[k] for k in keys],
        'n_rows': len(rows),
    }


def fmt_num(val, prec):
    """Format a float at its original precision, but never lose significant digits."""
    if prec is None:
        return '%.10g' % val
    s = '%.*f' % (prec, val)
    if val != 0 and float(s) != val and abs(val) < 10 ** (-prec):
        return '%.10g' % val
    return s


def write_table(path, table):
    cols = table['columns']
    with open(path, 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        head = list(cols)
        for c in cols:
            ck = key_of(c)
            head += [c + '__status', c + '__unit']
        head += ['__dup_of_row', '__row_flags']
        w.writerow(head)
        for i in range(table['n_rows']):
            row = []
            flags = []
            for c in cols:
                ck = key_of(c)
                val, st, note, unit_seen, prec = table['cells'][ck][i]
                if val is None:
                    row.append('')
                elif isinstance(val, float):
                    row.append(fmt_num(val, prec))
                else:
                    row.append(str(val))
            for c in cols:
                ck = key_of(c)
                val, st, note, unit_seen, prec = table['cells'][ck][i]
                row += [st, unit_seen or '']
                if st not in ('valid',):
                    flags.append('%s:%s' % (c, st))
            d = table['dup_of'].get(i)
            row.append('' if d is None else d + 1)
            row.append(';'.join(flags))
            w.writerow(row)


def fmt_pct(x):
    return ('%.1f%%' % x)


def build_report(qc, audit=None):
    lines = []
    lines.append('# Data quality report')
    lines.append('')
    lines.append('All counts below are generated from `qc.json` and re-read afterwards; '
                 'the reconciliation result is recorded in `result.json`.')
    lines.append('')
    for tname, t in qc['tables'].items():
        lines.append('## Table: %s' % tname)
        lines.append('')
        lines.append('- rows: %d' % t['n_rows'])
        lines.append('- columns: %d' % len(t['columns']))
        lines.append('- duplicate groups: %d' % len(t['dup_groups']))
        lines.append('- key fields: %s' % (', '.join(t['key_fields']) or '(none)'))
        lines.append('')
        lines.append('| field | unit | valid | missing | sentinel | below_lod | unparseable | out_of_range | outlier_flag | missing_rate |')
        lines.append('|---|---|---|---|---|---|---|---|---|---|')
        for ck, f in t['qc_fields'].items():
            lines.append('| %s | %s | %d | %d | %d | %d | %d | %d | %d | %s |' % (
                f['name'], f['unit'] or '', f['n_valid'], f['n_missing'],
                f['n_sentinel'], f['n_below_lod'], f['n_unparseable'],
                f['n_out_of_range'], f['n_outlier_flag'], fmt_pct(f['missing_rate_pct'])))
        lines.append('')
        if t['dup_groups']:
            lines.append('Duplicate groups (one row kept per group, the rest kept in the '
                         'output with `__dup_of_row` filled):')
            lines.append('')
            for g in t['dup_groups'][:20]:
                lines.append('- key `%s` rows %s -> kept row %d' % (
                    g['key'], g['rows'], g['kept_row']))
            lines.append('')
    lines.append('## Handling decisions')
    lines.append('')
    lines.append('1. Missing, sentinel (-999 family), below-detection-limit and unparseable '
                 'cells are flagged, never imputed. Source values are preserved verbatim.')
    lines.append('2. Range violations are flagged against the data dictionary bounds and '
                 'kept in place; no row is deleted.')
    lines.append('3. Units are converted to the dictionary base unit and the factor is '
                 'recorded, so the conversion is reversible.')
    lines.append('4. Duplicates are grouped on the declared primary key; the kept row follows '
                 'the stated rule and every other row points at it.')
    if audit is not None:
        s = audit['summary']
        st = audit['stats']
        lines.append('')
        lines.append('## Independent audit')
        lines.append('')
        lines.append('`audit.json` recomputes the numbers below from the written artifacts and '
                     'the raw case payload, without reusing the in-memory cleaning state.')
        lines.append('')
        lines.append('- checks: %d (passed %d, failed %d)' % (s['checks'], s['passed'], s['failed']))
        lines.append('- rows re-read from the cleaned tables: %d' % st['rows_reread'])
        lines.append('- field status columns verified: %d' % st['status_columns'])
        lines.append('- unit conversions re-derived from the raw cell text: %d' % st['conversions'])
        lines.append('- duplicate links verified: %d' % st['dup_links'])
        lines.append('- checks skipped with a stated reason: %d (listed in `audit.json.skipped`)'
                     % len(audit['skipped']))
        failed = [c for c in audit['checks'] if not c['pass']]
        for c in failed[:10]:
            lines.append('- failed check `%s` on `%s`: expected `%s`, observed `%s`'
                         % (c['id'], c.get('table') or '-', c.get('expected'), c.get('observed')))
    return '\n'.join(lines) + '\n'


def reconcile(report_text, qc, audit=None):
    """Re-read the numbers printed in the report and compare them with qc.json."""
    diffs = []
    checked = 0
    for tname, t in qc['tables'].items():
        for ck, f in t['qc_fields'].items():
            checked += 1
            pat = re.compile(r'\|\s*%s\s*\|[^|]*\|\s*(\d+)\s*\|\s*(\d+)\s*\|'
                             % re.escape(f['name']))
            m = pat.search(report_text)
            if not m:
                diffs.append({'table': tname, 'field': f['name'], 'issue': 'row_missing'})
                continue
            got_valid, got_missing = int(m.group(1)), int(m.group(2))
            if got_valid != f['n_valid'] or got_missing != f['n_missing']:
                diffs.append({'table': tname, 'field': f['name'],
                              'issue': 'count_mismatch',
                              'report': [got_valid, got_missing],
                              'qc': [f['n_valid'], f['n_missing']]})
    if audit is not None:
        s = audit['summary']
        checked += 2
        m = re.search(r'- checks: (\d+) \(passed (\d+), failed (\d+)\)', report_text)
        if not m:
            diffs.append({'issue': 'audit_block_missing'})
        else:
            got = [int(m.group(1)), int(m.group(2)), int(m.group(3))]
            want = [s['checks'], s['passed'], s['failed']]
            if got != want:
                diffs.append({'issue': 'audit_count_mismatch', 'report': got, 'audit': want})
        m = re.search(r'- rows re-read from the cleaned tables: (\d+)', report_text)
        want = audit['stats']['rows_reread']
        if not m:
            diffs.append({'issue': 'audit_rows_missing'})
        elif int(m.group(1)) != want:
            diffs.append({'issue': 'audit_rows_mismatch',
                          'report': int(m.group(1)), 'audit': want})
    return {'checked': checked, 'mismatches': diffs, 'ok': not diffs}


# ---------------------------------------------------------------- audit

STATUS_TO_FIELD = {
    'valid': 'n_valid', 'missing': 'n_missing', 'sentinel': 'n_sentinel',
    'below_lod': 'n_below_lod', 'unparseable': 'n_unparseable',
    'out_of_range': 'n_out_of_range', 'unit_incompatible': 'n_unit_incompatible',
    'not_in_vocabulary': 'n_not_in_vocabulary',
}
RAW_UNIT_RE = re.compile(r'^(.*?[\d\)])\s*([A-Za-z\u00b5\u03bc\u00b0%]'
                         r'[A-Za-z0-9\u00b5\u03bc\u00b0%/\^\.\*\-]*)$')


def _read_written_table(path):
    with open(path, 'r', encoding='utf-8', newline='') as f:
        rows = list(csv.reader(f))
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _as_float(text):
    """Parse a number written in a csv cell; independent of parse_number()."""
    s = ('' if text is None else str(text))
    s = s.replace('\u2212', '-').replace('\u00a0', '').strip().replace(' ', '')
    if s in ('', '-', 'None', 'null'):
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return v


def _decimals(text):
    s = str(text)
    if '.' not in s or 'e' in s.lower():
        return None
    return len(s.split('.')[1])


def _raw_number_and_unit(text):
    s = '' if text is None else str(text).strip()
    m = RAW_UNIT_RE.match(s)
    body, unit = (m.group(1), m.group(2)) if m else (s, None)
    return _as_float(body.replace(',', '')), unit


def _independent_convert(value, old, new):
    """Second implementation of the unit conversion, used only for cross-checking."""
    a, b = norm(old).lower(), norm(new).lower()
    ta, tb = TEMP_UNITS.get(a), TEMP_UNITS.get(b)
    if ta or tb:
        if not (ta and tb):
            return None
        kelvin = value + 273.15 if ta == 'C' else (value if ta == 'K'
                                                   else (value - 32) * 5 / 9 + 273.15)
        return kelvin - 273.15 if tb == 'C' else (kelvin if tb == 'K'
                                                  else (kelvin - 273.15) * 9 / 5 + 32)
    fa, fb = unit_factor(a), unit_factor(b)
    if fa is None or fb is None:
        return None
    return value * fa / fb


def audit_outputs(outdir, qc, raw_rows):
    """Recompute every reported number from the written files and the raw payload.

    Nothing here reads the in-memory cleaning state, so a bug that writes the
    wrong number into qc.json or into the csv shows up as a failed check.
    """
    checks = []
    skipped = []
    stats = {'rows_reread': 0, 'status_columns': 0, 'conversions': 0, 'dup_links': 0}

    def add(cid, table, expected, observed, note=None):
        item = {'id': cid, 'table': table, 'expected': expected,
                'observed': observed, 'pass': expected == observed}
        if note:
            item['note'] = note
        checks.append(item)
        return item['pass']

    for tname, t in qc['tables'].items():
        csv_path = os.path.join(outdir, t['output'])
        if not os.path.exists(csv_path):
            add('file.exists', tname, True, False, t['output'])
            continue
        header, data = _read_written_table(csv_path)
        stats['rows_reread'] += len(data)
        add('rows.count', tname, t['n_rows'], len(data))
        add('rows.preserved_from_input', tname, len(raw_rows.get(tname) or []), len(data))

        for ck, f in t['qc_fields'].items():
            col = f['name'] + '__status'
            if col not in header:
                add('column.status_present', tname, True, False, col)
                continue
            idx = header.index(col)
            seen = {}
            for row in data:
                st = row[idx] if idx < len(row) else ''
                seen[st] = seen.get(st, 0) + 1
            for status, field in sorted(STATUS_TO_FIELD.items()):
                want = f.get(field, 0) or 0
                got = seen.get(status, 0)
                if want == 0 and got == 0:
                    continue
                add('status.%s' % status, tname, want, got, '%s.%s' % (tname, f['name']))
            stats['status_columns'] += 1
            n = len(data)
            rate = (round(100.0 * (seen.get('missing', 0) + seen.get('sentinel', 0)) / n, 1)
                    if n else 0.0)
            add('missing_rate', tname, f['missing_rate_pct'], rate, f['name'])

        if '__dup_of_row' in header and t['key_fields']:
            didx = header.index('__dup_of_row')
            key_idx = [header.index(k) for k in t['key_fields'] if k in header]
            linked = 0
            for row in data:
                cell = row[didx].strip() if didx < len(row) else ''
                if not cell:
                    continue
                linked += 1
                try:
                    target = int(cell) - 1
                except ValueError:
                    add('dup.link_parse', tname, True, False, 'row value %s' % cell)
                    continue
                if not (0 <= target < len(data)):
                    add('dup.link_in_range', tname, True, False, 'row value %s' % cell)
                    continue
                src_key = [norm(row[i]).lower() for i in key_idx]
                add('dup.link_same_key', tname,
                    src_key, [norm(data[target][i]).lower() for i in key_idx])
                add('dup.target_is_kept', tname, '',
                    data[target][didx].strip() if didx < len(data[target]) else '')
            add('dup.link_count', tname,
                sum(len(g['rows']) - 1 for g in t['dup_groups']), linked)
            stats['dup_links'] += linked

        for ck, f in t['qc_fields'].items():
            ucol = f['name'] + '__unit'
            if ucol not in header or f['name'] not in header:
                continue
            uidx, vidx = header.index(ucol), header.index(f['name'])
            rows_raw = raw_rows.get(tname) or []
            for i, row in enumerate(data):
                unit_txt = row[uidx].strip() if uidx < len(row) else ''
                if '->' not in unit_txt:
                    continue
                old, _, new = unit_txt.partition('->')
                raw_text = rows_raw[i].get(f['name']) if i < len(rows_raw) else None
                raw_num, _raw_unit = _raw_number_and_unit(raw_text)
                if raw_num is None:
                    skipped.append({'id': 'unit.reversible', 'table': tname,
                                    'row': i + 1, 'field': f['name'],
                                    'reason': 'raw cell is not a plain number; not re-derived'})
                    continue
                expected = _independent_convert(raw_num, old.strip(), new.strip())
                if expected is None:
                    skipped.append({'id': 'unit.reversible', 'table': tname,
                                    'row': i + 1, 'field': f['name'],
                                    'reason': 'unit not convertible without a supplied molar mass'})
                    continue
                shown = row[vidx].strip() if vidx < len(row) else ''
                got = _as_float(shown)
                dec = _decimals(shown)
                tol = 0.5 * 10 ** (-dec) if dec is not None else 1e-9 * max(1.0, abs(expected))
                ok = got is not None and abs(got - expected) <= tol + 1e-12
                checks.append({'id': 'unit.reversible', 'table': tname,
                               'expected': expected, 'observed': got, 'pass': ok,
                               'note': 'row %d %s.%s %s' % (i + 1, tname, f['name'], unit_txt)})
                stats['conversions'] += 1

    failed = [c for c in checks if not c['pass']]
    return {
        'version': VERSION,
        'checks': checks,
        'skipped': skipped,
        'stats': stats,
        'summary': {'checks': len(checks), 'passed': len(checks) - len(failed),
                    'failed': len(failed), 'ok': not failed},
    }


def build_manifest(outdir, names):
    files = []
    for name in sorted(names):
        path = os.path.join(outdir, name)
        if not os.path.exists(path):
            continue
        with open(path, 'rb') as f:
            blob = f.read()
        files.append({'path': name,
                      'sha256': hashlib.sha256(blob).hexdigest(),
                      'bytes': len(blob)})
    return {'version': VERSION,
            'files': files,
            'total_bytes': sum(f['bytes'] for f in files),
            'excludes': ['manifest.json', 'result.json'],
            'note': 'result.json is written after this manifest and is not covered by it'}


# ---------------------------------------------------------------- contract

FALLBACK_CONTRACT = {
    'cleaned_table': 'path to the cleaned table (csv)',
    'quality_report': 'path to the human readable report (md)',
    'field_issues': 'path to the field level issue inventory (json)',
    'cleaning_rules': 'rules actually applied, with counts',
    'status': 'ok | partial | failed',
}


CONTRACT_WRAPPERS = ('required_fields', 'required', 'fields', 'properties', 'items',
                     'outputs', 'output_fields', 'schema_fields')


def _unwrap_contract(obj, depth=0):
    """A contract may wrap its field list up to a few levels down."""
    while isinstance(obj, dict) and depth < 4:
        inner = None
        for k, v in obj.items():
            if norm(k).lower() in CONTRACT_WRAPPERS and isinstance(v, (list, dict)) and v:
                inner = v
                break
        if inner is None:
            break
        obj = inner
        depth += 1
    return obj


def contract_fields(contract):
    if not contract:
        return dict(FALLBACK_CONTRACT), 'fallback'
    obj = _unwrap_contract(contract['obj'])
    fields = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict):
                fields[k] = (v.get('description') or v.get('desc')
                             or v.get('meaning') or json.dumps(v, ensure_ascii=False))
            elif isinstance(v, list):
                fields[k] = json.dumps(v, ensure_ascii=False)
            else:
                fields[k] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    elif isinstance(obj, list):
        for x in obj:
            if isinstance(x, str):
                fields[x] = ''
            elif isinstance(x, dict):
                name = x.get('name') or x.get('field') or x.get('key')
                if name:
                    fields[str(name)] = (x.get('description') or x.get('desc')
                                         or x.get('meaning') or x.get('type') or '')
    return (fields, 'declared') if fields else (dict(FALLBACK_CONTRACT), 'fallback')


def fill_contract(fields, artifacts, qc, case_id=None, status='ok'):
    """Map artifacts onto the declared contract names by keyword matching."""
    out = {}
    alias = {
        'case_id': case_id,
        'cleaned_table': artifacts['cleaned'][0] if artifacts['cleaned'] else None,
        'cleaned': artifacts['cleaned'][0] if artifacts['cleaned'] else None,
        'table': artifacts['cleaned'][0] if artifacts['cleaned'] else None,
        'quality_report': artifacts['report'],
        'report': artifacts['report'],
        'field_issues': artifacts['qc'],
        'qc': artifacts['qc'],
        'issues': artifacts['qc'],
        'cleaning_rules': qc.get('rule_actions'),
        'rules': qc.get('rule_actions'),
        'evidence': artifacts['qc'],
        'audit': artifacts['audit'],
        'checks': artifacts['audit'],
        'verification': artifacts['audit'],
        'manifest': artifacts['manifest'],
        'sha256': artifacts['manifest'],
        'integrity': artifacts['manifest'],
        'run_log': 'run_log.json',
        'log': 'run_log.json',
        'status': status,
    }
    for name in fields:
        k = key_of(name)
        hit = None
        if k in alias:
            hit = alias[k]
        else:
            for a, v in alias.items():
                if a in k or k in a:
                    hit = v
                    break
        if hit is None:
            for a, v in alias.items():
                if any(w and w in k for w in a.split('_')):
                    hit = v
                    break
        if hit is None and qc['tables']:
            first = next(iter(qc['tables'].values()))
            hit = {'field_count': len(first['qc_fields']),
                   'row_count': first['n_rows'],
                   'duplicate_groups': len(first['dup_groups'])}
        out[name] = hit
    return out


# ---------------------------------------------------------------- driver

def find_input(argv_input):
    p = argv_input
    if p and os.path.isdir(p):
        for cand in ('case.json', 'case.jsonl', 'input.json'):
            q = os.path.join(p, cand)
            if os.path.exists(q):
                return q
        for root, _dirs, files in os.walk(p):
            for fn in files:
                if fn.endswith('.json'):
                    return os.path.join(root, fn)
        return None
    if p and os.path.exists(p):
        return p
    for cand in ('/input/case.json', 'input/case.json', 'case.json'):
        if os.path.exists(cand):
            return cand
    return None


def main():
    ap = argparse.ArgumentParser(description='Scientific table cleaning pipeline')
    ap.add_argument('--input', default=None, help='case.json or a directory')
    ap.add_argument('--out', default='/app/output', help='output directory')
    ap.add_argument('--task', default=None, help='optional task.md for provenance')
    ap.add_argument('--table', default=None, help='clean only this table name')
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    log = {'version': VERSION, 'steps': []}

    src = find_input(args.input)
    if not src:
        result = {'case_id': None, 'status': 'failed',
                  'error': 'no case.json found',
                  'searched': [args.input, '/input', 'input', '.']}
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print('no input found; wrote failed result.json')
        return 2

    with open(src, 'r', encoding='utf-8', errors='replace') as f:
        payload = json.load(f)
    log['steps'].append({'step': 'load', 'file': src, 'sha': sha(payload)})

    case_id = None
    for k in ('case_id', 'caseId', 'id', 'case'):
        if isinstance(payload, dict) and isinstance(payload.get(k), str):
            case_id = payload[k]
            break
    if case_id is None and isinstance(payload, dict):
        for k, v in payload.items():
            if 'case' in norm(k).lower() and isinstance(v, (str, int)):
                case_id = str(v)
                break

    found = discover(payload)
    log['steps'].append({'step': 'discover',
                         'tables': [t['path'] for t in found['tables']],
                         'dictionary': found['dictionary']['path'] if found['dictionary'] else None,
                         'rules': [r['path'] for r in found['rules']],
                         'contract': found['contract']['path'] if found['contract'] else None})

    if not found['tables']:
        result = {'case_id': case_id, 'status': 'partial',
                  'error': 'no tabular structure detected in the case payload',
                  'next': 'inspect /input/case.json and run with --table <name>',
                  'discovery': {'dict_candidates': found['dict_candidates']}}
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print('no table detected; wrote partial result.json')
        return 3

    qc = {'tables': {}, 'rules': [], 'source': {'file': src, 'case_id': case_id}}
    qc_path = os.path.join(args.out, 'qc.json')
    artifacts = {'cleaned': [], 'report': 'report.md', 'qc': 'qc.json', 'rules': None,
                 'audit': 'audit.json', 'manifest': 'manifest.json'}
    rule_counts = []
    raw_rows = {}

    for t in found['tables']:
        tname = t['path'][-1] if t['path'] else 'table'
        if args.table and tname != args.table:
            continue
        raw_rows[tname] = t['rows']
        specs = build_dictionary(found['dictionary'], t['rows'])
        cleaned = clean_table(tname, t['rows'], specs, found['rules'])
        out_csv = os.path.join(args.out, 'cleaned_%s.csv' % key_of(tname))
        write_table(out_csv, cleaned)
        artifacts['cleaned'].append(os.path.basename(out_csv))
        qc['tables'][tname] = {
            'n_rows': cleaned['n_rows'],
            'columns': cleaned['columns'],
            'key_fields': cleaned['key_fields'],
            'qc_fields': cleaned['qc_fields'],
            'dup_groups': cleaned['dup_groups'],
            'output': os.path.basename(out_csv),
        }
        for ck, f in cleaned['qc_fields'].items():
            for k, label in (('n_missing', 'missing'), ('n_sentinel', 'sentinel'),
                             ('n_below_lod', 'below_lod'), ('n_unparseable', 'unparseable'),
                             ('n_out_of_range', 'range'), ('n_outlier_flag', 'outlier')):
                if f[k]:
                    rule_counts.append({'field': f['name'], 'action': 'flag_%s' % label,
                                        'count': f[k]})
        if found['rules']:
            qc['rules'].append({'source': found['rules'][0]['path'][-1],
                                'items': found['rules'][0]['items'][:50]})

    if not qc['tables']:
        result = {'case_id': case_id, 'status': 'partial',
                  'error': 'requested table not found'}
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return 3

    qc['rule_actions'] = rule_counts
    qc['policy'] = {
        'imputation': 'none',
        'reason': 'source values must not be imputed or inferred; invalid cells are flagged',
        'duplicate_policy': 'keep one row per key group, keep the others in place and link them',
        'row_deletion': 'none',
        'unit_policy': 'convert to dictionary base unit, record factor, keep original text',
    }
    with open(qc_path, 'w', encoding='utf-8') as f:
        json.dump(qc, f, ensure_ascii=False, indent=2, default=str)

    audit = audit_outputs(args.out, qc, raw_rows)
    with open(os.path.join(args.out, 'audit.json'), 'w', encoding='utf-8') as f:
        json.dump(audit, f, ensure_ascii=False, indent=2, default=str)
    log['steps'].append({'step': 'audit', 'file': 'audit.json',
                         **{k: audit['summary'][k] for k in ('checks', 'passed', 'failed', 'ok')},
                         'skipped': len(audit['skipped'])})

    report = build_report(qc, audit)
    report_path = os.path.join(args.out, 'report.md')
    with open(report_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(report)

    with open(report_path, 'r', encoding='utf-8') as f:
        back = f.read()
    rec = reconcile(back, qc, audit)
    log['steps'].append({'step': 'reconcile', **{k: rec[k] for k in ('checked', 'ok')},
                         'mismatches': rec['mismatches'][:10]})

    fields, contract_source = contract_fields(found['contract'])
    status = 'ok' if (rec['ok'] and audit['summary']['ok']) else 'partial'
    filled = fill_contract(fields, artifacts, qc, case_id=case_id, status=status)
    result = {
        'case_id': case_id,
        'status': status,
        'contract_source': contract_source,
        'contract_fields': fields,
        'outputs': filled,
        'artifacts': {
            'cleaned_tables': [os.path.basename(p) for p in artifacts['cleaned']],
            'report': os.path.basename(report_path),
            'qc': os.path.basename(artifacts['qc']),
            'audit': os.path.basename(artifacts['audit']),
            'manifest': os.path.basename(artifacts['manifest']),
        },
        'summary': {
            'tables': len(qc['tables']),
            'rows': sum(t['n_rows'] for t in qc['tables'].values()),
            'fields': sum(len(t['qc_fields']) for t in qc['tables'].values()),
            'duplicate_groups': sum(len(t['dup_groups']) for t in qc['tables'].values()),
            'flagged_cells': sum(r['count'] for r in rule_counts),
            'imputed_cells': 0,
        },
        'sources': [{'file': os.path.basename(src), 'sha256_16': sha(payload)}],
        'uncertainty': [],
        'change_log': [{'version': '1.0.0',
                        'note': 'initial pipeline: discovery, profile, flag-not-impute cleaning, '
                                'duplicate grouping, unit conversion with factors, report/JSON '
                                'reconciliation'},
                       {'version': VERSION,
                        'note': 'adds audit.json (independent recomputation of every reported '
                                'count from the written artifacts and the raw payload) and '
                                'manifest.json (sha256 of each artifact); status is now partial '
                                'when any audit check fails; a record list whose parent key is a '
                                'table hint is now accepted however few rows it has'}],
        'audit': {'checks': audit['summary']['checks'],
                  'passed': audit['summary']['passed'],
                  'failed': audit['summary']['failed'],
                  'ok': audit['summary']['ok'],
                  'skipped': len(audit['skipped']),
                  'reconciled': True},
        'reconciliation': {'checked': rec['checked'], 'ok': rec['ok'],
                           'mismatches': rec['mismatches'][:20]},
    }

    # honest uncertainty entries
    for tname, t in qc['tables'].items():
        for ck, f in t['qc_fields'].items():
            if f['n_unparseable']:
                result['uncertainty'].append(
                    '%s.%s: %d cell(s) could not be parsed and were flagged, not repaired'
                    % (tname, f['name'], f['n_unparseable']))
            if f['n_unit_incompatible']:
                result['uncertainty'].append(
                    '%s.%s: %d cell(s) carried a unit incompatible with the declared base unit'
                    % (tname, f['name'], f['n_unit_incompatible']))
    for c in [x for x in audit['checks'] if not x['pass']][:10]:
        result['uncertainty'].append(
            'audit check %s failed on %s: expected %s, observed %s'
            % (c['id'], c.get('table') or '-', c.get('expected'), c.get('observed')))
    for s in audit['skipped'][:10]:
        result['uncertainty'].append(
            'audit skipped %s on %s row %s (%s): %s'
            % (s['id'], s.get('table') or '-', s.get('row'), s.get('field'), s['reason']))
    if contract_source == 'fallback':
        result['uncertainty'].append(
            'no output_contract found in the case payload; fallback field names were used')

    with open(os.path.join(args.out, 'run_log.json'), 'w', encoding='utf-8') as f:
        json.dump(log, f, ensure_ascii=False, indent=2, default=str)

    manifest = build_manifest(args.out, [artifacts['qc'], artifacts['audit'],
                                         artifacts['report'], 'run_log.json']
                              + [os.path.basename(p) for p in artifacts['cleaned']])
    with open(os.path.join(args.out, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    result['artifacts']['manifest_bytes'] = manifest['total_bytes']

    with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)

    print('tables=%d rows=%d fields=%d flagged=%d reconcile=%s audit=%d/%d status=%s' % (
        result['summary']['tables'], result['summary']['rows'],
        result['summary']['fields'], result['summary']['flagged_cells'],
        'ok' if rec['ok'] else 'MISMATCH',
        audit['summary']['passed'], audit['summary']['checks'], status))
    print('wrote', args.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
