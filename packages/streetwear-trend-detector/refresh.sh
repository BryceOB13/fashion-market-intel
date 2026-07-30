#!/bin/zsh
# The continuous loop: run any time (or on a schedule) to bring everything
# current. Each step is incremental and cached; a no-op refresh is fast.
#   1. pull any archive months that are new since last time (seed.py diffs)
#   2. top up Google Trends for any new lexicon entities
#   3. rebuild trends.duckdb (the standing SQL surface)
#   4. re-run discovery for new unnamed-trend candidates
set -e
cd "$(dirname "$0")"
uv run python seed.py
uv run python pull_gtrends.py
uv run python build_db.py
nice -n 15 uv run python discover.py --months 24 --max-docs 80000
uv run python vocab_scout.py
echo "refresh complete: query trends.duckdb, run the app, or open the notebook"
