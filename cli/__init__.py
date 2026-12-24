"""Minimal CLI launcher for the Nagare MCP server."""

import asyncio
import logging
import os
import sys
import uuid

import click
from pydantic import ValidationError as PydanticValidationError

from core import (
    ConfigurationError,
    bind_contextvars,
    clear_contextvars,
    configure_logging,
    get_settings,
    logs_dir,
    reset_settings,
    set_log_level,
)


def _activate_no_spend(no_spend: bool) -> None:
    if no_spend:
        os.environ["NAGARE_NO_SPEND"] = "1"
        sys.stderr.write("[nagare] no-spend mode: generate tools not registered\n")


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Verbose logging.")
@click.pass_context
def main(ctx: click.Context, verbose: bool) -> None:
    """nagare — Google Flow MCP server launcher."""
    try:
        settings = get_settings()
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first.get("loc", ())) or "(unknown)"
        msg = first.get("msg", "invalid value").removeprefix("Value error, ")
        click.echo(f"Configuration error: NAGARE_{field.upper()} — {msg}", err=True)
        sys.exit(11)
    configure_logging(
        settings.log_format,
        settings.log_level,
        log_dir=logs_dir(settings.home),
    )
    clear_contextvars()
    bind_contextvars(correlation_id=str(uuid.uuid4()))
    if verbose:
        set_log_level(logging.DEBUG)
    ctx.ensure_object(dict)


@main.command()
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Port to bind the daemon to (overrides NAGARE_PORT, default: 2050).",
)
@click.option("--host", default="127.0.0.1", show_default=True, help="Host to bind.")
@click.option("--profile", default=None, help="Default profile for incoming requests.")
@click.option("--no-spend", is_flag=True, help="Do not register credit-spending generate tools.")
@click.option(
    "--disable-tool-groups",
    default=None,
    help="Comma-separated tool groups to hide: image,video,music,character,media.",
)
def serve(
    port: int | None,
    host: str,
    profile: str | None,
    no_spend: bool,
    disable_tool_groups: str | None,
) -> None:
    """Start the Nagare MCP server over Streamable HTTP (/mcp)."""
    _activate_no_spend(no_spend)
    if profile:
        os.environ["NAGARE_PROFILE"] = profile
        reset_settings()
    if disable_tool_groups is not None:
        os.environ["NAGARE_DISABLED_TOOL_GROUPS"] = disable_tool_groups
        reset_settings()

    settings = get_settings()
    if host != "127.0.0.1":
        token = settings.daemon_token
        if not token:
            click.echo(
                "Error: Binding to a non-localhost address requires NAGARE_DAEMON_TOKEN.",
                err=True,
            )
            sys.exit(11)

    resolved_port = port if port is not None else settings.port
    from mcp_server import main_http

    try:
        main_http(host=host, port=resolved_port)
    except ConfigurationError as exc:
        click.echo(f"Error: {exc.detail}", err=True)
        sys.exit(11)


@main.command()
@click.option("--profile", default=None, help="Profile name to sign into.")
@click.option(
    "--music",
    is_flag=True,
    help="Sign into Google Flow Music (flowmusic.app) instead of Flow.",
)
def login(profile: str | None, music: bool) -> None:
    """Open Chrome to sign into Google Flow or Flow Music and save the session."""
    import auth

    target = profile or get_settings().profile or "default"
    if not music:
        asyncio.run(auth.login(name=target))
        return

    from core import GFlowError, exit_code_for

    try:
        asyncio.run(auth.login_music(name=target))
    except GFlowError as exc:
        click.echo(f"Error: {exc.detail or exc.title}", err=True)
        sys.exit(exit_code_for(exc))


@main.group()
def mcp() -> None:
    """MCP server commands."""


@mcp.command("run")
@click.option("--profile", default=None, envvar="NAGARE_PROFILE", help="Profile to use.")
@click.option("--no-spend", is_flag=True, help="Do not register credit-spending generate tools.")
@click.option(
    "--disable-tool-groups",
    default=None,
    help="Comma-separated tool groups to hide: image,video,music,character,media.",
)
def mcp_run(
    profile: str | None, no_spend: bool, disable_tool_groups: str | None
) -> None:
    """Start the MCP server over stdio transport."""
    from mcp_server import main_stdio

    if profile:
        os.environ["NAGARE_PROFILE"] = profile
        reset_settings()
        sys.stderr.write(f"[nagare] MCP server using profile: {profile}\n")
    if disable_tool_groups is not None:
        os.environ["NAGARE_DISABLED_TOOL_GROUPS"] = disable_tool_groups
        reset_settings()

    _activate_no_spend(no_spend)
    main_stdio()


if __name__ == "__main__":
    main()
