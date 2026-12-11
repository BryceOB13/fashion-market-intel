# Cached garment specifications

Public garment specifications used as a reference corpus for
construction vocabulary and for the measurement-convention study in
`docs/RISE_CONVENTION.md`. This index is the output of
`scripts/fetch_specs.py`: the table lists what the script produced when
it was last run, not files present in this repository. The source
documents are not redistributed here; run the script to regenerate the
PDFs (under `.fmi/corpus/specs` in your home directory) and the
extracted text (`docs/specs/*.txt`, git-ignored).

A MIL-SPEC is the document a contractor sews
from: TABLE II in the -T- and -C- specs is titled MANUFACTURING
OPERATIONS REQUIREMENTS and gives seam type (FED-STD-751), stitch
type, SPI and thread size per numbered operation.

These are NOT patterns -- every elbow/knee spec says "see pattern
for placement" and Natick's pattern set is not public.

| spec | title | pages | chars | text |
|---|---|---|---|---|
| MIL-T-44047E | Trousers, Camouflage Pattern, Combat | 57 | 75514 | ok |
| MIL-DTL-44048H | Coats, Camouflage Pattern, Combat | 25 | 41190 | ok |
| MIL-C-44048G | Coats, Camouflage Pattern, Combat (rev G) | 54 | 83817 | ok |
| MIL-C-44048F | Coats, Camouflage Pattern, Combat (rev F) | 56 | 62282 | ok |
| MIL-DTL-43455K | Coat, Cold Weather, Field (M-65), rev K | 39 | 99173 | ok |
| A-A-55297 | Shirt, Man's, Poly/Cotton, Tropical, Short Sleeve (USN) | 10 | 20158 | ok |
| MIL-S-3001K-N1 | Shirts, Utility (OG-107 lineage) -- Notice 1 | 1 | 305 | **image scan, needs OCR** |
| GL-PD-14-04A | Coat, Army Combat Uniform -- elbow reinforcement patch | 56 | 111939 | ok |
| GL-PD-15-04G | Coat, Improved Hot Weather Combat Uniform (IHWCU) | 37 | 74499 | ok |
| GL-PD-10-02C | Shirt, Combat, Flame Resistant (Army Combat Shirt) | 32 | 64887 | ok |
| GL-PD-07-13A | Coat, Army Combat Uniform | 45 | 86358 | ok |
| DA-PAM-670-1 | Guide to Wear and Appearance of Army Uniforms | 369 | 553936 | ok |
| UK-SC-4440 | Smock, Parachutist's (British MOD, FOI 2020-00188) | 30 | 40083 | ok |
