#!/usr/bin/env bash
# Build the handbook in the TeX Live container: ./build.sh for the whole book (build/main.pdf),
# ./build.sh ch05 for one chapter on its own (build/ch05/ch05.pdf).
set -euo pipefail
cd "$(dirname "$0")"
# Pinned, so a local build and the CI check (.github/workflows/handbook.yml) give the same book.
image=texlive/texlive@sha256:24face11dc1c64a6e650356a90ea8624d28ebabd83c2d5d7e4f611816d204b68
run() { docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/doc" -w /doc "$image" "$@"; }
if [[ $# -eq 0 ]]; then
    run latexmk
else
    run latexmk -outdir="build/$1" -jobname="$1" \
        -pdflatex="pdflatex -interaction=nonstopmode -halt-on-error -file-line-error %O '\\def\\onlychapter{$1}\\input{%S}'"
fi
