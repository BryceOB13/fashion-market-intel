"""Cache the verified garment specifications locally, as text.

These are public garment specifications used as a reference corpus for
construction vocabulary (seam, stitch and operation terms) and for the
measurement-convention study in docs/RISE_CONVENTION.md. They are fetched
once, extracted once, and kept locally so the text can be searched.

PDFs land in ~/.fmi/corpus/specs (they are big and binary, and the rest
of the corpus already lives there). The extracted TEXT lands in
docs/specs (git-ignored; only INDEX.md is tracked), because that is the
part anyone greps. Requires `pypdf` (not a declared dependency).

WHAT THESE DOCUMENTS ARE. A MIL-SPEC is the document the government
hands a contractor to sew from. MIL-T-44047E TABLE II is titled
MANUFACTURING OPERATIONS REQUIREMENTS and gives, per numbered
operation: the seam type to FED-STD-751, the stitch type (301, 401,
501, 503...), stitches per inch as a range, and thread size for needle,
looper and cover separately. That IS the factory instruction.

WHAT THEY ARE NOT. They are not patterns -- every elbow- and
knee-carrying spec says "see pattern for placement" and Natick's
pattern set is not public. And they are not production orders; a DLA
solicitation references the spec rather than restating it. So these
give construction, not geometry.
"""
import pathlib, sys, urllib.request

SPECS = {
    # trousers, with the full operations table
    "MIL-T-44047E": ("Trousers, Camouflage Pattern, Combat",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-T/download.php?spec=MIL-T-44047E.009088.PDF"),
    # coats -- the companion garment
    "MIL-DTL-44048H": ("Coats, Camouflage Pattern, Combat",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-DTL/download.php?spec=MIL-DTL-44048H.027762.pdf"),
    "MIL-C-44048G": ("Coats, Camouflage Pattern, Combat (rev G)",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-C/download.php?spec=MIL-C-44048G.027760.pdf"),
    "MIL-C-44048F": ("Coats, Camouflage Pattern, Combat (rev F)",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-C/download.php?spec=MIL-C-44048F.027761.pdf"),
    # M-65 field coat, the revision that IS text-extractable
    "MIL-DTL-43455K": ("Coat, Cold Weather, Field (M-65), rev K",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-DTL/download.php?spec=MIL-DTL-43455K.043130.pdf"),
    # shirts
    "A-A-55297": ("Shirt, Man's, Poly/Cotton, Tropical, Short Sleeve (USN)",
        "https://everyspec.com/COMML_ITEM_DESC/A-A-55000_A-A-55999/download.php?spec=A-A-55297.024069.pdf"),
    "MIL-S-3001K-N1": ("Shirts, Utility (OG-107 lineage) -- Notice 1",
        "https://everyspec.com/MIL-SPECS/MIL-SPECS-MIL-S/download.php?spec=MIL-S-3001K_NOTICE-1.037715.pdf"),
    # the GL/PD purchase descriptions -- these carry the ELBOW patch
    "GL-PD-14-04A": ("Coat, Army Combat Uniform -- elbow reinforcement patch",
        "https://ciehub.info/spec/PD/GL-PD-14-04A.pdf"),
    "GL-PD-15-04G": ("Coat, Improved Hot Weather Combat Uniform (IHWCU)",
        "https://ciehub.info/spec/PD/GL-PD-15-04G.pdf"),
    "GL-PD-10-02C": ("Shirt, Combat, Flame Resistant (Army Combat Shirt)",
        "https://ciehub.info/spec/PD/GL-PD-10-02C.pdf"),
    "GL-PD-07-13A": ("Coat, Army Combat Uniform",
        "https://ciehub.info/spec/PD/GL-PD-07-13A.pdf"),
    # wear/appearance, and the British manufacturing spec released by FOI
    "DA-PAM-670-1": ("Guide to Wear and Appearance of Army Uniforms",
        "https://home.army.mil/jackson/application/files/6816/1186/3535/PAM_670-1.pdf"),
    "UK-SC-4440": ("Smock, Parachutist's (British MOD, FOI 2020-00188)",
        "https://assets.publishing.service.gov.uk/media/5eb2d941d3bf7f5d364bfb73/Information_regarding_copies_of_the_manufacturing_specifications_for_combat_clothing___2020_00188.pdf"),
}

PDF_DIR = pathlib.Path.home() / ".fmi/corpus/specs"
TXT_DIR = pathlib.Path("docs/specs")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}


def main() -> int:
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    TXT_DIR.mkdir(parents=True, exist_ok=True)
    import pypdf

    index = ["# Cached garment specifications", "",
             "Public garment specifications used as a reference corpus for",
             "construction vocabulary and for the measurement-convention study in",
             "`docs/RISE_CONVENTION.md`. This index is the output of",
             "`scripts/fetch_specs.py`: the table lists what the script produced when",
             "it was last run, not files present in this repository. The source",
             "documents are not redistributed here; run the script to regenerate the",
             "PDFs (under `.fmi/corpus/specs` in your home directory) and the",
             "extracted text (`docs/specs/*.txt`, git-ignored).", "",
             "A MIL-SPEC is the document a contractor sews",
             "from: TABLE II in the -T- and -C- specs is titled MANUFACTURING",
             "OPERATIONS REQUIREMENTS and gives seam type (FED-STD-751), stitch",
             "type, SPI and thread size per numbered operation.", "",
             "These are NOT patterns -- every elbow/knee spec says \"see pattern",
             "for placement\" and Natick's pattern set is not public.", "",
             "| spec | title | pages | chars | text |", "|---|---|---|---|---|"]
    for name, (title, url) in SPECS.items():
        pdf = PDF_DIR / f"{name}.pdf"
        txt = TXT_DIR / f"{name}.txt"
        try:
            if not pdf.exists():
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=90) as r:
                    pdf.write_bytes(r.read())
            reader = pypdf.PdfReader(str(pdf))
            text = "".join((p.extract_text() or "") for p in reader.pages)
            n = len(reader.pages)
        except Exception as exc:                       # noqa: BLE001
            print(f"  !! {name}: {type(exc).__name__} {exc}")
            index.append(f"| {name} | {title} | — | — | **FAILED** |")
            continue
        txt.write_text(f"{name} — {title}\nsource: {url}\n\n{text}")
        state = "ok" if len(text) > 4000 else "**image scan, needs OCR**"
        print(f"  {name:16s} {n:3d}pp  {len(text):7d} chars  {state}")
        index.append(f"| {name} | {title} | {n} | {len(text)} | {state} |")
    (TXT_DIR / "INDEX.md").write_text("\n".join(index) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
