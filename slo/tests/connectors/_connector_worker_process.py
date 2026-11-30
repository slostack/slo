"""Independent-process connector operations coordinated through real barrier files."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Optional

import aiohttp

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import ActionPolicyMode, ConnectRequestDAO
from src.connectors.errors import ConnectorError
from src.connectors.service import ConnectorService
from src.connectors.protocol import AuthCallbacksProtocol


class ProcessBarrierCallbacks:
    """Pause OAuth consent at a named filesystem barrier and resume after parent release."""

    def __init__(self, *, barrier_dir: Path, account_subject: str, scopes: tuple[str, ...]) -> None:
        """Retain test-owned barrier location and auth result data for this child."""
        self._barrier_dir: Path = barrier_dir
        self._account_subject: str = account_subject
        self._scopes: tuple[str, ...] = scopes

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Publish consent readiness and follow the local IdP only after release."""
        self._barrier_dir.mkdir(parents=True, exist_ok=True)
        (self._barrier_dir / f"ready-{os.getpid()}").write_text("ready", encoding="utf-8")
        await self._wait_for_release()
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(
                url=presentation.authorize_url,
                allow_redirects=True,
            ) as response:
                if response.status != 200:
                    raise RuntimeError("local identity provider did not complete callback")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Reject unexpected secret prompts in the process barrier fixture."""
        raise AssertionError("Unexpected secret prompt")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Reject unexpected text prompts in the process barrier fixture."""
        raise AssertionError("Unexpected text prompt")

    async def wait_for_manual_response(self) -> str:
        """Wait cancellably while this fixture completes auth through loopback."""
        await asyncio.Future()
        raise AssertionError("Manual response unexpectedly completed")

    async def _wait_for_release(self) -> None:
        """Wait for the parent-owned release file with a strict bounded deadline."""
        release_path: Path = self._barrier_dir / "release"
        async with asyncio.timeout(20.0):
            while not release_path.exists():
                await asyncio.sleep(0.01)


def _parse_arguments() -> argparse.Namespace:
    """Parse only the private process helper's test operation arguments."""
    argument_parser: argparse.ArgumentParser = argparse.ArgumentParser()
    argument_parser.add_argument(
        "--operation", choices=("connect", "disconnect", "policy", "refresh"), required=True
    )
    argument_parser.add_argument("--connectors-dir", type=Path, required=True)
    argument_parser.add_argument("--barrier-dir", type=Path, required=True)
    argument_parser.add_argument("--connector-id", required=True)
    argument_parser.add_argument("--adapter-ref", default="tests.connectors._fakes:FakeOAuthConnector")
    argument_parser.add_argument("--account-subject", default="fake-account-subject")
    argument_parser.add_argument("--scopes", default="fake.read")
    argument_parser.add_argument("--force-reauth", action="store_true")
    argument_parser.add_argument("--policy-mode", default="allow")
    argument_parser.add_argument("--refresh-count", type=int, default=5)
    return argument_parser.parse_args()


async def _main() -> int:
    """Run one isolated connector service operation and print a single safe outcome."""
    arguments: argparse.Namespace = _parse_arguments()
    service: ConnectorService = ConnectorService.build(connectors_dir=arguments.connectors_dir)
    try:
        if arguments.operation == "connect":
            callbacks: ProcessBarrierCallbacks = ProcessBarrierCallbacks(
                barrier_dir=arguments.barrier_dir,
                account_subject=arguments.account_subject,
                scopes=tuple(sorted(set(arguments.scopes.split(",")))) if arguments.scopes else (),
            )
            connected_status = await service.connect(
                request=ConnectRequestDAO(
                    connector_id=arguments.connector_id,
                    adapter_reference=arguments.adapter_ref,
                    requested_scopes=(
                        tuple(sorted(set(arguments.scopes.split(",")))) if arguments.scopes else ()
                    ),
                    force_reauth=arguments.force_reauth,
                ),
                callbacks=callbacks,
            )
            outcome: dict[str, object] = {
                "outcome": connected_status.status,
                "connection_id": connected_status.connection_id,
                "error_code": None,
            }
        elif arguments.operation == "disconnect":
            disconnect_result = await service.disconnect(connector_id=arguments.connector_id)
            outcome = {
                "outcome": (
                    "connection_deleted" if disconnect_result.connection_deleted else "binding_removed"
                ),
                "connection_id": None,
                "error_code": None,
            }
        elif arguments.operation == "policy":
            policy = await service.set_policy(
                connector_id=arguments.connector_id,
                action_id="fake_read",
                mode=ActionPolicyMode(arguments.policy_mode),
            )
            outcome = {"outcome": policy.mode.value, "connection_id": None, "error_code": None}
        else:
            await service._open_repository()
            arguments.barrier_dir.mkdir(parents=True, exist_ok=True)
            (arguments.barrier_dir / f"ready-{os.getpid()}").write_text("ready", encoding="utf-8")
            await ProcessBarrierCallbacks(
                barrier_dir=arguments.barrier_dir,
                account_subject=arguments.account_subject,
                scopes=(),
            )._wait_for_release()
            binding = await service._repository.find_binding(connector_id=arguments.connector_id)
            if binding is None:
                raise RuntimeError("refresh worker binding is missing")
            _descriptor, adapter = service._resolve_adapter_for_binding(binding=binding)
            refresh_coroutines = [
                service._refresher.refresh_if_stale(
                    connection_id=binding.connection_id,
                    binding=binding,
                    adapter=adapter,
                )
                for _ in range(arguments.refresh_count)
            ]
            refreshed_credentials = await asyncio.gather(*refresh_coroutines)
            outcome = {
                "outcome": "refreshed",
                "connection_id": binding.connection_id,
                "credential_version": refreshed_credentials[0].credential_version,
                "refresh_count": len(refreshed_credentials),
                "error_code": None,
            }
    except ConnectorError as error:
        outcome = {"outcome": "error", "connection_id": None, "error_code": error.error_code}
    except BaseException as error:
        outcome = {"outcome": "error", "connection_id": None, "error_code": type(error).__name__}
    finally:
        await service.close()
    print(json.dumps(outcome, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
