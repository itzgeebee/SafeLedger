"""Assemble a namespaced adapter from the server's canonical posting modules."""

import re
import shutil
import sys
from pathlib import Path

MODULES = (
    "engine embedded observability domain/accounts domain/entry_type domain/ledger domain/exceptions "
    "schemas/hold schemas/transfer schemas/money services/holds services/transfer_service "
    "services/audit_service services/balance_service services/idempotency_service "
    "infrastructure/advisory_lock infrastructure/repositories/accounts_repo "
    "infrastructure/repositories/balance_repo infrastructure/repositories/idempotency_repo "
    "infrastructure/repositories/ledger_repo"
).split()


def build(target: Path):
    shutil.copytree(
        "postgres",
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "dist"),
    )
    shutil.copyfile("LICENSE", target / "LICENSE")
    paths = [Path("app", name + ".py") for name in MODULES]
    for path in paths + sorted(Path("app/models").glob("*.py")):
        out = target / "safeledger_postgres" / path.relative_to("app")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            re.sub(
                r"^(\s*from )app\.",
                r"\1safeledger_postgres.",
                path.read_text(),
                flags=re.M,
            )
        )


if __name__ == "__main__":
    build(Path(sys.argv[1]))
