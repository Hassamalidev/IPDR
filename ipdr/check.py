"""`python -m ipdr.check`: which settings were read, and whether the database can be used from this computer."""
import sys

from .config import ENV_FILE, settings
from .db import QueryError, db


def main() -> int:
    print(f"Settings file  {ENV_FILE}  ({'found' if ENV_FILE.is_file() else 'NOT FOUND'})")
    print(f"Database       {settings.ch_url or 'not set'}")
    print(f"Login          {settings.ch_user or 'not set'}  (password {'set' if settings.ch_password else 'empty'})")
    print(f"Table          {settings.full_table}")
    if settings.setup_problem:
        print(f"\nFAILED  {settings.setup_problem}")
        return 1
    for step, sql in (("Connect and log in", "SELECT 1"), ("Read the table", f"DESCRIBE TABLE {settings.full_table}")):
        try:
            rows = db.query(sql, timeout=20).rows
        except QueryError as e:
            print(f"\nFAILED  {step}: {e}")
            return 1
        print(f"OK      {step}" + (f" ({len(rows)} columns)" if "TABLE" in sql else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
