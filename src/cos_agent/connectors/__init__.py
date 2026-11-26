"""Connector adapters. Every source implements :class:`Connector`."""

from cos_agent.connectors.base import Connector, OutboundAction
from cos_agent.connectors.fixture import FixtureConnector

__all__ = ["Connector", "FixtureConnector", "OutboundAction", "build_connectors"]


def build_connectors(settings) -> dict[str, Connector]:  # noqa: ANN001
    """Real adapters when credentials exist, otherwise the offline fixture adapter for every source."""
    import os

    conns: dict[str, Connector] = {}
    if os.getenv("GOOGLE_REFRESH_TOKEN"):
        from cos_agent.connectors.google import GmailConnector, GoogleCalendarConnector

        conns["email"] = GmailConnector.from_env()
        conns["calendar"] = GoogleCalendarConnector.from_env()
    if os.getenv("SLACK_BOT_TOKEN"):
        from cos_agent.connectors.slack import SlackConnector

        conns["slack"] = SlackConnector.from_env()
    fixture = FixtureConnector(settings.data_path)
    for src in ("email", "calendar", "slack"):
        conns.setdefault(src, fixture)
    return conns
