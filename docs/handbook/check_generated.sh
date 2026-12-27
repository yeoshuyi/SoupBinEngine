#!/usr/bin/env bash
# Check that the generated chapters and figures are what their generators write. The generators run
# on a copy of their inputs, so the working tree is left as it is. gen_appA.py needs PyYAML.
set -euo pipefail
cd "$(dirname "$0")/../.."
python=${PYTHON:-.venv/bin/python}
[[ -x $python ]] || python=python3
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/docs/handbook"
cp -r csr rtl sw "$tmp"
cp -r docs/handbook/{chapters,figures,scripts} "$tmp/docs/handbook"
for script in ch06-src/assemble.py gen_appA.py gen_ch05.py; do
    "$python" -B "$tmp/docs/handbook/scripts/$script" >/dev/null
done
drifted=0
for dir in chapters figures; do
    for fresh in "$tmp/docs/handbook/$dir"/*; do
        file=docs/handbook/$dir/${fresh##*/}
        if ! cmp -s "$fresh" "$file"; then
            echo "$file differs from what its generator writes" >&2
            diff -u "$file" "$fresh" | head -n 20 >&2 || true  # head closes the pipe early
            drifted=1
        fi
    done
done
if [[ $drifted != 0 ]]; then
    echo "Make the change in the generator's source under docs/handbook/scripts and run it again." >&2
    exit 1
fi
echo "generated chapters and figures match their generators"
