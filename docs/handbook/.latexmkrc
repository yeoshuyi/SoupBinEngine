# latexmk settings: `latexmk` builds main.pdf, `latexmk -c` cleans aux files.
@default_files = ('main.tex');
$pdf_mode = 1;
$out_dir = 'build';
$pdflatex = 'pdflatex -interaction=nonstopmode -halt-on-error -file-line-error -synctex=1 %O %S';
