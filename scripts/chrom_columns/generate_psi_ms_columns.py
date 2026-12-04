#!/usr/bin/env python3
"""Generate psi-ms-columns.obo-fragment from the RepoRT column catalog.

The fragment is [Term] stanzas only, which scripts/build_release_obo.py splices into
psi-ms-core.obo. It has no header, and the terms it references are defined in core:

    MS:5000000+  <company> chromatographic column model   is_a MS:1004013
    MS:5001000+  <model>                           is_a its vendor term, MS:1003921
                 has_separation_mode and usp_designation when every catalog row agrees

The previous fragment is the only state. A term's identity is RepoRT's
(company, column) key, which parse_state rebuilds from the OBO, so an id survives any
change of label. A model that leaves the catalog becomes an obsolete term and is
un-obsoleted if it returns: no id is ever deleted or reused. A changed name is kept as
an EXACT synonym.

The catalog is never corrected. A malformed file aborts the run, and a model whose
rows disagree on mode or usp gets neither and is reported for fixing upstream.

.github/repo-rt/psi-ms-column-ids.tsv is written from the fragment for RepoRT to join
on, and never read back. RepoRT may mirror the ids in a psi_ms_id catalog column,
which is cross-checked and is the only proof of a rename (see apply_mirror).

Usage:
    generate_psi_ms_columns.py --input column_database.tsv
    generate_psi_ms_columns.py --check-core-refs
    generate_psi_ms_columns.py --check-state
"""

import argparse
import csv
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import fastobo
from fastobo.id import PrefixedIdent, UnprefixedIdent
from fastobo.pv import LiteralPropertyValue
from fastobo.syn import Synonym
from fastobo.term import (
    CommentClause,
    DefClause,
    IsAClause,
    IsObsoleteClause,
    NameClause,
    PropertyValueClause,
    RelationshipClause,
    SubsetClause,
    SynonymClause,
    TermFrame,
)
from fastobo.xref import Xref, XrefList

OUTPUT_DEFAULT = "psi-ms-columns.obo-fragment"
MAPPING_DEFAULT = ".github/repo-rt/psi-ms-column-ids.tsv"
CORE_DEFAULT = "psi-ms-core.obo"
MAPPING_HEADER = "company\tcolumn\tpsi_ms_id"

VENDOR_BAND = (5000000, 5000999)
LEAF_BAND = (5001000, 5999999)

# A catalog keeping fewer than this fraction of the live models is taken for a
# truncated download.
MIN_RETAIN_FRACTION = 0.5

SUBSET = "columns"
PSI_MS = PrefixedIdent("PSI", "MS")
XSD_STRING = PrefixedIdent("xsd", "string")

# The wording of these four is state: parse_state reads identity back from it.
VENDOR_SUFFIX = " chromatographic column model"
MADE_BY = " liquid chromatographic column model manufactured by "
OBSOLETE_MODEL = (
    "This term was made obsolete because the column model was removed from RepoRT."
)
OBSOLETE_VENDOR = (
    "This term was made obsolete because all of this manufacturer's column models "
    "were removed from RepoRT."
)

# Separation mode -> (technique term id, its name, adjective used in the definition).
MODE_INFO = {
    "RP": ("MS:1003582", "reversed phase chromatography", "reversed-phase"),
    "NP": ("MS:1003583", "normal phase chromatography", "normal-phase"),
    "HILIC": ("MS:1003584", "hydrophilic interaction liquid chromatography", "HILIC"),
    "IEX": ("MS:1003579", "ion-exchange chromatography", "ion-exchange"),
    "SEC": ("MS:1003580", "size-exclusion chromatography", "size-exclusion"),
    "mixed": ("MS:1003586", "mixed mode chromatography", "mixed-mode"),
}
# Catalog "mode" cell -> separation mode.
TSV_MODE = {m: m for m in ("RP", "NP", "HILIC", "IEX", "SEC")} | {"mixed-Mode": "mixed"}
# Cells meaning "no value", compared casefolded. Any other unmapped mode is reported.
NON_MODES = {"", "na", "n/a", "other", "unknown"}
NO_ID = {"", "na", "n/a"}
NO_USP = NO_ID | {"n.a.", "n.d.", "nd", "-", "--", "none", "null", "unknown", "?"}
USP_CODE = re.compile(r"[LGS]\d{1,3}")

# What the fragment references in psi-ms-core.obo, by id and expected name.
PARENT_ID = "MS:1004013"
LIQUID_COLUMN = "MS:1003921"
REQUIRED_CORE_TERMS = {
    PARENT_ID: "chromatographic column model",
    LIQUID_COLUMN: "liquid chromatographic column",
    **{term_id: name for term_id, name, _ in MODE_INFO.values()},
}
REQUIRED_CORE_TYPEDEFS = ("has_separation_mode", "usp_designation")
REQUIRED_COLUMNS = ("company", "column", "mode", "usp")


def ms_num(ms_id):
    return int(ms_id.split(":")[1])


def in_band(ms_id, band):
    return band[0] <= ms_num(ms_id) <= band[1]


def some(items, limit=10):
    """The first few items, for an error message."""
    return f"{items[:limit]}{' ...' if len(items) > limit else ''}"


# --- reading the catalog -------------------------------------------------------


def clean(text):
    """Drop control and format characters and collapse whitespace.

    Not NFKC: it rewrites visible names (π² to π2, µ to μ) and so changes keys."""
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))
    return re.sub(r"\s+", " ", text).strip()


def read_catalog(tsv_path):
    """The catalog rows as dicts of literal strings, or ValueError if it is malformed.

    QUOTE_NONE: a TSV has no quoting, so only tabs delimit fields."""
    try:
        with open(tsv_path, encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
            lines = [(n, fields) for n, fields in enumerate(reader, start=1) if fields]
    except UnicodeDecodeError as e:
        raise ValueError(
            f"{tsv_path} is not valid UTF-8 ({e}); the catalog must be pre-cleaned "
        )
    if not lines:
        raise ValueError(f"{tsv_path} is empty or has no header row")
    header = lines[0][1]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"catalog is missing required columns: {missing}")
    # A newline inside a cell splits a row in two, and each half would mint a term.
    ragged = [n for n, fields in lines[1:] if len(fields) != len(header)]
    if ragged:
        raise ValueError(
            f"{tsv_path} has row(s) with the wrong field count at line(s) "
            f"{some(ragged)} (the header has {len(header)} tab-separated fields); fix "
            "the field count upstream rather than letting the row be padded, dropped "
            "or shifted"
        )
    rows = [dict(zip(header, fields)) for _, fields in lines[1:]]
    # A cell wrapped in quotes comes from a CSV export and would change keys or values.
    quoted = sorted(
        {
            f"{column}={row[column].strip()!r}"
            for row in rows
            for column in REQUIRED_COLUMNS
            if re.fullmatch(r'".*"', row[column].strip(), re.S)
        }
    )
    if quoted:
        raise ValueError(
            f"{tsv_path} has CSV-quoted field(s): {some(quoted)}; a tab-delimited "
            "catalog must not wrap fields in double quotes (strip the quoting upstream)"
        )
    return rows


def usp_tokens(cell):
    """Split a usp cell such as 'L1/L11' into (USP packing codes, rejected tokens)."""
    if cell.strip().casefold() in NO_USP:
        return [], []
    codes, rejected = [], []
    for token in filter(None, (t.strip() for t in re.split(r"[/,;]", cell))):
        if USP_CODE.fullmatch(token.upper()):
            codes.append(token.upper())
        else:
            rejected.append(token)
    return codes, rejected


def usp_sort_key(code):
    return int(code[1:]), code


def load_models(tsv_path):
    """Group the catalog rows (one per column size) by model.

    Returns ({(company, column): {"modes", "usps", "ms_ids"}}, notes). Each value is a
    Counter of the distinct cell values over the model's rows. notes counts the input
    that was skipped: rows without a key, unknown modes, non-USP tokens."""
    models = {}
    notes = {"dropped_rows": 0, "unmapped_modes": Counter(), "rejected_usp": Counter()}
    for row in read_catalog(tsv_path):
        key = clean(row["company"]), clean(row["column"])
        if not all(key):
            notes["dropped_rows"] += 1
            continue
        entry = models.setdefault(
            key, {"modes": Counter(), "usps": Counter(), "ms_ids": Counter()}
        )
        mode = row["mode"].strip()
        if mode in TSV_MODE:
            entry["modes"][TSV_MODE[mode]] += 1
        elif mode.casefold() not in NON_MODES:
            notes["unmapped_modes"][mode] += 1
        codes, rejected = usp_tokens(row["usp"])
        notes["rejected_usp"].update(rejected)
        if codes:
            entry["usps"]["/".join(sorted(set(codes), key=usp_sort_key))] += 1
        ms_id = row.get("psi_ms_id", "").strip()
        if ms_id.casefold() not in NO_ID:
            entry["ms_ids"][ms_id] += 1
    return models, notes


def agreed(values):
    """The value every row of a model gave, or None. Disagreement is never voted on."""
    return next(iter(values)) if len(values) == 1 else None


# --- naming ----------------------------------------------------------------------


def colliding_names(keys):
    """Model names used by more than one company."""
    companies = defaultdict(set)
    for company, column in keys:
        companies[column].add(company)
    return {column for column, sharers in companies.items() if len(sharers) > 1}


def leaf_label(company, column, colliding):
    return f"{column} ({company})" if column in colliding else column


def with_period(sentence):
    return sentence if sentence.endswith(".") else sentence + "."


def leaf_definition(company, mode):
    if not mode:
        return with_period(f"A{MADE_BY}{company}")
    adjective = MODE_INFO[mode][2]
    article = "An" if adjective[0].lower() in "aeiou" else "A"
    return with_period(f"{article} {adjective}{MADE_BY}{company}")


# --- stanzas -----------------------------------------------------------------------


def ms(term_id):
    return PrefixedIdent(*term_id.split(":"))


def commented(clause, name):
    """Add the `! name` comment that follows a referenced id."""
    clause.comment = name
    return clause


def stanza(term_id, name, definition, synonyms, clauses, comment=None):
    """One [Term] stanza as text, serialised (and so escaped) by fastobo."""
    frame = TermFrame(
        ms(term_id),
        [
            NameClause(name),
            DefClause(definition, XrefList([Xref(PSI_MS)])),
            SubsetClause(UnprefixedIdent(SUBSET)),
            *([CommentClause(comment)] if comment else []),
            *(SynonymClause(Synonym(synonym, "EXACT")) for synonym in synonyms),
            *clauses,
        ],
    )
    return str(frame).rstrip("\n")


def vendor_stanza(term_id, company, synonyms):
    return stanza(
        term_id,
        f"{company}{VENDOR_SUFFIX}",
        with_period(f"Chromatographic column model manufactured by {company}"),
        synonyms,
        [commented(IsAClause(ms(PARENT_ID)), REQUIRED_CORE_TERMS[PARENT_ID])],
    )


def leaf_stanza(term_id, company, vendor_id, name, mode, usp_codes, synonyms):
    clauses = [
        commented(IsAClause(ms(vendor_id)), f"{company}{VENDOR_SUFFIX}"),
        commented(IsAClause(ms(LIQUID_COLUMN)), REQUIRED_CORE_TERMS[LIQUID_COLUMN]),
    ]
    if mode:
        mode_id, mode_name, _ = MODE_INFO[mode]
        clauses.append(
            commented(
                RelationshipClause(UnprefixedIdent("has_separation_mode"), ms(mode_id)),
                mode_name,
            )
        )
    clauses += [
        PropertyValueClause(
            LiteralPropertyValue(UnprefixedIdent("usp_designation"), code, XSD_STRING)
        )
        for code in usp_codes
    ]
    return stanza(term_id, name, leaf_definition(company, mode), synonyms, clauses)


def obsolete_stanza(term_id, name, definition, synonyms, is_vendor):
    """An obsolete term keeps its name, definition and synonyms, and no is_a (#568)."""
    return stanza(
        term_id,
        name,
        definition,
        synonyms,
        [IsObsoleteClause(True)],
        comment=OBSOLETE_VENDOR if is_vendor else OBSOLETE_MODEL,
    )


# --- core references ---------------------------------------------------------------


def check_core_refs(core_path):
    """Count what the fragment references in core, or raise ValueError listing every
    term or typedef that is missing, renamed or obsolete there."""
    terms, typedefs, obsolete, replaced_by = {}, {}, set(), {}
    for frame in fastobo.load(core_path):
        if isinstance(frame, TermFrame):
            table = terms
        elif isinstance(frame, fastobo.typedef.TypedefFrame):
            table = typedefs
        else:
            continue
        ref_id = str(frame.id)
        table.setdefault(ref_id, None)
        # Term and typedef clauses are separate classes, so match on the tag.
        for clause in frame:
            tag = clause.raw_tag()
            if tag == "name":
                table[ref_id] = clause.name
            elif tag == "is_obsolete" and clause.obsolete:
                obsolete.add(ref_id)
            elif tag == "replaced_by":
                replaced_by[ref_id] = clause.raw_value()

    def obsolete_note(ref_id):
        successor = replaced_by.get(ref_id)
        return f"{ref_id} is obsolete in {core_path}" + (
            f" (replaced_by {successor}; point the fragment at it)"
            if successor
            else " and has no replaced_by"
        )

    problems = []
    for term_id, expected in sorted(REQUIRED_CORE_TERMS.items()):
        actual = terms.get(term_id)
        if actual is None:
            problems.append(
                f"{term_id} is not defined in {core_path} (expected {expected!r})"
            )
        elif actual != expected:
            problems.append(
                f"{term_id} is named {actual!r} in {core_path}, expected {expected!r}"
            )
        elif term_id in obsolete:
            problems.append(obsolete_note(term_id))
    for typedef_id in sorted(REQUIRED_CORE_TYPEDEFS):
        if typedef_id not in typedefs:
            problems.append(f"typedef {typedef_id} is not declared in {core_path}")
        elif typedef_id in obsolete:
            problems.append(obsolete_note(typedef_id))
    if problems:
        raise ValueError(
            f"{core_path} no longer provides what this fragment references:\n  "
            + "\n  ".join(problems)
        )
    return len(REQUIRED_CORE_TERMS) + len(REQUIRED_CORE_TYPEDEFS)


# --- state: the previous fragment --------------------------------------------------


@dataclass(frozen=True)
class PriorTerm:
    key: tuple[str, str]  # (company, column); column is "" for a vendor term
    name: str
    definition: str
    synonyms: frozenset[str]
    obsolete: bool


def parse_state(frames, source):
    """{id: PriorTerm} for a generated fragment. The inverse of the stanza builders.

    The key is rebuilt from the OBO:
      vendor term     company = name without VENDOR_SUFFIX
      live model      company = that of its vendor parent
      obsolete model  company = the vendor whose name ends its definition
      column          the name, without " (<company>)" when another company has a
                      term named "<column> (<that company>)"
    Raises ValueError for a fragment the builders could not have written."""
    errors, raw = [], {}
    for frame in frames:
        ms_id = str(frame.id)
        if not re.fullmatch(r"MS:\d{7}", ms_id) or not (
            in_band(ms_id, VENDOR_BAND) or in_band(ms_id, LEAF_BAND)
        ):
            errors.append(f"{ms_id}: not an id in the vendor or model band")
        elif ms_id in raw:
            errors.append(f"{ms_id}: defined more than once")
        else:
            raw[ms_id] = frame

    def values(ms_id, clause_type, get):
        return [get(c) for c in raw[ms_id] if isinstance(c, clause_type)]

    names, definitions = {}, {}
    for ms_id in raw:
        name = values(ms_id, NameClause, lambda c: c.name)
        definition = values(ms_id, DefClause, lambda c: c.definition)
        if len(name) == len(definition) == 1:
            names[ms_id], definitions[ms_id] = name[0], definition[0]
        else:
            errors.append(f"{ms_id}: expected exactly one name and one def")
    obsolete = {
        i for i in names if any(values(i, IsObsoleteClause, lambda c: c.obsolete))
    }

    company = {}  # id -> company, vendor terms first
    for ms_id, name in names.items():
        if not in_band(ms_id, VENDOR_BAND):
            continue
        if name.endswith(VENDOR_SUFFIX):
            company[ms_id] = name.removesuffix(VENDOR_SUFFIX)
        else:
            errors.append(f"{ms_id}: vendor name does not end in {VENDOR_SUFFIX!r}")
    by_sentence_end = defaultdict(list)
    for vendor in company.values():
        by_sentence_end[with_period(vendor)].append(vendor)
    leaves = [i for i in names if in_band(i, LEAF_BAND)]
    vendor_company = dict(company)
    for ms_id in leaves:
        if ms_id in obsolete:
            makers = by_sentence_end.get(definitions[ms_id].partition(MADE_BY)[2], [])
            expected = "vendor named in its def"
        else:
            parents = values(ms_id, IsAClause, lambda c: str(c.term))
            makers = [vendor_company[p] for p in parents if p in vendor_company]
            expected = "vendor parent"
        if len(makers) == 1:
            company[ms_id] = makers[0]
        else:
            errors.append(
                f"{ms_id}: expected exactly one {expected}, found {len(makers)}"
            )

    def suffix(ms_id):
        return f" ({company[ms_id]})"

    sharers = defaultdict(set)  # column -> companies whose term carries the suffix
    for ms_id in leaves:
        if ms_id in company and names[ms_id].endswith(suffix(ms_id)):
            sharers[names[ms_id].removesuffix(suffix(ms_id))].add(company[ms_id])

    state, by_key = {}, {}
    for ms_id, name in names.items():
        if ms_id not in company:
            continue
        column = ""
        if in_band(ms_id, LEAF_BAND):
            column = name.removesuffix(suffix(ms_id))
            if len(sharers[column]) < 2:
                column = name
        key = (company[ms_id], column)
        if key in by_key:
            errors.append(f"{ms_id} and {by_key[key]} both read back as {key!r}")
            continue
        by_key[key] = ms_id
        synonyms = values(ms_id, SynonymClause, lambda c: c.synonym)
        state[ms_id] = PriorTerm(
            key,
            name,
            definitions[ms_id],
            frozenset(s.desc for s in synonyms if s.scope == "EXACT"),
            ms_id in obsolete,
        )
    if errors:
        raise ValueError(
            f"{source}: cannot rebuild the (company, column) keys of {len(errors)} "
            "term(s) (was the fragment edited by hand?):\n  "
            + "\n  ".join(errors[:20])
            + ("\n  ..." if len(errors) > 20 else "")
        )
    return state


def read_state(path):
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"{path} not found: the previous fragment is required to preserve "
            "published ids. Pass --reset-ids only to mint a fresh baseline (every id "
            "changes)."
        )
    return parse_state(fastobo.load(path), path)


def assign_ids(keys, ids, band):
    """{key: id}: the known id, else the next one above the highest ever used."""
    used = [ms_num(i) for i in ids.values() if in_band(i, band)]
    nxt = max(used, default=band[0] - 1) + 1
    result = {}
    for key in keys:
        if key in ids:
            if not in_band(ids[key], band):
                raise RuntimeError(f"id {ids[key]} for {key!r} is outside band {band}")
            result[key] = ids[key]
        else:
            if nxt > band[1]:
                raise RuntimeError(f"id band {band} exhausted; widen it")
            result[key] = f"MS:{nxt}"
            nxt += 1
    return result


def apply_mirror(models, ids):
    """Check the catalog's psi_ms_id column against `ids` and apply proven renames.

    Returns (ids, [(old_key, new_key, id)]). A new key carrying the id of a key that
    has left the catalog is a rename, and the id moves to it. A blank cell is a new
    model. Anything else that disagrees raises ValueError."""
    by_id = {i: k for k, i in ids.items()}
    problems, renames = [], []
    for key, entry in sorted(models.items()):
        mirrored = sorted(entry["ms_ids"])
        if not mirrored:
            continue
        if len(mirrored) > 1:
            problems.append(f"conflicting ids within model {key!r}: {mirrored}")
            continue
        (mirror,) = mirrored
        holder = by_id.get(mirror)
        if key in ids:
            if mirror != ids[key]:
                problems.append(f"drift: {key!r} mirror={mirror} fragment={ids[key]}")
        elif holder is None or holder in models or not holder[1]:
            if holder is None:
                what = "an id that was never minted"
            elif holder in models:
                what = f"the id of live model {holder!r}"
            else:
                what = f"the id of vendor term {holder[0]!r}"
            problems.append(f"new key {key!r} carries {what} (mirror={mirror})")
        else:
            del ids[holder]
            ids[key] = mirror
            by_id[mirror] = key
            renames.append((holder, key, mirror))
    if problems:
        raise ValueError(
            "psi_ms_id mirror disagrees with the previous fragment (aborting sync):\n  "
            + "\n  ".join(problems)
        )
    return ids, renames


# --- writing -----------------------------------------------------------------------


def render_mapping(ids):
    """The TSV RepoRT joins on: one row per term, vendor rows with an empty column."""
    rows = [f"{company}\t{column}\t{i}" for (company, column), i in sorted(ids.items())]
    return "\n".join([MAPPING_HEADER, *rows]) + "\n"


def build_columns_obo(models, prior=None, allow_shrink=False):
    """Return (fragment text, mapping text, report) for the catalog `models`.

    Every term of `prior` (read_state) is emitted again: live when its key is in the
    catalog, obsolete otherwise."""
    prior = prior or {}
    if not models:
        raise ValueError(
            "catalog produced 0 column models; refusing to write an empty module"
        )
    prior_leaves = sum(
        in_band(i, LEAF_BAND) and not t.obsolete for i, t in prior.items()
    )
    if not prior_leaves:
        print(
            "no live model in a previous fragment: the "
            f"{MIN_RETAIN_FRACTION:.0%} shrink floor is not enforced on this run"
        )
    elif len(models) < prior_leaves * MIN_RETAIN_FRACTION and not allow_shrink:
        raise ValueError(
            f"catalog shrank from {prior_leaves} to {len(models)} models "
            f"(<{MIN_RETAIN_FRACTION:.0%} retained); aborting as a likely truncated "
            "download. Re-run with --allow-shrink if the drop is intentional (no id "
            "moves: the vanished models become obsolete terms)."
        )

    known = {t.key: i for i, t in prior.items()}
    known, renames = apply_mirror(models, known) if known else (known, [])
    vendors = sorted({company for company, _ in models})
    ids = {
        **known,
        **assign_ids([(v, "") for v in vendors], known, VENDOR_BAND),
        **assign_ids(sorted(models), known, LEAF_BAND),
    }
    live = set(models) | {(v, "") for v in vendors}
    retired = {k: i for k, i in ids.items() if k not in live}

    # "A" and "A." end a definition identically, so an obsolete model of either could
    # not be read back. Refuse the pair before either has one.
    by_sentence_end = defaultdict(list)
    for company in sorted(company for company, column in ids if not column):
        by_sentence_end[with_period(company)].append(company)
    twins = [pair for pair in by_sentence_end.values() if len(pair) > 1]
    if twins:
        raise ValueError(
            "vendor names that differ only by a final full stop (merge them in the "
            f"upstream catalog): {twins}"
        )

    # Obsolete models count as sharers of a name, so a label never flips when one
    # retires or returns.
    leaf_keys = [key for key in ids if key[1]]
    colliding = colliding_names(leaf_keys)
    names = {
        ids[key]: leaf_label(*key, colliding) if key[1] else f"{key[0]}{VENDOR_SUFFIX}"
        for key in ids
    }
    labels = Counter(names[ids[key]] for key in leaf_keys)
    duplicates = sorted(label for label, n in labels.items() if n > 1)
    if duplicates:
        raise ValueError(
            f"non-unique leaf labels (fix in the upstream catalog): {duplicates}"
        )

    def synonyms(ms_id):
        """Every name the term has been published under, except its current one."""
        was = prior.get(ms_id)
        return sorted((was.synonyms | {was.name}) - {names[ms_id]}) if was else []

    report = {
        "synonyms": sorted(
            (i, t.name)
            for i, t in prior.items()
            if t.name != names[i] and t.name not in t.synonyms
        ),
        "deviations": [],
        "renames": renames,
        "minted": sorted((k, ids[k]) for k in live if k not in known),
        "retired": sorted((k, i) for k, i in retired.items() if not prior[i].obsolete),
        "resurrected": sorted(
            (k, known[k]) for k in live if k in known and prior[known[k]].obsolete
        ),
        "obsolete_total": len(retired),
    }

    stanzas = {}
    for vendor in vendors:
        vendor_id = ids[(vendor, "")]
        stanzas[vendor_id] = vendor_stanza(vendor_id, vendor, synonyms(vendor_id))
    for key, entry in models.items():
        company, _ = key
        usp = agreed(entry["usps"])
        stanzas[ids[key]] = leaf_stanza(
            ids[key],
            company,
            ids[(company, "")],
            names[ids[key]],
            agreed(entry["modes"]),
            usp.split("/") if usp else [],
            synonyms(ids[key]),
        )
        deviations = {
            field: dict(entry[f"{field}s"])
            for field in ("usp", "mode")
            if len(entry[f"{field}s"]) > 1
        }
        if deviations:
            report["deviations"].append((key, deviations))
    for (_, column), ms_id in retired.items():
        was = prior[ms_id]
        stanzas[ms_id] = obsolete_stanza(
            ms_id,
            names[ms_id],
            was.definition if was.obsolete else f"OBSOLETE {was.definition}",
            synonyms(ms_id),
            is_vendor=not column,
        )
    text = "\n\n".join(stanzas[i] for i in sorted(stanzas, key=ms_num)) + "\n"

    # The fragment is the next run's state, so it must read back to these keys.
    read_back = {
        t.key: i for i, t in parse_state(fastobo.loads(text), "output").items()
    }
    if read_back != ids:
        lost = sorted(set(ids.items()) - set(read_back.items()))
        raise ValueError(
            "the generated fragment would not read back to the same (company, column) "
            "keys, so ids could move on the next run (fix in the upstream catalog): "
            f"{some(lost)}"
        )
    return text, render_mapping(ids), report


def report_markdown(models, report):
    """The sync summary, printed to the log and pasted into the sync PR body."""

    def code(text):
        """A code span that catalog text cannot close: fenced one backtick longer
        than any run inside it."""
        fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
        pad = " " if text.startswith("`") or text.endswith("`") else ""
        return f"{fence}{pad}{text}{pad}{fence}"

    def key_str(key):
        company, column = key
        return code(f"{company} / {column}" if column else f"{company} (vendor)")

    def counts(counter):
        return [f"- {code(value)} — {n} row(s)" for value, n in sorted(counter.items())]

    # (heading, note or None, lines); a section is printed when it has lines.
    sections = [
        (
            "New ids minted",
            None,
            [f"- {key_str(k)} → {i}" for k, i in report["minted"]],
        ),
        (
            "Renames (id transferred, proven by the psi_ms_id mirror)",
            None,
            [
                f"- {key_str(old)} → {key_str(new)} (keeps {i})"
                for old, new, i in report["renames"]
            ],
        ),
        (
            "Names changed (old name kept as a synonym)",
            None,
            [f"- {i}: {code(old)}" for i, old in report["synonyms"]],
        ),
        (
            "Retired (left the catalog; term made obsolete, id preserved)",
            "_Policy: columns are annotation targets in perpetuity and should not "
            "leave repo-rt except error additions — before merging, check whether "
            "these upstream deletions should instead be restored in repo-rt._",
            [f"- {key_str(k)} ({i})" for k, i in report["retired"]],
        ),
        (
            "Resurrected (returned to the catalog; term un-obsoleted under its "
            "original id)",
            None,
            [f"- {key_str(k)} ({i})" for k, i in report["resurrected"]],
        ),
        (
            "Within-model value deviations (fix upstream)",
            None,
            [
                f"- {key_str(key)} — {field}={values}"
                for key, deviations in report["deviations"]
                for field, values in deviations.items()
            ],
        ),
        (
            "Unrecognised `mode` values (fix upstream)",
            "_Not in the generator's mode vocabulary, so every term built from these "
            "rows loses its `has_separation_mode` and its definition adjective. A whole "
            "vocabulary drifting (e.g. a casing change) shows up here as one value with "
            "a large count._",
            counts(report["unmapped_modes"]),
        ),
        (
            "Unrecognised `usp` values (fix upstream)",
            "_Not USP packing codes, so they are dropped rather than published as "
            "`usp_designation` annotations._",
            counts(report["rejected_usp"]),
        ),
    ]
    lines = [
        f"- vendors: {len({company for company, _ in models})}",
        f"- models: {len(models)}",
        f"- obsolete terms kept: {report['obsolete_total']}",
        "",
    ]
    for heading, note, items in sections:
        if items:
            lines += [f"### {heading} — {len(items)}"]
            lines += [note] if note else []
            lines += [*items, ""]
    if report["dropped_rows"]:
        lines += [
            f"### Rows dropped for a blank company/column — {report['dropped_rows']}",
            "",
        ]
    if not any(value for name, value in report.items() if name != "obsolete_total"):
        lines.append("No id changes, input problems or within-model deviations.")
    return "\n".join(lines).rstrip() + "\n"


def write_atomic(path, text):
    tmp = f"{path}.tmp"
    Path(tmp).write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", help="the RepoRT column_database.tsv")
    parser.add_argument("--output", default=OUTPUT_DEFAULT, help="fragment to rewrite")
    parser.add_argument("--mapping", default=MAPPING_DEFAULT, help="id TSV to write")
    parser.add_argument("--core", default=CORE_DEFAULT, help="psi-ms-core.obo")
    parser.add_argument("--report", help="write the Markdown sync summary here")
    parser.add_argument(
        "--reset-ids",
        action="store_true",
        help="ignore the previous fragment and mint every id afresh",
    )
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="accept a catalog that lost more than half of its models",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="run every check but write no file"
    )
    parser.add_argument(
        "--check-core-refs",
        action="store_true",
        help="only check that --core provides what the fragment references",
    )
    parser.add_argument(
        "--check-state",
        action="store_true",
        help="only check that --output reads back and that --mapping matches it",
    )
    args = parser.parse_args()

    if args.check_core_refs:
        n = check_core_refs(args.core)
        print(
            f"{args.core}: all {n} referenced terms and typedefs present, live, "
            "and named as expected"
        )
        return
    if args.check_state:
        state = read_state(args.output)
        expected = render_mapping({t.key: i for i, t in state.items()})
        if Path(args.mapping).read_text(encoding="utf-8") != expected:
            raise ValueError(
                f"{args.mapping} is not what {args.output} implies; it is generated, "
                "so regenerate it rather than editing either file by hand"
            )
        obsolete = sum(t.obsolete for t in state.values())
        print(
            f"{args.output}: {len(state)} terms ({obsolete} obsolete), every key "
            f"recovered; {args.mapping} matches"
        )
        return
    if args.input is None:
        parser.error(
            "--input is required unless --check-core-refs or --check-state is given"
        )

    check_core_refs(args.core)
    models, notes = load_models(args.input)
    prior = {} if args.reset_ids else read_state(args.output)
    obo_text, mapping_text, report = build_columns_obo(
        models, prior, allow_shrink=args.allow_shrink
    )

    if args.dry_run:
        print(f"dry run: {args.output} and {args.mapping} left untouched")
    else:
        Path(args.mapping).parent.mkdir(parents=True, exist_ok=True)
        # The fragment first: the mapping is derived from it.
        write_atomic(args.output, obo_text)
        print(f"wrote {args.output}")
        write_atomic(args.mapping, mapping_text)
        print(f"wrote {args.mapping}")

    text = report_markdown(models, {**report, **notes})
    if args.report:
        write_atomic(args.report, text)
        print(f"wrote {args.report}")
    print(text, end="")


if __name__ == "__main__":
    # Bad input, not a bug: print the message without a traceback. SyntaxError is
    # fastobo's, for a file that is not valid OBO.
    try:
        main()
    except (ValueError, RuntimeError, FileNotFoundError, SyntaxError) as exc:
        sys.exit(f"error: {exc}")
