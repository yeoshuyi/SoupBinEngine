#!/usr/bin/env bash
# Check that the committed handbook (main.pdf) is what the sources build: ./check_pdf.sh builds the
# book and compares the text of each page, ./check_pdf.sh --update copies the fresh build over it.
# Text is compared, not bytes: two builds of the same sources differ in their timestamps and IDs.
# The title page's build date (\today) is left out of the comparison for the same reason.
# BUILD=0 skips the build and compares an existing build/main.pdf (CI builds it in its own step).
# Either way, check_generated.sh first checks the generated chapters against their generators.
set -euo pipefail
cd "$(dirname "$0")"
./check_generated.sh
if [[ "${BUILD:-1}" != 0 ]]; then
    ./build.sh
fi
if [[ "${1:-}" == --update ]]; then
    cp build/main.pdf main.pdf
    echo "main.pdf updated from build/main.pdf"
    exit 0
fi
if [[ ! -f main.pdf ]]; then
    echo "main.pdf is not committed" >&2
    exit 1
fi
months="January|February|March|April|May|June|July|August|September|October|November|December"
undated() {
    pdftotext -layout "$1" - | sed -E "/^ *($months) [0-9]{1,2}, [0-9]{4} *\$/d" > "$2"
}
undated main.pdf build/committed.txt
undated build/main.pdf build/fresh.txt
if ! diff -q build/committed.txt build/fresh.txt >/dev/null; then
    echo "main.pdf does not match its sources. Run docs/handbook/check_pdf.sh --update and commit it." >&2
    diff -u build/committed.txt build/fresh.txt | head -n 40 >&2 || true  # head closes the pipe early
    exit 1
fi
echo "main.pdf matches its sources"
