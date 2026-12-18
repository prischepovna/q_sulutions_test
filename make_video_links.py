"""make_video_links.py - generate and print shareable /watch?id=... links (Task 6).

For every company that has a video (JOIN videos) and no link_token yet
(or all matching companies with --force):
  1. token = HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id)).hexdigest()
  2. UPDATE companies SET link_token = token WHERE id = company_id
  3. print <base-url>/watch?id=<token>

Re-running without --force is idempotent: companies that already have a token
are skipped. Use --force after rotating VIDEO_LINK_SECRET to regenerate all
tokens (old links stop working).
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

import web_service

DEFAULT_BASE_URL = 'http://localhost:8000'


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        '--company',
        help='Generate/print a link only for this company name.',
    )
    parser.add_argument(
        '--base-url',
        default=os.environ.get('VIDEO_BASE_URL') or DEFAULT_BASE_URL,
        help='Base URL used in printed links (default: VIDEO_BASE_URL or %s).'
             % DEFAULT_BASE_URL,
    )
    parser.add_argument(
        '--force',
        action='store_true',
        help='Regenerate and overwrite link_token even if it already exists.',
    )
    return parser.parse_args(argv)


def build_watch_url(base_url: str, token: str) -> str:
    return f"{base_url.rstrip('/')}/watch?id={token}"


def fetch_companies_with_video(
    cur: Any,
    company_name: str | None = None,
) -> list[dict[str, Any]]:
    """Companies that have a video row, optionally filtered by exact name."""
    cur.execute(
        '''
        SELECT c.id, c.company_name, c.link_token
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE (%s IS NULL OR c.company_name = %s)
        ORDER BY c.id
        ''',
        (company_name, company_name),
    )
    return cur.fetchall()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_url = args.base_url.rstrip('/')

    try:
        conn = web_service.connect(retries=3, delay=1.0)
    except Exception as exc:
        print(f'Database connection error: {exc}', file=sys.stderr)
        return 2

    generated = 0
    skipped = 0
    try:
        with conn:
            with conn.cursor() as cur:
                rows = fetch_companies_with_video(cur, args.company)
                if not rows:
                    print('No matching companies with a video found.')
                    return 0

                for row in rows:
                    company_id = row['id']
                    company_name = row['company_name']
                    if row.get('link_token') and not args.force:
                        skipped += 1
                        print(f'{company_name} -> skipped (link already exists)')
                        continue

                    token = web_service.make_link_token(company_id)
                    cur.execute(
                        '''
                        UPDATE companies
                        SET link_token = %s, updated_at = NOW()
                        WHERE id = %s
                        ''',
                        (token, company_id),
                    )
                    generated += 1
                    print(f'{company_name} -> {build_watch_url(base_url, token)}')
    except RuntimeError as exc:
        print(f'Configuration error: {exc}', file=sys.stderr)
        return 2
    except Exception as exc:
        print(f'Failed to generate links: {exc}', file=sys.stderr)
        return 2
    finally:
        conn.close()

    print(f'Generated: {generated}, skipped: {skipped}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
