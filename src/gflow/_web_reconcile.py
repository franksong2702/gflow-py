"""Explicit local-only closure for the offline web experiment."""

import argparse
import os

from ._batch import BatchStore
from ._web_batch import reconcile_web
from .exceptions import GFlowError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("profile", "project", "batch-key", "click-id"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--revision", required=True, type=int)
    parser.add_argument(
        "--confirm-reviewed-keep-budget",
        action="store_true",
        required=True,
        help="Keep the estimate. A new batch key may incur another charge.",
    )
    args = parser.parse_args()
    if not os.environ.get("GFLOW_HOME", "").strip():
        parser.error("Set GFLOW_HOME to the isolated experiment directory.")
    try:
        store = BatchStore(args.profile, args.project, args.batch_key)
        result = reconcile_web(
            store,
            args.revision,
            args.click_id,
            confirm=args.confirm_reviewed_keep_budget,
        )
    except GFlowError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("Local storage error. Recheck the checkpoint and guard.")
    if result.get("guard_warning"):
        parser.error(
            "Attempt closed. Restore the project guard and repeat with the latest revision."
        )
    print("Attempt archived. Budget retained. No submission or refund.")
    print("A new batch key may incur another charge, even for an unusable output.")


if __name__ == "__main__":
    main()
