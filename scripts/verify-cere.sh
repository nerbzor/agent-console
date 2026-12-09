#!/usr/bin/env bash
# Re-checks that every hash pinned in requirements.txt is a file PyPI serves for that cere version.
# Proves provenance (same bytes PyPI has), not safety.
set -euo pipefail
cd "$(dirname "$0")/.."
ver=$(sed -n 's/^cere==\([0-9.]*\).*/\1/p' requirements.txt)
pypi=$(curl -sf "https://pypi.org/pypi/cere/$ver/json" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(d["info"]["author"]); [print(u["digests"]["sha256"]) for u in d["urls"]]')
echo "PyPI cere $ver author: $(echo "$pypi" | head -1)"
fail=0
for h in $(grep -o 'sha256:[0-9a-f]*' requirements.txt | cut -d: -f2); do
  if echo "$pypi" | grep -qx "$h"; then echo "ok   $h"; else echo "MISS $h"; fail=1; fi
done
exit $fail
