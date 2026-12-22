"""The host's agent services for tests that allow real agents."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agnette.agent.session.service import create_agl_session_host
from agnette.agl.runtime.engine_config import EngineSettings
from agnette.agl.runtime.test_sessions import RealAgents
from agnette.agm.cli_support.agl_errors import exit_for_config_file_error
from agnette.agm.cli_support.engine_seeds import (
    host_agent_sandbox_resolver,
    host_agent_spec_resolver,
)
from agnette.config.general import ConfigFileError, load_general_config
from agnette.sandbox.prepare import lazy_sandbox_context

if TYPE_CHECKING:
    from agnette.config.context import ConfigContext
    from agnette.config.general import GeneralConfig

__all__ = ["host_real_agents"]


def host_real_agents(context: ConfigContext) -> RealAgents:
    """Return the agent services *context*'s configuration gives real agents.

    Nothing is read until a service is called for, so a process forked meanwhile reads
    its own. An unusable config file or an invalid key is reported and exits 1.
    """
    sandbox = lazy_sandbox_context(context)

    def config() -> GeneralConfig:
        try:
            return load_general_config(
                home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
            )
        except ConfigFileError as exc:
            exit_for_config_file_error(exc)

    return RealAgents(
        session_host=lambda: create_agl_session_host(
            idle_timeout=None, get_sandbox_context=sandbox
        ),
        sandbox_context=sandbox,
        agent_spec_resolver=lambda: host_agent_spec_resolver(config()),
        agent_sandbox_resolver=lambda decoders: host_agent_sandbox_resolver(
            config(), EngineSettings({}, {}), decoders
        ),
    )
