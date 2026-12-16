"""`gflow` CLI — notebooklm-py-style command-line interface for Google Flow.

Commands live in feature modules (session, projects, media, inspect, scene, batch, admin);
importing them registers each command on the shared root ``cli`` group.
"""

from __future__ import annotations

from ..client import FlowClient
from . import admin, batch, batch_resolve, extension, inspect, media, projects, scene, session, web_quote  # noqa: F401  (registers commands)
from ._common import CliState, cli
from .web import web

__all__ = ["CliState", "FlowClient", "cli"]


def web_main() -> None:
    """Compatibility executable for existing gflow-web callers."""

    web.main(prog_name="gflow-web", obj=CliState(profile=None, storage=None, as_json=True))
