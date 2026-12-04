#!/usr/bin/env python3
"""Fail if the spliced release OBO has unresolved references or unnamed terms.

This runs against the spliced psi-ms.obo and asserts that every MS:/PEFF: id referenced 
by a term is defined in the file, and every term carries a name. Ids in other namespaces 
(UO:, PATO:, NCIT:) are imported and are not expected to be defined here.

Related but narrower: `generate_psi_ms_columns.py --check-core-refs` checks the same
cross-file targets by id *and name*, so it also catches a rename -- which resolves
fine here, leaving only the `! label` comments silently wrong.

Usage:
    python scripts/check_aggregate.py <merged.obo>
"""

import re
import sys

LOCAL_PREFIXES = ("MS:", "PEFF:")
# Clauses whose value is a bare term id, and relationship/intersection_of clauses
# where the id is the last whitespace-separated token before any trailing comment.
ID_CLAUSE = re.compile(r"^(?:is_a|union_of|disjoint_from): (\S+)")
TYPED_CLAUSE = re.compile(r"^(?:relationship|intersection_of): \S+ (\S+)")


def scan(path):
    """Return (defined ids, named ids, referenced ids) across [Term] stanzas."""
    defined, named, refs = set(), set(), set()
    in_term, current = False, None
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        if line.startswith("[") and line.endswith("]"):
            in_term, current = line == "[Term]", None
            continue
        if not in_term:
            continue
        if line.startswith("id: "):
            current = line[4:].strip()
            defined.add(current)
        elif line.startswith("name: ") and current:
            named.add(current)
        else:
            m = ID_CLAUSE.match(line) or TYPED_CLAUSE.match(line)
            if m:
                refs.add(m.group(1))
    return defined, named, refs


def check(path):
    defined, named, refs = scan(path)
    local = {i for i in refs if i.startswith(LOCAL_PREFIXES)}
    errors = []
    unresolved = sorted(local - defined)
    if unresolved:
        errors.append(f"referenced but not defined: {unresolved[:10]}"
                      f"{' ...' if len(unresolved) > 10 else ''}")
    unnamed = sorted(defined - named)
    if unnamed:
        errors.append(f"terms without a name: {unnamed[:10]}"
                      f"{' ...' if len(unnamed) > 10 else ''}")
    return errors, len(defined), len(local)


def main(argv):
    if len(argv) < 2:
        print("usage: check_aggregate.py <merged.obo>", file=sys.stderr)
        return 2
    errors, terms, refs = check(argv[1])
    if errors:
        print(f"ERROR validating {argv[1]}:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print(f"{argv[1]}: {terms} terms, {refs} local references, all resolved and named")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
