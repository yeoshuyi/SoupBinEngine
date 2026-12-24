#!/usr/bin/env bash
# Build the handbook in the TeX Live container: ./build.sh for the whole book (build/main.pdf),
# ./build.sh ch05 for one chapter on its own (build/ch05/ch05.pdf).
set -euo pipefail
cd "$(dirname "$0")"
image=texlive/texlive:latest
run() { docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:/doc" -w /doc "$image" "$@"; }
if [[ $# -eq 0 ]]; then
    run latexmk
else
    run latexmk -outdir="build/$1" -jobname="$1" \
        -pdflatex="pdflatex -interaction=nonstopmode -halt-on-error -file-line-error %O '\\def\\onlychapter{$1}\\input{%S}'"
fi
