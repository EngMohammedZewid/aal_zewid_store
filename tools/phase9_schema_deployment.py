"""Run the authorized schema-only deployment. This is not application startup.

The database path has no default. The live store file is changed only when the
operator passes it explicitly, with the authorization phrase, a maintenance
acknowledgement, and a backup that this command rechecks.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.phase9_schema_deployment import SchemaDeploymentRefused, deploy_authorized_schema


def main(argv=None):
    parser = argparse.ArgumentParser(description="Apply missing schema versions 19-26 after a verified backup.")
    parser.add_argument("--database", required=True, help="Database file. There is no default.")
    parser.add_argument("--backup", required=True, help="Backup file that must already match the database.")
    parser.add_argument("--authorize", required=True, help="Explicit production schema authorization phrase.")
    parser.add_argument("--maintenance-window", action="store_true", help="Acknowledge that the application is stopped.")
    args = parser.parse_args(argv)
    try:
        report = deploy_authorized_schema(
            args.database,
            args.backup,
            args.authorize,
            maintenance_window=args.maintenance_window,
        )
    except SchemaDeploymentRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
