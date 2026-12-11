# Documentation index

## System

| Document | What it covers |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Each layer of the workbook architecture, and what ships as working code versus scaffold |
| [PROJECT_BLUEPRINT.md](PROJECT_BLUEPRINT.md) | End-to-end data flow, the 16 tables, cloud topology, code layout |
| [SHEET_MAP.md](SHEET_MAP.md) | Workbook sheet → spec file → implementing modules → tests |
| [MONOREPO.md](MONOREPO.md) | How the embedded trend detector and the main engine divide responsibility |
| [INFRASTRUCTURE.md](INFRASTRUCTURE.md) | Services, Prefect deployments, per-run secret resolution, reproducing a checkout |
| [BACKUP.md](BACKUP.md) | Nightly corpus export and the restore drill |
| [TESTING.md](TESTING.md) | The kinds of test in the suite and what they do not cover |

## Capture

| Document | What it covers |
| --- | --- |
| [CAPTURE_STANDARD.md](CAPTURE_STANDARD.md) | The 18 capture controls and where each is implemented |
| [GRAILED_ENGINE.md](GRAILED_ENGINE.md) | Partition planning, raw layout, merge, validation, flows, browser route |
| [SOURCE_STATUS.md](SOURCE_STATUS.md) | Per-source corpus snapshot (2026-08-05) with calibration lines |
| [SOURCE_ACCESS_VERIFIED.md](SOURCE_ACCESS_VERIFIED.md) | Survey of the route used for each source |
| [GOAT_PRICE_METADATA.md](GOAT_PRICE_METADATA.md) | Price-field semantics for one source, and why they are kept apart |
| [LIVE_RETAIL.md](LIVE_RETAIL.md) | Brand-direct retail reference capture |
| [HARVEST_RUNBOOK.md](HARVEST_RUNBOOK.md) | The human-in-the-loop page workflow |
| [CADENCE.md](CADENCE.md) | Refresh cadence for the human-in-the-loop panel |

## Agent surface

| Document | What it covers |
| --- | --- |
| [MCP_TOOLS.md](MCP_TOOLS.md) | Reference for the four MCP tools |
| [TOOL_SURFACE_AUDIT.md](TOOL_SURFACE_AUDIT.md) | Why the surface was consolidated, with sources |
| [PRODUCT_GUIDE.md](PRODUCT_GUIDE.md) | A walkthrough of what the engine can answer |

## Analysis and research

| Document | What it covers |
| --- | --- |
| [ANALYSIS_SPEC.md](ANALYSIS_SPEC.md) | Which source can answer which question; standing refusals |
| [GRAILED_STRUCTURAL_ANALYSIS.md](GRAILED_STRUCTURAL_ANALYSIS.md) | Brand-normalised term premiums on 1.26M realized sales (sold rows with a positive price) |
| [RISE_CONVENTION.md](RISE_CONVENTION.md) | A measurement-convention study built from listing text and published size charts |
| [RESEARCH_SYNTHESIS.md](RESEARCH_SYNTHESIS.md) | Thirty sources mapped to a feature roadmap (design research, not a feature list) |
| [SHARE_README.md](SHARE_README.md) | Schema and usage note that accompanies a data-share build |
| [PROJECT_HISTORY.md](PROJECT_HISTORY.md) | Technical retrospective on building the capture engine |
| [specs/INDEX.md](specs/INDEX.md) | Expected output of `scripts/fetch_specs.py`: public garment specifications used as a construction-vocabulary reference (text not redistributed) |
