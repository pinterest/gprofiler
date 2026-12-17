#
# Copyright (C) 2022 Intel Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""NodeJS settings of heartbeat profiling commands: continuous and ad-hoc commands inherit the agent's
--nodejs-mode, and a command can turn NodeJS attach off."""

from typing import Any, Dict, Optional

import configargparse
import pytest

from gprofiler.dynamic_profiling_management import create_profiler_args


def _base_args(nodejs_mode: str) -> configargparse.Namespace:
    # what main.py produces for the agent's startup --nodejs-mode
    return configargparse.Namespace(
        duration=60,
        frequency=11,
        profiling_mode="cpu",
        perf_mode="fp",
        perf_events="cycles",
        nodejs_mode=nodejs_mode,
        perf_node_attach=nodejs_mode == "attach-maps",
        perf_inject=nodejs_mode == "perf",
        heartbeat_perf_restricted_max_system_processes=600,
        heartbeat_perf_restricted_max_docker_containers=2,
        heartbeat_perf_aggressive_max_system_processes=1500,
        heartbeat_perf_aggressive_max_docker_containers=50,
    )


def _command(continuous: bool, nodejs_perf: Optional[str]) -> Dict[str, Any]:
    profiler_configs = {} if nodejs_perf is None else {"perf": "enabled_restricted", "nodejs_perf": nodejs_perf}
    return {"combined_config": {"continuous": continuous, "profiler_configs": profiler_configs}}


@pytest.mark.parametrize("continuous", [True, False], ids=["continuous", "ad-hoc"])
@pytest.mark.parametrize("nodejs_perf", ["enabled", None], ids=["enabled", "unset"])
def test_command_inherits_attach_maps(continuous: bool, nodejs_perf: Optional[str]) -> None:
    args = create_profiler_args(_base_args("attach-maps"), _command(continuous, nodejs_perf), "host")

    assert args is not None
    assert args.perf_node_attach is True
    assert args.perf_inject is False


@pytest.mark.parametrize("continuous", [True, False], ids=["continuous", "ad-hoc"])
@pytest.mark.parametrize("nodejs_mode", ["attach-maps", "perf"])
def test_disabled_command_turns_nodejs_off(continuous: bool, nodejs_mode: str) -> None:
    args = create_profiler_args(_base_args(nodejs_mode), _command(continuous, "disabled"), "host")

    assert args is not None
    assert args.perf_node_attach is False
    assert args.perf_inject is False


def test_enabled_command_does_not_turn_on_attach_maps_disabled_at_startup() -> None:
    args = create_profiler_args(_base_args("disabled"), _command(False, "enabled"), "host")

    assert args is not None
    assert args.perf_node_attach is False
