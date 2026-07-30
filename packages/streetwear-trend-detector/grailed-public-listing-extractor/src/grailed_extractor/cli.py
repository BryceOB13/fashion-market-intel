from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .browser import PublicPageBlockedError, fetch_public_page
from .extractor import extract_listing
from .url import validate_grailed_listing_url


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grailed-extract",
        description=(
            "Extract one public Grailed listing with ordinary Selenium or "
            "from manually saved HTML."
        ),
        epilog=(
            "Only standard public-page collection is used; authenticated "
            "sessions and private resources remain out of scope."
        ),
    )
    parser.add_argument("--url", help="HTTPS Grailed /listings/{id} URL")
    parser.add_argument(
        "--html", type=Path, help="Read saved public HTML instead of opening the URL"
    )
    parser.add_argument("--out", type=Path, help="Write JSON to this file")
    parser.add_argument("--timeout-seconds", type=float, default=30)
    parser.add_argument("--render-wait-seconds", type=float, default=1.5)
    parser.add_argument("--compact", action="store_true")
    return parser


def run(args: argparse.Namespace) -> dict:
    if not args.url and not args.html:
        raise ValueError("Provide --url or --html.")
    if args.url:
        args.url = validate_grailed_listing_url(args.url)

    if args.html:
        html = args.html.resolve().read_text(encoding="utf-8")
        source_url = args.url
        input_mode = "saved_html"
    else:
        fetched = fetch_public_page(
            args.url,
            timeout_seconds=args.timeout_seconds,
            render_wait_seconds=args.render_wait_seconds,
        )
        html = fetched.html
        source_url = fetched.final_url
        input_mode = "selenium"

    return extract_listing(
        html,
        input_mode=input_mode,
        source_url=source_url,
    )


def main() -> None:
    parser = build_parser()
    try:
        args = parser.parse_args()
        result = run(args)
        output = json.dumps(result, indent=None if args.compact else 2) + "\n"
        if args.out:
            output_path = args.out.resolve()
            output_path.write_text(output, encoding="utf-8")
            print(f"Wrote {output_path}", file=sys.stderr)
        else:
            sys.stdout.write(output)
    except PublicPageBlockedError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from error
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
