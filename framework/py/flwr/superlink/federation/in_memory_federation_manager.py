# Copyright 2025 Flower Labs GmbH. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ==============================================================================
"""In-memory implementation of FederationManager.

Ported to the current FederationManager interface from the `mentishubext`
branch of the MentisHub Flower fork. Upstream Flower moved federation
management behind the Enterprise Edition (`flwr.ee`) in July 2026; this
implementation keeps the Open Source, single-account behaviour needed by the
MentisHub local deployment.
"""


import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from flwr.common.constant import NOOP_ACCOUNT_NAME, NOOP_FLWR_AID, SUPERLINK_NODE_ID
from flwr.proto.federation_config_pb2 import SimulationConfig  # pylint: disable=E0611
from flwr.proto.federation_pb2 import (  # pylint: disable=E0611
    Account,
    Invitation,
    Member,
)
from flwr.supercore.constant import ActionType
from flwr.supercore.typing import ActionContext
from flwr.superlink.federation.typing import Federation

from .federation_manager import FederationManager


def _dbg(message: str) -> None:
    """Emit a diagnostic line to the SuperLink log."""
    print(f"[fedmgmt] {message}", flush=True)


def _normalize(federation_id: str) -> str:
    """Return the bare federation name.

    The Control API stores federations under the account-prefixed ID
    ``@{account}/{name}`` while ``AddNodeToFederation`` receives the bare name.
    Normalising both to the same key keeps the two paths consistent without
    requiring Flower accounts.
    """
    if federation_id.startswith("@") and "/" in federation_id:
        return federation_id.split("/", 1)[1]
    return federation_id


@dataclass
class _FederationRecord:
    federation_id: str
    description: str
    members: dict[str, str] = field(default_factory=dict)
    node_ids: set[int] = field(default_factory=set)
    archived: bool = False
    simulation: bool = False
    config: SimulationConfig | None = None


@dataclass
class _InvitationRecord:
    federation_id: str
    inviter_flwr_aid: str
    inviter_account_name: str
    invitee_flwr_aid: str
    invitee_account_name: str
    status: str
    created_at: str
    status_changed_at: str


# pylint: disable-next=too-many-public-methods
class InMemoryFederationManager(FederationManager):
    """In-memory FederationManager for local, single-account deployments.

    Stores federations, memberships, nodes and invitations in memory. Access
    control is permissive: the deployment runs without Flower accounts, so any
    account that knows a federation ID may operate on it.
    """

    def __init__(self, simulation: bool = False) -> None:
        self._lock = threading.Lock()
        self._simulation = simulation
        # bare federation name -> _FederationRecord
        self._federations: dict[str, _FederationRecord] = {}
        self._invitations: list[_InvitationRecord] = []
        # flwr_aid -> account_name
        self._accounts: dict[str, str] = {NOOP_FLWR_AID: NOOP_ACCOUNT_NAME}

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def exists(self, federation_id: str) -> bool:
        """Check if a federation exists."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            return rec is not None and not rec.archived

    def has_member(self, flwr_aid: str, federation_id: str) -> bool:
        """Check if the given account is a member of the federation."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            return flwr_aid in rec.members or flwr_aid == NOOP_FLWR_AID

    def filter_nodes(self, node_ids: set[int], federation_id: str) -> set[int]:
        """Return the subset of node_ids that belong to the federation."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            # The SuperLink node is always a valid member of every federation:
            # ServerApps send messages with `src_node_id=SUPERLINK_NODE_ID`, and
            # the LinkState rejects messages whose endpoints are not both in the
            # federation. Mirror the permissive behaviour of the previous
            # generation federation manager.
            result = (node_ids & rec.node_ids) | ({SUPERLINK_NODE_ID} & node_ids)
            _dbg(
                f"filter_nodes fid={_normalize(federation_id)} "
                f"asked={sorted(node_ids)} member={sorted(rec.node_ids)} "
                f"-> {sorted(result)}"
            )
            return result

    def has_node(self, node_id: int, federation_id: str) -> bool:
        """Check if a node is in the federation."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            result = node_id == SUPERLINK_NODE_ID or node_id in rec.node_ids
            _dbg(f"has_node fid={_normalize(federation_id)} node={node_id} -> {result}")
            return result

    def ensure_default_federations_exist(self, flwr_aid: str) -> None:
        """No default federations are created for the local deployment."""
        _ = flwr_aid

    def get_federations(self, flwr_aid: str) -> list[Federation]:
        """Get federations of which the account is a member (summary only)."""
        with self._lock:
            return [
                Federation(
                    id=rec.federation_id,
                    description=rec.description,
                    members=[],
                    nodes=[],
                    runs=[],
                    archived=rec.archived,
                    simulation=rec.simulation,
                    config=rec.config,
                    can_invite_members=True,
                    can_add_supernodes=True,
                )
                for rec in self._federations.values()
                if not rec.archived
                and (flwr_aid in rec.members or flwr_aid == NOOP_FLWR_AID)
            ]

    def get_details(self, federation_id: str) -> Federation:
        """Get details of a federation, enriching with LinkState data."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            snapshot = _FederationRecord(
                federation_id=rec.federation_id,
                description=rec.description,
                members=dict(rec.members),
                node_ids=set(rec.node_ids),
                archived=rec.archived,
                simulation=rec.simulation,
                config=rec.config,
            )

        nodes: list = []
        runs: list = []
        try:
            if snapshot.node_ids:
                nodes = list(self.linkstate.get_node_info(node_ids=list(snapshot.node_ids)))
        except Exception:  # pylint: disable=broad-except
            nodes = []
        try:
            runs = list(self.linkstate.get_run_info(federation_ids=[snapshot.federation_id]))
        except Exception:  # pylint: disable=broad-except
            runs = []

        members = [
            Member(account=Account(id=aid, name=self._accounts.get(aid, aid)), role=role)
            for aid, role in snapshot.members.items()
        ]
        return Federation(
            id=snapshot.federation_id,
            description=snapshot.description,
            members=members,
            nodes=nodes,
            runs=runs,
            archived=snapshot.archived,
            simulation=snapshot.simulation,
            config=snapshot.config,
            can_invite_members=True,
            can_add_supernodes=True,
        )

    def get_simulation_config(self, federation_id: str) -> SimulationConfig | None:
        """Get the simulation configuration for a federation."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            if not rec.simulation:
                return None
            config = SimulationConfig()
            if rec.config is not None:
                config.CopyFrom(rec.config)
            return config

    def set_simulation_config(
        self, flwr_aid: str, federation_id: str, config: SimulationConfig
    ) -> None:
        """Set the simulation configuration for a federation."""
        _ = flwr_aid
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived or not rec.simulation:
                raise ValueError(
                    f"Cannot set simulation configuration for federation "
                    f"'{federation_id}'."
                )
            stored = SimulationConfig()
            stored.CopyFrom(config)
            rec.config = stored

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def create_federation(
        self,
        flwr_aid: str,
        federation_id: str,
        description: str,
        simulation: bool | None = None,
    ) -> Federation:
        """Create a federation (idempotent for an existing name)."""
        key = _normalize(federation_id)
        with self._lock:
            rec = self._federations.get(key)
            if rec is not None and not rec.archived:
                return Federation(
                    id=rec.federation_id,
                    description=rec.description,
                    members=[],
                    nodes=[],
                    runs=[],
                    archived=rec.archived,
                    simulation=rec.simulation,
                    config=rec.config,
                    can_invite_members=True,
                    can_add_supernodes=True,
                )
            is_simulation = self._simulation if simulation is None else simulation
            rec = _FederationRecord(
                federation_id=federation_id,
                description=description,
                members={flwr_aid: "owner"},
                simulation=is_simulation,
            )
            self._federations[key] = rec
            self._accounts.setdefault(flwr_aid, flwr_aid)
            _dbg(f"create_federation key={key} id={federation_id} by={flwr_aid}")
        return Federation(
            id=rec.federation_id,
            description=rec.description,
            members=[
                Member(
                    account=Account(id=flwr_aid, name=self._accounts.get(flwr_aid, flwr_aid)),
                    role="owner",
                )
            ],
            nodes=[],
            runs=[],
            archived=False,
            simulation=rec.simulation,
            config=rec.config,
            can_invite_members=True,
            can_add_supernodes=True,
        )

    def archive_federation(self, flwr_aid: str, federation_id: str) -> None:
        """Archive a federation."""
        _ = flwr_aid
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            rec.archived = True

    def add_supernode(self, flwr_aid: str, federation_id: str, node_id: int) -> None:
        """Add a SuperNode to a federation."""
        _ = flwr_aid
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            rec.node_ids.add(node_id)
            _dbg(
                f"add_supernode fid={_normalize(federation_id)} node={node_id} "
                f"members={sorted(rec.node_ids)}"
            )

    def remove_supernode(self, flwr_aid: str, federation_id: str, node_id: int) -> None:
        """Remove a SuperNode from a federation."""
        _ = flwr_aid
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            rec.node_ids.discard(node_id)

    def remove_account(
        self, flwr_aid: str, federation_id: str, target_account_name: str | None
    ) -> str:
        """Remove an account from a federation (single-account: no-op)."""
        _ = (flwr_aid, federation_id, target_account_name)
        return flwr_aid

    # ------------------------------------------------------------------
    # Invitation operations
    # ------------------------------------------------------------------

    def create_invitation(
        self, flwr_aid: str, federation_id: str, invitee_account_name: str
    ) -> None:
        """Create an invitation for an account to join a federation."""
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is None or rec.archived:
                raise ValueError(f"Federation '{federation_id}' does not exist.")
            now = datetime.now(timezone.utc).isoformat()
            self._invitations.append(
                _InvitationRecord(
                    federation_id=rec.federation_id,
                    inviter_flwr_aid=flwr_aid,
                    inviter_account_name=self._accounts.get(flwr_aid, flwr_aid),
                    invitee_flwr_aid=invitee_account_name,
                    invitee_account_name=invitee_account_name,
                    status="pending",
                    created_at=now,
                    status_changed_at=now,
                )
            )

    def list_invitations(
        self, flwr_aid: str
    ) -> tuple[list[Invitation], list[Invitation]]:
        """List pending invitations created by and received by the account."""
        created: list[Invitation] = []
        received: list[Invitation] = []
        with self._lock:
            for inv in self._invitations:
                if inv.status != "pending":
                    continue
                proto = Invitation(
                    federation_name=inv.federation_id,
                    inviter=Account(id=inv.inviter_flwr_aid, name=inv.inviter_account_name),
                    invitee=Account(id=inv.invitee_flwr_aid, name=inv.invitee_account_name),
                    status=inv.status,
                    created_at=inv.created_at,
                    status_changed_at=inv.status_changed_at,
                )
                if inv.inviter_flwr_aid == flwr_aid:
                    created.append(proto)
                elif inv.invitee_flwr_aid == flwr_aid:
                    received.append(proto)
        return created, received

    def accept_invitation(self, flwr_aid: str, federation_id: str) -> None:
        """Accept a pending invitation and become a member."""
        self._set_invitation_status(flwr_aid, federation_id, "accepted")
        with self._lock:
            rec = self._federations.get(_normalize(federation_id))
            if rec is not None and not rec.archived:
                rec.members.setdefault(flwr_aid, "member")

    def reject_invitation(self, flwr_aid: str, federation_id: str) -> None:
        """Reject a pending invitation."""
        self._set_invitation_status(flwr_aid, federation_id, "rejected")

    def revoke_invitation(
        self, flwr_aid: str, federation_id: str, invitee_account_name: str
    ) -> None:
        """Revoke a pending invitation (single-account: match by federation)."""
        _ = (flwr_aid, invitee_account_name)
        self._set_invitation_status(flwr_aid, federation_id, "revoked")

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    def report_run_usage(self) -> None:
        """No usage reporting for the local deployment."""

    def can_execute(
        self, flwr_aid: str, action: ActionType, context: ActionContext
    ) -> None:
        """Allow every action (local, single-account deployment)."""
        _ = (flwr_aid, action, context)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _set_invitation_status(
        self, flwr_aid: str, federation_id: str, status: str
    ) -> None:
        target = _normalize(federation_id)
        with self._lock:
            for inv in self._invitations:
                if (
                    inv.status == "pending"
                    and _normalize(inv.federation_id) == target
                    and inv.invitee_flwr_aid == flwr_aid
                ):
                    inv.status = status
                    inv.status_changed_at = datetime.now(timezone.utc).isoformat()
                    return
        raise ValueError(
            f"No pending invitation for '{flwr_aid}' in federation '{federation_id}'."
        )
